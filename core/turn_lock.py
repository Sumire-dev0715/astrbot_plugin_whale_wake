"""同一个机器人的私聊回合一次只跑一个（PLAN 3.13.6 全局排队）。

挂点和放锁点按 ROUND7-J0-VERIFY.md 的结论：

- 在 ``on_waiting_llm_request`` 拿锁，这时 AstrBot 自己的会话锁还没拿；
- 放锁不看 ``after_message_sent`` / ``on_decorating_result``：消息链为空或
  没有结果时这两个钩子不会触发，只有本事件的 pipeline task 结束才是
  全覆盖的终点，所以拿锁时抓住 ``asyncio.current_task()``，另起 watcher
  等它结束再放锁；
- 同一个事件里这个钩子可能被调用两次（插件先 request_llm、默认链路再来
  一次），锁按事件记 token，第二次直接放行，否则会自己等自己；
- 等待上限到了就放行并记 warning，租约到期也放行并记 warning，宁可多跑
  一轮也不让一条卡住的请求堵住所有消息；
- 锁按 ``platform_id`` 分，不同机器人互不阻塞。

锁只在单进程单事件循环里有效；插件热重载时旧实例的 watcher 由
``close()`` 收掉。
"""

from __future__ import annotations

import asyncio
import logging
import uuid

LOG_PREFIX = "[whale_wake] "
# 同一个事件里第二次 on_waiting_llm_request 时用来识别自己的标记
TURN_TOKEN_KEY = "_whale_turn_token"

# J0 建议值：等 120s 放行，租约 600s 作为模型卡死时的兜底。
DEFAULT_WAIT_TIMEOUT = 120.0
DEFAULT_LEASE = 600.0

logger = logging.getLogger("astrbot.plugin.astrbot_plugin_whale_wake")


class GlobalTurnLock:
    """按 platform_id 分的全局回合锁，带 token 守卫与租约看门狗。"""

    def __init__(
        self,
        *,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT,
        lease: float = DEFAULT_LEASE,
    ):
        self.wait_timeout = float(wait_timeout)
        self.lease = float(lease)
        self._locks: dict[str, asyncio.Lock] = {}
        self._owners: dict[str, str] = {}
        # watcher 必须留强引用，否则可能在等 task 时被垃圾回收
        self._watchers: set[asyncio.Task] = set()

    def _lock_for(self, platform_id: str) -> asyncio.Lock:
        lock = self._locks.get(platform_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[platform_id] = lock
        return lock

    async def enter(self, event) -> None:
        """为这个私聊事件拿全局回合锁；拿不到就按超时放行。"""
        if event.get_extra(TURN_TOKEN_KEY):
            # 同一事件的第二次等待：本事件的 pipeline task 已经持有这把锁，
            # 再等一次会对自己死等（J0 实测 2.04s 卡住）。
            return
        token = uuid.uuid4().hex
        event.set_extra(TURN_TOKEN_KEY, token)
        platform_id = event.get_platform_id()
        try:
            await asyncio.wait_for(
                self._lock_for(platform_id).acquire(),
                self.wait_timeout,
            )
        except TimeoutError:
            logger.warning(
                LOG_PREFIX
                + f"等待全局回合锁超过 {self.wait_timeout:g}s，本次先放行："
                + platform_id
            )
            return
        self._owners[platform_id] = token
        task = asyncio.current_task()
        if task is None:
            # 理论上 enter 总在任务里跑；拿不到任务就没法等终点，直接放锁。
            logger.warning(LOG_PREFIX + "拿不到当前任务，无法挂全局回合锁的 watcher")
            self._release(platform_id, token)
            return
        watcher = asyncio.create_task(self._release_when_done(platform_id, token, task))
        self._watchers.add(watcher)
        watcher.add_done_callback(self._watchers.discard)

    async def _release_when_done(self, platform_id: str, token: str, task) -> None:
        """等本事件的 pipeline task 结束（或租约到期）再放锁。"""
        try:
            await asyncio.wait({task}, timeout=self.lease)
            if not task.done():
                logger.warning(
                    LOG_PREFIX
                    + f"单轮租约 {self.lease:g}s 到期，先放锁让后面的消息进来："
                    + platform_id
                )
        finally:
            self._release(platform_id, token)

    def _release(self, platform_id: str, token: str) -> None:
        # 租约到期后锁可能已经被下一个事件接管，token 对不上时不能放别人的锁
        if self._owners.get(platform_id) != token:
            return
        self._owners.pop(platform_id, None)
        lock = self._locks.get(platform_id)
        if lock is not None and lock.locked():
            lock.release()

    async def close(self) -> None:
        """插件卸载/重载时收掉所有 watcher；未结束的轮次由 AstrBot 自己收尾。"""
        watchers = list(self._watchers)
        for watcher in watchers:
            watcher.cancel()
        if watchers:
            await asyncio.gather(*watchers, return_exceptions=True)
        self._watchers.clear()
