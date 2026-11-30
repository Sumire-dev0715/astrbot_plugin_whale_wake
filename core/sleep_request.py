"""Coordinate a platform's sleep using private-chat activity and preferences."""

from __future__ import annotations

import asyncio
import logging
import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from .store import ACTION_SLEEP_REQUEST, OPERATOR_SYSTEM, StateStore, format_action_reason, parse_time

IDLE_SECONDS = 5 * 60
REQUEST_SECONDS = 15 * 60
FIXED_GRACE_SECONDS = 60
ALWAYS_PREFIX = "sleep_always:"
FIXED_PREFIX = "sleep_fixed_last:"
WAIT_REPLY = "我还在和其他人聊天，等聊完再睡吧。"
LATER_REPLY = "我这会儿还有事没聊完，晚点再睡吧。"
SLEEP_REPLY = "我这边都聊完了，现在可以睡了。我睡下了。"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SleepRequest:
    platform_id: str
    umo: str
    peer_name: str
    reason: str
    until: float | None
    expires: float
    actor_name: str


def fixed_times(values: object) -> tuple[float, ...]:
    """Parse one-shot local date-times in the same format as sleep-until."""
    if not isinstance(values, list):
        return ()
    times = set()
    for value in values:
        try:
            if not isinstance(value, str) or not value.strip():
                continue
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?", value.strip()):
                raise ValueError
            timestamp = parse_time(value)
            if timestamp is None or not math.isfinite(timestamp):
                raise ValueError
        except (ValueError, OverflowError, OSError):
            logger.warning("固定睡眠申请时间无效，已跳过该项")
        else:
            times.add(timestamp)
    return tuple(sorted(times))


