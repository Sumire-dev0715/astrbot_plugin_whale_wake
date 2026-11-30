"""自我唤醒（PLAN 3.13.6 R5.5、R5.6）：约唤醒、取消、上限、重启恢复与合成事件。"""

from __future__ import annotations

import asyncio
import logging
import time

from scripts.astrbot_stub import Filter
from support import (
    FakeClock,
    FakeContext,
    FakeEvent,
    FakePlatformManager,
    FakeRequest,
    PluginClass,
    make_plugin,
    main,
    message_text,
    new_run_context,
    prompts,
    run,
    skip,
    start_wake_rounds,
    star_tools,
    store,
    wake,
    wake_event,
)


def _use_clock(plugin, clock: FakeClock) -> None:
    plugin.wake_runtime.clock = clock


def _complete_scheduled_reply(plugin, synthetic):
    async def turn():
        await plugin.gate_blocked(synthetic)
        assert synthetic.get_extra("enable_streaming") is False
        await plugin.remember_turn_start(synthetic, new_run_context()[0])
        confirm = synthetic.get_extra("_whale_on_reply_sent")
        confirm()
        confirm()  # Multiple deliveries still count once per wake round.
        await plugin.release_after_message(synthetic)

    run(turn())


def _round_replied_and_peer_answered(plugin, record) -> None:
    """模拟唤醒轮真的回了消息，对方随后也回了：连发计数清零。"""
    synthetic = wake_event(record)
    _complete_scheduled_reply(plugin, synthetic)
    run(
        plugin.gate_blocked(
            FakeEvent(sender_id=synthetic.get_sender_id(), message_str="回你")
        )
    )


def test_synthetic_round_goes_through_llm_request_and_is_distinguishable(tmp_path):
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    run(plugin.whale_start_sleep(FakeEvent(sender_id="999"), ""))
    run(plugin.gate_blocked(FakeEvent(sender_id="123", name="小林", message_str="在吗")))
    star_tools.reset()

    run(plugin.wake_runtime.tick())  # 没到 until，不会醒
    assert star_tools.committed_events == []
    run(plugin.wake_runtime.wake("测试醒来"))

    record = star_tools.committed_events[0]
    abm = record.abm
    assert record.platform == "Bot-A"
    assert record.is_wake is True
    assert abm.message_id.startswith(main.WAKE_MESSAGE_PREFIX)
    assert abm.sender.user_id == "123"
    assert abm.session_id == "123"  # aiocqhttp 私聊按它投递
    assert abm.message_str.startswith("（系统提醒）")
    assert abm.self_id == "10000"  # 从真实消息里记下的机器人 self_id

    synthetic = FakeEvent(
        platform_id="Bot-A",
        sender_id="123",
        umo="Bot-A:FriendMessage:123",
        message_id=abm.message_id,
        message_str=abm.message_str,
    )
    real = FakeEvent(platform_id="Bot-A", sender_id="123", message_id="1001")
    assert plugin._is_own_wake(synthetic) is True
    assert plugin._is_own_wake(real) is False

    # 按管道的顺序走一遍：门卫先放行，on_llm_request 再注入鲸醒说明
    run(plugin.gate_blocked(synthetic))
    assert synthetic.is_stopped() is False  # 自己投的唤醒不算对方消息
    request = FakeRequest("你是小林")
    run(plugin.inject_private_guidance(synthetic, request))
    assert prompts.guidance() in request.system_prompt


def test_whale_schedule_wakeup_fires_at_the_due_time(tmp_path):
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    event = FakeEvent(sender_id="123", name="小林")

    reply = run(plugin.whale_schedule_wakeup(event, minutes=5, note="看看他"))

    assert "编号" in reply
    pending = plugin.store.list_pending()
    assert len(pending) == 1
    assert pending[0].due_at == 1_000_300
    assert pending[0].note == "看看他"
    assert pending[0].umo == event.unified_msg_origin
    star_tools.reset()

    clock.value = 1_000_299
    run(plugin.wake_runtime.tick())
    assert star_tools.committed_events == []

    clock.value = 1_000_300
    run(plugin.wake_runtime.tick())

    assert plugin.store.list_pending() == []
    assert len(star_tools.committed_events) == 1
    assert star_tools.committed_events[0].abm.message_str == "（系统提醒）你约过的：看看他"
    woken = [
        record
        for record in plugin.store.query_actions()
        if record.action == "woken"
    ]
    assert len(woken) == 1
    assert woken[0].reason == "约好的唤醒"


