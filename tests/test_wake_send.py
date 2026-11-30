"""目标私聊异步审批后的发送、历史、锁与连发上限。"""

from __future__ import annotations

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from support import (
    FakeClock,
    FakeContext,
    FakeConversationManager,
    FakeEvent,
    FakeRequest,
    prompts,
    astrbot_stub,
    main,
    make_plugin,
    run,
    star_tools,
)

PLATFORM = "Bot-A"
handoffs = astrbot_stub.import_core("handoff")


@pytest.fixture(autouse=True)
def review_calls(monkeypatch):
    calls = []

    async def review(context, handoff, self_id):
        calls.append((context, handoff, self_id))
        return handoffs.Decision(handoff.intent, "可以转告"), "aiocqhttp"

    monkeypatch.setattr(handoffs, "review", review)
    return calls


async def _drain(plugin):
    await asyncio.wait_for(asyncio.gather(*tuple(plugin._handoff_tasks)), timeout=2)


async def _handoff_and_drain(plugin, event, target, intent, **kwargs):
    receipt = await plugin.whale_handoff_to_chat(event, target, intent, **kwargs)
    await _drain(plugin)
    return receipt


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


def test_approved_reply_segments_and_backfills_history(tmp_path, monkeypatch):
    plugin, manager, context = _plugin(
        tmp_path,
        segmented={"enable": True, "interval": "0,0"},
    )
    _chat(manager, "200")
    text = "你好。今天也不错！"

    intent = "分享一个可转告的事实"

    async def review(review_context, handoff, self_id):
        assert review_context is context
        assert handoff.intent == intent
        assert handoff.source_umo == _umo("123")
        assert handoff.target_umo == _umo("200")
        return handoffs.Decision(text, "目标愿意联系"), "aiocqhttp"

    monkeypatch.setattr(handoffs, "review", review)
    reply = run(_handoff_and_drain(plugin, _event(), "200", intent, reason="适合交接"))

    assert "已交接" in reply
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
    # 排队和实际发送各记一次，分别记录各自的原因。
    records = plugin.store.query_actions()
    assert [(record.action, record.reason) for record in records] == [
        ("send", "目标愿意联系"), ("handoff_queued", "适合交接"),
    ]
    assert all(record.target == "200" and record.umo == _umo("123") for record in records)
    assert all(record.peer_name == "" for record in records)
    raw = (plugin.data_dir / "whale_wake.sqlite3").read_bytes()
    assert text.encode() not in raw
    assert intent.encode() not in raw
    assert manager.history(_umo("123")) == []


def test_send_by_id_uses_remembered_peer_name_for_action_log(tmp_path):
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

    rejected = run(_handoff_and_drain(plugin, _event(name="小周"), "小林", "在吗？"))
    assert "只能用数字 0–9" in rejected
    reply = run(_handoff_and_drain(plugin, _event(name="小周"), "200", "在吗？"))

    assert "已交接" in reply
    assert context.sent_messages == [(_umo("200"), "在吗？")]
    record = plugin.store.query_actions()[0]
    assert record.peer_name == "小林"
    assert record.target == "200"


def test_unknown_or_never_chatted_target_is_rejected(tmp_path, review_calls):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")

    assert "没和这个人私聊过" in run(_handoff_and_drain(plugin, _event(), "999", "你好"))
    for target in ("", "没有的人", "２００", "²00", "+200", " 200", "200 ", "2 00", 200):
        assert "只能用数字 0–9" in run(_handoff_and_drain(plugin, _event(), target, "你好"))
    plugin.store.remember_peer(PLATFORM, "300", "只有名字")
    assert "没和这个人私聊过" in run(_handoff_and_drain(plugin, _event(), "300", "你好"))
    assert context.sent_messages == []
    assert review_calls == []


def test_target_equal_to_current_session_is_rejected(tmp_path):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "123")

    reply = run(_handoff_and_drain(plugin, _event("123"), "123", "你好"))

    assert "当前私聊" in reply
    assert context.sent_messages == []