class SleepCoordinator:
    def __init__(
        self,
        store: StateStore,
        clock: Callable[[], float],
        sleep: Callable[..., str],
        is_sleeping: Callable[[str], bool],
        signal: Callable[[], None],
        platforms: Callable[[], Iterable[str]],
        schedule: tuple[float, ...],
    ):
        self.store = store
        self.clock = clock
        self.sleep = sleep
        self.is_sleeping = is_sleeping
        self.signal = signal
        self.platforms = platforms
        self.schedule = schedule
        self.pending: dict[str, SleepRequest] = {}
        self.last_message: dict[tuple[str, str], float] = {}
        self.held_until: dict[tuple[str, str], float] = {}
        self.always = {
            key.removeprefix(ALWAYS_PREFIX)
            for key, value in store.list_meta(ALWAYS_PREFIX) if value == "1"
        }
        self.agreed: dict[str, set[str]] = {}
        self.active: dict[asyncio.Task, tuple[str, str]] = {}

    def user_message(self, platform_id: str, umo: str) -> None:
        self.last_message[platform_id, umo] = self.clock()
        self.agreed.get(platform_id, set()).discard(umo)
        if umo in self.always:
            self.always.discard(umo)
            try:
                self.store.delete_meta(ALWAYS_PREFIX + umo)
            except Exception:
                logger.warning("清除睡眠自动同意失败")
        self.signal()

    def track(self, platform_id: str, umo: str) -> asyncio.Task | None:
        task = asyncio.current_task()
        if task is not None and task not in self.active:
            self.active[task] = (platform_id, umo)
            task.add_done_callback(self._finished)
        return task

    def _finished(self, task: asyncio.Task) -> None:
        self.active.pop(task, None)
        self.signal()

    def cancel(self, platform_id: str) -> None:
        if not platform_id:
            self.pending.clear()
            self.agreed.clear()
            return
        self.pending.pop(platform_id, None)
        self.agreed.pop(platform_id, None)

    def pending_request(self, platform_id: str) -> SleepRequest | None:
        request = self.pending.get(platform_id)
        if request is None:
            return None
        now = self.clock()
        if (
            self.is_sleeping(platform_id)
            or now >= request.expires
            or (request.until is not None and now >= request.until)
        ):
            self.cancel(platform_id)
            return None
        return request

    def opinion(self, platform_id: str, umo: str, choice: str) -> str:
        key = (platform_id, umo)
        if choice == "agree" and self.pending_request(platform_id) is None:
            return "我这边还没有待处理的睡眠申请。"
        if choice == "always":
            self.store.set_meta(ALWAYS_PREFIX + umo, "1")
            self.always.add(umo)
            self.held_until.pop(key, None)
            self.signal()
            return "我这边随时可以睡。等对方再发消息，我再重新判断。"
        if umo in self.always:
            self.store.delete_meta(ALWAYS_PREFIX + umo)
            self.always.discard(umo)
        if choice == "agree":
            self.held_until.pop(key, None)
            self.agreed.setdefault(platform_id, set()).add(umo)
            self.signal()
            return "我这边聊完了，可以睡了。"
        if choice == "wait":
            self.held_until.pop(key, None)
            self.agreed.get(platform_id, set()).discard(umo)
            self.last_message[key] = self.clock()
            self.signal()
            return "我这边还在聊，等聊完再睡吧。"
        self.held_until[key] = self.clock() + REQUEST_SECONDS
        self.cancel(platform_id)
        return LATER_REPLY

    def request(
        self,
        platform_id: str,
        umo: str = "",
        peer_name: str = "",
        *,
        reason: str = "",
        until: float | None = None,
        owner: asyncio.Task | None = None,
        actor_name: str = OPERATOR_SYSTEM,
    ) -> str:
        now = self.clock()
        if not platform_id:
            return "拿不到机器人标识，没法申请睡觉。"
        if until is not None and (not math.isfinite(until) or until <= now):
            return "这个时间已经过了，换一个时间再睡。"
        request = SleepRequest(
            platform_id, umo, peer_name, reason, until, now + REQUEST_SECONDS, actor_name,
        )
        if self.is_sleeping(platform_id):
            self.cancel(platform_id)
            return self._sleep(request)
        if self.pending_request(platform_id) is not None:
            self._record_request(request, WAIT_REPLY)
            return WAIT_REPLY
        self.agreed[platform_id] = {umo} if umo else set()
        result = self._decision(request, now, owner=owner)
        if result == WAIT_REPLY:
            self.pending[platform_id] = request
            self.signal()
        else:
            self.cancel(platform_id)
        if result == SLEEP_REPLY:
            self._sleep(request)
            return result
        self._record_request(request, result)
        return result

    def _record_request(self, request: SleepRequest, result: str) -> None:
        try:
            self.store.record_action(
                ACTION_SLEEP_REQUEST, platform_id=request.platform_id,
                umo=request.umo, peer_name=request.peer_name, actor_name=request.actor_name,
                reason=format_action_reason(request.reason, summary=result), ts=self.clock(),
            )
        except Exception:
            logger.warning("记录睡眠申请失败")

    def _sleep(self, request: SleepRequest) -> str:
        return self.sleep(
            request.until, platform_id=request.platform_id, umo=request.umo,
            peer_name=request.peer_name, reason=request.reason, actor_name=request.actor_name,
        )

    def _decision(self, request: SleepRequest, now: float, *, owner=None) -> str:
        platform_id = request.platform_id
        if any(pid == platform_id and until > now for (pid, _), until in self.held_until.items()):
            return LATER_REPLY
        if any(
            pid == platform_id and not task.done()
            and (task is not owner or umo != request.umo)
            for task, (pid, umo) in self.active.items()
        ):
            return WAIT_REPLY
        agreed = self.agreed.get(platform_id, set())
        if any(
            pid == platform_id and umo not in agreed and umo not in self.always
            and now - last < IDLE_SECONDS
            for (pid, umo), last in self.last_message.items()
        ):
            return WAIT_REPLY
        return SLEEP_REPLY

    def tick(self) -> None:
        now = self.clock()
        self.last_message = {
            key: last for key, last in self.last_message.items()
            if now - last < IDLE_SECONDS
        }
        self.held_until = {
            key: until for key, until in self.held_until.items() if now < until
        }
        for platform_id in tuple(self.pending):
            request = self.pending_request(platform_id)
            if request is not None and self._decision(request, now) == SLEEP_REPLY:
                self._sleep(request)
                self.cancel(platform_id)
        if self.schedule:
            due = [timestamp for timestamp in self.schedule if now - FIXED_GRACE_SECONDS <= timestamp <= now]
            if due:
                latest = max(due)
                for platform_id in sorted(set(self.platforms())):
                    key = FIXED_PREFIX + platform_id
                    try:
                        processed = float(self.store.get_meta(key, "0"))
                    except ValueError:
                        processed = 0
                    if processed >= latest:
                        continue
                    self.store.set_meta(key, repr(latest))
                    if not self.is_sleeping(platform_id):
                        self.request(platform_id, reason="到了设定的睡眠申请时间")

    def next_due(self) -> float | None:
        now = self.clock()
        due = [timestamp for timestamp in self.schedule if timestamp > now]
        for platform_id, request in self.pending.items():
            due.append(request.expires)
            if request.until is not None:
                due.append(request.until)
            agreed = self.agreed.get(platform_id, set())
            due.extend(
                last + IDLE_SECONDS
                for (pid, umo), last in self.last_message.items()
                if pid == platform_id and umo not in agreed and umo not in self.always
                and last + IDLE_SECONDS > now
            )
        return min(due, default=None)