def test_whale_schedule_wakeup_accepts_absolute_time(tmp_path):
    plugin = make_plugin(tmp_path)
    _use_clock(plugin, FakeClock(1_000_000))
    event = FakeEvent(sender_id="123")
    due = time.mktime(time.strptime("2030-01-01 08:00:00", "%Y-%m-%d %H:%M:%S"))

    reply = run(
        plugin.whale_schedule_wakeup(
            event, at="2030-01-01 08:00:00", note="新年"
        )
    )

    assert "编号" in reply
    assert plugin.store.list_pending()[0].due_at == due


def test_whale_schedule_wakeup_rejects_past_and_ambiguous_times(tmp_path):
    plugin = make_plugin(tmp_path)
    _use_clock(plugin, FakeClock(1_000_000))
    event = FakeEvent()

    assert "大于 0" in run(plugin.whale_schedule_wakeup(event, minutes=-1))
    assert "给 at" in run(plugin.whale_schedule_wakeup(event, minutes=0))
    assert "只能给一个" in run(plugin.whale_schedule_wakeup(event, minutes=5, at="2026-11-28"))
    assert "只能给一种" in run(
        plugin.whale_schedule_wakeup(event, minutes=5, window_minutes=10)
    )
    assert "给 at" in run(plugin.whale_schedule_wakeup(event))
    assert plugin.store.list_pending() == []


def test_whale_cancel_wakeup_removes_pending(tmp_path):
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    event = FakeEvent(sender_id="123", name="小林")
    run(plugin.whale_schedule_wakeup(event, minutes=5, note="叫他"))
    pending_id = plugin.store.list_pending()[0].id
    star_tools.reset()

    reply = run(plugin.whale_cancel_wakeup(event, pending_id))

    assert "已取消" in reply
    assert plugin.store.list_pending() == []
    clock.value = 1_000_300
    run(plugin.wake_runtime.tick())
    assert star_tools.committed_events == []
    records = plugin.store.query_actions()
    assert [record.action for record in records] == ["wake_cancel", "wake_later"]
    assert records[0].target == str(pending_id)

    assert "没有这个唤醒" in run(plugin.whale_cancel_wakeup(event, pending_id))
    assert "编号不对" in run(plugin.whale_cancel_wakeup(event, "abc"))


def test_each_session_caps_at_three_pending(tmp_path):
    plugin = make_plugin(tmp_path)
    _use_clock(plugin, FakeClock(1_000_000))
    first = FakeEvent(sender_id="123", name="甲")
    for minutes in (10, 20, 30):
        assert "编号" in run(plugin.whale_schedule_wakeup(first, minutes=minutes))

    rejected = run(plugin.whale_schedule_wakeup(first, minutes=40))

    assert "3 个" in rejected
    assert plugin.store.count_pending(umo=first.unified_msg_origin) == 3
    # 别的会话还能约
    other = FakeEvent(sender_id="456", name="乙")
    assert "编号" in run(plugin.whale_schedule_wakeup(other, minutes=10))


def test_global_caps_at_ten_pending(tmp_path):
    plugin = make_plugin(tmp_path)
    _use_clock(plugin, FakeClock(1_000_000))
    people = ["1", "2", "3"]
    for sender_id in people:
        event = FakeEvent(sender_id=sender_id)
        for minutes in (10, 20, 30):
            assert "编号" in run(plugin.whale_schedule_wakeup(event, minutes=minutes))
    fourth = FakeEvent(sender_id="4")
    assert "编号" in run(plugin.whale_schedule_wakeup(fourth, minutes=10))
    assert plugin.store.count_pending() == 10

    rejected = run(plugin.whale_schedule_wakeup(fourth, minutes=20))

    assert "10 个" in rejected
    assert plugin.store.count_pending() == 10


