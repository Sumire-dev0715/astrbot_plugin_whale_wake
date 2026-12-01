"""鲸醒的 SQLite 状态库（PLAN 3.13.1、3.13.6）。

状态放在插件数据目录下的一个 SQLite 文件里，这是"记忆不用 SQLite"的
例外，只针对鲸醒自己的状态。表覆盖：

- ``actions``          行动记录：只记动作，不记消息正文与记忆正文，按 ``action_keep_days`` 保留；
- ``pending_wakes``    待唤醒：她自己约的唤醒，睡眠与自我唤醒用；
- ``unread``           未读：睡着时收到的私聊消息按会话记数；
- ``blocks``           拉黑：按 platform_id + sender_id 记；
- ``deferred_handoffs`` 待交接：限量且到期，交给目标的真实模型回合；
- ``thread_messages``   递话线程：按 thread_id 记双方来回的内容，24 小时后到期；
- ``line_threads``      未回复线：按「来源→目标」记连续评估没回的轮次，24 小时后清；
- ``send_streaks``     连发计数：主动发消息时对方一直没回的连发条数；
- ``meta``             模式版本、睡眠状态，以及见过的私聊对象（称呼）也放这里。

睡眠/唤醒用 ``meta``、``pending_wakes``、``unread`` 三张表；发给别的私聊
用 ``send_streaks`` 与 ``meta`` 里的 ``peer:`` 项；递话评估的未回复计数用
``line_threads``；管理页只读这些表并做解封/取消，不改已有列的含义。行动
记录默认保留 ``action_keep_days`` 天（0 表示永久），由 main.py 在加载完成
后异步调用 :meth:`StateStore.purge_old_actions`。
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
import unicodedata
import uuid
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

SCHEMA_VERSION = 1
# wake_log 每次最多返回这么多条（PLAN 3.13.6）
MAX_LOG_LIMIT = 50
DEFAULT_LOG_LIMIT = 20
MAX_ACTION_REASON_CHARS = 200
_REASON_MARKUP = str.maketrans("<>[]", "＜＞［］")
# 近况块计入 1200 字上限。昵称可缩短，数字标识必须完整显示或整项省略。
BRIEF_FIELD_CHARS = 6
BRIEF_QQ_ID_CHARS = 20
OPERATOR_DASHBOARD = "管理页"
OPERATOR_ADMIN = "管理员"
OPERATOR_SYSTEM = "系统"
# 私聊对象存在 meta 里的键前缀，值为对方称呼；只记称呼，不记消息正文
PEER_META_PREFIX = "peer:"
MAX_DEFERRED_PER_TARGET = 3
MAX_DEFERRED_TOTAL = 100
DEFERRED_TTL_SECONDS = 24 * 60 * 60
DEFERRED_LEASE_SECONDS = 10 * 60
# 递话线程与待交接同样保留 24 小时（PLAN 3.14.1）
THREAD_TTL_SECONDS = DEFERRED_TTL_SECONDS
# 全局线程消息上限；超出后不再新建线程，已有线程照常续传
MAX_THREAD_MESSAGES = 500

# 插件配置的默认值与允许范围（PLAN 3.14）。配置页把鲸醒的设置收在
# 「鲸醒」分组下，读取时也认顶层同名键。
CONFIG_GROUP = "wake"
DEFAULT_MAX_HANDOFF_TURNS = 10
MIN_MAX_HANDOFF_TURNS = 1
MAX_MAX_HANDOFF_TURNS = 20
DEFAULT_THREAD_REPLY_DELAY_SECONDS = 10
MIN_THREAD_REPLY_DELAY_SECONDS = 0
MAX_THREAD_REPLY_DELAY_SECONDS = 120
DEFAULT_NO_REPLY_NOTIFICATION = True
DEFAULT_NO_REPLY_MESSAGE = "（系统提醒）你发出的递话，对方一直没有回应。"
MAX_SILENT_MESSAGE_CHARS = 300
DEFAULT_MAX_NO_REPLY_ROUNDS = 2
MIN_MAX_NO_REPLY_ROUNDS = 1
MAX_MAX_NO_REPLY_ROUNDS = 20
DEFAULT_ACTION_KEEP_DAYS = 365
ACTION_KEEP_FOREVER = 0
# 清理行动记录时每批删除的条数：分批提交，别让一次 DELETE 长时间占住写锁
PURGE_BATCH_SIZE = 5000

# 3.13.6 列出的全部动作。醒来、睡下、不回、约唤醒、取消唤醒、被唤醒、
# 主动发消息、拉黑、解除拉黑都由对应路径写入。另加唤醒跳过：对方一直没回、
# 连发已满时，到点的自我唤醒不发起（见 3.13.6 的连发限制）。
ACTION_WAKE = "wake"
ACTION_SLEEP = "sleep"
ACTION_SLEEP_REQUEST = "sleep_request"
ACTION_SLEEP_OPINION = "sleep_opinion"
ACTION_SKIP = "skip"
ACTION_WAKE_LATER = "wake_later"
ACTION_WAKE_CANCEL = "wake_cancel"
ACTION_WOKEN = "woken"
ACTION_WAKE_UNANSWERED = "wake_unanswered"
ACTION_SEND = "send"
ACTION_BLOCK = "block"
ACTION_UNBLOCK = "unblock"
ACTION_HANDOFF_QUEUED = "handoff_queued"
ACTION_HANDOFF_SKIPPED = "handoff_skipped"
ACTION_LIST_ACTIONS = "list_actions"
# 工具回执不代表已送达或有新的状态，近况块只显示实际行动。
CALL_ONLY_ACTIONS = (
    ACTION_HANDOFF_QUEUED, ACTION_LIST_ACTIONS, ACTION_SLEEP_REQUEST, ACTION_SLEEP_OPINION,
)

ACTION_LABELS = {
    ACTION_WAKE: "醒来",
    ACTION_SLEEP: "睡下",
    ACTION_SLEEP_REQUEST: "申请睡觉",
    ACTION_SLEEP_OPINION: "睡眠意见",
    ACTION_SKIP: "不回",
    ACTION_WAKE_LATER: "约唤醒",
    ACTION_WAKE_CANCEL: "取消唤醒",
    ACTION_WOKEN: "被唤醒",
    ACTION_WAKE_UNANSWERED: "跳过唤醒",
    ACTION_SEND: "主动发消息",
    ACTION_BLOCK: "拉黑",
    ACTION_UNBLOCK: "解除拉黑",
    ACTION_HANDOFF_QUEUED: "交接已排队",
    ACTION_HANDOFF_SKIPPED: "跳过交接",
    ACTION_LIST_ACTIONS: "查询行动",
}

# These actions were written with the affected person's ID in target. Their UMO
# may instead belong to the caller, so never fall back to it if target is unknown.
_PEER_FROM_TARGET = (
    ACTION_BLOCK, ACTION_UNBLOCK, ACTION_SEND, ACTION_HANDOFF_QUEUED, ACTION_HANDOFF_SKIPPED,
)
_PEER_FROM_UMO = (
    ACTION_WAKE, ACTION_SLEEP, ACTION_SLEEP_REQUEST, ACTION_SLEEP_OPINION, ACTION_SKIP,
    ACTION_WAKE_LATER, ACTION_WAKE_CANCEL, ACTION_WOKEN, ACTION_WAKE_UNANSWERED, ACTION_LIST_ACTIONS,
)


def _action_peer_id(action: str, platform_id: str, umo: str, target: str) -> str:
    if not platform_id:
        return ""
    prefix = f"{platform_id}:FriendMessage:"
    session_id = umo.removeprefix(prefix)
    if umo and (session_id == umo or not session_id or ":" in session_id):
        return ""
    if action in _PEER_FROM_TARGET:
        candidate = target
    elif action in _PEER_FROM_UMO:
        candidate = session_id
    else:
        return ""
    return candidate if candidate.isascii() and candidate.isdigit() else ""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    action TEXT NOT NULL,
    platform_id TEXT NOT NULL DEFAULT '',
    umo TEXT NOT NULL DEFAULT '',
    peer_name TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    peer_id TEXT NOT NULL DEFAULT '',
    actor_name TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_actions_ts ON actions (ts);
CREATE TABLE IF NOT EXISTS pending_wakes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform_id TEXT NOT NULL,
    umo TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'at',
    due_at REAL NOT NULL,
    window_end REAL,
    repeat_total INTEGER NOT NULL DEFAULT 1,
    repeat_done INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS unread (
    platform_id TEXT NOT NULL,
    umo TEXT NOT NULL,
    peer_name TEXT NOT NULL DEFAULT '',
    count INTEGER NOT NULL DEFAULT 0,
    first_at REAL NOT NULL,
    last_at REAL NOT NULL,
    PRIMARY KEY (platform_id, umo)
);
CREATE TABLE IF NOT EXISTS unread_arrivals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform_id TEXT NOT NULL,
    umo TEXT NOT NULL,
    count INTEGER NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_unread_arrivals_session
    ON unread_arrivals (platform_id, umo, id);
-- A pre-upgrade unread aggregate is a single arrival for snapshot purposes.
INSERT INTO unread_arrivals (platform_id, umo, count, ts)
SELECT platform_id, umo, count, first_at FROM unread
WHERE NOT EXISTS (
    SELECT 1 FROM unread_arrivals
    WHERE unread_arrivals.platform_id = unread.platform_id
      AND unread_arrivals.umo = unread.umo
);
CREATE TABLE IF NOT EXISTS blocks (
    platform_id TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    peer_name TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    PRIMARY KEY (platform_id, sender_id)
);
CREATE TABLE IF NOT EXISTS deferred_handoffs (
    id INTEGER PRIMARY KEY,
    platform_id TEXT NOT NULL,
    source_umo TEXT NOT NULL,
    target_umo TEXT NOT NULL,
    note TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_deferred_target ON deferred_handoffs (platform_id, target_umo);
CREATE TABLE IF NOT EXISTS thread_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL,
    platform_id TEXT NOT NULL,
    source_umo TEXT NOT NULL,
    target_umo TEXT NOT NULL,
    turn INTEGER NOT NULL,
    content TEXT NOT NULL,
    ts REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_thread_id ON thread_messages (thread_id);
CREATE INDEX IF NOT EXISTS idx_thread_target ON thread_messages (platform_id, target_umo);
CREATE TABLE IF NOT EXISTS line_threads (
    platform_id TEXT NOT NULL,
    source_umo TEXT NOT NULL,
    target_umo TEXT NOT NULL,
    thread_id TEXT NOT NULL DEFAULT '',
    no_reply_streak INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (platform_id, source_umo, target_umo)
);
CREATE TABLE IF NOT EXISTS send_streaks (
    platform_id TEXT NOT NULL,
    umo TEXT NOT NULL,
    streak INTEGER NOT NULL DEFAULT 0,
    last_sent_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (platform_id, umo)
);
"""