def test_streak_caps_at_two_until_the_peer_replies(tmp_path):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    event = _event()

    assert "已交接" in run(_handoff_and_drain(plugin, event, "200", "第一条"))
    assert "已交接" in run(_handoff_and_drain(plugin, event, "200", "第二条"))
    refused = run(_handoff_and_drain(plugin, event, "200", "第三条"))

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
    assert plugin.wake_runtime.proactive_streak(PLATFORM, _umo("200")) == 0
    assert "已交接" in run(_handoff_and_drain(plugin, event, "200", "第四条"))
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

    run(_handoff_and_drain(plugin, _event(), "200", "一句。两句！"))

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

    run(_handoff_and_drain(plugin, _event(), "200", "你好。再见！"))

    assert context.sent_messages == [(target, "你好。再见！")]


def test_excluded_platform_is_not_segmented(tmp_path, monkeypatch):
    """按评估事件的平台类型决定是否分段。"""
    plugin, manager, context = _plugin(
        tmp_path, segmented={"enable": True, "interval": "0,0"}
    )
    _chat(manager, "200")

    async def review(context, handoff, self_id):
        return handoffs.Decision("你好。再见！", "适合联系"), "dingtalk"

    monkeypatch.setattr(handoffs, "review", review)
    run(_handoff_and_drain(plugin, _event(), "200", "打个招呼"))

    assert context.sent_messages == [(_umo("200"), "你好。再见！")]


def test_history_backfill_survives_a_target_turn_that_saved_meanwhile(tmp_path, review_calls):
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
        receipt = await plugin.whale_handoff_to_chat(_event(), "200", "你好")
        assert plugin._handoff_tasks
        await asyncio.sleep(0)
        assert review_calls == []
        assert context.sent_messages == []
        release.set()
        await task
        await _drain(plugin)
        return receipt

    reply = asyncio.run(scenario())

    assert "已交接" in reply
    history = manager.history(_umo("200"))
    assert history[-1]["content"] == [
        {"type": "text", "text": "（主动发的）你好"}
    ]
    assert context.sent_messages == [(_umo("200"), "你好")]


def test_target_lock_timeout_does_not_send(tmp_path, review_calls):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")

    async def hold_and_send():
        # 真实 AstrBot 的 acquire_lock 是 async context manager
        async with astrbot_stub.session_lock_manager.acquire_lock(_umo("200")):
            plugin.send_lock_timeout = 0.01
            return await _handoff_and_drain(plugin, _event(), "200", "你好")

    reply = asyncio.run(hold_and_send())

    assert "已交接" in reply
    assert context.sent_messages == []
    assert manager.history(_umo("200")) == []
    assert plugin.wake_runtime.proactive_streak(PLATFORM, _umo("200")) == 0
    assert review_calls == []


def test_send_failure_leaves_no_history_or_streak(tmp_path):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    context.send_ok = False

    reply = run(_handoff_and_drain(plugin, _event(), "200", "你好"))

    assert "已交接" in reply
    assert manager.history(_umo("200")) == []
    assert plugin.wake_runtime.proactive_streak(PLATFORM, _umo("200")) == 0
    assert [record.action for record in plugin.store.query_actions()] == ["handoff_queued"]


def test_send_exception_leaves_no_history_or_streak(tmp_path):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    context.send_error = RuntimeError("platform send failed")

    reply = run(_handoff_and_drain(plugin, _event(), "200", "你好"))

    assert "已交接" in reply
    assert manager.history(_umo("200")) == []
    assert plugin.wake_runtime.proactive_streak(PLATFORM, _umo("200")) == 0
    assert [record.action for record in plugin.store.query_actions()] == ["handoff_queued"]


def test_cleanup_removing_everything_sends_nothing(tmp_path):
    plugin, manager, context = _plugin(
        tmp_path,
        segmented={"enable": True, "content_cleanup_rule": ".*"},
    )
    _chat(manager, "200")

    reply = run(_handoff_and_drain(plugin, _event(), "200", "你好。"))

    assert "已交接" in reply
    assert context.sent_messages == []
    assert [record.action for record in plugin.store.query_actions()] == ["handoff_queued"]


