"""全局排队（PLAN 3.13.6 R5.8）：A、B 同时来、异常、等锁超时、同一事件两次挂钩。"""

from __future__ import annotations

import asyncio
import logging
import time

from support import FakeEvent, make_plugin, run, turn_lock


def _events():
    a = FakeEvent(platform_id="Bot-A", sender_id="1", umo="Bot-A:FriendMessage:1")
    b = FakeEvent(platform_id="Bot-A", sender_id="2", umo="Bot-A:FriendMessage:2")
    return a, b


def test_a_and_b_run_one_at_a_time(tmp_path):
    plugin = make_plugin(tmp_path)
    a, b = _events()
    state = {"active": 0, "max": 0, "finished": []}

    async def one_round(event, name):
        await plugin.queue_private_turn(event)
        state["active"] += 1
        state["max"] = max(state["max"], state["active"])
        await asyncio.sleep(0.03)
        state["active"] -= 1
        state["finished"].append(name)

    async def scenario():
        await asyncio.gather(one_round(a, "A"), one_round(b, "B"))
        await asyncio.sleep(0.02)

    run(scenario())

    assert state["max"] == 1
    assert sorted(state["finished"]) == ["A", "B"]  # 不丢消息
    assert not plugin.turn_lock._locks["Bot-A"].locked()


def test_exception_in_one_round_releases_lock(tmp_path):
    plugin = make_plugin(tmp_path)
    a, b = _events()
    order: list[str] = []

    async def round_a():
        await plugin.queue_private_turn(a)
        order.append("A-start")
        await asyncio.sleep(0.02)
        order.append("A-end")
        raise RuntimeError("这一轮炸了")

    async def round_b():
        await plugin.queue_private_turn(b)
        order.append("B-start")
        await asyncio.sleep(0.01)
        order.append("B-end")

    async def scenario():
        results = await asyncio.gather(
            round_a(), round_b(), return_exceptions=True
        )
        await asyncio.sleep(0.02)
        return results

    results = run(scenario())

    assert isinstance(results[0], RuntimeError)
    assert results[1] is None
    assert order == ["A-start", "A-end", "B-start", "B-end"]
    assert not plugin.turn_lock._locks["Bot-A"].locked()


def test_wait_timeout_lets_later_message_pass(tmp_path, caplog):
    plugin = make_plugin(tmp_path)
    plugin.turn_lock = turn_lock.GlobalTurnLock(wait_timeout=0.05, lease=10.0)
    a, b = _events()
    caplog.set_level(logging.WARNING)

    async def scenario():
        started = asyncio.Event()

        async def holder():
            await plugin.queue_private_turn(a)
            started.set()
            await asyncio.sleep(0.4)

        async def waiter():
            await started.wait()
            begin = time.monotonic()
            await plugin.queue_private_turn(b)
            return time.monotonic() - begin

        elapsed, _ = await asyncio.gather(waiter(), holder())
        await asyncio.sleep(0.02)
        return elapsed

    elapsed = run(scenario())

    assert elapsed < 0.3  # 到上限就放行，不陪跑满 0.4 秒
    assert "等待全局回合锁超过" in caplog.text
    assert not plugin.turn_lock._locks["Bot-A"].locked()


def test_same_event_twice_does_not_deadlock(tmp_path):
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    elapsed = []

    async def scenario():
        await plugin.queue_private_turn(event)
        began = time.monotonic()
        # 同一事件第二次 on_waiting_llm_request：必须立刻放行
        await asyncio.wait_for(plugin.queue_private_turn(event), timeout=0.5)
        elapsed.append(time.monotonic() - began)

    run(scenario())

    assert elapsed and elapsed[0] < 0.1
    assert event.get_extra(turn_lock.TURN_TOKEN_KEY)


def test_different_platforms_run_in_parallel(tmp_path):
    plugin = make_plugin(tmp_path)
    a = FakeEvent(platform_id="Bot-A", sender_id="1")
    b = FakeEvent(platform_id="Bot-B", sender_id="1")
    state = {"active": 0, "max": 0}

    async def one_round(event):
        await plugin.queue_private_turn(event)
        state["active"] += 1
        state["max"] = max(state["max"], state["active"])
        await asyncio.sleep(0.03)
        state["active"] -= 1

    async def scenario():
        await asyncio.gather(one_round(a), one_round(b))
        await asyncio.sleep(0.02)

    run(scenario())

    assert state["max"] == 2


def test_lease_expiry_lets_next_round_start(tmp_path):
    """单轮卡住时租约到期先放锁；等它真的结束后也不会乱放别人的锁。"""
    plugin = make_plugin(tmp_path)
    plugin.turn_lock = turn_lock.GlobalTurnLock(wait_timeout=1.0, lease=0.05)
    a, b = _events()
    order: list[str] = []

    async def long_round():
        await plugin.queue_private_turn(a)
        order.append("A-start")
        await asyncio.sleep(0.4)
        order.append("A-end")

    async def next_round():
        await plugin.queue_private_turn(b)
        order.append("B-start")
        await asyncio.sleep(0.05)
        order.append("B-end")

    async def scenario():
        await asyncio.gather(long_round(), next_round())
        await asyncio.sleep(0.02)

    run(scenario())

    assert order.index("B-start") < order.index("A-end")
    assert not plugin.turn_lock._locks["Bot-A"].locked()


def test_queue_settings_from_plugin_config(tmp_path):
    """配置页把两项收在 wake 分组里；顶层同名键也认，非法值回默认。"""
    grouped = make_plugin(
        tmp_path / "grouped",
        wake={"global_wait_timeout": 30, "global_lease": 90},
    )
    assert grouped.turn_lock.wait_timeout == 30
    assert grouped.turn_lock.lease == 90

    flat = make_plugin(
        tmp_path / "flat", global_wait_timeout=45, global_lease=180
    )
    assert flat.turn_lock.wait_timeout == 45
    assert flat.turn_lock.lease == 180

    default = make_plugin(tmp_path / "default", wake={"global_wait_timeout": 0})
    assert default.turn_lock.wait_timeout == turn_lock.DEFAULT_WAIT_TIMEOUT
    assert default.turn_lock.lease == turn_lock.DEFAULT_LEASE


def test_group_message_does_not_take_lock(tmp_path):
    plugin = make_plugin(tmp_path)
    group_event = FakeEvent(private=False)

    run(plugin.queue_private_turn(group_event))

    assert plugin.turn_lock._locks == {}
    assert group_event.get_extra(turn_lock.TURN_TOKEN_KEY) is None