@dataclass(frozen=True)
class ActionRecord:
    """一条行动记录。没有消息正文、记忆正文这类字段。"""

    id: int
    ts: float
    action: str
    platform_id: str
    umo: str
    peer_name: str
    target: str
    reason: str
    peer_id: str = ""
    actor_name: str = ""

    @property
    def label(self) -> str:
        return ACTION_LABELS.get(self.action, self.action)


@dataclass(frozen=True)
class BlockRecord:
    """一条拉黑记录。"""

    platform_id: str
    sender_id: str
    peer_name: str
    reason: str
    created_at: float


@dataclass(frozen=True)
class PendingWake:
    """一条约好的唤醒。``repeat_total`` / ``repeat_done`` 表示不定时唤醒的次数。"""

    id: int
    platform_id: str
    umo: str
    kind: str
    due_at: float
    window_end: float | None
    repeat_total: int
    repeat_done: int
    note: str
    created_at: float


@dataclass(frozen=True)
class UnreadRecord:
    """一个会话里睡着时收到的未读。只记条数与时间，不记正文。"""

    platform_id: str
    umo: str
    peer_name: str
    count: int
    first_at: float
    last_at: float
    through_id: int


def parse_time(value: str | int | float | None, *, end_of_day: bool = False) -> float | None:
    """把 wake_log 的时间参数转成时间戳；空串表示不限。

    接受 ``YYYY-MM-DD``、``YYYY-MM-DD HH:MM[:SS]``、ISO 8601（T 分隔）
    和秒级时间戳（数字或数字字符串）。只写日期时，起始按当天 0 点算，
    结束按当天最后一秒算。时区用本机时区（与行动记录显示一致）。
    """
    text = str(value).strip() if value is not None else ""
    if not text:
        return None
    if re.fullmatch(r"\d{9,}", text):
        return float(text)
    normalized = text.replace("/", "-").replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(normalized, fmt)
        except ValueError:
            continue
        if fmt == "%Y-%m-%d" and end_of_day:
            parsed = parsed + timedelta(days=1) - timedelta(seconds=1)
        return parsed.timestamp()
    raise ValueError(
        f"时间「{text}」看不懂，请用 2026-11-27 或 2026-11-27 10:00 这样的格式。"
    )