def test_irregular_wake_limits_and_repeats(tmp_path):
    plugin = make_plugin(tmp_path)
    _use_clock(plugin, FakeClock(1_000_000))
    event = FakeEvent(sender_id="123")

    assert "最多 5 次" in run(
        plugin.whale_schedule_wakeup(event, window_minutes=10, times=6)
    )
    assert "24 小时" in run(
        plugin.whale_schedule_wakeup(event, window_minutes=24 * 60 + 1, times=2)
    )
    assert "同时给 window_minutes" in run(plugin.whale_schedule_wakeup(event, times=2))
    assert plugin.store.list_pending() == []

    # 随机时刻在排的时候按区间分桶挑好：同一次计划不会到最后挤在一起
    plugin.wake_runtime.rand = lambda low, high: high
    clock = plugin.wake_runtime.clock
    reply = run(plugin.whale_schedule_wakeup(event, window_minutes=3, times=3, note="随机醒"))
    assert "随机醒 3 次" in reply
    pending = plugin.store.list_pending()
    assert len(pending) == 1  # 一条记录记多次，不占三个名额
    assert pending[0].repeat_total == 3
    times = plugin.wake_runtime._load_pending_times(pending[0].id)
    assert times is not None
    assert [round(item - 1_000_000) for item in times] == [60, 120, 180]

    for index, due in enumerate(times):
        clock.value = due - 1
        run(plugin.wake_runtime.tick())
        assert len(star_tools.committed_events) == index
        clock.value = due
        run(plugin.wake_runtime.tick())
        assert len(star_tools.committed_events) == index + 1
        # 每一轮都回了消息、对方也回了：连发计数清零，下一次照常醒
        _round_replied_and_peer_answered(plugin, star_tools.committed_events[-1])
    assert plugin.store.list_pending() == []
    assert all(
        "你约过的：随机醒" in item.abm.message_str
        for item in star_tools.committed_events
    )


def test_new_wake_signals_the_timer(tmp_path):
    """新约的唤醒不用等下一次 60 秒轮询。"""
    plugin = make_plugin(tmp_path)
    _use_clock(plugin, FakeClock(1_000_000))
    assert plugin.wake_runtime._wakeup.is_set() is False

    run(plugin.whale_schedule_wakeup(FakeEvent(sender_id="123"), minutes=5))

    assert plugin.wake_runtime._wakeup.is_set() is True


def test_concurrent_wake_delivers_one_round(tmp_path):
    plugin = make_plugin(tmp_path)
    _use_clock(plugin, FakeClock(1_000_000))
    run(plugin.whale_start_sleep(FakeEvent(sender_id="999"), ""))
    run(plugin.gate_blocked(FakeEvent(sender_id="123", message_str="在吗")))
    original = plugin._commit_wake_round

    async def slow_deliver(wake_round):
        await asyncio.sleep(0.02)
        return await original(wake_round)

    plugin.wake_runtime.deliver = slow_deliver

    async def scenario():
        await asyncio.gather(
            plugin.wake_runtime.wake("管理员唤醒"),
            plugin.wake_runtime.wake("另一个唤醒"),
        )

    run(scenario())

    assert len(star_tools.committed_events) == 1


def test_delete_failure_does_not_resend_round(tmp_path):
    """投递成功但删待唤醒失败时，下一次 tick 只补收尾，不再发一遍。"""
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    run(plugin.whale_schedule_wakeup(FakeEvent(sender_id="123"), minutes=1))
    pending = plugin.store.list_pending()[0]
    original_delete = plugin.store.delete_pending
    failed = {"once": True}

    def flaky_delete(pending_id):
        if failed["once"]:
            failed["once"] = False
            raise RuntimeError("database is locked")
        return original_delete(pending_id)

    plugin.store.delete_pending = flaky_delete
    clock.value = pending.due_at
    run(plugin.wake_runtime.tick())

    assert len(star_tools.committed_events) == 1
    assert len(plugin.store.list_pending()) == 1

    run(plugin.wake_runtime.tick())

    assert len(star_tools.committed_events) == 1
    assert plugin.store.list_pending() == []


def test_advance_failure_does_not_resend_round(tmp_path):
    """投递成功但推进不定时唤醒失败时，下一次 tick 只补收尾。"""
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    plugin.wake_runtime.rand = lambda low, high: low
    run(
        plugin.whale_schedule_wakeup(
            FakeEvent(sender_id="123"), window_minutes=2, times=2, note="两次"
        )
    )
    original_advance = plugin.store.advance_pending
    failed = {"once": True}

    def flaky_advance(pending_id, due_at):
        if failed["once"]:
            failed["once"] = False
            raise RuntimeError("database is locked")
        return original_advance(pending_id, due_at)

    plugin.store.advance_pending = flaky_advance
    run(plugin.wake_runtime.tick())

    assert len(star_tools.committed_events) == 1
    pending = plugin.store.list_pending()
    assert len(pending) == 1
    assert pending[0].repeat_done == 0

    run(plugin.wake_runtime.tick())

    assert len(star_tools.committed_events) == 1
    pending = plugin.store.list_pending()
    assert len(pending) == 1
    assert pending[0].repeat_done == 1

    clock.value = pending[0].due_at
    run(plugin.wake_runtime.tick())
    assert len(star_tools.committed_events) == 2
    assert plugin.store.list_pending() == []


