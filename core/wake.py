"""睡眠、自我唤醒与未读（PLAN 3.13.6 R5.5–R5.7）。

纯逻辑，不依赖 AstrBot：时钟、随机数和“发起一轮”的投递函数都由调用方
注入，测试用可控的时钟。状态全部落在 StateStore：

- 睡没睡着、睡到什么时候：``meta`` 表；
- 约好的唤醒：``pending_wakes`` 表，插件重启后按绝对时间恢复；
- 睡着时收到的消息：``unread`` 表，按会话记条数与最早时间。

唤醒的三种来源都走 :meth:`WakeRuntime.wake`：睡到 ``until``、约好的唤醒
到点、管理员指令。``wake()`` 只负责把每个有未读的会话按最早未读时间排好
再交给 ``deliver``；真正构造合成事件、投进 AstrBot 队列的是 main.py。

上限（PLAN 3.13.6）：每个会话最多挂 3 个唤醒，同一个机器人最多 10 个；
不定时唤醒一次最多 5 次，区间不超过 24 小时。重复次数算在一条记录里。
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .store import (
    ACTION_SLEEP,
    ACTION_WAKE,
    ACTION_WAKE_CANCEL,
    ACTION_WAKE_LATER,
    ACTION_WOKEN,
    PendingWake,
    StateStore,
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
# 待唤醒的对方称呼单独放 meta，状态库表结构沿用上一版
PENDING_PEER_PREFIX = "pending_peer:"

MAX_PENDING_PER_SESSION = 3
MAX_PENDING_GLOBAL = 10
MAX_REPEAT_TIMES = 5
MAX_WINDOW_SECONDS = 24 * 3600

# 后台定时任务的节奏：没有到点项时最多睡这么久，有到点项时贴着到点时间醒
DEFAULT_TICK_SECONDS = 60.0
MIN_TICK_SECONDS = 1.0

# 唤醒提醒的固定开头，方便和真实用户消息区分（PLAN 3.13.2 重跑复核）
REMINDER_PREFIX = "（系统提醒）"
WAKE_AGAIN_REASON = "约好的唤醒"
WAKE_MISSED_REASON = "错过的唤醒，补发一次"


@dataclass(frozen=True)
class WakeRound:
    """要在一个私聊会话里发起的一轮合成唤醒。"""

    platform_id: str
    umo: str
    sender_id: str
    peer_name: str
    text: str


# deliver 返回是否真的投进了事件队列；失败时未读保留，下次醒来再提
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
    ):
        self.store = store
        self.deliver = deliver
        self.clock = clock
        self.rand = rand
        self._sleeping = store.get_meta(META_SLEEPING) == "1"
        self._sleep_until = _as_float(store.get_meta(META_SLEEP_UNTIL))
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------ 状态

    def is_sleeping(self) -> bool:
        return self._sleeping

    def sleep_until(self) -> float | None:
        return self._sleep_until

    def _set_sleeping(self, sleeping: bool, until: float | None) -> None:
        # 先落库再改内存：写不进去时工具会报错，别让内存与状态库不一致
        self.store.set_meta(META_SLEEPING, "1" if sleeping else "0")
        self.store.set_meta(
            META_SLEEP_UNTIL, "" if until is None else repr(float(until))
        )
        self._sleeping = sleeping
        self._sleep_until = until

    # ------------------------------------------------------------ 睡下

    def sleep(
        self,
        until: float | None,
        *,
        platform_id: str = "",
        umo: str = "",
        peer_name: str = "",
    ) -> str:
        """睡下；``until`` 为空表示一直睡到有人叫醒。"""
        if until is not None and until <= self.clock():
            return "这个时间已经过了，换一个时间再睡。"
        already = self._sleeping
        self._set_sleeping(True, until)
        self._remember_sleep_session(platform_id, umo, peer_name)
        reason = f"睡到 {format_ts(until)}" if until is not None else "等叫醒"
        self._record(
            ACTION_SLEEP,
            platform_id=platform_id,
            umo=umo,
            peer_name=peer_name,
            reason=reason,
        )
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
        self.store.add_unread(
            platform_id, umo, peer_name, ts=self.clock()
        )

    # ------------------------------------------------------------ 醒来

    async def wake(
        self,
        reason: str,
        *,
        platform_id: str = "",
        umo: str = "",
        peer_name: str = "",
    ) -> list[WakeRound]:
        """醒来：清掉睡眠状态，给每个有未读的会话发起一轮。

        会话按最早未读时间排序；投递成功的会话才清未读，投递失败的留到
        下次醒来再提。返回这一轮实际投出去的会话。
        """
        was_sleeping = self._sleeping
        self._set_sleeping(False, None)
        unread_items = self.store.list_unread()
        if not umo:
            # 到点醒来没有触发会话：优先记睡下的那个会话，其次最早未读的
            umo = self.store.get_meta(META_SLEEP_UMO)
            platform_id = platform_id or self.store.get_meta(META_SLEEP_PLATFORM)
            peer_name = peer_name or self.store.get_meta(META_SLEEP_PEER)
        if not umo and unread_items:
            first = unread_items[0]
            platform_id, umo, peer_name = (
                first.platform_id,
                first.umo,
                first.peer_name,
            )
        self._record(
            ACTION_WAKE,
            platform_id=platform_id,
            umo=umo,
            peer_name=peer_name,
            reason=reason,
        )
        rounds: list[WakeRound] = []
        for unread in unread_items:
            sender_id = _sender_of(unread.umo)
            wake_round = WakeRound(
                platform_id=unread.platform_id,
                umo=unread.umo,
                sender_id=sender_id,
                peer_name=unread.peer_name,
                text=(
                    f"{REMINDER_PREFIX}你刚醒，这里有 {unread.count} 条未读。"
                ),
            )
            if await self._deliver(wake_round):
                self.store.clear_unread(unread.platform_id, unread.umo)
                rounds.append(wake_round)
        if not was_sleeping and not rounds:
            logger.debug(LOG_PREFIX + "收到唤醒，但本来醒着且没有未读")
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
        if has_window:
            if str(at or "").strip() or minutes_value > 0:
                return None, "at / minutes 和 window_minutes 只能给一种。"
            window_seconds = window_value * 60
            if window_seconds > MAX_WINDOW_SECONDS:
                return None, "不定时唤醒的区间不能超过 24 小时。"
            if not 1 <= times_value <= MAX_REPEAT_TIMES:
                return None, f"不定时唤醒一次最多 {MAX_REPEAT_TIMES} 次。"
            due_at = self._pick(now, now + window_seconds)
            kind = "window"
            window_end: float | None = now + window_seconds
            reason = f"区间 {window_value:g} 分钟内 {times_value} 次"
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
            reason = f"约在 {format_ts(due_at)}"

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
        self._record(
            ACTION_WAKE_LATER,
            platform_id=platform_id,
            umo=umo,
            peer_name=peer_name,
            target=str(pending_id),
            reason=reason,
        )
        when = format_ts(due_at)
        if has_window:
            return pending_id, (
                f"约好了，编号 {pending_id}：接下来 {window_value:g} 分钟里"
                f"随机醒 {times_value} 次。"
            )
        return pending_id, f"约好了，编号 {pending_id}：{when}。"

    def cancel(
        self, pending_id: int, *, platform_id: str | None = None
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
            self.store.delete_pending(number)
        except Exception:  # noqa: BLE001
            logger.warning(LOG_PREFIX + "删除待唤醒失败")
            return "暂时取消不了，等会儿再试。"
        self._record(
            ACTION_WAKE_CANCEL,
            platform_id=pending.platform_id,
            umo=pending.umo,
            peer_name=_peer_of(self.store, pending),
            target=str(number),
        )
        self._forget_pending_peer(number)
        return "已取消。"

    # ------------------------------------------------------------ 定时

    async def start(self) -> None:
        """插件加载/重载后启动：先补上停着时错过的，再进后台定时循环。"""
        if self._task is not None:
            return
        try:
            await self._catch_up()
        except Exception:  # noqa: BLE001 - 补发失败也要继续跑定时循环
            logger.warning(LOG_PREFIX + "恢复待唤醒时出错，定时循环继续")
        self._task = asyncio.create_task(self._loop(), name="whale-wake-timer")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def tick(self) -> None:
        """检查一次到点项；测试直接调它，生产由后台循环调。"""
        now = self.clock()
        if (
            self._sleeping
            and self._sleep_until is not None
            and self._sleep_until <= now
        ):
            await self.wake("睡到的时间到了")
        for pending in self.store.list_pending():
            if pending.due_at <= now:
                await self._fire_pending(pending, missed=False)

    def next_due(self) -> float | None:
        """最近一个要处理的时间点：睡到的时间或待唤醒里最早的。"""
        dues = [pending.due_at for pending in self.store.list_pending()]
        if self._sleeping and self._sleep_until is not None:
            dues.append(self._sleep_until)
        return min(dues) if dues else None

    async def _catch_up(self) -> None:
        """插件停着时到点的唤醒：补发一次，并记成错过。"""
        now = self.clock()
        if (
            self._sleeping
            and self._sleep_until is not None
            and self._sleep_until <= now
        ):
            await self.wake("错过的醒来时间，补醒")
        for pending in self.store.list_pending():
            if pending.due_at <= now:
                await self._fire_pending(pending, missed=True)

    async def _fire_pending(self, pending: PendingWake, *, missed: bool) -> None:
        peer_name = _peer_of(self.store, pending)
        if self._sleeping:
            # 约好的唤醒也是一种叫醒：先把睡觉状态收掉，未读一起提
            await self.wake(
                "补上错过的唤醒" if missed else "约好的唤醒",
                platform_id=pending.platform_id,
                umo=pending.umo,
                peer_name=peer_name,
            )
        wake_round = WakeRound(
            platform_id=pending.platform_id,
            umo=pending.umo,
            sender_id=_sender_of(pending.umo),
            peer_name=peer_name,
            text=_scheduled_text(pending.note),
        )
        delivered = await self._deliver(wake_round)
        if delivered:
            self._record(
                ACTION_WOKEN,
                platform_id=pending.platform_id,
                umo=pending.umo,
                peer_name=peer_name,
                reason=WAKE_MISSED_REASON if missed else WAKE_AGAIN_REASON,
            )
        # 不管这次投没投出去，都只补发一次
        if pending.repeat_done + 1 < pending.repeat_total:
            try:
                self.store.advance_pending(
                    pending.id, self._next_repeat_time(pending)
                )
            except Exception:  # noqa: BLE001 - 下次 tick 会再遇到这条
                logger.warning(LOG_PREFIX + "更新不定时唤醒失败")
        else:
            try:
                self.store.delete_pending(pending.id)
                self._forget_pending_peer(pending.id)
            except Exception:  # noqa: BLE001
                logger.warning(LOG_PREFIX + "删除已到点的唤醒失败")

    def _next_repeat_time(self, pending: PendingWake) -> float:
        now = self.clock()
        window_end = pending.window_end
        if window_end is None or window_end <= now:
            return now
        return self._pick(now, window_end)

    def _pick(self, low: float, high: float) -> float:
        if high <= low:
            return low
        value = float(self.rand(low, high))
        return min(max(value, low), high)

    async def _loop(self) -> None:
        try:
            while True:
                try:
                    delay = self._next_delay()
                except Exception:  # noqa: BLE001
                    delay = DEFAULT_TICK_SECONDS
                await asyncio.sleep(delay)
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

    # ------------------------------------------------------------ 内部

    async def _deliver(self, wake_round: WakeRound) -> bool:
        try:
            return bool(await self.deliver(wake_round))
        except Exception:  # noqa: BLE001 - 投不出去留未读，下次再提
            logger.warning(LOG_PREFIX + "发起唤醒轮失败")
            return False

    def _remember_sleep_session(
        self, platform_id: str, umo: str, peer_name: str
    ) -> None:
        """记下睡下时所在的会话；记不上不影响睡眠本身。"""
        for key, value in (
            (META_SLEEP_PLATFORM, platform_id),
            (META_SLEEP_UMO, umo),
            (META_SLEEP_PEER, peer_name),
        ):
            try:
                self.store.set_meta(key, str(value or ""))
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

    def _forget_pending_peer(self, pending_id: int) -> None:
        try:
            self.store.delete_meta(f"{PENDING_PEER_PREFIX}{pending_id}")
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


def _scheduled_text(note: str) -> str:
    note = str(note or "").strip()
    if note:
        return f"{REMINDER_PREFIX}你约过的：{note}"
    return f"{REMINDER_PREFIX}你约好的唤醒到了。"
