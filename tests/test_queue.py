"""全局排队（PLAN 3.13.6 R5.8）：A、B 同时来、异常、等锁超时、同一事件两次挂钩。"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
import types

from support import (
    FakeContext,
    FakeEvent,
    make_plugin,
    new_run_context,
    run,
    skip,
    turn_lock,
)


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
        return len(plugin.turn_lock._holds), plugin.turn_lock._locks["Bot-A"].locked()

    holds, locked = run(scenario())

    assert elapsed and elapsed[0] < 0.1
    # 锁按 pipeline task 记；同一 task 第二次直接放行，不会被自己挡住
    assert holds == 1
    assert locked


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
    assert plugin.turn_lock._holds == {}


def test_blocked_while_waiting_stops_turn_and_releases_lock(tmp_path):
    """排队期间被拉黑：轮到它时不跑模型，放掉全局锁，后面的消息照常跑。"""
    plugin = make_plugin(tmp_path)
    holder = FakeEvent(sender_id="1", umo="Bot-A:FriendMessage:1")
    queued = FakeEvent(sender_id="2", umo="Bot-A:FriendMessage:2")
    later = FakeEvent(sender_id="3", umo="Bot-A:FriendMessage:3")

    async def scenario():
        await plugin.queue_private_turn(holder)
        waiter = asyncio.create_task(plugin.queue_private_turn(queued))
        await asyncio.sleep(0.02)
        assert waiter.done() is False

        # 门卫已经查过，排队窗口里被拉黑
        await plugin.whale_block_contact(FakeEvent(sender_id="999"), "2", "排队期间拉黑")
        assert queued.is_stopped() is False  # 还没轮到它

        plugin.turn_lock.release_current()  # 前一轮结束，放锁
        await asyncio.wait_for(waiter, 0.5)

        assert queued.is_stopped() is True  # 轮到它时停下，不跑模型
        # 锁没有漏放：后面的人照常拿锁
        await plugin.queue_private_turn(later)
        assert later.is_stopped() is False
        locked = plugin.turn_lock._locks["Bot-A"].locked()
        plugin.turn_lock.release_current()
        return locked

    assert run(scenario()) is True
    assert not plugin.turn_lock._locks["Bot-A"].locked()


def test_queue_fails_open_when_blacklist_cannot_be_read(tmp_path, caplog):
    """读不出黑名单时照门卫的做法放行并记 warning，不吞消息。"""
    plugin = make_plugin(tmp_path)
    event = FakeEvent(sender_id="2", umo="Bot-A:FriendMessage:2")

    def boom(*args, **kwargs):
        raise RuntimeError("database is locked")

    plugin.store.is_blocked = boom
    caplog.set_level(logging.WARNING)

    async def scenario():
        await plugin.queue_private_turn(event)
        locked = plugin.turn_lock._locks["Bot-A"].locked()
        plugin.turn_lock.release_current()
        return locked

    assert run(scenario()) is True
    assert event.is_stopped() is False
    assert "黑名单" in caplog.text


def test_copied_event_gets_its_own_turn(tmp_path):
    """AstrBot 空 mention 用 copy.copy 复用事件；克隆事件必须自己排队。"""
    plugin = make_plugin(tmp_path)
    original = FakeEvent(sender_id="1", umo="Bot-A:FriendMessage:1")
    clone = copy.copy(original)  # 浅拷贝共享 _extras
    state = {"active": 0, "max": 0}

    async def one_round(event):
        await plugin.queue_private_turn(event)
        state["active"] += 1
        state["max"] = max(state["max"], state["active"])
        await asyncio.sleep(0.05)
        state["active"] -= 1

    async def scenario():
        await asyncio.gather(one_round(original), one_round(clone))
        await asyncio.sleep(0.02)

    run(scenario())

    assert state["max"] == 1
    assert not plugin.turn_lock._locks["Bot-A"].locked()


def test_release_after_message_does_not_wait_for_session_waiter(tmp_path):
    """空 mention 的 60 秒会话等待不能占着全局锁（审查问题 2）。"""
    plugin = make_plugin(tmp_path)
    holder_event = FakeEvent(sender_id="1", umo="Bot-A:FriendMessage:1")
    other_event = FakeEvent(sender_id="2", umo="Bot-A:FriendMessage:2")
    response = types.SimpleNamespace(completion_text="你好", result_chain=None)

    async def turn_then_wait():
        await plugin.queue_private_turn(holder_event)
        run_context = types.SimpleNamespace(messages=[])
        await plugin.rewrite_skip_turn(holder_event, run_context, response)
        await plugin.release_after_message(holder_event)
        await asyncio.sleep(0.3)  # 模拟 AstrBot 的 session_waiter(60)

    async def other():
        await asyncio.sleep(0.05)
        began = time.monotonic()
        await plugin.queue_private_turn(other_event)
        return time.monotonic() - began

    async def scenario():
        elapsed, _ = await asyncio.gather(other(), turn_then_wait())
        await asyncio.sleep(0.02)
        return elapsed

    elapsed = run(scenario())

    assert elapsed < 0.1
    assert not plugin.turn_lock._locks["Bot-A"].locked()


def test_skip_and_empty_response_release_lock_at_agent_done(tmp_path):
    plugin = make_plugin(tmp_path)
    empty_event = FakeEvent(sender_id="1")
    skip_event = FakeEvent(sender_id="2")
    error_event = FakeEvent(sender_id="3")

    async def scenario():
        await plugin.queue_private_turn(empty_event)
        run_context = types.SimpleNamespace(messages=[])
        # 空回复不会走发送阶段，agent 结束就放锁
        empty = types.SimpleNamespace(completion_text="", result_chain=None)
        await plugin.rewrite_skip_turn(empty_event, run_context, empty)
        assert plugin.turn_lock._locks["Bot-A"].locked() is False

        # 模型报错也一样：错误消息不经过 RespondStage
        await plugin.queue_private_turn(error_event)
        error = types.SimpleNamespace(
            role="err", completion_text="出错了", result_chain=None
        )
        await plugin.rewrite_skip_turn(error_event, run_context, error)
        assert plugin.turn_lock._locks["Bot-A"].locked() is False

        # 不回也不会发消息，agent 结束就放锁
        await plugin.queue_private_turn(skip_event)
        skip_context, begin = new_run_context()
        skip_event.set_extra(skip.SKIP_BEGIN, begin)
        skip_event.set_extra(skip.SKIP_FLAG, True)
        interrupted = types.SimpleNamespace(
            completion_text="Output stopped.", result_chain=None
        )
        await plugin.rewrite_skip_turn(skip_event, skip_context, interrupted)
        return plugin.turn_lock._locks["Bot-A"].locked()

    assert run(scenario()) is False


def test_close_releases_waiting_turns(tmp_path):
    """热重载/卸载时不能把旧锁留着不放，等锁的事件要能继续。"""
    plugin = make_plugin(tmp_path)
    holder_event = FakeEvent(sender_id="1", umo="Bot-A:FriendMessage:1")
    waiter_event = FakeEvent(sender_id="2", umo="Bot-A:FriendMessage:2")

    async def hold():
        await plugin.queue_private_turn(holder_event)
        await asyncio.sleep(1.0)

    async def scenario():
        holder = asyncio.create_task(hold())
        await asyncio.sleep(0.02)
        waiter = asyncio.create_task(plugin.queue_private_turn(waiter_event))
        await asyncio.sleep(0.02)
        assert not waiter.done()
        await plugin.terminate()
        await asyncio.wait_for(waiter, 0.3)
        holder.cancel()
        try:
            await holder
        except asyncio.CancelledError:
            pass

    run(scenario())


def test_cancelled_wait_can_retry(tmp_path):
    """等锁时被取消（AstrBot 会吞掉 CancelledError）后，同一 task 再挂钩要能重新排队。"""
    plugin = make_plugin(tmp_path)
    holder_event = FakeEvent(sender_id="1", umo="Bot-A:FriendMessage:1")
    retry_event = FakeEvent(sender_id="2", umo="Bot-A:FriendMessage:2")

    async def hold():
        await plugin.queue_private_turn(holder_event)
        await asyncio.sleep(0.15)

    async def cancelled_then_retry():
        try:
            await plugin.queue_private_turn(retry_event)
            return -1.0
        except asyncio.CancelledError:
            pass  # call_event_hook 会吞掉它，事件继续跑
        began = time.monotonic()
        await plugin.queue_private_turn(retry_event)
        return time.monotonic() - began

    async def scenario():
        holder = asyncio.create_task(hold())
        await asyncio.sleep(0.02)
        retry = asyncio.create_task(cancelled_then_retry())
        await asyncio.sleep(0.02)
        retry.cancel()
        elapsed = await retry
        await holder
        return elapsed

    elapsed = run(scenario())

    assert 0.03 < elapsed < 0.5


def test_runner_type_warning(tmp_path, caplog):
    """第三方 runner 不走 on_waiting_llm_request，加载时要提醒。"""
    plugin = make_plugin(tmp_path)
    plugin.context = FakeContext({"agent_runner": {"runner_type": "dify"}})
    caplog.set_level(logging.WARNING)

    plugin._check_astrbot_runner()

    assert "第三方 runner" in caplog.text