def test_reply_does_not_cancel_pending_wake(tmp_path):
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    event = FakeEvent(sender_id="123")
    run(plugin.whale_schedule_wakeup(event, minutes=10))

    other = FakeEvent(sender_id="123", message_str="我先回一句")
    run(plugin.gate_blocked(other))

    assert other.is_stopped() is False
    assert plugin.store.count_pending() == 1


def test_scheduled_wake_wakes_sleeping_and_mentions_unread(tmp_path):
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    event = FakeEvent(sender_id="123", name="小林")
    run(plugin.whale_schedule_wakeup(event, minutes=5, note="起来看看"))
    run(plugin.whale_start_sleep(FakeEvent(sender_id="999"), ""))
    run(plugin.gate_blocked(FakeEvent(sender_id="123", name="小林", message_str="在吗")))
    star_tools.reset()

    clock.value = 1_000_300
    run(plugin.wake_runtime.tick())

    assert plugin.wake_runtime.is_sleeping() is False
    texts = [item.abm.message_str for item in star_tools.committed_events]
    assert len(texts) == 2
    assert "你刚醒，这里有 1 条未读" in texts[0]  # 先提未读
    assert "你约过的：起来看看" in texts[1]
    run(start_wake_rounds(plugin, star_tools.committed_events))
    assert plugin.store.list_unread() == []


def test_plugin_defers_timer_until_platforms_are_ready(tmp_path):
    """AstrBot 冷启动时插件比平台适配器先加载，不能立刻补发。"""

    async def scenario():
        plugin = PluginClass(
            FakeContext(platform_manager=FakePlatformManager([])), {}
        )
        assert plugin._wake_start_task is None
        await plugin.start_wake_runtime()
        assert plugin._wake_start_task is not None
        await plugin.terminate()

    run(scenario())


def test_plugin_starts_timer_when_platforms_already_loaded(tmp_path):
    """热重载时平台已经初始化，可以直接启动定时任务。"""

    async def scenario():
        plugin = PluginClass(
            FakeContext(platform_manager=FakePlatformManager([object()])), {}
        )
        assert plugin._wake_start_task is not None
        await plugin.terminate()

    run(scenario())


def test_failed_pending_delivery_is_kept_and_retried(tmp_path):
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    run(
        plugin.whale_schedule_wakeup(
            FakeEvent(sender_id="123", name="小林"), minutes=1, note="起来"
        )
    )
    pending = plugin.store.list_pending()[0]
    star_tools.create_event_error = RuntimeError("Platform not found")

    clock.value = pending.due_at
    run(plugin.wake_runtime.tick())

    assert star_tools.committed_events == []
    still = plugin.store.list_pending()
    assert len(still) == 1
    assert still[0].due_at == pending.due_at + wake.WAKE_RETRY_SECONDS
    assert [
        record for record in plugin.store.query_actions() if record.action == "woken"
    ] == []

    star_tools.create_event_error = None
    clock.value = still[0].due_at
    run(plugin.wake_runtime.tick())

    assert plugin.store.list_pending() == []
    assert len(star_tools.committed_events) == 1
    assert "你约过的：起来" in star_tools.committed_events[0].abm.message_str


def test_failed_unread_delivery_is_kept_and_retried(tmp_path):
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    run(plugin.whale_start_sleep(FakeEvent(sender_id="999"), ""))
    run(plugin.gate_blocked(FakeEvent(sender_id="123", message_str="在吗")))
    star_tools.create_event_error = RuntimeError("Platform not found")

    run(plugin.wake_runtime.wake("测试醒来"))
    assert star_tools.committed_events == []
    assert plugin.store.list_unread()[0].count == 1

    star_tools.create_event_error = None
    clock.value += wake.UNREAD_RETRY_SECONDS
    run(plugin.wake_runtime.tick())

    assert len(star_tools.committed_events) == 1
    # 投出去还没进 agent，未读先留着；on_agent_begin 才清
    assert plugin.store.list_unread()[0].count == 1
    run(start_wake_rounds(plugin, star_tools.committed_events))
    assert plugin.store.list_unread() == []


def test_target_session_llm_off_keeps_pending(tmp_path):
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    plugin.context = FakeContext({"provider_settings": {"enable": False}})
    run(plugin.whale_schedule_wakeup(FakeEvent(sender_id="123"), minutes=1))
    pending = plugin.store.list_pending()[0]

    clock.value = pending.due_at
    run(plugin.wake_runtime.tick())

    assert star_tools.committed_events == []
    assert len(plugin.store.list_pending()) == 1