def format_ts(ts: float) -> str:
    """行动记录里显示的时间，精确到分钟。"""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def format_action_reason(reason: str, *, summary: str = "") -> str:
    """把自由文本压成有长度限制的一行，可附在已有的时间摘要之后。"""
    if not isinstance(reason, str):
        return summary
    text = "".join(
        " " if char.isspace() else char
        for char in reason
        if char.isspace() or not unicodedata.category(char).startswith("C")
    )
    text = " ".join(text.split()).translate(_REASON_MARKUP)
    text = text[:MAX_ACTION_REASON_CHARS].rstrip()
    return "；".join(part for part in (summary, text) if part)


def format_action(record: ActionRecord) -> str:
    """把一条行动记录排成一行，供 whale_list_actions 交给模型。"""
    parts = [f"{format_ts(record.ts)} {record.label}"]
    if record.peer_id:
        parts.append(f"对方 QQ ID：{record.peer_id}")
    if record.target and record.target != record.peer_id:
        parts.append(f"目标：{record.target}")
    if record.reason:
        parts.append(f"原因：{record.reason}")
    if record.umo:
        parts.append(f"会话：{record.umo}")
    return " · ".join(parts)


def _brief_field(text: str) -> str:
    """把近况块中的非 QQ 目标压成单行短标签。"""
    value = " ".join(str(text or "").split())
    value = (
        value.replace("<", "＜")
        .replace(">", "＞")
        .replace("[", "［")
        .replace("]", "］")
        .replace("｜", "|")
    )
    if len(value) <= BRIEF_FIELD_CHARS:
        return value
    return value[:BRIEF_FIELD_CHARS]


def format_action_brief(record: ActionRecord) -> str:
    """把行动压成时间、动作与对方 QQ（或短目标），不带原因与会话。"""
    parts = [time.strftime("%m-%d %H:%M", time.localtime(record.ts)), record.label]
    if record.peer_id and len(record.peer_id) <= BRIEF_QQ_ID_CHARS:
        parts.append(f"QQ {record.peer_id}")
    elif not record.peer_id and record.target:
        target = _brief_field(record.target)
        if record.action not in _PEER_FROM_TARGET and not (
            record.target.isdigit() and len(target) != len(record.target)
        ):
            parts.append("→" + target)
    return " ".join(parts)


def _config_value(config, key: str, default):
    """读插件配置里的一个值；兼容「鲸醒」分组与顶层两种写法。"""
    if not isinstance(config, Mapping):
        return default
    group = config.get(CONFIG_GROUP)
    if isinstance(group, Mapping) and key in group:
        return group[key]
    return config.get(key, default)


def _config_int(
    config, key: str, default: int, *, minimum: int, maximum: int | None = None
) -> int:
    """读整数配置；读不出时用默认值，越界收到最近的边界。"""
    raw = _config_value(config, key, default)
    try:
        value = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        value = default
    if maximum is not None:
        value = min(value, maximum)
    return max(value, minimum)


def read_max_handoff_turns(config) -> int:
    """一条递话线程最多几条消息（双向合计）；默认 10，范围 1–20。"""
    return _config_int(
        config, "max_handoff_turns", DEFAULT_MAX_HANDOFF_TURNS,
        minimum=MIN_MAX_HANDOFF_TURNS, maximum=MAX_MAX_HANDOFF_TURNS,
    )


def read_thread_reply_delay_seconds(config) -> int:
    """回传后隔多久再触发来源的下一轮；默认 10 秒，范围 0–120。"""
    return _config_int(
        config, "thread_reply_delay_seconds", DEFAULT_THREAD_REPLY_DELAY_SECONDS,
        minimum=MIN_THREAD_REPLY_DELAY_SECONDS, maximum=MAX_THREAD_REPLY_DELAY_SECONDS,
    )


@dataclass(frozen=True, slots=True)
class SilentModeConfig:
    """静默模式的读取结果：是否通知、通知正文、连续多少轮才通知。"""

    notify: bool
    message: str
    max_rounds: int


def _config_bool(section, key: str, default: bool) -> bool:
    """读一个布尔项；字符串按常见写法解析，读不出时用默认值。"""
    value = section.get(key, default) if isinstance(section, Mapping) else default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "off", "")
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _silent_message(value) -> str:
    """通知正文压成单行并限制长度；空串回落默认值。"""
    message = " ".join(str(value or "").split())
    if not message:
        return DEFAULT_NO_REPLY_MESSAGE
    return message[:MAX_SILENT_MESSAGE_CHARS]


def read_silent_mode(config) -> SilentModeConfig:
    """读静默模式配置；兼容顶层与「鲸醒」分组两种放法。

    ``no_reply_notification`` 默认开；``no_reply_message`` 压成单行、最多
    300 字，空串回落默认提醒；``max_no_reply_rounds`` 默认 2，范围 1–20。
    """
    section = _config_value(config, "silent_mode", {})
    if not isinstance(section, Mapping):
        section = {}
    raw_rounds = section.get("max_no_reply_rounds", DEFAULT_MAX_NO_REPLY_ROUNDS)
    try:
        rounds = int(float(raw_rounds))
    except (TypeError, ValueError, OverflowError):
        rounds = DEFAULT_MAX_NO_REPLY_ROUNDS
    rounds = max(MIN_MAX_NO_REPLY_ROUNDS, min(MAX_MAX_NO_REPLY_ROUNDS, rounds))
    return SilentModeConfig(
        notify=_config_bool(
            section, "no_reply_notification", DEFAULT_NO_REPLY_NOTIFICATION,
        ),
        message=_silent_message(section.get("no_reply_message", DEFAULT_NO_REPLY_MESSAGE)),
        max_rounds=rounds,
    )


def read_action_keep_days(config) -> int:
    """行动记录保留天数；默认 365，0 或负数表示永久保留。"""
    return _config_int(
        config, "action_keep_days", DEFAULT_ACTION_KEEP_DAYS,
        minimum=ACTION_KEEP_FOREVER,
    )


def _pending_from_row(row) -> PendingWake:
    window_end = row["window_end"]
    return PendingWake(
        id=int(row["id"]),
        platform_id=str(row["platform_id"]),
        umo=str(row["umo"]),
        kind=str(row["kind"]),
        due_at=float(row["due_at"]),
        window_end=None if window_end is None else float(window_end),
        repeat_total=int(row["repeat_total"]),
        repeat_done=int(row["repeat_done"]),
        note=str(row["note"]),
        created_at=float(row["created_at"]),
    )


