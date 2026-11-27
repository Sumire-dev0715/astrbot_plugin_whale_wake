"""发给别的私聊（PLAN 3.13.6、3.13.7）：只能发给聊过的人、分段、补历史、连发上限。"""

from __future__ import annotations

import asyncio
import sqlite3

from support import (
    FakeClock,
    FakeContext,
    FakeConversationManager,
    FakeEvent,
    astrbot_stub,
    make_plugin,
    run,
    star_tools,
)

PLATFORM = "Bot-A"


def _umo(sender_id: str) -> str:
    return f"{PLATFORM}:FriendMessage:{sender_id}"


def _chat(manager: FakeConversationManager, sender_id: str) -> None:
    """先让这个人私聊过：造一个对话。"""
    run(manager.new_conversation(_umo(sender_id), platform_id=PLATFORM))


def _plugin(tmp_path, *, manager=None, segmented=None, configs=None):
    manager = manager if manager is not None else FakeConversationManager()
    settings = segmented if segmented is not None else {"enable": False}
    context = FakeContext(
        config={"platform_settings": {"segmented_reply": settings}},
        conversation_manager=manager,
        configs=configs,
    )
    return make_plugin(tmp_path, context=context), manager, context


def _event(sender_id: str = "123", name: str = "小周") -> FakeEvent:
    return FakeEvent(platform_id=PLATFORM, sender_id=sender_id, name=name)


def test_send_by_qq_segments_and_backfills_history(tmp_path):
    plugin, manager, context = _plugin(
        tmp_path,
        segmented={"enable": True, "interval": "0,0"},
    )
    _chat(manager, "200")
    text = "你好。今天也不错！"

    reply = run(plugin.wake_send(_event(), "200", text))

    assert "已发给" in reply
    # 按目标会话的分段设置拆开发；配置把间隔设成 0，测试不等
    assert context.sent_messages == [
        (_umo("200"), "你好。"),
        (_umo("200"), "今天也不错！"),
    ]
    history = manager.history(_umo("200"))
    assert history[-1]["role"] == "assistant"
    assert history[-1]["content"] == [
        {"type": "text", "text": "（主动发的）" + text}
    ]
    # 行动记录只记目标，不记正文；不知道目标称呼时只写 QQ 号
    records = plugin.store.query_actions()
    assert [record.action for record in records] == ["send"]
    assert records[0].target == "200"
    assert records[0].peer_name == ""
    raw = (plugin.data_dir / "whale_wake.sqlite3").read_bytes()
    assert text.encode() not in raw


def test_send_by_name_uses_remembered_private_peer(tmp_path):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    # 对方发过一条私聊，门卫记下称呼
    run(
        plugin.gate_blocked(
            FakeEvent(
                platform_id=PLATFORM,
                sender_id="200",
                name="小林",
                umo=_umo("200"),
            )
        )
    )

    reply = run(plugin.wake_send(_event(name="小周"), "小林", "在吗？"))

    assert "已发给小林" in reply
    assert context.sent_messages == [(_umo("200"), "在吗？")]
    record = plugin.store.query_actions()[0]
    assert record.peer_name == "小林"
    assert record.target == "200"


def test_unknown_or_never_chatted_target_is_rejected(tmp_path):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")

    assert "没和这个人私聊过" in run(plugin.wake_send(_event(), "999", "你好"))
    assert "没和这个人私聊过" in run(plugin.wake_send(_event(), "没有的人", "你好"))
    assert context.sent_messages == []
    # 昵称认识、但会话历史里没有这个人，也不能发
    plugin.store.remember_peer(PLATFORM, "300", "只有名字")
    assert "没和这个人私聊过" in run(plugin.wake_send(_event(), "只有名字", "你好"))
    assert context.sent_messages == []


def test_target_equal_to_current_session_is_rejected(tmp_path):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "123")

    reply = run(plugin.wake_send(_event("123"), "123", "你好"))

    assert "当前会话" in reply
    assert context.sent_messages == []