def test_restart_restores_pending_and_fires_missed_once(tmp_path):
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    event = FakeEvent(sender_id="123", name="小林")
    run(plugin.whale_schedule_wakeup(event, minutes=5, note="起床"))
    pending_id = plugin.store.list_pending()[0].id

    restarted = make_plugin(tmp_path)
    restarted.wake_runtime.clock = FakeClock(1_000_900)
    star_tools.reset()

    async def scenario():
        await restarted.wake_runtime.start()
        await restarted.wake_runtime.stop()

    run(scenario())

    assert restarted.store.list_pending() == []
    assert len(star_tools.committed_events) == 1
    assert star_tools.committed_events[0].abm.message_str == (
        "（系统提醒）你约过的：起床"
    )
    woken = [
        record
        for record in restarted.store.query_actions()
        if record.action == "woken"
    ]
    assert len(woken) == 1
    assert "错过" in woken[0].reason
    assert woken[0].umo == event.unified_msg_origin
    assert pending_id == 1

    # 只补一次；之后再 tick 不会重复发
    run(restarted.wake_runtime.tick())
    assert len(star_tools.committed_events) == 1


def test_wake_command_name_is_configurable(tmp_path):
    plugin = make_plugin(tmp_path, wake={"wake_command": "  /wake up  "})

    filters = PluginClass.admin_wake.__astrbot_filters__
    permissions = [item for item in filters if item["kind"] == "permission_type"]
    assert len(permissions) == 1
    assert permissions[0]["args"] == (Filter.PermissionType.ADMIN,)
    assert permissions[0]["kwargs"].get("raise_error") is False

    assert plugin._is_wake_command(FakeEvent(message_str="wake up")) is False
    assert plugin._is_wake_command(FakeEvent(message_str="/wake")) is False
    assert plugin._is_wake_command(FakeEvent(message_str="/wake  up")) is False

    _use_clock(plugin, FakeClock(1_000_000))
    run(plugin.whale_start_sleep(FakeEvent(sender_id="999"), ""))
    admin = FakeEvent(sender_id="999", admin=True, message_str="\t/wake up ")
    admin.message_str = "wake up"
    run(plugin.admin_wake(admin))
    assert admin.is_stopped() is True
    assert plugin.wake_runtime.is_sleeping() is False

    bare = make_plugin(tmp_path / "bare", wake={"wake_command": "wake"})
    assert bare._is_wake_command(FakeEvent(message_str="wake")) is True
    assert bare._is_wake_command(FakeEvent(message_str="/wake")) is False

    rewritten = FakeEvent(message_str="ordinary")
    rewritten.message_str = "/wake"
    default = make_plugin(tmp_path / "default")
    assert not default._is_wake_command(rewritten)
    rewritten.message_obj = None
    assert not default._is_wake_command(rewritten)


def test_whale_schedule_wakeup_docstring_covers_both_modes():
    doc = PluginClass.whale_schedule_wakeup.__doc__ or ""
    assert "window_minutes" in doc
    assert "whale_cancel_wakeup" in doc
    assert "times" in doc


def test_load_warns_when_private_wake_premise_is_broken(tmp_path, caplog):
    """J0：私聊要求唤醒前缀或白名单时，合成唤醒事件会被静默丢掉。"""
    plugin = make_plugin(tmp_path)
    plugin.context = FakeContext(
        {
            "platform_settings": {
                "friend_message_needs_wake_prefix": True,
                "id_whitelist": ["Bot-A:FriendMessage:123"],
            },
            "provider_settings": {"enable": False, "wake_prefix": "bot"},
        }
    )
    caplog.set_level(logging.WARNING)

    plugin._check_wake_environment()

    assert "friend_message_needs_wake_prefix" in caplog.text
    assert "白名单" in caplog.text
    assert "provider_settings.enable" in caplog.text
    assert "provider_settings.wake_prefix" in caplog.text


def test_runtime_stop_is_idempotent(tmp_path):
    plugin = make_plugin(tmp_path)

    async def scenario():
        await plugin.wake_runtime.stop()
        await plugin.wake_runtime.stop()

    run(scenario())


