"""目标会话锁的唯一入口（ROUND7-J0-VERIFY.md 问题 4）。

``session_lock_manager`` 没有从 ``astrbot.api`` 导出，这是鲸醒里唯一一处
经 J0 结论允许的非公开 import。理由：睡着时补写历史、主动发消息时，
都必须和目标会话里正在跑的那一轮用同一把锁；不拿锁补写的条目会被那一轮
结束时整段回存覆盖（J0 实测 ``survived: False``）。

集中包在这里，别处不再直接 import 这个模块。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from astrbot.core.utils.session_lock import session_lock_manager


def acquire_lock(unified_msg_origin: str):
    """按 unified_msg_origin 拿目标会话锁，用法 ``async with acquire_lock(umo):``。"""
    return session_lock_manager.acquire_lock(unified_msg_origin)


@asynccontextmanager
async def hold_lock(unified_msg_origin: str, timeout: float):
    """在短超时内拿目标会话锁；超时抛 ``TimeoutError``，不无限等下去。

    ``session_lock_manager.acquire_lock`` 本身是 ``@asynccontextmanager``，
    没有公开的 ``acquire()``；这里按上下文管理器的 ``__aenter__`` /
    ``__aexit__`` 手动控制，才能只给"等锁"加超时。

    ``asyncio.Lock`` 不可重入：调用方必须保证目标会话不是当前会话
    （``whale_handoff_to_chat`` 会先拒绝这种情况）。
    """
    manager = session_lock_manager.acquire_lock(unified_msg_origin)
    await asyncio.wait_for(manager.__aenter__(), timeout)
    try:
        yield
    finally:
        await manager.__aexit__(None, None, None)