def test_streak_caps_at_two_until_the_peer_replies(tmp_path):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    event = _event()

    assert "已发给" in run(plugin.wake_send(event, "200", "第一条"))
    assert "已发给" in run(plugin.wake_send(event, "200", "第二条"))
    refused = run(plugin.wake_send(event, "200", "第三条"))

    assert "还没回" in refused
    assert len(context.sent_messages) == 2
    assert plugin.store.get_send_streak(PLATFORM, _umo("200")) == 2

    # 对方回了消息：计数清零，可以再发
    run(
        plugin.gate_blocked(
            FakeEvent(
                platform_id=PLATFORM,
                sender_id="200",
                name="小林",
                umo=_umo("200"),
            )
        )
    )
    assert plugin.store.get_send_streak(PLATFORM, _umo("200")) == 0
    assert "已发给" in run(plugin.wake_send(event, "200", "第四条"))
    assert len(context.sent_messages) == 3


def test_send_happens_before_history_write(tmp_path):
    journal: list[str] = []
    manager = FakeConversationManager()

    async def record_history(*args, **kwargs):
        journal.append("history")
        return await orig_update(*args, **kwargs)

    orig_update = manager.update_conversation
    manager.update_conversation = record_history  # type: ignore[method-assign]
    plugin, manager, context = _plugin(
        tmp_path,
        manager=manager,
        segmented={"enable": True, "interval": "0,0"},
    )
    _chat(manager, "200")
    context.journal = journal

    run(plugin.wake_send(_event(), "200", "一句。两句！"))

    assert journal == ["send", "send", "history"]


def test_segmentation_uses_target_session_config(tmp_path):
    """分段设置读的是目标会话的，不是当前会话或全局的。"""
    target = _umo("200")
    manager = FakeConversationManager()
    _chat(manager, "200")
    context = FakeContext(
        config={
            "platform_settings": {
                "segmented_reply": {"enable": True, "interval": "0,0"}
            }
        },
        conversation_manager=manager,
        configs={
            target: {
                "platform_settings": {"segmented_reply": {"enable": False}}
            }
        },
    )
    plugin = make_plugin(tmp_path, context=context)

    run(plugin.wake_send(_event(), "200", "你好。再见！"))

    assert context.sent_messages == [(target, "你好。再见！")]


def test_excluded_platform_is_not_segmented(tmp_path):
    """AstrBot 不对官方号/钉钉分段，wake_send 也照做。"""
    plugin, manager, context = _plugin(
        tmp_path, segmented={"enable": True, "interval": "0,0"}
    )
    _chat(manager, "200")
    event = FakeEvent(
        platform_id=PLATFORM,
        sender_id="123",
        name="小周",
        platform_name="dingtalk",
    )

    run(plugin.wake_send(event, "200", "你好。再见！"))

    assert context.sent_messages == [(_umo("200"), "你好。再见！")]


def test_history_backfill_survives_a_target_turn_that_saved_meanwhile(tmp_path):
    """目标会话先跑完一轮并回存历史，随后补写的条目仍然在（J0 问题 4）。"""
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    started = asyncio.Event()
    release = asyncio.Event()

    async def target_turn():
        async with astrbot_stub.session_lock_manager.acquire_lock(_umo("200")):
            snapshot = manager.history(_umo("200"))
            started.set()
            await release.wait()
            # 模拟目标会话那一轮的 _save_to_history：用旧快照整段覆盖
            await manager.update_conversation(
                _umo("200"), None, history=snapshot
            )

    async def scenario():
        task = asyncio.create_task(target_turn())
        await started.wait()
        plugin.send_lock_timeout = 1.0
        send_task = asyncio.create_task(
            plugin.wake_send(_event(), "200", "你好")
        )
        await asyncio.sleep(0.02)  # wake_send 正在等目标会话锁
        release.set()
        await task
        return await send_task

    reply = asyncio.run(scenario())

    assert "已发给" in reply
    history = manager.history(_umo("200"))
    assert history[-1]["content"] == [
        {"type": "text", "text": "（主动发的）你好"}
    ]
    assert context.sent_messages == [(_umo("200"), "你好")]


def test_target_lock_timeout_does_not_send(tmp_path):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")

    async def hold_and_send():
        # 真实 AstrBot 的 acquire_lock 是 async context manager
        async with astrbot_stub.session_lock_manager.acquire_lock(_umo("200")):
            plugin.send_lock_timeout = 0.01
            return await plugin.wake_send(_event(), "200", "你好")

    reply = asyncio.run(hold_and_send())

    assert "正忙" in reply
    assert context.sent_messages == []
    assert manager.history(_umo("200")) == []
    assert plugin.store.get_send_streak(PLATFORM, _umo("200")) == 0