def test_blocked_unread_is_not_delivered_on_wake(tmp_path):
    """拉黑后不再为这个人发起唤醒；其他人的未读照常提。"""
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    run(plugin.whale_start_sleep(FakeEvent(sender_id="999"), ""))
    run(plugin.gate_blocked(FakeEvent(sender_id="111", message_str="甲")))
    run(plugin.gate_blocked(FakeEvent(sender_id="222", message_str="乙")))
    run(plugin.whale_block_contact(FakeEvent(sender_id="999"), "111", "骚扰"))
    star_tools.reset()

    run(plugin.wake_runtime.wake("测试醒来"))

    assert [item.abm.sender.user_id for item in star_tools.committed_events] == ["222"]
    unread = plugin.store.list_unread()
    assert [item.umo for item in unread] == ["Bot-A:FriendMessage:222"]


def test_blocked_pending_is_cancelled_at_due_time(tmp_path):
    """约好的唤醒到点时对方已被拉黑：不投递，也不留在待唤醒列表里。"""
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    run(plugin.whale_schedule_wakeup(FakeEvent(sender_id="123"), minutes=5, note="看看他"))
    run(plugin.whale_block_contact(FakeEvent(sender_id="999"), "123", "骚扰"))
    star_tools.reset()

    clock.value = 1_000_300
    run(plugin.wake_runtime.tick())

    assert star_tools.committed_events == []
    assert plugin.store.list_pending() == []


def test_scheduled_wake_reply_counts_toward_the_streak(tmp_path):
    """自我唤醒在原会话发出的回复算连发；到第 3 次时不再发起这一轮。"""
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    event = FakeEvent(sender_id="123", name="小林")
    umo = event.unified_msg_origin

    for expected in (1, 2):
        run(plugin.whale_schedule_wakeup(event, minutes=1, note="看看他"))
        pending = plugin.store.list_pending()[0]
        clock.value = pending.due_at
        run(plugin.wake_runtime.tick())

        assert len(star_tools.committed_events) == expected
        synthetic = wake_event(star_tools.committed_events[-1])
        _complete_scheduled_reply(plugin, synthetic)
        assert plugin.store.get_send_streak("Bot-A", umo) == expected

    # 已经连发 2 条、对方没回：第 3 次到点不发起，只记一条行动
    run(plugin.whale_schedule_wakeup(event, minutes=1, note="第三次"))
    pending = plugin.store.list_pending()[0]
    clock.value = pending.due_at
    run(plugin.wake_runtime.tick())

    assert len(star_tools.committed_events) == 2
    assert plugin.store.list_pending() == []
    skipped = [
        record
        for record in plugin.store.query_actions()
        if record.action == store.ACTION_WAKE_UNANSWERED
    ]
    assert len(skipped) == 1
    assert skipped[0].label == "跳过唤醒"
    assert skipped[0].reason == "对方没回，跳过"
    assert "对方没回，跳过" in store.format_action(skipped[0])
    assert skipped[0].umo == umo


def test_skipped_window_wake_consumes_one_and_keeps_the_rest(tmp_path):
    """不定时唤醒里被跳过的那一次算用掉，剩下的次数照常挂着。"""
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    plugin.wake_runtime.rand = lambda low, high: high
    event = FakeEvent(sender_id="123", name="小林")
    umo = event.unified_msg_origin
    run(
        plugin.whale_schedule_wakeup(
            event, window_minutes=3, times=3, note="随机醒"
        )
    )
    pending = plugin.store.list_pending()[0]
    times = plugin.wake_runtime._load_pending_times(pending.id)
    assert times is not None
    assert [round(item - 1_000_000) for item in times] == [60, 120, 180]
    plugin.store.bump_send_streak("Bot-A", umo)
    plugin.store.bump_send_streak("Bot-A", umo)

    clock.value = times[0]
    run(plugin.wake_runtime.tick())

    assert star_tools.committed_events == []
    still = plugin.store.list_pending()
    assert len(still) == 1
    assert still[0].repeat_done == 1  # 这一次算用掉
    assert still[0].due_at == times[1]
    assert len(
        [
            record
            for record in plugin.store.query_actions()
            if record.action == store.ACTION_WAKE_UNANSWERED
        ]
    ) == 1

    # 对方回了，计数清零：剩下两次照常醒
    plugin.store.reset_send_streak("Bot-A", umo)
    clock.value = times[1]
    run(plugin.wake_runtime.tick())
    assert len(star_tools.committed_events) == 1
    still = plugin.store.list_pending()
    assert len(still) == 1
    assert still[0].repeat_done == 2
    assert still[0].due_at == times[2]

    clock.value = times[2]
    run(plugin.wake_runtime.tick())
    assert len(star_tools.committed_events) == 2
    assert plugin.store.list_pending() == []


