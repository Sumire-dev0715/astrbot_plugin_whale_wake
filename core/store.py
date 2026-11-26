"""鲸醒的 SQLite 状态库（PLAN 3.13.1、3.13.6）。

状态放在插件数据目录下的一个 SQLite 文件里，这是"记忆不用 SQLite"的
例外，只针对鲸醒自己的状态。表覆盖：

- ``actions``          行动记录：只记动作，不记消息正文与记忆正文，全量保留；
- ``pending_wakes``    待唤醒：她自己约的唤醒，睡眠与自我唤醒用；
- ``unread``           未读：睡着时收到的私聊消息按会话记数；
- ``blocks``           拉黑：按 platform_id + sender_id 记；
- ``send_streaks``     连发计数：主动发消息时对方一直没回的连发条数；
- ``meta``             模式版本，睡眠状态等少量全局状态也放这里。

后面两项（睡眠/唤醒、发给别的私聊、管理页）只在这套表上加读写，不改
已有列的含义。行动记录没有自动清理逻辑（PLAN 3.13.1：全量保留）。
"""

from __future__ import annotations

import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

SCHEMA_VERSION = 1
# wake_log 每次最多返回这么多条（PLAN 3.13.6）
MAX_LOG_LIMIT = 50
DEFAULT_LOG_LIMIT = 20

# 3.13.6 列出的全部动作。现在执行的是不回、拉黑、解除拉黑；醒来、睡下、
# 约唤醒、取消唤醒、被唤醒、主动发消息由后面两项写入。
ACTION_WAKE = "wake"
ACTION_SLEEP = "sleep"
ACTION_SKIP = "skip"
ACTION_WAKE_LATER = "wake_later"
ACTION_WAKE_CANCEL = "wake_cancel"
ACTION_WOKEN = "woken"
ACTION_SEND = "send"
ACTION_BLOCK = "block"
ACTION_UNBLOCK = "unblock"

ACTION_LABELS = {
    ACTION_WAKE: "醒来",
    ACTION_SLEEP: "睡下",
    ACTION_SKIP: "不回",
    ACTION_WAKE_LATER: "约唤醒",
    ACTION_WAKE_CANCEL: "取消唤醒",
    ACTION_WOKEN: "被唤醒",
    ACTION_SEND: "主动发消息",
    ACTION_BLOCK: "拉黑",
    ACTION_UNBLOCK: "解除拉黑",
}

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
    reason TEXT NOT NULL DEFAULT ''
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
CREATE TABLE IF NOT EXISTS blocks (
    platform_id TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    peer_name TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    PRIMARY KEY (platform_id, sender_id)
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


def format_action(record: ActionRecord) -> str:
    """把一条行动记录排成一行，供 wake_log 交给模型。"""
    parts = [f"{format_ts(record.ts)} {record.label}"]
    if record.peer_name:
        parts.append(f"对方：{record.peer_name}")
    if record.target and record.target != record.peer_name:
        parts.append(f"目标：{record.target}")
    if record.reason:
        parts.append(f"原因：{record.reason}")
    if record.umo:
        parts.append(f"会话：{record.umo}")
    return " · ".join(parts)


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
            conn.commit()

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
        ts: float | None = None,
    ) -> int:
        """记一条行动。调用方只传动作和定位信息，不传任何正文。"""
        if action not in ACTION_LABELS:
            raise ValueError(f"未知的行动记录类型：{action}")
        moment = time.time() if ts is None else float(ts)
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                "INSERT INTO actions "
                "(ts, action, platform_id, umo, peer_name, target, reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    moment,
                    action,
                    str(platform_id or ""),
                    str(umo or ""),
                    str(peer_name or ""),
                    str(target or ""),
                    str(reason or ""),
                ),
            )
            conn.commit()
            return int(cursor.lastrowid or 0)

    def query_actions(
        self,
        start: float | None = None,
        end: float | None = None,
        limit: int = DEFAULT_LOG_LIMIT,
    ) -> list[ActionRecord]:
        """按时间段查行动记录，从新到旧；最多 MAX_LOG_LIMIT 条。"""
        count = max(1, min(int(limit), MAX_LOG_LIMIT))
        sql = (
            "SELECT id, ts, action, platform_id, umo, peer_name, target, reason "
            "FROM actions WHERE 1 = 1"
        )
        params: list[float] = []
        if start is not None:
            sql += " AND ts >= ?"
            params.append(start)
        if end is not None:
            sql += " AND ts <= ?"
            params.append(end)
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
            )
            for row in rows
        ]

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