def test_send_failure_leaves_no_history_or_streak(tmp_path):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    context.send_ok = False

    reply = run(plugin.wake_send(_event(), "200", "你好"))

    assert "发不出去" in reply
    assert manager.history(_umo("200")) == []
    assert plugin.store.get_send_streak(PLATFORM, _umo("200")) == 0
    assert plugin.store.query_actions() == []


def test_send_exception_leaves_no_history_or_streak(tmp_path):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    context.send_error = RuntimeError("platform send failed")

    reply = run(plugin.wake_send(_event(), "200", "你好"))

    assert "发不出去" in reply
    assert manager.history(_umo("200")) == []
    assert plugin.store.get_send_streak(PLATFORM, _umo("200")) == 0
    assert plugin.store.query_actions() == []


def test_cleanup_removing_everything_sends_nothing(tmp_path):
    plugin, manager, context = _plugin(
        tmp_path,
        segmented={"enable": True, "content_cleanup_rule": ".*"},
    )
    _chat(manager, "200")

    reply = run(plugin.wake_send(_event(), "200", "你好。"))

    assert "删空" in reply
    assert context.sent_messages == []
    assert plugin.store.query_actions() == []


def test_empty_text_is_rejected(tmp_path):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")

    assert "空的" in run(plugin.wake_send(_event(), "200", "   "))
    assert context.sent_messages == []


def test_send_record_survives_restart_of_store(tmp_path):
    """行动记录落库；重开 StateStore 仍只有目标，没有正文。"""
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    run(plugin.wake_send(_event(), "200", "不该落库的正文"))

    conn = sqlite3.connect(plugin.data_dir / "whale_wake.sqlite3")
    try:
        row = conn.execute(
            "SELECT action, target, reason FROM actions ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    assert row == ("send", "200", "")


def test_send_refuses_blocked_target(tmp_path):
    """被拉黑的人不再收到她的主动消息，也不补历史、不记连发。"""
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    run(plugin.wake_block(_event(), "200", "骚扰"))

    reply = run(plugin.wake_send(_event(), "200", "这条不该发出去"))

    assert "黑名单" in reply
    assert context.sent_messages == []
    assert manager.history(_umo("200")) == []
    assert [record.action for record in plugin.store.query_actions()] == ["block"]
    assert plugin.store.get_send_streak(PLATFORM, _umo("200")) == 0


def test_scheduled_wake_is_skipped_after_two_wake_sends(tmp_path):
    """wake_send 与自我唤醒共用一个连发计数：发满 2 条后到点的唤醒不再发起。"""
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    clock = FakeClock(1_000_000)
    plugin.wake_runtime.clock = clock
    event = _event()

    assert "已发给" in run(plugin.wake_send(event, "200", "第一条"))
    assert "已发给" in run(plugin.wake_send(event, "200", "第二条"))
    run(
        plugin.wake_later(
            FakeEvent(platform_id=PLATFORM, sender_id="200", umo=_umo("200")),
            minutes=1,
            note="看看他",
        )
    )

    clock.advance(60)
    run(plugin.wake_runtime.tick())

    assert star_tools.committed_events == []
    assert plugin.store.list_pending() == []
    assert [
        record.reason
        for record in plugin.store.query_actions()
        if record.action == "wake_unanswered"
    ] == ["对方没回，跳过"]


def test_wake_send_sees_an_inflight_scheduled_wake(tmp_path):
    """到点的唤醒已经投出去、回复还没发出时，wake_send 不能再多算一条。"""
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    clock = FakeClock(1_000_000)
    plugin.wake_runtime.clock = clock
    plugin.store.bump_send_streak(PLATFORM, _umo("200"))  # 已经 1 条没回
    run(
        plugin.wake_later(
            FakeEvent(platform_id=PLATFORM, sender_id="200", umo=_umo("200")),
            minutes=1,
            note="看看他",
        )
    )

    clock.advance(60)
    run(plugin.wake_runtime.tick())
    assert len(star_tools.committed_events) == 1  # 1 + 占位 = 2，还可以发起

    reply = run(plugin.wake_send(_event(), "200", "再发一条"))

    assert "还没回" in reply
    assert context.sent_messages == []
    assert plugin.store.get_send_streak(PLATFORM, _umo("200")) == 1
