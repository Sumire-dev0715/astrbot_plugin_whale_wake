"""睡眠、自我唤醒与未读（PLAN 3.13.6 R5.5–R5.7）。

纯逻辑，不依赖 AstrBot：时钟、随机数和“发起一轮”的投递函数都由调用方
注入，测试用可控的时钟。状态全部落在 StateStore：

- 睡没睡着、睡到什么时候：``meta`` 表，按机器人（platform_id）各记一份，
  旧的全局键在启动时搬到睡下时那台机器人名下；
- 约好的唤醒：``pending_wakes`` 表，插件重启后按绝对时间恢复；
- 睡着时收到的消息：``unread`` 表，按会话记条数与最早时间。

唤醒的三种来源都走 :meth:`WakeRuntime.wake`：睡到 ``until``、约好的唤醒
到点、管理员指令。``wake()`` 只负责把每个有未读的会话按最早未读时间排好
再交给 ``deliver``；真正构造合成事件、投进 AstrBot 队列的是 main.py。

投递成功不等于这一轮真的跑起来：AstrBot 可能在管道里把合成事件静默丢掉
（提供商唤醒前缀、会话关闭 AI 等）。所以未读要等 ``on_agent_begin`` 调
:meth:`WakeRuntime.round_started` 才清；投不出去或一直没跑起来的，按
``UNREAD_RETRY_SECONDS`` 重试。到点的待唤醒只有投递成功才消费，失败时往后
挪 ``WAKE_RETRY_SECONDS`` 再试，不会无声丢掉。

上限（PLAN 3.13.6）：每个会话最多挂 3 个唤醒，同一个机器人最多 10 个；
不定时唤醒一次最多 5 次，区间不超过 24 小时。重复次数算在一条记录里，
具体时刻在排的时候按区间分桶随机挑好，存在 meta 里，重启后照原计划醒。
对方一直没回、连发计数已经到 ``MAX_UNANSWERED_SENDS`` 时，到点的唤醒
不发起这一轮，只记一条「对方没回，跳过」；不定时唤醒的这一次照样算用掉。
计数要等那一轮的回复真的发出后才写进状态库，所以在发起时先占一个名额
（``reserve_proactive``），确认发出时再转成计数；同一会话多个唤醒同时到点
时，第二个之后的名额已经被占住，不会一起投出去。
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

from .sleep_request import SleepCoordinator
from .store import (
    ACTION_SLEEP,
    ACTION_WAKE,
    ACTION_WAKE_CANCEL,
    ACTION_WAKE_LATER,
    ACTION_WAKE_UNANSWERED,
    ACTION_WOKEN,
    OPERATOR_ADMIN,
    OPERATOR_SYSTEM,
    PendingWake,
    StateStore,
    UnreadRecord,
    format_action_reason,
    format_ts,
    parse_time,
)

LOG_PREFIX = "[whale_wake] "
logger = logging.getLogger("astrbot.plugin.astrbot_plugin_whale_wake")

META_SLEEPING = "sleeping"
META_SLEEP_UNTIL = "sleep_until"
# 睡下时所在的会话，醒来没有触发会话时用它记行动记录
META_SLEEP_PLATFORM = "sleep_platform"
META_SLEEP_UMO = "sleep_umo"
META_SLEEP_PEER = "sleep_peer"
# 旧版全局睡眠键已经处理过；写进 meta 后每次加载不再重复检查
META_LEGACY_SLEEP_MIGRATED = "legacy_sleep_migrated"
# 睡眠按机器人记（与未读/待唤醒/拉黑/连发/行动记录同一口径），
# 键是前缀 + 平台 ID；旧版的全局键由 _migrate_legacy_sleep 搬过来。
SLEEPING_PREFIX = "sleeping:"
SLEEP_UNTIL_PREFIX = "sleep_until:"
SLEEP_UMO_PREFIX = "sleep_umo:"
SLEEP_PEER_PREFIX = "sleep_peer:"
# 待唤醒的附加信息单独放 meta，状态库表结构沿用上一版
PENDING_PEER_PREFIX = "pending_peer:"
PENDING_TIMES_PREFIX = "pending_times:"
PENDING_DONE_PREFIX = "pending_done:"
# 已经投递过的次数下标；收尾（推进/删除）失败时下次只补收尾不再发
PENDING_FIRED_PREFIX = "pending_fired:"
MANUAL_REMINDER_PREFIX = "manual_wake_reminder:"

MAX_PENDING_PER_SESSION = 3
MAX_PENDING_GLOBAL = 10
MAX_REPEAT_TIMES = 5
MAX_WINDOW_SECONDS = 24 * 3600
# 对方一直没回时，对同一个人最多连发几条主动消息（PLAN 3.13.6）：
# whale_handoff_to_chat 与自我唤醒那一轮在原会话里发出的回复合计计数。
# 「对方回了」有两种，都清零：这个会话来了真实用户消息，或者对方在递话
# 评估的 reply 里回了话（统一走 main._clear_unanswered）。
MAX_UNANSWERED_SENDS = 2
# 已经发起、还没确认发出的主动消息按这个时长占住连发名额；管道把合成
# 事件静默丢掉时预留自动作废，不会永久挡住后面的唤醒。
PROACTIVE_RESERVE_SECONDS = 600.0

# 后台定时任务的节奏：没有到点项时最多睡这么久，有到点项时贴着到点时间醒
DEFAULT_TICK_SECONDS = 60.0
MIN_TICK_SECONDS = 1.0
# 投递失败时同一条待唤醒隔多久再试
WAKE_RETRY_SECONDS = 60.0
# 未读发起一轮后，等这么久还没真正开跑就再投一次
UNREAD_RETRY_SECONDS = 300.0
# 不定时唤醒的区间已经过去时，剩余次数至少隔这么久再醒
REPEAT_GAP_SECONDS = 60.0

# 唤醒提醒的固定开头，方便和真实用户消息区分（PLAN 3.13.2 重跑复核）
REMINDER_PREFIX = "（系统提醒）"
MANUAL_WAKE_REASON = "管理员唤醒"
WAKE_AGAIN_REASON = "约好的唤醒"
WAKE_MISSED_REASON = "错过的唤醒，补发一次"

ROUND_UNREAD = "unread"
ROUND_MANUAL = "manual"
ROUND_SCHEDULED = "scheduled"
# 递话线程的下一轮：由评估任务结束后直接投递，没有未读或待唤醒记录
ROUND_THREAD = "thread"


@dataclass(frozen=True)
class WakeRound:
    """要在一个私聊会话里发起的一轮合成唤醒。"""

    platform_id: str
    umo: str
    sender_id: str
    peer_name: str
    text: str
    kind: str = ROUND_UNREAD
    unread_through_id: int | None = None
    manual_reminder: tuple[str, str] | None = None
    # 递话线程的下一轮带线程 ID，请求钩子据此注入完整记录
    thread_id: str = ""


# deliver 返回是否真的投进了事件队列；失败时未读保留，待唤醒往后挪再试
Deliver = Callable[[WakeRound], Awaitable[bool]]


class WakeRuntime:
    """睡着时的未读、自己约的唤醒与到点醒来。"""

    def __init__(
        self,
        store: StateStore,
        deliver: Deliver,
        *,
        clock: Callable[[], float] = time.time,
        rand: Callable[[float, float], float] = random.uniform,
        sleep_schedule: tuple[float, ...] = (),
        platforms: Callable[[], Iterable[str]] = tuple,
    ):
        self.store = store
        self.deliver = deliver
        self.clock = clock
        self.rand = rand
        # platform_id -> 睡没睡着 / 睡到什么时候；内存缓存，state() 在门卫里高频调用
        self._sleeping: dict[str, bool] = {}
        self._sleep_until: dict[str, float | None] = {}
        self._migrate_legacy_sleep()
        self._load_sleep_state()
        self._task: asyncio.Task | None = None
        # wake() 重入会重复发起同一批未读；tick() 重入会重复消费同一条待唤醒
        self._wake_lock = asyncio.Lock()
        self._tick_lock = asyncio.Lock()
        # 新约的唤醒要能叫醒定时循环，不用干等 DEFAULT_TICK_SECONDS
        self._wakeup = asyncio.Event()
        self._unread_retry_at = 0.0
        # Each session has at most one current attempt, even if an older event is queued.
        self._inflight_wakes: dict[tuple[str, str], tuple[WakeRound, float]] = {}
        self._preparing_wakes: set[int] = set()
        self._wake_ack_pending: dict[tuple[str, str], WakeRound] = {}
        # 已经发起、还没确认发出的主动消息（含 whale_handoff_to_chat 与到点的自我唤醒），
        # 按会话记占位时间；连发上限要把这段窗口算进去
        self._proactive_reserved: dict[tuple[str, str], list[tuple[object | None, float]]] = {}

        self.sleep_requests = SleepCoordinator(
            store, lambda: self.clock(), self.sleep, self.is_sleeping,
            self._signal_timer, platforms, sleep_schedule,
        )

    # ------------------------------------------------------------ 状态

    def is_sleeping(self, platform_id: str = "") -> bool:
        """这个机器人睡没睡着；不传平台时表示有没有任何一个机器人睡着。"""
        platform_id = str(platform_id or "").strip()
        if platform_id:
            return bool(self._sleeping.get(platform_id, False))
        return any(self._sleeping.values())

    def sleep_until(self, platform_id: str = "") -> float | None:
        """这个机器人睡到什么时候；不传平台时取最早的一个（管理页显示用）。"""
        platform_id = str(platform_id or "").strip()
        if platform_id:
            if not self._sleeping.get(platform_id):
                return None
            return self._sleep_until.get(platform_id)
        dues = [
            until
            for pid, until in self._sleep_until.items()
            if self._sleeping.get(pid) and until is not None
        ]
        return min(dues) if dues else None

    def _migrate_legacy_sleep(self) -> None:
        """把旧版单个全局睡眠状态搬到 sleep_platform 指定的机器人名下。

        旧数据只有一个 ``sleeping`` / ``sleep_until`` 键；升级后如果还读
        全局键，一台机器人睡下会连带影响所有机器人。搬完就删旧键，只搬一次。
        处理完（包括本来就没有旧键）在 meta 里记 ``legacy_sleep_migrated``，
        之后每次加载直接跳过；新键、删除旧键与标记在同一个事务里写，
        中途出错整体回滚，下次重试。
        """
        try:
            if self.store.get_meta(META_LEGACY_SLEEP_MIGRATED) == "1":
                return
            legacy = self.store.get_meta(META_SLEEPING)
            if legacy != "1":
                self.store.set_meta(META_LEGACY_SLEEP_MIGRATED, "1")
                return
            platform_id = self.store.get_meta(META_SLEEP_PLATFORM).strip()
            if not platform_id:
                # 旧状态在、但不知道属于哪台机器人；不写标记，下次再试
                return
            until = _as_float(self.store.get_meta(META_SLEEP_UNTIL))
            old_keys = (
                META_SLEEPING,
                META_SLEEP_UNTIL,
                META_SLEEP_PLATFORM,
                META_SLEEP_UMO,
                META_SLEEP_PEER,
            )
            self.store.replace_meta_and_delete(
                {
                    f"{SLEEPING_PREFIX}{platform_id}": "1",
                    f"{SLEEP_UNTIL_PREFIX}{platform_id}": (
                        "" if until is None else repr(float(until))
                    ),
                    f"{SLEEP_UMO_PREFIX}{platform_id}": self.store.get_meta(META_SLEEP_UMO),
                    f"{SLEEP_PEER_PREFIX}{platform_id}": self.store.get_meta(META_SLEEP_PEER),
                    META_LEGACY_SLEEP_MIGRATED: "1",
                },
                old_keys,
            )
            logger.info(
                LOG_PREFIX + f"睡眠状态已从全局键迁到机器人 {platform_id} 名下"
            )
        except Exception:  # noqa: BLE001 - 迁移失败不影响睡眠本身
            logger.warning(LOG_PREFIX + "迁移旧睡眠状态失败")

    def _load_sleep_state(self) -> None:
        """从状态库读出每个机器人的睡眠状态（进程重启后恢复）。"""
        try:
            for key, value in self.store.list_meta(prefix=SLEEPING_PREFIX):
                platform_id = key[len(SLEEPING_PREFIX) :]
                if platform_id:
                    self._sleeping[platform_id] = value == "1"
            for key, value in self.store.list_meta(prefix=SLEEP_UNTIL_PREFIX):
                platform_id = key[len(SLEEP_UNTIL_PREFIX) :]
                if platform_id:
                    self._sleep_until[platform_id] = _as_float(value)
        except Exception:  # noqa: BLE001 - 读不出来按全体醒着处理
            logger.warning(LOG_PREFIX + "读取睡眠状态失败")

    def _set_sleeping(
        self, platform_id: str, sleeping: bool, until: float | None
    ) -> None:
        # 先落库再改内存：写不进去时工具会报错，别让内存与状态库不一致。
        # 不传平台表示"所有机器人"：只用于内部/测试的全局唤醒。
        platform_id = str(platform_id or "").strip()
        if not platform_id:
            for pid in sorted(set(self._sleeping) | set(self._sleep_until)):
                self._set_sleeping(pid, sleeping, until)
            return
        self.store.set_meta(
            f"{SLEEPING_PREFIX}{platform_id}", "1" if sleeping else "0"
        )
        self.store.set_meta(
            f"{SLEEP_UNTIL_PREFIX}{platform_id}",
            "" if until is None else repr(float(until)),
        )
        self._sleeping[platform_id] = sleeping
        self._sleep_until[platform_id] = until

    # ------------------------------------------------------------ 睡下

    def sleep(
        self,
        until: float | None,
        *,
        platform_id: str = "",
        umo: str = "",
        peer_name: str = "",
        reason: str = "",
        actor_name: str = OPERATOR_SYSTEM,
    ) -> str:
        """睡下；``until`` 为空表示一直睡到有人叫醒。"""
        platform_id = str(platform_id or "").strip()
        if not platform_id:
            return "拿不到机器人标识，没法记睡眠状态。"
        if until is not None and until <= self.clock():
            return "这个时间已经过了，换一个时间再睡。"
        try:
            summary = f"睡到 {format_ts(until)}" if until is not None else "等叫醒"
        except (ValueError, OverflowError, OSError) as exc:
            raise ValueError("这个时间无法使用。") from exc
        already = self.is_sleeping(platform_id)
        self._set_sleeping(platform_id, True, until)
        self._remember_sleep_session(platform_id, umo, peer_name)
        self._record(
            ACTION_SLEEP,
            actor_name=actor_name,
            platform_id=platform_id,
            umo=umo,
            peer_name=peer_name,
            reason=format_action_reason(reason, summary=summary),
        )
        self._signal_timer()
        if already:
            return "本来就睡着；醒来时间已更新。"
        return "睡下了。睡着时收到的私聊只补进历史、记成未读，不会叫醒你。"

    # ------------------------------------------------------------ 未读

    def mark_unread(
        self,
        platform_id: str,
        umo: str,
        peer_name: str = "",
    ) -> None:
        """睡着时收到一条私聊：按会话累加未读，等醒来一起说。"""
        self.store.add_unread(platform_id, umo, peer_name, ts=self.clock())

    def unread_retry_due(self) -> bool:
        """是不是该重投还没真正跑起来的未读。"""
        return self.clock() >= self._unread_retry_at

    def prepare_round(self, wake_round: WakeRound) -> bool:
        """Reject stale retries and protect a request preparing to enter the agent."""
        if wake_round.kind == ROUND_SCHEDULED:
            # 到点的唤醒会先把机器人叫醒，不受睡眠状态拦截。
            return True
        if wake_round.kind == ROUND_THREAD:
            # 线程回传不叫醒睡眠中的机器人；睡着时这一轮先不跑。
            return not self.is_sleeping(wake_round.platform_id)
        if not self._round_is_current(wake_round) or self.is_sleeping(wake_round.platform_id):
            return False
        round_id = id(wake_round)
        if round_id in self._preparing_wakes:
            return False
        if task := asyncio.current_task():
            self._preparing_wakes.add(round_id)
            task.add_done_callback(lambda _: self._preparing_wakes.discard(round_id))
        return True

    def _round_is_current(self, wake_round: WakeRound) -> bool:
        current = self._inflight_wakes.get((wake_round.platform_id, wake_round.umo))
        return current is not None and current[0] is wake_round

    async def round_started(self, wake_round: WakeRound) -> bool:
        """Acknowledge a wake round once it starts and preserve any later arrivals."""
        if wake_round.kind in (ROUND_SCHEDULED, ROUND_THREAD):
            return True
        async with self._wake_lock:
            if not self._round_is_current(wake_round):
                return False
            key = (wake_round.platform_id, wake_round.umo)
            self._preparing_wakes.discard(id(wake_round))
            self._inflight_wakes.pop(key)
            self._wake_ack_pending[key] = wake_round
            self._ack_started_rounds()
            return True

    def _ack_started_rounds(self) -> None:
        for key, wake_round in list(self._wake_ack_pending.items()):
            try:
                self.store.ack_unread_snapshot(
                    *key, wake_round.unread_through_id, reminder=wake_round.manual_reminder,
                )
            except Exception:  # noqa: BLE001 - retry the write without another model round
                logger.warning(LOG_PREFIX + "确认唤醒提醒及未读失败")
            else:
                self._wake_ack_pending.pop(key)

    # ------------------------------------------------------------ 醒来

    async def wake(
        self,
        reason: str,
        *,
        platform_id: str = "",
        umo: str = "",
        peer_name: str = "",
        manual: bool = False,
    ) -> list[WakeRound]:
        """醒来：给有未读的会话发起一轮，手动叫醒时也给发指令的会话发一轮。

        会话按最早未读时间排序；投递成功的会话等 ``round_started`` 才清
        未读，投递失败的留到下次重试。返回这一轮投出去的会话。
        """
        async with self._wake_lock:
            return await self._wake_locked(
                reason,
                platform_id=platform_id,
                umo=umo,
                peer_name=peer_name,
                manual=manual,
            )

    async def _wake_locked(
        self,
        reason: str,
        *,
        platform_id: str,
        umo: str,
        peer_name: str,
        manual: bool,
    ) -> list[WakeRound]:
        platform_id = str(platform_id or "").strip()
        delivery_platform = platform_id
        was_sleeping = self.is_sleeping(platform_id)
        if not was_sleeping or (manual and (
            not platform_id or not umo or self._blocked(platform_id, umo)
        )):
            return []
        if manual:
            reminder = (
                f"{MANUAL_REMINDER_PREFIX}{self.clock():020.6f}:{uuid.uuid4().hex}",
                json.dumps([platform_id, umo, peer_name], ensure_ascii=False),
            )
            self.store.persist_manual_wake(
                f"{SLEEPING_PREFIX}{platform_id}", f"{SLEEP_UNTIL_PREFIX}{platform_id}", reminder,
            )
            self._sleeping[platform_id] = False
            self._sleep_until[platform_id] = None
        else:
            self._set_sleeping(platform_id, False, None)
        self.sleep_requests.cancel(platform_id)
        if not umo:
            # 到点醒来没有触发会话：优先记睡下的那个会话，其次最早未读的
            if platform_id:
                umo = self.store.get_meta(f"{SLEEP_UMO_PREFIX}{platform_id}")
                peer_name = peer_name or self.store.get_meta(
                    f"{SLEEP_PEER_PREFIX}{platform_id}"
                )
            if not umo:
                unread_items = self.store.list_unread(platform_id=platform_id or None)
                if unread_items:
                    first = unread_items[0]
                    platform_id, umo, peer_name = (
                        first.platform_id,
                        first.umo,
                        first.peer_name,
                    )
        self._record(
            ACTION_WAKE,
            actor_name=OPERATOR_ADMIN if manual else OPERATOR_SYSTEM,
            platform_id=platform_id,
            umo=umo,
            peer_name=peer_name,
            reason=reason,
        )
        return await self._deliver_unread_locked(platform_id=delivery_platform)

    async def retry_unread(self) -> list[WakeRound]:
        """Retry pending reminders and unread rounds that have yet to start."""
        async with self._wake_lock:
            return await self._deliver_unread_locked()

    async def _deliver_unread_locked(self, *, platform_id: str = "") -> list[WakeRound]:
        self._ack_started_rounds()
        targets: dict[tuple[str, str], UnreadRecord | None] = {
            (item.platform_id, item.umo): item
            for item in self.store.list_unread(platform_id=platform_id or None)
        }
        # Merge the waking administrator's private reminder with their unread snapshot.
        reminders: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
        for key, value in sorted(self.store.list_meta(prefix=MANUAL_REMINDER_PREFIX)):
            try:
                bot, umo, name = json.loads(value)
                if not all(isinstance(part, str) for part in (bot, umo, name)):
                    continue
            except (TypeError, ValueError):
                logger.warning(LOG_PREFIX + "读取手动唤醒提醒失败")
                continue
            if not platform_id or bot == platform_id:
                target = (bot, umo)
                reminders.setdefault(target, []).append((key, value, name))
                targets.setdefault(target, None)
        rounds: list[WakeRound] = []
        now = self.clock()
        self._unread_retry_at = now + UNREAD_RETRY_SECONDS if targets else 0.0
        for key, unread in targets.items():
            target_platform, umo = key
            if self.is_sleeping(target_platform) or key in self._wake_ack_pending:
                continue
            pending = reminders.get(key, [])
            if self._blocked(target_platform, umo):
                # Keep the history, but discard delivery to a blocked contact.
                self._inflight_wakes.pop(key, None)
                try:
                    if unread is not None:
                        self.store.clear_unread(*key)
                    for reminder_key, _, _ in pending:
                        self.store.delete_meta(reminder_key)
                except Exception:  # noqa: BLE001 - try the cleanup again next tick
                    logger.warning(LOG_PREFIX + "清理已拉黑对象的唤醒提醒失败")
                continue
            current = self._inflight_wakes.get(key)
            if current is not None and (
                id(current[0]) in self._preparing_wakes
                or now - current[1] < UNREAD_RETRY_SECONDS
            ):
                continue
            manual_reminder = None
            if pending:
                reminder_key, value, peer_name = pending[0]
                manual_reminder = (reminder_key, value)
                name = format_action_reason(peer_name) or "这位联系人"
                text = f"{name}把你从睡眠中叫醒了"
            elif unread is not None:
                peer_name = unread.peer_name
                text = "你刚醒"
            else:
                continue
            if unread is not None:
                text += f"，这里有 {unread.count} 条未读"
            wake_round = WakeRound(
                platform_id=target_platform,
                umo=umo,
                sender_id=_sender_of(umo),
                peer_name=peer_name,
                text=f"{REMINDER_PREFIX}{text}。",
                kind=ROUND_UNREAD if unread is not None else ROUND_MANUAL,
                unread_through_id=unread.through_id if unread is not None else None,
                manual_reminder=manual_reminder,
            )
            self._inflight_wakes[key] = (wake_round, self.clock())
            try:
                delivered = await self._deliver(wake_round)
            except asyncio.CancelledError:
                self._inflight_wakes.pop(key, None)
                raise
            if delivered:
                rounds.append(wake_round)
            else:
                self._inflight_wakes.pop(key, None)
        return rounds

    # ------------------------------------------------------------ 约唤醒

    def schedule(
        self,
        *,
        platform_id: str,
        umo: str,
        peer_name: str = "",
        at: str = "",
        minutes: float = 0,
        note: str = "",
        window_minutes: float = 0,
        times: int = 1,
        reason: str = "",
        actor_name: str = OPERATOR_SYSTEM,
    ) -> tuple[int | None, str]:
        """挂一个唤醒，返回 (编号, 回执)；失败时编号为 None。"""
        now = self.clock()
        note = str(note or "").strip()
        try:
            minutes_value = float(minutes or 0)
            window_value = float(window_minutes or 0)
            times_value = int(times or 1)
        except (TypeError, ValueError):
            return None, "时间或次数看不懂，请用分钟数和整数次数。"
        if window_value < 0:
            return None, "window_minutes 要大于 0。"
        has_window = window_value > 0
        pending_times: list[float] | None = None
        if has_window:
            if str(at or "").strip() or minutes_value > 0:
                return None, "at / minutes 和 window_minutes 只能给一种。"
            window_seconds = window_value * 60
            if window_seconds > MAX_WINDOW_SECONDS:
                return None, "不定时唤醒的区间不能超过 24 小时。"
            if not 1 <= times_value <= MAX_REPEAT_TIMES:
                return None, f"不定时唤醒一次最多 {MAX_REPEAT_TIMES} 次。"
            # 按区间分桶随机挑好全部时刻，避免区间末尾连发
            pending_times = self._spread_times(
                now, now + window_seconds, times_value
            )
            due_at = pending_times[0]
            kind = "window"
            window_end: float | None = now + window_seconds
            summary = f"区间 {window_value:g} 分钟内 {times_value} 次"
        else:
            if times_value != 1:
                return None, "要醒几次请同时给 window_minutes。"
            at_text = str(at or "").strip()
            if at_text and minutes_value > 0:
                return None, "at 和 minutes 只能给一个。"
            if at_text:
                try:
                    parsed = parse_time(at_text)
                except ValueError as exc:
                    return None, str(exc)
                if parsed is None:
                    return None, "给一个时间点，或多少分钟后。"
                due_at = parsed
            elif minutes_value < 0:
                return None, "minutes 要大于 0。"
            elif minutes_value > 0:
                due_at = now + minutes_value * 60
            else:
                return None, "给 at、minutes 或 window_minutes 之一。"
            if due_at <= now:
                return None, "这个时间已经过了，换一个时间。"
            kind = "at"
            window_end = None
            summary = f"约在 {format_ts(due_at)}"

        try:
            session_count = self.store.count_pending(
                platform_id=platform_id, umo=umo
            )
            global_count = self.store.count_pending(platform_id=platform_id)
        except Exception:  # noqa: BLE001 - 读不出上限时别硬写
            logger.warning(LOG_PREFIX + "读取待唤醒数量失败")
            return None, "待唤醒列表暂时读不出来，等会儿再试。"
        if session_count >= MAX_PENDING_PER_SESSION:
            return None, (
                f"这个会话已经挂了 {MAX_PENDING_PER_SESSION} 个唤醒，"
                "先取消一个再约。"
            )
        if global_count >= MAX_PENDING_GLOBAL:
            return None, (
                f"已经挂了 {MAX_PENDING_GLOBAL} 个唤醒，先取消一个再约。"
            )

        try:
            pending_id = self.store.add_pending(
                platform_id,
                umo,
                due_at,
                kind=kind,
                window_end=window_end,
                repeat_total=times_value,
                note=note,
                ts=now,
            )
        except Exception:  # noqa: BLE001 - 状态库出错给一条可重试的回执
            logger.warning(LOG_PREFIX + "写入待唤醒失败")
            return None, "唤醒暂时约不上，等会儿再试。"
        self._save_pending_peer(pending_id, peer_name)
        if pending_times is not None:
            self._save_pending_times(pending_id, pending_times)
        self._record(
            ACTION_WAKE_LATER,
            actor_name=actor_name,
            platform_id=platform_id,
            umo=umo,
            peer_name=peer_name,
            target=str(pending_id),
            reason=format_action_reason(reason, summary=summary),
        )
        self._signal_timer()
        if has_window:
            return pending_id, (
                f"约好了，编号 {pending_id}：接下来 {window_value:g} 分钟里"
                f"随机醒 {times_value} 次。"
            )
        return pending_id, f"约好了，编号 {pending_id}：{format_ts(due_at)}。"

    def cancel(
        self, pending_id: int, *, platform_id: str | None = None, reason: str = "",
        actor_name: str = OPERATOR_SYSTEM,
    ) -> str:
        """按编号取消一个唤醒。"""
        try:
            number = int(pending_id)
        except (TypeError, ValueError):
            return "编号不对。"
        try:
            pending = self.store.get_pending(number)
        except Exception:  # noqa: BLE001 - 状态库出错给一条可重试的回执
            logger.warning(LOG_PREFIX + "读取待唤醒失败")
            return "待唤醒列表暂时读不出来，等会儿再试。"
        if pending is None or (
            platform_id is not None and pending.platform_id != platform_id
        ):
            return "没有这个唤醒。"
        try:
            if not self.store.delete_pending(number):
                return "没有这个唤醒。"
        except Exception:  # noqa: BLE001
            logger.warning(LOG_PREFIX + "删除待唤醒失败")
            return "暂时取消不了，等会儿再试。"
        self._record(
            ACTION_WAKE_CANCEL,
            actor_name=actor_name,
            platform_id=pending.platform_id,
            umo=pending.umo,
            peer_name=_peer_of(self.store, pending),
            target=str(number),
            reason=format_action_reason(reason),
        )
        self._forget_pending_meta(number)
        self._signal_timer()
        return "已取消。"

    # ------------------------------------------------------------ 管理页

    def pending_view(self, *, platform_id: str | None = None) -> list[dict]:
        """待唤醒列表（管理页用）：编号、会话、称呼、到点时间与次数。"""
        result: list[dict] = []
        for pending in self.store.list_pending(platform_id=platform_id):
            window_end = pending.window_end
            result.append(
                {
                    "id": pending.id,
                    "platformId": pending.platform_id,
                    "umo": pending.umo,
                    "peerName": _peer_of(self.store, pending),
                    "kind": pending.kind,
                    "dueAt": format_ts(pending.due_at),
                    "dueTimestamp": pending.due_at,
                    "windowEnd": (
                        format_ts(window_end) if window_end is not None else ""
                    ),
                    "repeatTotal": pending.repeat_total,
                    "repeatDone": pending.repeat_done,
                    "note": pending.note,
                }
            )
        return result

    # ------------------------------------------------------------ 定时

    async def start(self) -> None:
        """插件加载/重载后启动：先补上停着时错过的，再进后台定时循环。"""
        if self._task is not None:
            return
        try:
            await self._catch_up()
        except Exception:  # noqa: BLE001 - 补发失败也要继续跑定时循环
            logger.warning(LOG_PREFIX + "恢复待唤醒时出错，定时循环继续")
        if self.sleep_requests.schedule:
            self._signal_timer()
        self._task = asyncio.create_task(self._loop(), name="whale-wake-timer")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def tick(self) -> None:
        """检查一次到点项；测试直接调它，生产由后台循环调。"""
        async with self._tick_lock:
            await self._tick_locked()

    async def _tick_locked(self) -> None:
        now = self.clock()
        for platform_id, until in list(self._sleep_until.items()):
            if self._sleeping.get(platform_id) and until is not None and until <= now:
                await self.wake("睡到的时间到了", platform_id=platform_id)
        for pending in self.store.list_pending():
            if pending.due_at <= now:
                await self._fire_pending(pending, missed=False)
        if self.unread_retry_due():
            try:
                await self.retry_unread()
            except Exception:  # noqa: BLE001 - 重投失败下次再来
                logger.warning(LOG_PREFIX + "重投唤醒失败")
        self.sleep_requests.tick()

    def next_due(self) -> float | None:
        """最近一个要处理的时间点：睡到的时间或待唤醒里最早的。"""
        dues = [pending.due_at for pending in self.store.list_pending()]
        dues += [
            until
            for platform_id, until in self._sleep_until.items()
            if self._sleeping.get(platform_id) and until is not None
        ]
        sleep_due = self.sleep_requests.next_due()
        if sleep_due is not None:
            dues.append(sleep_due)
        return min(dues) if dues else None

    async def _catch_up(self) -> None:
        """插件停着时到点的唤醒：补发一次，并记成错过。"""
        async with self._tick_lock:
            now = self.clock()
            for platform_id, until in list(self._sleep_until.items()):
                if (
                    self._sleeping.get(platform_id)
                    and until is not None
                    and until <= now
                ):
                    await self.wake("错过的醒来时间，补醒", platform_id=platform_id)
            for pending in self.store.list_pending():
                if pending.due_at <= now:
                    await self._fire_pending(pending, missed=True)
            try:
                await self.retry_unread()
            except Exception:  # noqa: BLE001
                logger.warning(LOG_PREFIX + "重投唤醒失败")

    async def _fire_pending(self, pending: PendingWake, *, missed: bool) -> None:
        if self._pending_done(pending.id):
            # 上一次已经投出去，只是删除失败；只补收尾，不再发一遍
            self._finish_pending(pending)
            return
        if self._pending_fired(pending.id, pending.repeat_done):
            # 这一次已经投出去，只是推进/删除失败；只补收尾
            self._consume_pending(pending)
            return
        if self._blocked(pending.platform_id, pending.umo):
            # 拉黑后到点的唤醒不再投递，也不重试
            logger.info(LOG_PREFIX + "到点的唤醒目标已被拉黑，取消这一条")
            self._finish_pending(pending)
            return
        peer_name = _peer_of(self.store, pending)
        if self.is_sleeping(pending.platform_id):
            # 约好的唤醒也是一种叫醒：先把这台机器人的睡眠状态收掉，未读一起提。
            # 放在连发检查之前：这一轮即使被跳过，睡着的她也得醒过来，否则
            # 睡眠状态留着、这条唤醒又被消费掉，就没有任何路径能叫醒她了。
            await self.wake(
                "补上错过的唤醒" if missed else "约好的唤醒",
                platform_id=pending.platform_id,
                umo=pending.umo,
                peer_name=peer_name,
            )
        if self.proactive_streak(pending.platform_id, pending.umo) >= (
            MAX_UNANSWERED_SENDS
        ):
            # 对方一直没回、主动消息已经连发到上限：这一轮不发起，只记一条
            # 行动。不定时唤醒的这一次同样算用掉，剩下的次数照常挂着。
            logger.info(LOG_PREFIX + "连发已满，跳过到点的唤醒")
            if not self._record_unanswered(pending):
                # 行动记录写不进去就先不消费，下次 tick 再记一次；否则这条
                # 「对方没回，跳过」会悄悄丢掉（PLAN 3.13.6 要求记下来）
                return
            # 记录写在 fired 标记之前：进程在两步之间退出时，下次启动只会
            # 看到「已记录、未消费」，补一次消费，不会少记；标记或消费都写
            # 失败时最多再记一条，宁可重复也不丢
            self._mark_pending_fired(pending.id, pending.repeat_done)
            self._consume_pending(pending)
            return
        wake_round = WakeRound(
            platform_id=pending.platform_id,
            umo=pending.umo,
            sender_id=_sender_of(pending.umo),
            peer_name=peer_name,
            text=_scheduled_text(pending.note),
            kind=ROUND_SCHEDULED,
        )
        # 发起前先占一个连发名额：计数要等回复真的发出后才加，不占的话同一
        # 会话多个唤醒同时到点会全部投出去，突破「最多连发 2 条」
        self.reserve_proactive(pending.platform_id, pending.umo, token=wake_round)
        if not await self._deliver(wake_round):
            self.release_proactive(pending.platform_id, pending.umo, token=wake_round)
            # 投不出去就往后挪，不消费次数也不记“被唤醒”
            try:
                self.store.reschedule_pending(
                    pending.id, self.clock() + WAKE_RETRY_SECONDS
                )
            except Exception:  # noqa: BLE001 - 下次 tick 会再遇到这条
                logger.warning(LOG_PREFIX + "延后待唤醒失败")
            return
        # 入队成功就算这次唤醒已触发；之后管道静默丢弃属于 J0 记录的
        # 部署前提（提供商唤醒前缀、平台白名单等），加载时会对已知项记 warning
        self._record(
            ACTION_WOKEN,
            actor_name=OPERATOR_SYSTEM,
            platform_id=pending.platform_id,
            umo=pending.umo,
            peer_name=peer_name,
            reason=WAKE_MISSED_REASON if missed else WAKE_AGAIN_REASON,
        )
        self._mark_pending_fired(pending.id, pending.repeat_done)
        self._consume_pending(pending)

    def _consume_pending(self, pending: PendingWake) -> None:
        if pending.kind == "window":
            times = self._load_pending_times(pending.id)
            if times:
                # 只留比这次到点更晚的；时刻表没保存成功时也不会重复
                remaining = _spread_remaining(
                    [item for item in times if item > pending.due_at],
                    self.clock(),
                )
                if remaining:
                    try:
                        self.store.advance_pending(pending.id, remaining[0])
                        self._save_pending_times(pending.id, remaining)
                    except Exception:  # noqa: BLE001
                        logger.warning(LOG_PREFIX + "更新不定时唤醒失败")
                    return
            elif pending.repeat_done + 1 < pending.repeat_total:
                # 时刻表丢了：区间还在就在区间里挑，过点了至少隔一分钟
                try:
                    self.store.advance_pending(
                        pending.id, self._next_repeat_time(pending)
                    )
                except Exception:  # noqa: BLE001
                    logger.warning(LOG_PREFIX + "更新不定时唤醒失败")
                return
        self._finish_pending(pending)

    def _next_repeat_time(self, pending: PendingWake) -> float:
        now = self.clock()
        window_end = pending.window_end
        if window_end is None or window_end <= now:
            return now + REPEAT_GAP_SECONDS
        return self._pick(now, window_end)

    def _finish_pending(self, pending: PendingWake) -> None:
        # 先留“已投递”标记：删库这次失败，下次 tick 也不会再发一遍
        self._mark_pending_done(pending.id)
        try:
            self.store.delete_pending(pending.id)
            self._forget_pending_meta(pending.id)
        except Exception:  # noqa: BLE001
            logger.warning(LOG_PREFIX + "删除已到点的唤醒失败")

    def _pick(self, low: float, high: float) -> float:
        if high <= low:
            return low
        value = float(self.rand(low, high))
        return min(max(value, low), high)

    def _spread_times(self, low: float, high: float, count: int) -> list[float]:
        """把 count 个随机时刻分桶排在 [low, high] 里，返回升序列表。"""
        if count <= 1 or high <= low:
            return [self._pick(low, high)]
        span = (high - low) / count
        result: list[float] = []
        for index in range(count):
            bucket_low = low + span * index
            bucket_high = low + span * (index + 1)
            result.append(self._pick(bucket_low, bucket_high))
        return sorted(result)

    async def _loop(self) -> None:
        try:
            while True:
                try:
                    delay = self._next_delay()
                except Exception:  # noqa: BLE001
                    delay = DEFAULT_TICK_SECONDS
                if not self._wakeup.is_set() and delay > 0:
                    try:
                        await asyncio.wait_for(self._wakeup.wait(), timeout=delay)
                    except TimeoutError:
                        pass
                self._wakeup.clear()
                try:
                    await self.tick()
                except Exception:  # noqa: BLE001 - 一次出错不能停掉整个定时器
                    logger.warning(LOG_PREFIX + "定时检查唤醒时出错")
        except asyncio.CancelledError:
            raise

    def _next_delay(self) -> float:
        due = self.next_due()
        if due is None:
            return DEFAULT_TICK_SECONDS
        return max(MIN_TICK_SECONDS, min(DEFAULT_TICK_SECONDS, due - self.clock()))

    def _signal_timer(self) -> None:
        try:
            self._wakeup.set()
        except Exception:  # noqa: BLE001 - 事件循环已经关了
            pass

    # ------------------------------------------------------------ 内部

    def _blocked(self, platform_id: str, umo: str) -> bool:
        """这个会话的对方是不是被拉黑了；读不出来按没拉黑处理（与门卫一致）。"""
        sender_id = _sender_of(umo)
        try:
            return bool(self.store.is_blocked(platform_id, sender_id))
        except Exception:  # noqa: BLE001 - 状态库出错时别把唤醒全停掉
            logger.warning(LOG_PREFIX + "读取黑名单失败，按未拉黑处理")
            return False

    def _send_streak(self, platform_id: str, umo: str) -> int:
        """这个会话的连发计数；读不出来按 0 处理，宁可多醒一轮也不吞唤醒。"""
        try:
            return int(self.store.get_send_streak(platform_id, umo))
        except Exception:  # noqa: BLE001 - 计数读不到时照常发起这一轮
            logger.warning(LOG_PREFIX + "读取连发计数失败，按 0 处理")
            return 0

    # -------------------------------------------------------- 连发名额

    def proactive_streak(self, platform_id: str, umo: str) -> int:
        """连发上限用的条数：状态库里的计数 + 已经发起、还没确认发出的预留。"""
        return self._send_streak(platform_id, umo) + self._reserved_count(
            platform_id, umo
        )

    def reserve_proactive(self, platform_id: str, umo: str, *, token: object | None = None) -> None:
        """发起一条主动消息前占住一个名额，确认发出时再转成计数。"""
        key = (str(platform_id or ""), str(umo or ""))
        self._prune_reserved()
        self._proactive_reserved.setdefault(key, []).append((token, self.clock()))

    def release_proactive(self, platform_id: str, umo: str, *, token: object | None = None) -> None:
        """撤掉一个预留：这条没发出去，或者已经转成状态库里的计数。"""
        key = (str(platform_id or ""), str(umo or ""))
        stamps = self._proactive_reserved.get(key)
        if not stamps:
            return
        for index in range(len(stamps) - 1, -1, -1):
            if stamps[index][0] is token:
                stamps.pop(index)
                break
        if not stamps:
            self._proactive_reserved.pop(key, None)

    def confirm_proactive(self, platform_id: str, umo: str, *, token: object | None = None) -> None:
        """预留转成计数：先写库 +1，成功后再撤预留。

        写库失败时把预留留着（到期自动作废）：宁可少发一条，也不在计数
        丢了以后还继续连发。
        """
        try:
            self.store.bump_send_streak(platform_id, umo)
        except Exception:  # noqa: BLE001 - 已发出的消息不受影响
            logger.warning(LOG_PREFIX + "写入连发计数失败")
            return
        self.release_proactive(platform_id, umo, token=token)

    def _reserved_count(self, platform_id: str, umo: str) -> int:
        self._prune_reserved()
        key = (str(platform_id or ""), str(umo or ""))
        return len(self._proactive_reserved.get(key, ()))

    def _prune_reserved(self) -> None:
        """丢掉过期的预留；合成事件被管道静默丢掉时就靠它解封。"""
        now = self.clock()
        for key in list(self._proactive_reserved):
            stamps = [
                (token, ts)
                for token, ts in self._proactive_reserved[key]
                if now - ts <= PROACTIVE_RESERVE_SECONDS
            ]
            if stamps:
                self._proactive_reserved[key] = stamps
            else:
                self._proactive_reserved.pop(key, None)

    def _record_unanswered(self, pending: PendingWake) -> bool:
        """记一条「对方没回，跳过」；写不进去时返回 False，由调用方下次再试。"""
        try:
            self.store.record_action(
                ACTION_WAKE_UNANSWERED,
                actor_name=OPERATOR_SYSTEM,
                ts=self.clock(),
                platform_id=pending.platform_id,
                umo=pending.umo,
                peer_name=_peer_of(self.store, pending),
                reason="对方没回，跳过",
            )
        except Exception:  # noqa: BLE001 - 下次 tick 再记，别悄悄丢掉
            logger.warning(LOG_PREFIX + "跳过唤醒的行动记录没写进去，下次再试")
            return False
        return True

    async def _deliver(self, wake_round: WakeRound) -> bool:
        try:
            return bool(await self.deliver(wake_round))
        except Exception:  # noqa: BLE001 - 投不出去留未读/待唤醒，下次再提
            logger.warning(LOG_PREFIX + "发起唤醒轮失败")
            return False

    def _remember_sleep_session(
        self, platform_id: str, umo: str, peer_name: str
    ) -> None:
        """记下这个机器人睡下时所在的会话；记不上不影响睡眠本身。"""
        platform_id = str(platform_id or "").strip()
        if not platform_id:
            return
        for prefix, value in (
            (SLEEP_UMO_PREFIX, umo),
            (SLEEP_PEER_PREFIX, peer_name),
        ):
            try:
                self.store.set_meta(f"{prefix}{platform_id}", str(value or ""))
            except Exception:  # noqa: BLE001
                pass

    def _save_pending_peer(self, pending_id: int, peer_name: str) -> None:
        """把对方称呼存到 meta，醒来时行动记录还能写上是哪个会话。"""
        if not str(peer_name or "").strip():
            return
        try:
            self.store.set_meta(
                f"{PENDING_PEER_PREFIX}{pending_id}", str(peer_name)
            )
        except Exception:  # noqa: BLE001 - 称呼丢了不影响唤醒本身
            pass

    def _save_pending_times(self, pending_id: int, times: list[float]) -> None:
        try:
            self.store.set_meta(
                f"{PENDING_TIMES_PREFIX}{pending_id}",
                json.dumps([float(item) for item in times]),
            )
        except Exception:  # noqa: BLE001 - 时刻表丢了还能在区间里重挑
            pass

    def _load_pending_times(self, pending_id: int) -> list[float] | None:
        try:
            raw = self.store.get_meta(f"{PENDING_TIMES_PREFIX}{pending_id}")
            if not raw:
                return None
            values = json.loads(raw)
            if not isinstance(values, list):
                return None
            result = [float(item) for item in values]
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        return sorted(result)

    def _pending_done(self, pending_id: int) -> bool:
        try:
            return self.store.get_meta(
                f"{PENDING_DONE_PREFIX}{pending_id}"
            ) == "1"
        except Exception:  # noqa: BLE001
            return False

    def _mark_pending_done(self, pending_id: int) -> None:
        try:
            self.store.set_meta(f"{PENDING_DONE_PREFIX}{pending_id}", "1")
        except Exception:  # noqa: BLE001
            pass

    def _pending_fired(self, pending_id: int, repeat_done: int) -> bool:
        try:
            return self.store.get_meta(
                f"{PENDING_FIRED_PREFIX}{pending_id}"
            ) == str(int(repeat_done))
        except Exception:  # noqa: BLE001
            return False

    def _mark_pending_fired(self, pending_id: int, repeat_done: int) -> None:
        try:
            self.store.set_meta(
                f"{PENDING_FIRED_PREFIX}{pending_id}", str(int(repeat_done))
            )
        except Exception:  # noqa: BLE001
            pass

    def _forget_pending_meta(self, pending_id: int) -> None:
        for prefix in (
            PENDING_PEER_PREFIX,
            PENDING_TIMES_PREFIX,
            PENDING_DONE_PREFIX,
            PENDING_FIRED_PREFIX,
        ):
            try:
                self.store.delete_meta(f"{prefix}{pending_id}")
            except Exception:  # noqa: BLE001
                pass

    def _record(self, action: str, **kwargs) -> None:
        try:
            self.store.record_action(action, ts=self.clock(), **kwargs)
        except Exception:  # noqa: BLE001 - 行动记录失败不能拖垮睡眠/唤醒
            logger.warning(LOG_PREFIX + "行动记录写入失败")


def _as_float(text: str) -> float | None:
    try:
        return float(text) if str(text).strip() else None
    except (TypeError, ValueError):
        return None


def _sender_of(umo: str) -> str:
    """从 unified_msg_origin 取对方 QQ 号（私聊的最后一段）。"""
    return str(umo or "").rsplit(":", 1)[-1]


def _peer_of(store: StateStore, pending: PendingWake) -> str:
    try:
        saved = store.get_meta(f"{PENDING_PEER_PREFIX}{pending.id}")
    except Exception:  # noqa: BLE001
        saved = ""
    if saved:
        return saved
    record = store.get_unread(pending.platform_id, pending.umo)
    return record.peer_name if record is not None else ""


def _spread_remaining(remaining: list[float], now: float) -> list[float]:
    """区间已过时把剩余时刻按 REPEAT_GAP_SECONDS 排开，避免一秒连发。"""
    result: list[float] = []
    floor = now
    for value in remaining:
        if value <= floor:
            value = floor + REPEAT_GAP_SECONDS
        result.append(value)
        floor = value
    return result


def _scheduled_text(note: str) -> str:
    note = str(note or "").strip()
    if note:
        return f"{REMINDER_PREFIX}你约过的：{note}"
    return f"{REMINDER_PREFIX}你约好的唤醒到了。"
