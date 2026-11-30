"""整机睡眠申请通过私聊门卫和原有定时器协调。"""

import asyncio
import time
from types import SimpleNamespace

from support import FakeClock, FakeContext, FakeEvent, FakePlatformManager, FakeRequest, make_plugin, run


def _setup(tmp_path, **kwargs):
    plugin = make_plugin(tmp_path, **kwargs)
    clock = FakeClock(1_800_000_000)
    plugin.wake_runtime.clock = clock
    return plugin, clock


def test_recent_chat_defers_sleep_and_real_message_restarts_quiet_window(tmp_path):
    plugin, clock = _setup(tmp_path)
    runtime = plugin.wake_runtime
    active = FakeEvent(sender_id="101", message_str="还在聊")
    applicant = FakeEvent(sender_id="102")

    run(plugin.gate_blocked(active))
    assert run(plugin.whale_start_sleep(applicant)) == "我还在和其他人聊天，等聊完再睡吧。"
    assert not runtime.is_sleeping("Bot-A")
    clock.advance(299)
    run(plugin.gate_blocked(FakeEvent(sender_id="101", message_str="还想聊一会儿")))
    clock.advance(299)
    run(runtime.tick())
    assert not runtime.is_sleeping("Bot-A")

    clock.advance(1)
    run(runtime.tick())
    assert runtime.is_sleeping("Bot-A")
    assert not runtime.is_sleeping("Bot-B")
    assert [item.action for item in plugin.store.query_actions()] == ["sleep", "sleep_request"]


def test_request_ignores_its_own_pipeline_even_from_tool_child_task(tmp_path):
    plugin, _ = _setup(tmp_path)
    event = FakeEvent(sender_id="102")

    async def scenario():
        await plugin.gate_blocked(event)
        reply = await asyncio.create_task(plugin.whale_start_sleep(event))
        assert "我睡下了" in reply
        assert plugin.wake_runtime.is_sleeping("Bot-A")

    run(scenario())


def test_pending_waits_for_other_pipeline_even_with_automatic_consent(tmp_path):
    plugin, clock = _setup(tmp_path)
    runtime = plugin.wake_runtime

    async def scenario():
        entered = asyncio.Event()
        done = asyncio.Event()
        event = FakeEvent(sender_id="101", message_str="这轮还没发完")

        async def ongoing():
            await plugin.gate_blocked(event)
            await plugin.whale_start_sleep(event, choice="always")
            entered.set()
            await done.wait()

        task = asyncio.create_task(ongoing())
        try:
            await entered.wait()
            clock.advance(301)
            assert "等聊完" in await plugin.whale_start_sleep(FakeEvent(sender_id="102"))
            await runtime.tick()
            assert not runtime.is_sleeping("Bot-A")
        finally:
            done.set()
            await task
        await runtime.tick()
        assert runtime.is_sleeping("Bot-A")

    run(scenario())


def test_consents_are_per_chat_and_new_real_message_revokes_them(tmp_path):
    plugin, clock = _setup(tmp_path)
    runtime = plugin.wake_runtime
    active = FakeEvent(sender_id="101")
    applicant = FakeEvent(sender_id="102")
    run(plugin.gate_blocked(active))
    assert "随时可以睡" in run(plugin.whale_start_sleep(active, choice="always"))

    restarted = make_plugin(tmp_path)
    assert active.unified_msg_origin in restarted.wake_runtime.sleep_requests.always
    assert "睡下了" in run(plugin.whale_start_sleep(applicant))
    run(runtime.wake("测试", platform_id="Bot-A"))
    clock.advance(1)
    run(plugin.gate_blocked(FakeEvent(sender_id="101", message_str="我回来了")))
    assert active.unified_msg_origin not in runtime.sleep_requests.always
    assert active.unified_msg_origin not in make_plugin(tmp_path).wake_runtime.sleep_requests.always
    assert "等聊完" in run(plugin.whale_start_sleep(applicant))

    req = FakeRequest()
    run(plugin.inject_private_guidance(active, req))
    assert any("有待处理的睡眠申请" in part["text"] for part in req.extra_user_content_parts)
    assert "我这边聊完了" in run(plugin.whale_start_sleep(active, choice="agree"))
    run(runtime.tick())
    assert runtime.is_sleeping("Bot-A")


def test_expired_request_and_explicit_deferral_require_new_application(tmp_path):
    plugin, clock = _setup(tmp_path)
    runtime = plugin.wake_runtime
    active = FakeEvent(sender_id="101")
    applicant = FakeEvent(sender_id="102")
    run(plugin.gate_blocked(active))
    assert "等聊完" in run(plugin.whale_start_sleep(applicant))
    clock.advance(900)
    assert "没有待处理" in run(plugin.whale_start_sleep(active, choice="agree"))
    run(runtime.tick())
    assert not runtime.is_sleeping("Bot-A")
    assert not runtime.sleep_requests.pending

    run(plugin.gate_blocked(active))
    assert "等聊完" in run(plugin.whale_start_sleep(applicant))
    assert "晚点再睡" in run(plugin.whale_start_sleep(active, choice="later"))
    assert not runtime.sleep_requests.pending
    assert "晚点再睡" in run(plugin.whale_start_sleep(applicant))
    clock.advance(900)
    run(runtime.tick())
    assert not runtime.is_sleeping("Bot-A")
    assert "睡下了" in run(plugin.whale_start_sleep(applicant))


def test_fixed_times_apply_once_per_platform_with_same_quiet_policy(tmp_path):
    clock = FakeClock(1_800_000_000)
    start = clock() + 30
    second = start + 900
    dates = [time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) for ts in (start, second)]
    platforms = FakePlatformManager([
        SimpleNamespace(meta=lambda pid=pid: SimpleNamespace(id=pid, name="aiocqhttp"))
        for pid in ("Bot-A", "Bot-B")
    ])
    context = FakeContext(platform_manager=platforms)
    settings = {"sleep_request_times": [dates[0], "无效", dates[0], dates[1]]}
    plugin = make_plugin(tmp_path, context=context, wake=settings)
    runtime = plugin.wake_runtime
    runtime.clock = clock
    assert runtime.next_due() == start
    run(plugin.gate_blocked(FakeEvent(sender_id="101")))
    clock.advance(30)
    run(runtime.tick())
    assert runtime.is_sleeping("Bot-B")
    assert not runtime.is_sleeping("Bot-A")
    assert "Bot-A" in runtime.sleep_requests.pending

    run(runtime.wake("测试", platform_id="Bot-B"))
    restarted = make_plugin(tmp_path, context=context, wake=settings).wake_runtime
    restarted.clock = clock
    run(restarted.tick())
    assert not restarted.is_sleeping("Bot-B")
    assert not restarted.sleep_requests.pending
    clock.value = second
    run(restarted.tick())
    assert restarted.is_sleeping("Bot-A") and restarted.is_sleeping("Bot-B")
