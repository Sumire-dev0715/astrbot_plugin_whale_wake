"""睡眠（PLAN 3.13.6 R5.7）：睡着时补历史、记未读，到点或管理员叫醒后逐会话发起一轮。"""

from __future__ import annotations

import asyncio
import time

from support import (
    FakeClock,
    FakeComponent,
    FakeEvent,
    FakeRequest,
    PluginClass,
    make_plugin,
    run,
    session_lock_manager,
    start_wake_rounds,
    star_tools,
    store,
    wake,
    wake_event,
)


def _sleep(plugin, until=""):
    return run(plugin.whale_start_sleep(FakeEvent(sender_id="999", name="她自己"), until))


def _at(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def test_whale_start_sleep_sets_state_and_records(tmp_path):
    plugin = make_plugin(tmp_path)
    event = FakeEvent(sender_id="123", name="小林")

    result = run(plugin.whale_start_sleep(event, ""))

    assert "睡下" in result
    assert plugin.wake_runtime.is_sleeping() is True
    assert plugin.wake_runtime.sleep_until() is None
    records = plugin.store.query_actions()
    assert [record.action for record in records] == ["sleep"]
    assert records[0].umo == event.unified_msg_origin
    assert records[0].peer_name == "小林"
    # 工具说明里要提醒睡前写日记、更新 self.md（PLAN 3.13.6）
    doc = PluginClass.whale_start_sleep.__doc__ or ""
    assert "日记" in doc
    assert "self.md" in doc


def test_sleep_until_must_be_in_the_future(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin.wake_runtime.clock = FakeClock(1_000_000)

    result = run(plugin.whale_start_sleep(FakeEvent(), _at(999_000)))

    assert "已经过了" in result
    assert plugin.wake_runtime.is_sleeping() is False
    assert plugin.store.query_actions() == []


def test_attachment_only_message_is_backfilled(tmp_path):
    """纯图片/文件没有文字，也要在历史里留一条，不然 N 条未读对不上。"""
    plugin = make_plugin(tmp_path)
    _sleep(plugin)
    event = FakeEvent(
        sender_id="123",
        message_str="",
        components=[FakeComponent("Image")],
    )

    run(plugin.gate_blocked(event))

    history = plugin.context.conversation_manager.history(
        event.unified_msg_origin
    )
    assert history == [
        {"role": "user", "content": [{"type": "text", "text": "[图片]"}]}
    ]
    assert plugin.store.list_unread()[0].count == 1


def test_text_with_attachment_backfills_both(tmp_path):
    plugin = make_plugin(tmp_path)
    _sleep(plugin)
    event = FakeEvent(
        sender_id="123",
        message_str="看看这个",
        components=[
            FakeComponent("Plain", "看看这个"),
            FakeComponent("Image"),
            FakeComponent("File"),
        ],
    )

    run(plugin.gate_blocked(event))

    history = plugin.context.conversation_manager.history(
        event.unified_msg_origin
    )
    assert history[0]["content"] == [
        {"type": "text", "text": "看看这个"},
        {"type": "text", "text": "[图片]"},
        {"type": "text", "text": "[文件]"},
    ]


def test_backfill_waits_for_target_session_lock(tmp_path):
    """J0 问题 4：补历史必须和目标会话里正在跑的那一轮互斥。"""
    plugin = make_plugin(tmp_path)
    _sleep(plugin)
    event = FakeEvent(sender_id="123", message_str="在吗")
    umo = event.unified_msg_origin

    async def scenario():
        task = None
        async with session_lock_manager.acquire_lock(umo):
            task = asyncio.create_task(plugin._backfill_sleeping_message(event))
            await asyncio.sleep(0.02)
            assert task.done() is False  # 锁在别人手里，补写要等
        await task
        assert plugin.context.conversation_manager.history(umo)

    run(scenario())


def test_sleep_again_updates_the_wake_time(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin.wake_runtime.clock = FakeClock(1_000_000)
    _sleep(plugin, _at(1_000_100))

    result = _sleep(plugin, _at(1_000_200))

    assert "本来就睡着" in result
    assert plugin.wake_runtime.sleep_until() == 1_000_200
    assert len(plugin.store.query_actions()) == 2


def test_sleeping_gate_backfills_history_and_counts_unread(tmp_path):
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    plugin.wake_runtime.clock = clock
    _sleep(plugin)

    first = FakeEvent(sender_id="123", name="小林", message_str="在吗")
    run(plugin.gate_blocked(first))

    assert first.is_stopped() is True
    umo = first.unified_msg_origin
    manager = plugin.context.conversation_manager
    assert manager.history(umo) == [
        {"role": "user", "content": [{"type": "text", "text": "在吗"}]}
    ]
    unread = plugin.store.list_unread()
    assert len(unread) == 1
    assert (unread[0].platform_id, unread[0].umo, unread[0].count) == (
        "Bot-A",
        umo,
        1,
    )
    assert unread[0].first_at == 1_000_000

    clock.advance(60)
    second = FakeEvent(sender_id="123", name="小林", message_str="还在吗")
    run(plugin.gate_blocked(second))
    unread = plugin.store.list_unread()
    assert unread[0].count == 2
    assert unread[0].first_at == 1_000_000  # 最早那条的时间不变
    assert unread[0].last_at == 1_000_060
    assert len(manager.history(umo)) == 2
    # 睡着时一条都没叫醒她，也没有任何合成事件
    assert star_tools.committed_events == []
    # 消息正文只进会话历史，不进行动记录所在的状态库
    raw = (plugin.data_dir / "whale_wake.sqlite3").read_bytes()
    assert "在吗".encode() not in raw


def test_sleeping_gate_creates_conversation_when_none_exists(tmp_path):
    plugin = make_plugin(tmp_path)
    _sleep(plugin)
    event = FakeEvent(sender_id="456", message_str="第一次说话")

    run(plugin.gate_blocked(event))

    # 没有当前对话时先建一个，再把这条用户消息补进去
    history = plugin.context.conversation_manager.history(event.unified_msg_origin)
    assert history == [
        {"role": "user", "content": [{"type": "text", "text": "第一次说话"}]}
    ]


def test_until_wakes_and_runs_unread_sessions_in_order(tmp_path):
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    plugin.wake_runtime.clock = clock
    assert "睡下" in _sleep(plugin, _at(1_000_060))

    early = FakeEvent(sender_id="111", name="甲", message_str="A 第一条")
    clock.value = 1_000_010
    run(plugin.gate_blocked(early))
    late = FakeEvent(sender_id="222", name="乙", message_str="B 第一条")
    clock.value = 1_000_020
    run(plugin.gate_blocked(late))
    star_tools.reset()

    clock.value = 1_000_059
    run(plugin.wake_runtime.tick())
    assert plugin.wake_runtime.is_sleeping() is True
    assert star_tools.committed_events == []

    clock.value = 1_000_060
    run(plugin.wake_runtime.tick())

    assert plugin.wake_runtime.is_sleeping() is False
    committed = star_tools.committed_events
    assert [item.abm.sender.user_id for item in committed] == ["111", "222"]
    assert all(item.abm.session_id == item.abm.sender.user_id for item in committed)
    assert all(
        item.abm.message_str == "（系统提醒）你刚醒，这里有 1 条未读。"
        for item in committed
    )
    # 投出去不等于真的开跑：等 on_agent_begin 才清未读
    assert len(plugin.store.list_unread()) == 2
    run(start_wake_rounds(plugin, committed))
    assert plugin.store.list_unread() == []
    wake_records = [
        record
        for record in plugin.store.query_actions()
        if record.action == "wake"
    ]
    assert len(wake_records) == 1
    assert "时间到了" in wake_records[0].reason


def test_sleeping_passes_group_and_cron(tmp_path):
    plugin = make_plugin(tmp_path)
    _sleep(plugin)

    group = FakeEvent(private=False, message_str="群里说话")
    run(plugin.gate_blocked(group))
    assert group.is_stopped() is False

    cron = FakeEvent(platform_name="cron", message_str="定时任务")
    run(plugin.gate_blocked(cron))
    assert cron.is_stopped() is False
    assert plugin.store.list_unread() == []


def test_blocked_person_is_still_dropped_while_sleeping(tmp_path):
    plugin = make_plugin(tmp_path)
    _sleep(plugin)
    run(plugin.whale_block_contact(FakeEvent(sender_id="999"), "123", "骚扰"))

    blocked = FakeEvent(sender_id="123", message_str="在吗")
    run(plugin.gate_blocked(blocked))

    assert blocked.is_stopped() is True
    assert plugin.store.list_unread() == []  # 拉黑的人不记未读、不补历史
    assert plugin.context.conversation_manager.history(
        blocked.unified_msg_origin
    ) == []


def test_admin_wake_command_passes_gate_and_wakes(tmp_path):
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    plugin.wake_runtime.clock = clock
    run(plugin.whale_start_sleep(FakeEvent(sender_id="456")))
    run(plugin.gate_blocked(FakeEvent(sender_id="123", message_str="在吗")))
    star_tools.reset()

    admin = FakeEvent(sender_id="999", name="小王", admin=True, message_str="/wake")
    # 模拟 WakingCheckStage 改写事件上的文字，保留消息对象上的原文。
    admin.message_str = "wake"
    run(plugin.gate_blocked(admin))
    assert admin.is_stopped() is False  # 不会被当成未读吞掉
    assert plugin.store.list_unread()[0].count == 1

    run(plugin.admin_wake(admin))

    assert admin.is_stopped() is True
    assert plugin.wake_runtime.is_sleeping() is False
    other_round, admin_round = map(wake_event, star_tools.committed_events)
    assert other_round.get_sender_id() == "123"
    assert other_round.message_str == "（系统提醒）你刚醒，这里有 1 条未读。"
    assert admin_round.unified_msg_origin == admin.unified_msg_origin
    assert admin_round.message_str == "（系统提醒）小王把你从睡眠中叫醒了。"
    assert plugin._is_own_wake(admin_round)
    assert plugin.context.conversation_manager.history(admin.unified_msg_origin) == []

    records = plugin.store.query_actions()
    assert [record.action for record in records] == ["wake", "sleep"]
    assert records[0].reason == "管理员唤醒"
    assert records[0].actor_name == "管理员"
    assert records[0].peer_id == "999"
    assert (records[0].umo, records[0].peer_name) == (admin.unified_msg_origin, "小王")

    req = FakeRequest()
    run(plugin.inject_private_guidance(other_round, req))
    context = "\n".join(part["text"] for part in req.extra_user_content_parts)
    assert "醒来" in context and "小王" not in context and "999" not in context
    log = run(plugin.whale_list_actions(other_round))
    assert "醒来" in log and "管理员唤醒" not in log and "999" not in log
    assert "对方 QQ ID：999" in run(plugin.whale_list_actions(admin_round))


def test_manual_wake_merges_invoker_unread_and_emits_once(tmp_path):
    plugin = make_plugin(tmp_path)
    _sleep(plugin)
    admin = FakeEvent(sender_id="999", name="小王", admin=True, message_str="/wake")
    for text in ("在吗", "还在吗"):
        run(plugin.gate_blocked(FakeEvent(sender_id="999", name="小王", message_str=text)))

    async def scenario():
        await asyncio.gather(plugin.admin_wake(admin), plugin.admin_wake(admin))
        await plugin.wake_runtime.tick()
        committed, = star_tools.committed_events
        assert committed.abm.message_str == "（系统提醒）小王把你从睡眠中叫醒了，这里有 2 条未读。"
        assert plugin.store.list_unread()[0].count == 2
        await start_wake_rounds(plugin, [committed])
        assert plugin.store.list_unread() == []
        await plugin.wake_runtime.retry_unread()
        assert len(star_tools.committed_events) == 1
        assert plugin.store.get_send_streak("Bot-A", admin.unified_msg_origin) == 0
        assert len(plugin.store.query_actions(action="wake")) == 1

    run(scenario())


def test_manual_wake_retries_failed_enqueue_without_unread(tmp_path):
    plugin = make_plugin(tmp_path)
    clock = FakeClock()
    plugin.wake_runtime.clock = clock
    _sleep(plugin)
    # Another bot being asleep must not stop this bot's retry.
    plugin.wake_runtime.sleep(None, platform_id="Bot-B")
    plugin.wake_runtime.deliver = lambda _: asyncio.sleep(0, result=False)
    admin = FakeEvent(sender_id="999", name="小王", admin=True, message_str="/wake")
    run(plugin.admin_wake(admin))
    assert not plugin.wake_runtime.is_sleeping("Bot-A")
    assert star_tools.committed_events == []
    assert plugin.store.list_unread() == []

    restarted = make_plugin(tmp_path)
    restarted.wake_runtime.clock = clock

    async def scenario():
        await restarted.wake_runtime.start()
        await restarted.wake_runtime.stop()
        first, = star_tools.committed_events
        assert restarted.wake_runtime.is_sleeping("Bot-B")
        assert not restarted.wake_runtime.is_sleeping("Bot-A")
        await restarted.wake_runtime.tick()
        assert len(star_tools.committed_events) == 1

        clock.advance(wake.UNREAD_RETRY_SECONDS)
        await restarted.wake_runtime.tick()
        _, retry = star_tools.committed_events
        assert first.abm.message_str == retry.abm.message_str == "（系统提醒）小王把你从睡眠中叫醒了。"
        stale_event = wake_event(first)
        await restarted.prepare_wake_round(stale_event, FakeRequest())
        assert stale_event.is_stopped()
        await start_wake_rounds(restarted, [retry])

        clock.advance(wake.UNREAD_RETRY_SECONDS)
        await restarted.wake_runtime.tick()
        assert len(star_tools.committed_events) == 2
        assert len(restarted.store.query_actions(action="wake")) == 1

    run(scenario())


def test_wake_ack_preserves_unread_arriving_after_enqueue(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path)
    clock = FakeClock()
    runtime = plugin.wake_runtime
    runtime.clock = clock
    admin = FakeEvent(sender_id="999", name="小王", admin=True, message_str="/wake")
    target = (admin.get_platform_id(), admin.unified_msg_origin)
    _sleep(plugin)
    runtime.mark_unread(*target)
    run(plugin.admin_wake(admin))
    first, = star_tools.committed_events
    assert first.abm.message_str.endswith("这里有 1 条未读。")
    # A backfill already in progress can finish at the same clock instant.
    runtime.mark_unread(*target)
    clock.advance(1)
    runtime.mark_unread(*target)

    ack = plugin.store.ack_unread_snapshot

    def ack_fails(*args, **kwargs):
        raise RuntimeError("temporary write failure")

    monkeypatch.setattr(plugin.store, "ack_unread_snapshot", ack_fails)
    run(start_wake_rounds(plugin, [first]))
    clock.advance(wake.UNREAD_RETRY_SECONDS)
    run(runtime.tick())
    assert len(star_tools.committed_events) == 1
    assert plugin.store.get_unread(*target).count == 3

    monkeypatch.setattr(plugin.store, "ack_unread_snapshot", ack)
    run(runtime.retry_unread())
    pending = plugin.store.get_unread(*target)
    assert (pending.count, pending.first_at, pending.last_at) == (2, 1_000_000, 1_000_001)
    _, followup = star_tools.committed_events
    assert followup.abm.message_str == "（系统提醒）你刚醒，这里有 2 条未读。"
    run(start_wake_rounds(plugin, [first, followup]))
    assert plugin.store.get_unread(*target) is None


def test_awake_wake_command_is_silent_without_new_action_or_reminder(tmp_path):
    plugin = make_plugin(tmp_path)
    admin = FakeEvent(sender_id="999", name="小王", admin=True, message_str="/wake")
    plugin.store.bump_send_streak("Bot-A", admin.unified_msg_origin)

    run(plugin.gate_blocked(admin))
    run(plugin.admin_wake(admin))

    assert admin.is_stopped()
    assert plugin.store.query_actions(action="wake") == []
    assert star_tools.committed_events == []
    assert plugin.store.get_send_streak("Bot-A", admin.unified_msg_origin) == 1


def test_non_admin_wake_command_does_not_wake(tmp_path):
    plugin = make_plugin(tmp_path)
    _sleep(plugin)
    run(plugin.gate_blocked(FakeEvent(sender_id="123", message_str="在吗")))

    ordinary = FakeEvent(sender_id="123", admin=False, message_str="/wake")
    run(plugin.admin_wake(ordinary))

    assert ordinary.is_stopped() is False  # 监听器自己也不处理
    assert plugin.wake_runtime.is_sleeping() is True


def test_sleep_state_survives_restart(tmp_path):
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    plugin.wake_runtime.clock = clock
    _sleep(plugin, _at(1_000_120))

    restarted = make_plugin(tmp_path)
    restarted.wake_runtime.clock = FakeClock(1_000_050)
    assert restarted.wake_runtime.is_sleeping() is True
    assert restarted.wake_runtime.sleep_until() == 1_000_120
    star_tools.reset()

    restarted.wake_runtime.clock.value = 1_000_121
    run(restarted.wake_runtime.tick())

    assert restarted.wake_runtime.is_sleeping() is False
    records = [
        record
        for record in restarted.store.query_actions()
        if record.action == "wake"
    ]
    assert len(records) == 1


def test_wake_runtime_startup_catches_missed_until(tmp_path):
    """插件停着时睡到的时间过了：启动补一次醒来，行动记录注明错过。"""
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_000_000)
    plugin.wake_runtime.clock = clock
    _sleep(plugin, _at(1_000_060))

    restarted = make_plugin(tmp_path)
    restarted.wake_runtime.clock = FakeClock(1_000_500)

    async def scenario():
        await restarted.wake_runtime.start()
        await restarted.wake_runtime.stop()

    run(scenario())

    assert restarted.wake_runtime.is_sleeping() is False
    records = [
        record
        for record in restarted.store.query_actions()
        if record.action == "wake"
    ]
    assert len(records) == 1
    assert "错过" in records[0].reason


def test_sleep_is_per_platform(tmp_path):
    """一台机器人睡下不影响另一台：门卫、未读和醒来都按 platform_id 分。"""
    plugin = make_plugin(tmp_path)
    plugin.wake_runtime.sleep(
        None, platform_id="Bot-A", umo="Bot-A:FriendMessage:1", peer_name="甲"
    )
    assert plugin.wake_runtime.is_sleeping("Bot-A") is True
    assert plugin.wake_runtime.is_sleeping("Bot-B") is False

    other = FakeEvent(platform_id="Bot-B", sender_id="222", message_str="B 的消息")
    run(plugin.gate_blocked(other))
    assert other.is_stopped() is False
    assert plugin.store.list_unread() == []
    assert plugin.context.conversation_manager.history(
        other.unified_msg_origin
    ) == []

    first = FakeEvent(platform_id="Bot-A", sender_id="111", message_str="A 的消息")
    run(plugin.gate_blocked(first))
    assert first.is_stopped() is True
    assert [item.platform_id for item in plugin.store.list_unread()] == ["Bot-A"]

    run(
        plugin.wake_runtime.wake(
            "管理员唤醒", platform_id="Bot-A", umo=first.unified_msg_origin
        )
    )
    assert plugin.wake_runtime.is_sleeping("Bot-A") is False
    assert plugin.wake_runtime.is_sleeping("Bot-B") is False


def test_waking_one_platform_does_not_take_other_unread(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin.wake_runtime.sleep(None, platform_id="Bot-A", umo="Bot-A:FriendMessage:1")
    plugin.wake_runtime.sleep(None, platform_id="Bot-B", umo="Bot-B:FriendMessage:2")
    plugin.wake_runtime.mark_unread("Bot-A", "Bot-A:FriendMessage:1")
    plugin.wake_runtime.mark_unread("Bot-B", "Bot-B:FriendMessage:2")
    star_tools.reset()

    run(
        plugin.wake_runtime.wake(
            "管理员唤醒", platform_id="Bot-A", umo="Bot-A:FriendMessage:1"
        )
    )

    assert plugin.wake_runtime.is_sleeping("Bot-A") is False
    assert plugin.wake_runtime.is_sleeping("Bot-B") is True
    assert [item.abm.sender.user_id for item in star_tools.committed_events] == ["1"]
    # 投出去只是入队，on_agent_begin 才清未读；Bot-B 的未读不能被这轮带走
    run(start_wake_rounds(plugin, star_tools.committed_events))
    assert [item.platform_id for item in plugin.store.list_unread()] == ["Bot-B"]


def test_legacy_global_sleep_key_is_migrated(tmp_path):
    """旧版的全局睡眠键搬到睡下时那个机器人的名下，不再影响所有机器人。"""
    # 先按旧版的样子建库写键，再让插件第一次加载；否则加载时已经写过迁移标记
    legacy = store.StateStore(tmp_path / "whale_wake.sqlite3")
    legacy.init()
    legacy.set_meta("sleeping", "1")
    legacy.set_meta("sleep_platform", "Bot-A")
    legacy.set_meta("sleep_until", repr(1_000_120.0))

    restarted = make_plugin(tmp_path)
    restarted.wake_runtime.clock = FakeClock(1_000_000)

    assert restarted.wake_runtime.is_sleeping("Bot-A") is True
    assert restarted.wake_runtime.is_sleeping("Bot-B") is False
    assert restarted.wake_runtime.sleep_until("Bot-A") == 1_000_120
    assert restarted.store.get_meta("sleeping") == ""


def test_backfill_failure_does_not_swallow_message(tmp_path, caplog):
    """补历史失败时放行这条消息，而不是 stop 掉让内容彻底消失。"""
    import logging

    plugin = make_plugin(tmp_path)
    _sleep(plugin)
    event = FakeEvent(sender_id="123", message_str="这条不能丢")

    async def fail(*_args, **_kwargs):
        raise OSError("模拟历史写入失败")

    plugin._append_history_locked = fail
    caplog.set_level(logging.WARNING)

    run(plugin.gate_blocked(event))

    assert event.is_stopped() is False
    assert plugin.store.list_unread() == []
    assert plugin.context.conversation_manager.history(
        event.unified_msg_origin
    ) == []
    assert "按正常消息放行" in caplog.text