def test_empty_intent_is_rejected(tmp_path, review_calls):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")

    for intent in ("   ", "字" * (handoffs.MAX_NOTE_CHARS + 1)):
        assert "来意" in run(_handoff_and_drain(plugin, _event(), "200", intent))
    assert context.sent_messages == []
    assert review_calls == []


def test_send_record_survives_restart_of_store(tmp_path):
    """行动记录落库；重开 StateStore 仍只有目标，没有正文。"""
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    run(_handoff_and_drain(plugin, _event(), "200", "不该落库的正文"))

    conn = sqlite3.connect(plugin.data_dir / "whale_wake.sqlite3")
    try:
        row = conn.execute(
            "SELECT action, target, reason FROM actions ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    assert row == ("send", "200", "可以转告")


def test_send_refuses_blocked_target(tmp_path):
    """被拉黑的人不再收到她的主动消息，也不补历史、不记连发。"""
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    run(plugin.whale_block_contact(_event(), "200", "骚扰"))

    reply = run(_handoff_and_drain(plugin, _event(), "200", "这条不该发出去"))

    assert "不能接收交接" in reply
    assert context.sent_messages == []
    assert manager.history(_umo("200")) == []
    assert [record.action for record in plugin.store.query_actions()] == ["block"]
    assert plugin.wake_runtime.proactive_streak(PLATFORM, _umo("200")) == 0


def test_scheduled_wake_is_skipped_after_two_wake_sends(tmp_path):
    """whale_handoff_to_chat 与自我唤醒共用一个连发计数：发满 2 条后到点的唤醒不再发起。"""
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    clock = FakeClock(1_000_000)
    plugin.wake_runtime.clock = clock
    event = _event()

    assert "已交接" in run(_handoff_and_drain(plugin, event, "200", "第一条"))
    assert "已交接" in run(_handoff_and_drain(plugin, event, "200", "第二条"))
    run(
        plugin.whale_schedule_wakeup(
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


def test_handoff_sees_an_inflight_scheduled_wake(tmp_path):
    """到点的唤醒已经投出去、回复还没发出时，whale_handoff_to_chat 不能再多算一条。"""
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    clock = FakeClock(1_000_000)
    plugin.wake_runtime.clock = clock
    plugin.store.bump_send_streak(PLATFORM, _umo("200"))  # 已经 1 条没回
    run(
        plugin.whale_schedule_wakeup(
            FakeEvent(platform_id=PLATFORM, sender_id="200", umo=_umo("200")),
            minutes=1,
            note="看看他",
        )
    )

    clock.advance(60)
    run(plugin.wake_runtime.tick())
    assert len(star_tools.committed_events) == 1  # 1 + 占位 = 2，还可以发起

    reply = run(_handoff_and_drain(plugin, _event(), "200", "再发一条"))

    assert "还没回" in reply
    assert context.sent_messages == []
    assert plugin.store.get_send_streak(PLATFORM, _umo("200")) == 1


def test_handoff_ack_reserves_before_review_finishes(tmp_path, monkeypatch):
    plugin, manager, context = _plugin(tmp_path)
    target = _umo("200")
    _chat(manager, "200")
    plugin.store.bump_send_streak(PLATFORM, target)
    clock = FakeClock()
    plugin.wake_runtime.clock = clock

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def review(context, handoff, self_id):
            started.set()
            await release.wait()
            return None, "aiocqhttp"

        monkeypatch.setattr(handoffs, "review", review)
        await plugin.whale_schedule_wakeup(_event("200"), minutes=1)
        receipt = await asyncio.wait_for(
            plugin.whale_handoff_to_chat(_event(), "200", "有可转告的事情"), 1
        )
        assert "已交接" in receipt
        await asyncio.wait_for(started.wait(), 1)
        assert context.sent_messages == []
        assert manager.history(target) == []
        assert plugin.store.get_send_streak(PLATFORM, target) == 1
        assert plugin.wake_runtime.proactive_streak(PLATFORM, target) == 2
        assert "还没回" in await plugin.whale_handoff_to_chat(_event(), "200", "又一个来意")
        clock.advance(60)
        await plugin.wake_runtime.tick()
        assert star_tools.committed_events == []
        assert plugin.store.list_pending() == []
        release.set()
        await _drain(plugin)
        assert plugin._handoff_tasks == set()
        assert plugin.wake_runtime.proactive_streak(PLATFORM, target) == 1
        assert manager.history(target) == []
        assert all(record.action != "send" for record in plugin.store.query_actions())

    run(scenario())


@pytest.mark.parametrize("outcome", ["decline", "error", "timeout"])
def test_review_failure_refunds_and_allows_retry(tmp_path, monkeypatch, outcome):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    target = _umo("200")
    called = []

    async def failed_review(context, handoff, self_id):
        called.append(handoff.target_umo)
        if outcome == "timeout":
            await asyncio.Event().wait()
        if outcome == "error":
            raise RuntimeError("synthetic provider failure")
        return None, "aiocqhttp"

    async def approve(context, handoff, self_id):
        return handoffs.Decision("来自目标私聊的回复", "适合联系"), "aiocqhttp"

    async def scenario():
        with monkeypatch.context() as patch:
            patch.setattr(handoffs, "review", failed_review)
            if outcome == "timeout":
                patch.setattr(main, "HANDOFF_REVIEW_TIMEOUT", 0.02)
            assert "已交接" in await _handoff_and_drain(plugin, _event(), "200", "来意")
        assert called == [target]
        assert context.sent_messages == []
        assert manager.history(target) == []
        assert [record.action for record in plugin.store.query_actions()] == ["handoff_queued"]
        assert plugin.wake_runtime.proactive_streak(PLATFORM, target) == 0
        monkeypatch.setattr(handoffs, "review", approve)
        assert "已交接" in await _handoff_and_drain(plugin, _event(), "200", "同一来意")
        assert context.sent_messages == [(target, "来自目标私聊的回复")]
        assert plugin.wake_runtime.proactive_streak(PLATFORM, target) == 1

    run(scenario())


def test_handoff_reviews_different_targets_one_at_a_time(tmp_path, monkeypatch):
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")
    _chat(manager, "300")

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        order = []

        async def review(context, handoff, self_id):
            order.append(("start", handoff.sender_id))
            if handoff.sender_id == "200":
                started.set()
                await release.wait()
            order.append(("done", handoff.sender_id))
            return None, "aiocqhttp"

        monkeypatch.setattr(handoffs, "review", review)
        assert "已交接" in await plugin.whale_handoff_to_chat(_event(), "200", "甲")
        await asyncio.wait_for(started.wait(), 1)
        assert "已交接" in await plugin.whale_handoff_to_chat(_event(), "300", "乙")
        await asyncio.sleep(0)
        assert order == [("start", "200")]
        release.set()
        await _drain(plugin)
        assert order == [
            ("start", "200"), ("done", "200"), ("start", "300"), ("done", "300")
        ]

    run(scenario())


def test_review_event_cannot_handoff_again(tmp_path, review_calls):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    event = _event()
    event.set_extra(handoffs.EVENT_EXTRA, True)

    receipt = run(_handoff_and_drain(plugin, event, "200", "递归交接"))

    assert "已交接" not in receipt
    assert review_calls == []
    assert context.sent_messages == []
    assert plugin.wake_runtime.proactive_streak(PLATFORM, _umo("200")) == 0


def test_partial_delivery_records_only_published_segment(tmp_path, monkeypatch):
    plugin, manager, context = _plugin(
        tmp_path, segmented={"enable": True, "interval": "0,0"}
    )
    target = _umo("200")
    _chat(manager, "200")
    original_send = context.send_message

    async def send(session, chain):
        if context.sent_messages:
            return False
        return await original_send(session, chain)

    monkeypatch.setattr(context, "send_message", send)
    assert "已交接" in run(_handoff_and_drain(plugin, _event(), "200", "你好。再见！"))

    assert context.sent_messages == [(target, "你好。")]
    assert manager.history(target) == [
        {"role": "assistant", "content": [{"type": "text", "text": "（主动发的）你好。"}]}
    ]
    assert plugin.wake_runtime.proactive_streak(PLATFORM, target) == 1
    assert [record.action for record in plugin.store.query_actions()] == ["send", "handoff_queued"]


def _notes(req):
    return [part for part in req.extra_user_content_parts if part["text"].startswith(prompts.DEFERRED_MARKER)]


async def _target_request(plugin, event, *, gate=True, tools=None):
    if gate:
        await plugin.gate_blocked(event)
    req = FakeRequest("目标人格", tools)
    await plugin.inject_private_guidance(event, req)
    await plugin.inject_deferred_handoffs(event, req)
    return req


def test_now_runs_and_can_send_without_toggling_sleep(tmp_path, review_calls):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    plugin.wake_runtime.sleep(None, platform_id=PLATFORM)
    assert "已交接" in run(_handoff_and_drain(plugin, _event(), "200", "睡着时也可联系"))
    assert len(review_calls) == 1
    assert context.sent_messages == [(_umo("200"), "睡着时也可联系")]
    assert plugin.wake_runtime.is_sleeping(PLATFORM)
    assert [record.action for record in plugin.store.query_actions()][-1:] == ["sleep"]
    assert plugin.store.list_unread() == []
    assert star_tools.committed_events == []


def test_later_survives_restart_and_only_reaches_next_real_target_request(tmp_path, review_calls):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    plugin.store.bump_send_streak(PLATFORM, _umo("200"))
    plugin.store.bump_send_streak(PLATFORM, _umo("200"))
    intent = "仅供目标参考的来意"
    assert "真实消息" in run(_handoff_and_drain(plugin, _event(), "200", intent, mode="later"))
    plugin = make_plugin(tmp_path, context=context)

    async def scenario():
        plugin.wake_runtime.sleep(None, platform_id=PLATFORM)
        sleeping = _event("200")
        sleeping.message_str = "睡着时的真实消息"
        assert not _notes(await _target_request(plugin, sleeping))
        assert sleeping.is_stopped()
        assert plugin.store.get_unread(PLATFORM, _umo("200")).count == 1
        await plugin.wake_runtime.wake("测试", platform_id=PLATFORM)
        plugin._mark_own_wake("whale-wake:tracked")
        synthetic = _event("200")
        synthetic.message_obj.message_id = "whale-wake:tracked"
        assert not _notes(await _target_request(plugin, synthetic))
        assert not _notes(await _target_request(plugin, _event("200"), gate=False))
        assert not _notes(await _target_request(plugin, _event("300")))
        assert not _notes(await _target_request(plugin, FakeEvent(platform_id="Bot-B", sender_id="200")))
        target = _event("200")
        req = await _target_request(plugin, target)
        [part] = _notes(req)
        assert part["_no_save"] is True
        assert intent in part["text"] and _umo("123") not in part["text"]
        assert "目标人格" in req.system_prompt and intent not in req.system_prompt
        assert not _notes(await _target_request(plugin, target, gate=False))
        assert not _notes(await _target_request(plugin, _event("200")))
        assert "不能再发起" in await plugin.whale_handoff_to_chat(target, "123", "转发")

    run(scenario())
    assert intent not in str(manager.history(_umo("200")))
    assert review_calls == []
    assert context.sent_messages == []


@pytest.mark.parametrize("reply_to_source", [False, True])
def test_now_skip_records_reason_and_feedback_requires_opt_in(tmp_path, monkeypatch, reply_to_source):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    feedback = "只有来源可以参考的反馈"

    async def review(context, handoff, self_id):
        assert handoff.allow_feedback is reply_to_source
        return handoffs.Decision("", "已经聊过", feedback), "aiocqhttp"

    monkeypatch.setattr(handoffs, "review", review)
    assert "已交接" in run(_handoff_and_drain(
        plugin, _event(), "200", "来意", reply_to_source=reply_to_source,
    ))
    record = plugin.store.query_actions()[0]
    assert (record.action, record.reason) == ("handoff_skipped", "已经聊过")
    assert not _notes(run(_target_request(plugin, _event("200"))))
    notes = _notes(run(_target_request(plugin, _event())))
    assert bool(notes) is reply_to_source
    if notes:
        assert feedback in notes[0]["text"]
    assert context.sent_messages == []
    assert plugin.wake_runtime.proactive_streak(PLATFORM, _umo("200")) == 0


@pytest.mark.parametrize("blocked_id", ["123", "200"])
def test_block_purges_pending_handoff_even_after_unblock(tmp_path, blocked_id):
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")
    assert "已交接" in run(_handoff_and_drain(plugin, _event(), "200", "来意", mode="later"))
    plugin.store.add_block(PLATFORM, blocked_id)
    plugin.store.remove_block(PLATFORM, blocked_id)
    assert not _notes(run(_target_request(plugin, _event("200"))))


def test_later_queue_limits_expiration_and_options(tmp_path):
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")
    assert "mode" in run(_handoff_and_drain(plugin, _event(), "200", "来意", mode="soon"))
    assert "只有 now" in run(_handoff_and_drain(
        plugin, _event(), "200", "来意", mode="later", reply_to_source=True,
    ))
    for index in range(3):
        assert "已交接" in run(_handoff_and_drain(plugin, _event(), "200", f"来意{index}", mode="later"))
    assert "已满" in run(_handoff_and_drain(plugin, _event(), "200", "满了", mode="later"))
    with sqlite3.connect(plugin.store.path) as conn:
        conn.execute("UPDATE deferred_handoffs SET expires_at = 0")
    assert not _notes(run(_target_request(plugin, _event("200"))))
    assert "已交接" in run(_handoff_and_drain(plugin, _event(), "200", "过期后可入队", mode="later"))


@pytest.mark.parametrize(
    ("raw", "attrs", "allow_feedback", "expected"),
    [
        ('{"decision":"send","message":"  你好  ","reason":"问候"}', {}, False,
         handoffs.Decision("你好", "问候")),
        ('{"decision":"skip","message":"","reason":"已聊过"}', {}, False,
         handoffs.Decision("", "已聊过")),
        ('{"decision":"skip","message":"不能发","reason":"已聊过"}', {}, False, None),
        ('{"decision":"send","message":" ","reason":"问候"}', {}, False, None),
        ('{"decision":"send","message":["不能发"],"reason":"问候"}', {}, False, None),
        ('{"decision":"send","message":"你好"}', {}, False, None),
        ('{"decision":"send","message":"你好","reason":"","extra":true}', {}, False, None),
        ('{"decision":"send","message":"你好","reason":"问候","message":"另一个"}', {}, False, None),
        ('```json\n{"decision":"send","message":"你好","reason":"问候"}\n```', {}, False, None),
        ('{"decision":"send","message":"你好","reason":"问候"}', {"role": "tool"}, False, None),
        ('{"decision":"send","message":"你好","reason":"问候"}',
         {"tools_call_name": ["whale_handoff_to_chat"]}, False, None),
        ('{"decision":"send","message":"你好","reason":"问候"}',
         {"result_chain": SimpleNamespace(chain=[object()])}, False, None),
        ('{"decision":"skip","message":"","reason":"已聊过","feedback":"可以记住"}', {}, False, None),
        ('{"decision":"skip","message":"","reason":"已聊过","feedback":"可以记住"}', {}, True,
         handoffs.Decision("", "已聊过", "可以记住")),
        ('{"decision":"skip","message":"","reason":"已聊过","feedback":"'
         + "字" * (handoffs.MAX_FEEDBACK_CHARS + 1) + '"}', {}, True, None),
    ],
)
def test_review_accepts_only_explicit_plain_text_decisions(raw, attrs, allow_feedback, expected):
    response = SimpleNamespace(**{"role": "assistant", "completion_text": raw, **attrs})
    assert handoffs.accepted_decision(response, allow_feedback=allow_feedback) == expected
