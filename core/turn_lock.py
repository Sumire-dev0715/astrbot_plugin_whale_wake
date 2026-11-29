"""同一个机器人的私聊回合一次只跑一个（PLAN 3.13.6 全局排队）。

挂点和放锁点按 ROUND7-J0-VERIFY.md 的结论，并按审查补了三处：

- 在 ``on_waiting_llm_request`` 拿锁，这时 AstrBot 自己的会话锁还没拿；
- 锁按 **pipeline task** 记，不写在 event extras 里：AstrBot 的空 mention
  会用 ``copy.copy(event)`` 把事件重新入队，浅拷贝共享同一个 ``_extras``，
  按事件记 token 会让克隆事件跳过排队；
- 同一个 task 里这个钩子可能被调用两次（插件先 request_llm、默认链路再来
  一次），第二次直接放行，否则会自己等自己；
- 放锁的兜底仍然是 watcher 等本事件的 pipeline task 结束（J0）。但 AstrBot
  的空 mention 处理器在 yield 完 ProviderRequest 后，会在同一个 task 里
  ``await @session_waiter(60)``，只看 task 结束会让全局锁被白占 60 秒。所以
  main.py 在 agent 跑完（或这轮不发消息）时提前放锁，在消息发完后也放一次；
  watcher 继续作为 build 失败、门卫停掉等没有 agent 的路径的兜底；
- 等待上限到了就放行并记 warning，租约到期也放行并记 warning，宁可多跑
  一轮也不让一条卡住的请求堵住所有消息；
- 锁按 ``platform_id`` 分，不同机器人互不阻塞。

锁只在单进程单事件循环里有效；``close()`` 会强制放掉旧实例持有的锁并收掉
watcher，免得卸载后旧锁永远不放。
"""

from __future__ import annotations

import asyncio
import logging
import uuid

LOG_PREFIX = "[whale_wake] "

# J0 建议值：等 120s 放行，租约 600s 作为模型卡死时的兜底。
DEFAULT_WAIT_TIMEOUT = 120.0
DEFAULT_LEASE = 600.0

logger = logging.getLogger("astrbot.plugin.astrbot_plugin_whale_wake")


class GlobalTurnLock:
    """按 platform_id 分的全局回合锁，带 task 守卫、提前放锁与租约看门狗。"""

    def __init__(
        self,
        *,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT,
        lease: float = DEFAULT_LEASE,
    ):
        self.wait_timeout = float(wait_timeout)
        self.lease = float(lease)
        self._locks: dict[str, asyncio.Lock] = {}
        # platform_id -> 当前持有者的 token
        self._owners: dict[str, str] = {}
        # pipeline task -> (platform_id, token)；一个 task 就是一个事件
        self._holds: dict[asyncio.Task, tuple[str, str]] = {}
        # 已经调用过 enter、但没拿到锁（超时）的 task；同一 task 再来时直接放行
        self._attempted: set[asyncio.Task] = set()
        # 本轮 agent 已经跑完、可以等消息发完再放锁的 task
        self._agent_done: set[asyncio.Task] = set()
        # watcher 必须留强引用，否则可能在等 task 时被垃圾回收
        self._watchers: set[asyncio.Task] = set()
        self._watcher_by_task: dict[asyncio.Task, asyncio.Task] = {}

    def _lock_for(self, platform_id: str) -> asyncio.Lock:
        lock = self._locks.get(platform_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[platform_id] = lock
        return lock

    async def enter(self, event) -> None:
        """为这个私聊事件拿全局回合锁；拿不到就按超时放行。"""
        await self.enter_platform(event.get_platform_id())

    async def enter_platform(self, platform_id: str) -> bool:
        """后台交接必须拿到回合锁才可继续。"""
        task = asyncio.current_task()
        if task is None:
            logger.warning(LOG_PREFIX + "拿不到当前任务，跳过全局排队")
            return False
        if task in self._attempted or task in self._holds:
            return task in self._holds
        self._attempted.add(task)
        task.add_done_callback(self._forget_task)
        token = uuid.uuid4().hex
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
            return False
        except asyncio.CancelledError:
            # 被外部取消时不留“已经排过队”的痕迹，下一次 on_waiting 还能再拿
            self._attempted.discard(task)
            raise
        self._attempted.discard(task)
        self._owners[platform_id] = token
        self._holds[task] = (platform_id, token)
        watcher = asyncio.create_task(
            self._release_when_done(platform_id, token, task)
        )
        self._watchers.add(watcher)
        self._watcher_by_task[task] = watcher
        watcher.add_done_callback(self._watchers.discard)
        watcher.add_done_callback(
            lambda done, held_task=task: self._forget_watcher(held_task, done)
        )
        return True

    def mark_agent_done(self) -> None:
        """记下本轮 agent 跑完；等消息发完（或这轮不发）再放锁。"""
        task = asyncio.current_task()
        if task is not None:
            self._agent_done.add(task)

    def release_if_agent_done(self) -> None:
        """消息发完后调用：本轮 agent 已经跑完就放锁。"""
        task = asyncio.current_task()
        if task is not None and task in self._agent_done:
            self._agent_done.discard(task)
            self.release_current()

    def release_current(self) -> None:
        """立即放掉当前 task 持有的锁；没持有就什么都不做。"""
        task = asyncio.current_task()
        if task is None:
            return
        self._attempted.discard(task)
        self._agent_done.discard(task)
        entry = self._holds.pop(task, None)
        watcher = self._watcher_by_task.pop(task, None)
        if watcher is not None and not watcher.done():
            watcher.cancel()
        if entry is not None:
            self._release(entry[0], entry[1])

    async def _release_when_done(self, platform_id: str, token: str, task) -> None:
        """兜底：等本事件的 pipeline task 结束（或租约到期）再放锁。"""
        try:
            await asyncio.wait({task}, timeout=self.lease)
            if not task.done():
                logger.warning(
                    LOG_PREFIX
                    + f"单轮租约 {self.lease:g}s 到期，先放锁让后面的消息进来："
                    + platform_id
                )
        finally:
            self._release(platform_id, token, task)

    def _release(self, platform_id: str, token: str, task=None) -> None:
        # 租约到期后锁可能已经被下一个事件接管，token 对不上时不能放别人的锁
        if task is not None and self._holds.get(task) == (platform_id, token):
            self._holds.pop(task, None)
        if self._owners.get(platform_id) != token:
            return
        self._owners.pop(platform_id, None)
        lock = self._locks.get(platform_id)
        if lock is not None and lock.locked():
            lock.release()

    def _forget_task(self, task) -> None:
        self._attempted.discard(task)
        self._agent_done.discard(task)
        # task 结束就是 J0 的兜底放锁点；watcher 被提前取消时这里也不会漏
        entry = self._holds.pop(task, None)
        if entry is not None:
            self._release(entry[0], entry[1])

    def _forget_watcher(self, task, watcher) -> None:
        if self._watcher_by_task.get(task) is watcher:
            self._watcher_by_task.pop(task, None)

    async def close(self) -> None:
        """插件卸载/重载时强制放掉旧锁并收掉 watcher，别让等待者永远卡住。"""
        for task in list(self._holds):
            entry = self._holds.get(task)
            if entry is not None:
                self._release(entry[0], entry[1], task)
        self._holds.clear()
        self._owners.clear()
        self._attempted.clear()
        self._agent_done.clear()
        watchers = list(self._watchers)
        self._watchers.clear()
        self._watcher_by_task.clear()
        for watcher in watchers:
            watcher.cancel()
        if watchers:
            await asyncio.gather(*watchers, return_exceptions=True)