@dataclass(frozen=True, slots=True)
class DeferredHandoff:
    """一条待交接资料。

    ``is_feedback`` 只用于读取旧队列里的回传；递话评估不再产生回传，
    这个字段进入只读兼容期。
    """

    note: str
    is_feedback: bool = False


@dataclass(frozen=True)
class ThreadMessage:
    """一条递话线程消息。保留来源与目标会话，方便区分发送方向。"""

    id: int
    thread_id: str
    platform_id: str
    source_umo: str
    target_umo: str
    turn: int
    content: str
    ts: float
    expires_at: float


class StateStore:
    """插件数据目录下的状态库；每次操作用一个短连接。"""

    def __init__(self, path: Path):
        self.path = Path(path)

    # ------------------------------------------------------------ 建库

    def _connect(self) -> sqlite3.Connection:
        # 短超时：状态库只在本进程里读写，别让一条外部锁把事件循环拖住
        conn = sqlite3.connect(self.path, timeout=1.0)
        conn.row_factory = sqlite3.Row
        return conn

    def init(self) -> None:
        """建表并检查模式版本；版本对不上时拒绝加载，免得写坏数据。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            conn.executescript(_SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            else:
                try:
                    version = int(row["value"])
                except (TypeError, ValueError):
                    version = -1
                if version != SCHEMA_VERSION:
                    raise RuntimeError(
                        "鲸醒状态库的模式版本是 "
                        f"{row['value']}，插件只支持 {SCHEMA_VERSION}。"
                        "请换回对应版本的插件；需要降级时先备份状态库，"
                        "不要直接删库。"
                    )
            # Additive migration keeps existing deferred notes and their expiry.
            columns = {column["name"] for column in conn.execute("PRAGMA table_info(deferred_handoffs)")}
            if "claim_token" not in columns:
                conn.execute("ALTER TABLE deferred_handoffs ADD COLUMN claim_token TEXT NOT NULL DEFAULT ''")
            if "claim_until" not in columns:
                conn.execute("ALTER TABLE deferred_handoffs ADD COLUMN claim_until REAL NOT NULL DEFAULT 0")
            if "is_feedback" not in columns:
                conn.execute("ALTER TABLE deferred_handoffs ADD COLUMN is_feedback INTEGER NOT NULL DEFAULT 0")
            action_columns = {column["name"] for column in conn.execute("PRAGMA table_info(actions)")}
            if "peer_id" not in action_columns:
                conn.execute("ALTER TABLE actions ADD COLUMN peer_id TEXT NOT NULL DEFAULT ''")
                # One transaction, bounded batches, and no guesses about legacy operators.
                rows = conn.execute("SELECT id, action, platform_id, umo, target FROM actions")
                while batch := rows.fetchmany(1000):
                    updates = []
                    for row in batch:
                        peer_id = _action_peer_id(row["action"], row["platform_id"], row["umo"], row["target"])
                        if peer_id:
                            updates.append((peer_id, row["id"]))
                    conn.executemany("UPDATE actions SET peer_id = ? WHERE id = ?", updates)
            if "actor_name" not in action_columns:
                conn.execute("ALTER TABLE actions ADD COLUMN actor_name TEXT NOT NULL DEFAULT ''")
            conn.commit()

    async def purge_old_actions(self, keep_days: int) -> int:
        """删掉超过 ``keep_days`` 天的行动记录，返回删除条数。

        加载时由 main.py 在 init() 之后再调用，不阻塞启动；0 或负数表示
        永久保留。每批删除放到线程里执行，批与批之间回到事件循环；卸载时
        取消协程只会停掉下一批，不会让工作线程把整段积压跑完。
        """
        try:
            days = int(float(keep_days))
        except (TypeError, ValueError, OverflowError):
            return 0
        if days <= ACTION_KEEP_FOREVER:
            return 0
        cutoff = time.time() - days * 24 * 60 * 60
        removed = 0
        while True:
            count = await asyncio.to_thread(self._purge_old_actions_batch, cutoff)
            removed += int(count)
            if count < PURGE_BATCH_SIZE:
                return removed

    def _purge_old_actions_batch(self, cutoff: float) -> int:
        """删一批超龄记录；调用方按批数循环，取消协程时最多再跑完这一批。"""
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                "DELETE FROM actions WHERE id IN "
                "(SELECT id FROM actions WHERE ts < ? LIMIT ?)",
                (cutoff, PURGE_BATCH_SIZE),
            )
            conn.commit()
            return int(cursor.rowcount)

    # -------------------------------------------------------- 行动记录

    def record_action(
        self,
        action: str,
        *,
        platform_id: str = "",
        umo: str = "",
        peer_name: str = "",
        target: str = "",
        reason: str = "",
        actor_name: str = "",
        ts: float | None = None,
    ) -> int:
        """记一条行动。调用方只传动作和定位信息，不传任何正文。"""
        if action not in ACTION_LABELS:
            raise ValueError(f"未知的行动记录类型：{action}")
        moment = time.time() if ts is None else float(ts)
        platform_id, umo, target = str(platform_id or ""), str(umo or ""), str(target or "")
        peer_id = _action_peer_id(action, platform_id, umo, target)
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                "INSERT INTO actions "
                "(ts, action, platform_id, umo, peer_name, target, reason, peer_id, actor_name) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    moment, action, platform_id, umo, str(peer_name or ""), target,
                    str(reason or ""), peer_id, str(actor_name or ""),
                ),
            )
            conn.commit()
            return int(cursor.lastrowid or 0)

    def query_actions(
        self,
        start: float | None = None,
        end: float | None = None,
        limit: int = DEFAULT_LOG_LIMIT,
        *,
        platform_id: str | None = None,
        action: str | None = None,
        exclude_actions: tuple[str, ...] = (),
    ) -> list[ActionRecord]:
        """按时间段/机器人/动作查行动记录，从新到旧；最多 MAX_LOG_LIMIT 条。"""
        count = max(1, min(int(limit), MAX_LOG_LIMIT))
        sql = (
            "SELECT id, ts, action, platform_id, umo, peer_name, target, reason, peer_id, actor_name "
            "FROM actions WHERE 1 = 1"
        )
        params: list = []
        if start is not None:
            sql += " AND ts >= ?"
            params.append(start)
        if end is not None:
            sql += " AND ts <= ?"
            params.append(end)
        if platform_id is not None:
            sql += " AND platform_id = ?"
            params.append(str(platform_id))
        if action is not None:
            sql += " AND action = ?"
            params.append(str(action))
        if exclude_actions:
            placeholders = ", ".join("?" for _ in exclude_actions)
            sql += f" AND action NOT IN ({placeholders})"
            params.extend(exclude_actions)
        sql += " ORDER BY ts DESC, id DESC LIMIT ?"
        params.append(count)
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            ActionRecord(
                id=int(row["id"]),
                ts=float(row["ts"]),
                action=str(row["action"]),
                platform_id=str(row["platform_id"]),
                umo=str(row["umo"]),
                peer_name=str(row["peer_name"]),
                target=str(row["target"]),
                reason=str(row["reason"]),
                peer_id=str(row["peer_id"]),
                actor_name=str(row["actor_name"]),
            )
            for row in rows
        ]

    # ------------------------------------------------------------ 全局状态

    def get_meta(self, key: str, default: str = "") -> str:
        """读一个全局状态值；没有时返回默认值。睡眠状态也放在这里。"""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = ?", (str(key),)
            ).fetchone()
        return default if row is None else str(row["value"])

    def set_meta(self, key: str, value: str) -> None:
        """写一个全局状态值。"""
        with closing(self._connect()) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (str(key), str(value)),
            )
            conn.commit()

    def delete_meta(self, key: str) -> None:
        with closing(self._connect()) as conn:
            conn.execute("DELETE FROM meta WHERE key = ?", (str(key),))
            conn.commit()

    def replace_meta_and_delete(
        self, values: Mapping[str, str], delete_keys: tuple[str, ...] = ()
    ) -> None:
        """一次事务里写若干 meta 并删掉旧键，中途出错整体回滚。"""
        with closing(self._connect()) as conn, conn:
            conn.executemany(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                [(str(key), str(value)) for key, value in values.items()],
            )
            if delete_keys:
                conn.executemany(
                    "DELETE FROM meta WHERE key = ?",
                    [(str(key),) for key in delete_keys],
                )

    def list_meta(self, prefix: str = "") -> list[tuple[str, str]]:
        """列出键以 prefix 开头的全局状态；meta 很小，直接在 Python 里筛。"""
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT key, value FROM meta").fetchall()
        return [
            (str(row["key"]), str(row["value"]))
            for row in rows
            if str(row["key"]).startswith(prefix)
        ]

    # ------------------------------------------------------ 私聊对象称呼

    def remember_peer(
        self, platform_id: str, sender_id: str, peer_name: str
    ) -> None:
        """记下一个私聊过的对象与称呼，供 wake_send 按称呼找人。

        只存称呼，不存消息正文。称为空时不写，免得把已有称呼覆盖成空；
        称呼没变时不重复写库。
        """
        name = str(peer_name or "").strip()
        sender_id = str(sender_id or "").strip()
        if not sender_id or not name:
            return
        key = f"{PEER_META_PREFIX}{platform_id}:{sender_id}"
        if self.get_meta(key) == name:
            return
        self.set_meta(key, name)

    def get_peer_name(self, platform_id: str, sender_id: str) -> str:
        """按机器人 + QQ 号取记下的称呼；没记过时返回空串。"""
        return self.get_meta(f"{PEER_META_PREFIX}{platform_id}:{sender_id}")

    def find_peers_by_name(
        self, platform_id: str, name: str
    ) -> list[tuple[str, str]]:
        """按称呼找这个机器人私聊过的对象，返回 [(sender_id, peer_name)]。"""
        name = str(name or "").strip()
        if not name:
            return []
        prefix = f"{PEER_META_PREFIX}{platform_id}:"
        result: list[tuple[str, str]] = []
        for key, value in self.list_meta(prefix):
            if value == name:
                result.append((key[len(prefix) :], value))
        return sorted(result)

    # ---------------------------------------------------------- 待交接

    @staticmethod
    def _prune_handoffs(conn: sqlite3.Connection, now: float) -> None:
        conn.execute("DELETE FROM deferred_handoffs WHERE expires_at <= ?", (now,))
        conn.execute("DELETE FROM thread_messages WHERE expires_at <= ?", (now,))
        # 未回复线同样 24 小时过期，避免长期只增不减
        conn.execute("DELETE FROM line_threads WHERE updated_at <= ?", (now - THREAD_TTL_SECONDS,))

    @staticmethod
    def _insert_deferred(
        conn: sqlite3.Connection, platform_id: str, source_umo: str, target_umo: str,
        note: str, expires_at: float, *, is_feedback: bool = False,
    ) -> bool:
        cursor = conn.execute(
            "INSERT INTO deferred_handoffs "
            "(platform_id, source_umo, target_umo, note, expires_at, is_feedback) "
            "SELECT ?, ?, ?, ?, ?, ? "
            "WHERE (SELECT COUNT(*) FROM deferred_handoffs) < ? "
            "AND (SELECT COUNT(*) FROM deferred_handoffs WHERE platform_id = ? AND target_umo = ?) < ?",
            (platform_id, source_umo, target_umo, note, expires_at, is_feedback,
             MAX_DEFERRED_TOTAL, platform_id, target_umo, MAX_DEFERRED_PER_TARGET),
        )
        return cursor.rowcount == 1

    def queue_feedback(
        self, platform_id: str, source_umo: str, target_umo: str, note: str,
    ) -> bool:
        """把一条回传写进 target_umo 的待读收件箱，随目标下条真实消息读取。

        已无生产入口：递话评估不再产生回传。保留给旧队列读取与兼容测试，
        旧记录 24 小时后自然清空。
        """
        with closing(self._connect()) as conn, conn:
            now = time.time()
            self._prune_handoffs(conn, now)
            return self._insert_deferred(
                conn, platform_id, source_umo, target_umo, note,
                now + DEFERRED_TTL_SECONDS, is_feedback=True,
            )

    def claim_handoffs(self, platform_id: str, target_umo: str) -> tuple[str, list[DeferredHandoff]]:
        """Lease available notes in FIFO order. Only the claim holder can settle them."""
        now = time.time()
        token = uuid.uuid4().hex
        with closing(self._connect()) as conn, conn:
            self._prune_handoffs(conn, now)
            conn.execute(
                "UPDATE deferred_handoffs SET claim_token = ?, claim_until = ? "
                "WHERE platform_id = ? AND target_umo = ? AND claim_until <= ?",
                (token, now + DEFERRED_LEASE_SECONDS, platform_id, target_umo, now),
            )
            rows = conn.execute(
                "SELECT note, is_feedback FROM deferred_handoffs "
                "WHERE claim_token = ? ORDER BY id",
                (token,),
            ).fetchall()
            return (token, [DeferredHandoff(row["note"], bool(row["is_feedback"]))
                            for row in rows]) if rows else ("", [])

    def settle_handoffs(self, token: str, *, processed: bool) -> None:
        """Acknowledge a successful turn, or make its surviving notes available again."""
        if not token:
            return
        with closing(self._connect()) as conn, conn:
            self._prune_handoffs(conn, time.time())
            if processed:
                conn.execute("DELETE FROM deferred_handoffs WHERE claim_token = ?", (token,))
            else:
                conn.execute(
                    "UPDATE deferred_handoffs SET claim_token = '', claim_until = 0 WHERE claim_token = ?",
                    (token,),
                )

    # ---------------------------------------------------------- 递话线程

    def write_thread_message(
        self,
        thread_id: str,
        platform_id: str,
        source_umo: str,
        target_umo: str,
        turn: int,
        content: str,
        *,
        ts: float | None = None,
    ) -> int:
        """记一条递话线程消息，返回编号；线程与待交接同样保留 24 小时。"""
        moment = time.time() if ts is None else float(ts)
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                "INSERT INTO thread_messages "
                "(thread_id, platform_id, source_umo, target_umo, turn, content, ts, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(thread_id or ""),
                    str(platform_id or ""),
                    str(source_umo or ""),
                    str(target_umo or ""),
                    int(turn),
                    str(content or ""),
                    moment,
                    moment + THREAD_TTL_SECONDS,
                ),
            )
            conn.commit()
            return int(cursor.lastrowid or 0)

    def read_thread_messages(
        self,
        thread_id: str,
        *,
        platform_id: str | None = None,
        now: float | None = None,
    ) -> list[ThreadMessage]:
        """按轮次从早到晚读一条线程尚未到期的消息，可按机器人过滤。"""
        moment = time.time() if now is None else float(now)
        sql = (
            "SELECT id, thread_id, platform_id, source_umo, target_umo, "
            "turn, content, ts, expires_at FROM thread_messages "
            "WHERE thread_id = ? AND expires_at > ?"
        )
        params: list = [str(thread_id or ""), moment]
        if platform_id is not None:
            sql += " AND platform_id = ?"
            params.append(str(platform_id))
        sql += " ORDER BY turn ASC, id ASC"
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            ThreadMessage(
                id=int(row["id"]),
                thread_id=str(row["thread_id"]),
                platform_id=str(row["platform_id"]),
                source_umo=str(row["source_umo"]),
                target_umo=str(row["target_umo"]),
                turn=int(row["turn"]),
                content=str(row["content"]),
                ts=float(row["ts"]),
                expires_at=float(row["expires_at"]),
            )
            for row in rows
        ]

    def count_thread_turns(
        self,
        thread_id: str,
        *,
        platform_id: str | None = None,
        now: float | None = None,
    ) -> int:
        """一条线程尚未到期的消息条数（双向合计），可按机器人过滤。"""
        moment = time.time() if now is None else float(now)
        sql = "SELECT COUNT(*) FROM thread_messages WHERE thread_id = ? AND expires_at > ?"
        params: list = [str(thread_id or ""), moment]
        if platform_id is not None:
            sql += " AND platform_id = ?"
            params.append(str(platform_id))
        with closing(self._connect()) as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row[0])

    def count_thread_messages(self, *, now: float | None = None) -> int:
        """全局尚未到期的线程消息总数；新建线程前判断 500 条上限用。"""
        moment = time.time() if now is None else float(now)
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM thread_messages WHERE expires_at > ?",
                (moment,),
            ).fetchone()
        return int(row[0])

    def prune_thread_messages(self, now: float) -> int:
        """删掉 ``now`` 时已经到期的线程消息，返回删除条数。"""
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                "DELETE FROM thread_messages WHERE expires_at <= ?", (float(now),)
            )
            conn.commit()
            return int(cursor.rowcount)

    # ---------------------------------------------------------- 待唤醒

    def add_pending(
        self,
        platform_id: str,
        umo: str,
        due_at: float,
        *,
        kind: str = "at",
        window_end: float | None = None,
        repeat_total: int = 1,
        note: str = "",
        ts: float | None = None,
    ) -> int:
        """挂一个唤醒，返回编号。不定时唤醒用一条记录记多次。"""
        moment = time.time() if ts is None else float(ts)
        total = max(1, int(repeat_total))
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                "INSERT INTO pending_wakes "
                "(platform_id, umo, kind, due_at, window_end, repeat_total, "
                "repeat_done, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (
                    str(platform_id or ""),
                    str(umo or ""),
                    str(kind or "at"),
                    float(due_at),
                    None if window_end is None else float(window_end),
                    total,
                    str(note or ""),
                    moment,
                ),
            )
            conn.commit()
            return int(cursor.lastrowid or 0)

    def get_pending(self, pending_id: int) -> PendingWake | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT id, platform_id, umo, kind, due_at, window_end, "
                "repeat_total, repeat_done, note, created_at "
                "FROM pending_wakes WHERE id = ?",
                (int(pending_id),),
            ).fetchone()
        return None if row is None else _pending_from_row(row)

    def list_pending(
        self, *, platform_id: str | None = None, umo: str | None = None
    ) -> list[PendingWake]:
        """列出待唤醒，按到点时间从早到晚。"""
        sql = (
            "SELECT id, platform_id, umo, kind, due_at, window_end, "
            "repeat_total, repeat_done, note, created_at FROM pending_wakes "
            "WHERE 1 = 1"
        )
        params: list[str] = []
        if platform_id is not None:
            sql += " AND platform_id = ?"
            params.append(str(platform_id))
        if umo is not None:
            sql += " AND umo = ?"
            params.append(str(umo))
        sql += " ORDER BY due_at ASC, id ASC"
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_pending_from_row(row) for row in rows]

    def count_pending(
        self, *, platform_id: str | None = None, umo: str | None = None
    ) -> int:
        sql = "SELECT COUNT(*) FROM pending_wakes WHERE 1 = 1"
        params: list[str] = []
        if platform_id is not None:
            sql += " AND platform_id = ?"
            params.append(str(platform_id))
        if umo is not None:
            sql += " AND umo = ?"
            params.append(str(umo))
        with closing(self._connect()) as conn:
            return int(conn.execute(sql, params).fetchone()[0])

    def advance_pending(self, pending_id: int, due_at: float) -> bool:
        """不定时唤醒醒过一次：次数 +1，改到下一次。"""
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                "UPDATE pending_wakes "
                "SET repeat_done = repeat_done + 1, due_at = ? WHERE id = ?",
                (float(due_at), int(pending_id)),
            )
            conn.commit()
            return cursor.rowcount > 0

    def reschedule_pending(self, pending_id: int, due_at: float) -> bool:
        """投递失败时把同一条唤醒往后挪，次数不变。"""
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                "UPDATE pending_wakes SET due_at = ? WHERE id = ?",
                (float(due_at), int(pending_id)),
            )
            conn.commit()
            return cursor.rowcount > 0

    def delete_pending(self, pending_id: int) -> bool:
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                "DELETE FROM pending_wakes WHERE id = ?", (int(pending_id),)
            )
            conn.commit()
            return cursor.rowcount > 0

    # ------------------------------------------------------------ 未读

    def add_unread(
        self,
        platform_id: str,
        umo: str,
        peer_name: str = "",
        *,
        count: int = 1,
        ts: float | None = None,
    ) -> None:
        """记一条未读；同一会话累加条数，``first_at`` 保持最早那条。"""
        moment = time.time() if ts is None else float(ts)
        platform_id, umo = str(platform_id or ""), str(umo or "")
        count = max(1, int(count))
        with closing(self._connect()) as conn:
            conn.execute(
                "INSERT INTO unread_arrivals (platform_id, umo, count, ts) "
                "VALUES (?, ?, ?, ?)",
                (platform_id, umo, count, moment),
            )
            conn.execute(
                "INSERT INTO unread "
                "(platform_id, umo, peer_name, count, first_at, last_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(platform_id, umo) DO UPDATE SET "
                "count = unread.count + excluded.count, "
                "last_at = excluded.last_at, "
                "peer_name = CASE WHEN excluded.peer_name <> '' "
                "THEN excluded.peer_name ELSE unread.peer_name END",
                (platform_id, umo, str(peer_name or ""), count, moment, moment),
            )
            conn.commit()

    def list_unread(self, *, platform_id: str | None = None) -> list[UnreadRecord]:
        """列出有未读的会话，按最早未读时间从早到晚。"""
        sql = (
            "SELECT platform_id, umo, peer_name, count, first_at, last_at, "
            "(SELECT MAX(id) FROM unread_arrivals "
            "WHERE platform_id = unread.platform_id AND umo = unread.umo) AS through_id "
            "FROM unread WHERE 1 = 1"
        )
        params: list[str] = []
        if platform_id is not None:
            sql += " AND platform_id = ?"
            params.append(str(platform_id))
        sql += " ORDER BY first_at ASC, umo ASC"
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            UnreadRecord(
                platform_id=str(row["platform_id"]),
                umo=str(row["umo"]),
                peer_name=str(row["peer_name"]),
                count=int(row["count"]),
                first_at=float(row["first_at"]),
                last_at=float(row["last_at"]),
                through_id=int(row["through_id"]),
            )
            for row in rows
        ]

    def get_unread(self, platform_id: str, umo: str) -> UnreadRecord | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT platform_id, umo, peer_name, count, first_at, last_at, "
                "(SELECT MAX(id) FROM unread_arrivals "
                "WHERE platform_id = unread.platform_id AND umo = unread.umo) AS through_id "
                "FROM unread WHERE platform_id = ? AND umo = ?",
                (str(platform_id or ""), str(umo or "")),
            ).fetchone()
        if row is None:
            return None
        return UnreadRecord(
            platform_id=str(row["platform_id"]),
            umo=str(row["umo"]),
            peer_name=str(row["peer_name"]),
            count=int(row["count"]),
            first_at=float(row["first_at"]),
            last_at=float(row["last_at"]),
            through_id=int(row["through_id"]),
        )

    def persist_manual_wake(
        self, sleep_key: str, until_key: str, reminder: tuple[str, str],
    ) -> None:
        """Commit the wake transition and its pending reminder together."""
        with closing(self._connect()) as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                ((sleep_key, "0"), (until_key, ""), reminder),
            )
            conn.commit()

    def ack_unread_snapshot(
        self,
        platform_id: str,
        umo: str,
        through_id: int | None,
        *,
        reminder: tuple[str, str] | None = None,
    ) -> None:
        """Acknowledge only arrivals and the exact reminder captured by a wake round."""
        target = (platform_id, umo)
        with closing(self._connect()) as conn:
            if through_id is not None:
                arrivals = conn.execute(
                    "DELETE FROM unread_arrivals WHERE platform_id = ? AND umo = ? AND id <= ?",
                    (*target, through_id),
                )
                if arrivals.rowcount:
                    remaining = conn.execute(
                        "SELECT SUM(count) AS count, MIN(ts) AS first_at "
                        "FROM unread_arrivals WHERE platform_id = ? AND umo = ?",
                        target,
                    ).fetchone()
                    if remaining["count"] is None:
                        conn.execute("DELETE FROM unread WHERE platform_id = ? AND umo = ?", target)
                    else:
                        conn.execute(
                            "UPDATE unread SET count = ?, first_at = ? WHERE platform_id = ? AND umo = ?",
                            (remaining["count"], remaining["first_at"], *target),
                        )
            if reminder is not None:
                conn.execute("DELETE FROM meta WHERE key = ? AND value = ?", reminder)
            conn.commit()

    def clear_unread(self, platform_id: str, umo: str) -> int:
        target = (str(platform_id or ""), str(umo or ""))
        with closing(self._connect()) as conn:
            conn.execute("DELETE FROM unread_arrivals WHERE platform_id = ? AND umo = ?", target)
            cursor = conn.execute("DELETE FROM unread WHERE platform_id = ? AND umo = ?", target)
            conn.commit()
            return cursor.rowcount

    # ------------------------------------------------------------ 拉黑

    def is_blocked(self, platform_id: str, sender_id: str) -> bool:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM blocks WHERE platform_id = ? AND sender_id = ?",
                (str(platform_id or ""), str(sender_id or "")),
            ).fetchone()
        return row is not None

    def add_block(
        self,
        platform_id: str,
        sender_id: str,
        peer_name: str = "",
        reason: str = "",
        *,
        ts: float | None = None,
    ) -> bool:
        """拉黑；已经在黑名单里时返回 False，不更新原因。"""
        moment = time.time() if ts is None else float(ts)
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO blocks "
                "(platform_id, sender_id, peer_name, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    str(platform_id or ""),
                    str(sender_id or ""),
                    str(peer_name or ""),
                    str(reason or ""),
                    moment,
                ),
            )
            umo = f"{platform_id}:FriendMessage:{sender_id}"
            conn.execute(
                "DELETE FROM deferred_handoffs WHERE platform_id = ? AND (target_umo = ? OR source_umo = ?)",
                (platform_id, umo, umo),
            )
            # 拉黑任一方时，相关的未回复线也一并清掉，和待交接保持同一语义。
            conn.execute(
                "DELETE FROM line_threads WHERE platform_id = ? AND (source_umo = ? OR target_umo = ?)",
                (platform_id, umo, umo),
            )
            conn.commit()
            return cursor.rowcount > 0

    def remove_block(self, platform_id: str, sender_id: str) -> bool:
        """解除拉黑；没这条记录时返回 False。"""
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                "DELETE FROM blocks WHERE platform_id = ? AND sender_id = ?",
                (str(platform_id or ""), str(sender_id or "")),
            )
            conn.commit()
            return cursor.rowcount > 0

    def get_block(self, platform_id: str, sender_id: str) -> BlockRecord | None:
        """按机器人 + QQ 号取一条拉黑记录；没有时返回 None。"""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT platform_id, sender_id, peer_name, reason, created_at "
                "FROM blocks WHERE platform_id = ? AND sender_id = ?",
                (str(platform_id or ""), str(sender_id or "")),
            ).fetchone()
        if row is None:
            return None
        return BlockRecord(
            platform_id=str(row["platform_id"]),
            sender_id=str(row["sender_id"]),
            peer_name=str(row["peer_name"]),
            reason=str(row["reason"]),
            created_at=float(row["created_at"]),
        )

    def find_blocks_by_name(self, platform_id: str, name: str) -> list[BlockRecord]:
        """按黑名单里的称呼找人；同名可能不止一个。"""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT platform_id, sender_id, peer_name, reason, created_at "
                "FROM blocks WHERE platform_id = ? AND peer_name = ?",
                (str(platform_id or ""), str(name or "")),
            ).fetchall()
        return [
            BlockRecord(
                platform_id=str(row["platform_id"]),
                sender_id=str(row["sender_id"]),
                peer_name=str(row["peer_name"]),
                reason=str(row["reason"]),
                created_at=float(row["created_at"]),
            )
            for row in rows
        ]

    def list_blocks(self, *, platform_id: str | None = None) -> list[BlockRecord]:
        """列出黑名单，按拉黑时间从早到晚；管理页和解封入口用。"""
        sql = (
            "SELECT platform_id, sender_id, peer_name, reason, created_at "
            "FROM blocks WHERE 1 = 1"
        )
        params: list[str] = []
        if platform_id is not None:
            sql += " AND platform_id = ?"
            params.append(str(platform_id))
        sql += " ORDER BY created_at ASC, sender_id ASC"
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            BlockRecord(
                platform_id=str(row["platform_id"]),
                sender_id=str(row["sender_id"]),
                peer_name=str(row["peer_name"]),
                reason=str(row["reason"]),
                created_at=float(row["created_at"]),
            )
            for row in rows
        ]

    # -------------------------------------------------------- 连发计数

    def get_send_streak(self, platform_id: str, umo: str) -> int:
        """这个私聊里连续主动发了几条、对方还没回。"""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT streak FROM send_streaks "
                "WHERE platform_id = ? AND umo = ?",
                (str(platform_id or ""), str(umo or "")),
            ).fetchone()
        return 0 if row is None else int(row["streak"])

    def bump_send_streak(
        self, platform_id: str, umo: str, *, ts: float | None = None
    ) -> int:
        """主动发出一条后计数 +1，返回新计数。"""
        moment = time.time() if ts is None else float(ts)
        current = self.get_send_streak(platform_id, umo)
        streak = current + 1
        with closing(self._connect()) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO send_streaks "
                "(platform_id, umo, streak, last_sent_at) VALUES (?, ?, ?, ?)",
                (str(platform_id or ""), str(umo or ""), streak, moment),
            )
            conn.commit()
        return streak

    def reset_send_streak(self, platform_id: str, umo: str) -> None:
        """对方有回应了：连发计数清零。没有记录时不写库。

        只有这个会话来了真实用户消息才算回应；递话评估不再产生回传。
        """
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM send_streaks WHERE platform_id = ? AND umo = ?",
                (str(platform_id or ""), str(umo or "")),
            ).fetchone()
            if row is None:
                return
            conn.execute(
                "DELETE FROM send_streaks WHERE platform_id = ? AND umo = ?",
                (str(platform_id or ""), str(umo or "")),
            )
            conn.commit()

    # -------------------------------------------------- 未回复计数（按线）

    def get_no_reply_streak(
        self, platform_id: str, source_umo: str, target_umo: str
    ) -> int:
        """这条「来源→目标」的线连续几轮评估没有给目标用户开口。

        超过 24 小时没有更新的记录视为过期，返回 0 并顺手删掉。
        """
        ttl = 24 * 3600
        now = time.time()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT no_reply_streak, updated_at FROM line_threads "
                "WHERE platform_id = ? AND source_umo = ? AND target_umo = ?",
                (str(platform_id or ""), str(source_umo or ""), str(target_umo or "")),
            ).fetchone()
            if row is None:
                return 0
            if now - float(row["updated_at"]) > ttl:
                conn.execute(
                    "DELETE FROM line_threads "
                    "WHERE platform_id = ? AND source_umo = ? AND target_umo = ?",
                    (str(platform_id or ""), str(source_umo or ""), str(target_umo or "")),
                )
                conn.commit()
                return 0
        return int(row["no_reply_streak"])

    def bump_no_reply_streak(
        self,
        platform_id: str,
        source_umo: str,
        target_umo: str,
        *,
        thread_id: str = "",
        ts: float | None = None,
    ) -> int:
        """一轮评估没开口后计数 +1，返回新计数；``thread_id`` 只记最近一条线程。"""
        moment = time.time() if ts is None else float(ts)
        current = self.get_no_reply_streak(platform_id, source_umo, target_umo)
        streak = current + 1
        with closing(self._connect()) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO line_threads "
                "(platform_id, source_umo, target_umo, thread_id, no_reply_streak, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    str(platform_id or ""),
                    str(source_umo or ""),
                    str(target_umo or ""),
                    str(thread_id or ""),
                    streak,
                    moment,
                ),
            )
            conn.commit()
        return streak

    def reset_no_reply_streak(
        self, platform_id: str, source_umo: str, target_umo: str
    ) -> None:
        """这条线有了开口或已通知过：未回复计数清零。没有记录时不写库。"""
        with closing(self._connect()) as conn:
            conn.execute(
                "DELETE FROM line_threads "
                "WHERE platform_id = ? AND source_umo = ? AND target_umo = ?",
                (str(platform_id or ""), str(source_umo or ""), str(target_umo or "")),
            )
            conn.commit()