def test_unread_wake_reply_does_not_count_as_an_unanswered_send(tmp_path):
    """睡醒回未读是对方发过消息后的回应，不记连发（门卫已把计数清零）。"""
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    umo = "Bot-A:FriendMessage:123"
    plugin.store.bump_send_streak("Bot-A", umo)
    plugin.store.bump_send_streak("Bot-A", umo)
    run(plugin.whale_start_sleep(FakeEvent(sender_id="999"), ""))
    run(plugin.gate_blocked(FakeEvent(sender_id="123", message_str="在吗")))
    assert plugin.store.get_send_streak("Bot-A", umo) == 0
    star_tools.reset()

    run(plugin.wake_runtime.wake("测试醒来"))

    assert len(star_tools.committed_events) == 1
    synthetic = wake_event(star_tools.committed_events[0])
    assert "你刚醒，这里有 1 条未读" in synthetic.message_str
    run(plugin.remember_turn_start(synthetic, new_run_context()[0]))
    run(plugin.release_after_message(synthetic))

    assert plugin.store.get_send_streak("Bot-A", umo) == 0


def test_wakes_due_together_do_not_exceed_the_streak(tmp_path):
    """同一会话多个唤醒同时到点：发起时先占名额，最多只投两条。"""
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    event = FakeEvent(sender_id="123", name="小林")
    umo = event.unified_msg_origin
    for _ in range(3):
        assert "编号" in run(plugin.whale_schedule_wakeup(event, minutes=1, note="看看他"))
    assert len(plugin.store.list_pending()) == 3

    clock.advance(60)
    run(plugin.wake_runtime.tick())

    assert len(star_tools.committed_events) == 2
    assert plugin.store.list_pending() == []
    skips = [
        record
        for record in plugin.store.query_actions()
        if record.action == store.ACTION_WAKE_UNANSWERED
    ]
    assert len(skips) == 1

    # 两条都发出回复以后：状态库计数 2、占位退干净，后续唤醒照样跳过
    for record in list(star_tools.committed_events):
        synthetic = wake_event(record)
        _complete_scheduled_reply(plugin, synthetic)
    assert plugin.store.get_send_streak("Bot-A", umo) == 2
    assert plugin.wake_runtime.proactive_streak("Bot-A", umo) == 2

    run(plugin.whale_schedule_wakeup(event, minutes=1, note="第四条"))
    clock.advance(60)
    run(plugin.wake_runtime.tick())
    assert len(star_tools.committed_events) == 2
    assert plugin.store.list_pending() == []


def test_skipped_wake_still_wakes_a_sleeping_bot(tmp_path):
    """睡着时约的唤醒被跳过，也要先把她叫醒，不能留下永远睡着的状态。"""
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    event = FakeEvent(sender_id="123", name="小林")
    umo = event.unified_msg_origin
    run(plugin.whale_start_sleep(FakeEvent(sender_id="999"), ""))  # 睡下，等叫醒
    # 睡着时另一个人留了未读；她对这个会话已经连发两条、对方没回
    run(plugin.gate_blocked(FakeEvent(sender_id="456", message_str="在吗")))
    plugin.store.bump_send_streak("Bot-A", umo)
    plugin.store.bump_send_streak("Bot-A", umo)
    run(plugin.whale_schedule_wakeup(event, minutes=5, note="看看他"))
    star_tools.reset()

    clock.advance(300)
    run(plugin.wake_runtime.tick())

    assert plugin.wake_runtime.is_sleeping("Bot-A") is False
    assert len(star_tools.committed_events) == 1
    assert "1 条未读" in star_tools.committed_events[0].abm.message_str
    assert plugin.store.list_pending() == []
    # 这一次仍然记成「对方没回，跳过」，没有当成一次唤醒
    assert [
        record.action
        for record in plugin.store.query_actions()
        if record.action in (store.ACTION_WAKE_UNANSWERED, store.ACTION_WOKEN)
    ] == [store.ACTION_WAKE_UNANSWERED]


def test_skip_record_is_retried_if_it_cannot_be_written(tmp_path):
    """跳过记录写不进去时先不消费，下一次 tick 补记，不能悄悄丢掉。"""
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    event = FakeEvent(sender_id="123", name="小林")
    umo = event.unified_msg_origin
    run(plugin.whale_schedule_wakeup(event, minutes=1, note="看看他"))
    plugin.store.bump_send_streak("Bot-A", umo)
    plugin.store.bump_send_streak("Bot-A", umo)
    original = plugin.store.record_action
    failed = {"once": True}

    def flaky(action, **kwargs):
        if action == store.ACTION_WAKE_UNANSWERED and failed["once"]:
            failed["once"] = False
            raise RuntimeError("database is locked")
        return original(action, **kwargs)

    plugin.store.record_action = flaky
    clock.advance(60)
    run(plugin.wake_runtime.tick())

    assert len(plugin.store.list_pending()) == 1  # 没消费，等下次补记
    assert [
        record
        for record in plugin.store.query_actions()
        if record.action == store.ACTION_WAKE_UNANSWERED
    ] == []

    run(plugin.wake_runtime.tick())

    assert plugin.store.list_pending() == []
    skips = [
        record
        for record in plugin.store.query_actions()
        if record.action == store.ACTION_WAKE_UNANSWERED
    ]
    assert len(skips) == 1  # 补记一次，不重复


def test_skipped_round_releases_its_reservation(tmp_path):
    """唤醒轮自己回了「不回」：占的连发名额要退掉，不能挡住下一次。"""
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    event = FakeEvent(sender_id="123", name="小林")
    umo = event.unified_msg_origin
    plugin.store.bump_send_streak("Bot-A", umo)  # 已经主动发过 1 条
    run(plugin.whale_schedule_wakeup(event, minutes=1, note="看看他"))
    clock.advance(60)
    run(plugin.wake_runtime.tick())

    assert len(star_tools.committed_events) == 1
    synthetic = wake_event(star_tools.committed_events[0])
    context = new_run_context()[0]
    async def turn():
        await plugin.remember_turn_start(synthetic, context)
        assert plugin.wake_runtime.proactive_streak("Bot-A", umo) == 2  # 1 + 占位
        await plugin.whale_skip_reply(synthetic, "不想说")
        await plugin.rewrite_skip_turn(synthetic, context, None)

    run(turn())

    assert plugin.wake_runtime.proactive_streak("Bot-A", umo) == 1
    # 下一次到点还能发起（1 < 2），不会被上一轮的占位挡住
    run(plugin.whale_schedule_wakeup(event, minutes=1, note="再过一次"))
    clock.advance(60)
    run(plugin.wake_runtime.tick())
    assert len(star_tools.committed_events) == 2


def test_stale_proactive_reservation_expires(tmp_path):
    """合成事件被管道静默丢掉时，占位到期自动作废，不会永久挡住唤醒。"""
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    umo = "Bot-A:FriendMessage:123"

    plugin.wake_runtime.reserve_proactive("Bot-A", umo)
    assert plugin.wake_runtime.proactive_streak("Bot-A", umo) == 1

    clock.advance(wake.PROACTIVE_RESERVE_SECONDS + 1)

    assert plugin.wake_runtime.proactive_streak("Bot-A", umo) == 0


def test_skip_discards_draft_and_releases_its_reservation(tmp_path):
    """同一响应里带有草稿和不回工具时，不应发送或占用连发名额。"""
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    _use_clock(plugin, clock)
    event = FakeEvent(sender_id="123", name="小林")
    umo = event.unified_msg_origin
    run(plugin.whale_schedule_wakeup(event, minutes=1, note="看看他"))
    clock.advance(60)
    run(plugin.wake_runtime.tick())

    synthetic = wake_event(star_tools.committed_events[0])
    context, begin = new_run_context(sent_text="先说一句")
    run(plugin.remember_turn_start(synthetic, context))
    synthetic.set_extra(skip.SKIP_BEGIN, begin)
    synthetic.set_extra(skip.SKIP_FLAG, True)

    run(plugin.rewrite_skip_turn(synthetic, context, None))

    assert context.messages[-1].role == "user"
    assert plugin.wake_runtime.proactive_streak("Bot-A", umo) == 0


def test_own_wake_ids_survive_a_reload(tmp_path):
    """热重载后新实例仍认得旧实例投进队列、还没跑完的唤醒事件。"""
    plugin = make_plugin(tmp_path)
    event = FakeEvent(message_id="whale-wake:persisted")
    plugin._mark_own_wake(event.message_obj.message_id)

    reloaded = make_plugin(tmp_path)
    assert reloaded._is_own_wake(event) is True
    # 前缀对、编号不在登记表里的伪造事件仍然不算自己的。
    assert reloaded._is_own_wake(FakeEvent(message_id="whale-wake:forged")) is False

    plugin._forget_own_wake(event.message_obj.message_id)
    assert make_plugin(tmp_path)._is_own_wake(event) is False
