"""连续往返递话（PLAN 3.14.1）：回传、未回传、延迟投递与线程历史块。"""

from __future__ import annotations

import pytest

from support import (
    FakeContext,
    FakeConversationManager,
    FakeEvent,
    FakeRequest,
    astrbot_stub,
    main,
    make_plugin,
    prompts,
    run,
    star_tools,
    store,
    wake_event,
)

PLATFORM = "Bot-A"
handoffs = astrbot_stub.import_core("handoff")


def _umo(sender_id: str) -> str:
    return f"{PLATFORM}:FriendMessage:{sender_id}"


def _chat(manager: FakeConversationManager, sender_id: str) -> None:
    run(manager.new_conversation(_umo(sender_id), platform_id=PLATFORM))


def _plugin(tmp_path, **config):
    manager = FakeConversationManager()
    context = FakeContext(conversation_manager=manager)
    return make_plugin(tmp_path, context=context, **config), manager, context


def _handoff(**overrides) -> handoffs.Handoff:
    fields = {
        "platform_id": PLATFORM,
        "source_umo": _umo("123"),
        "target_umo": _umo("200"),
        "sender_id": "200",
        "peer_name": "小林",
        "intent": "来意",
    }
    fields.update(overrides)
    return handoffs.Handoff(**fields)


@pytest.fixture
def sleeps(monkeypatch):
    """把 asyncio.sleep 换成可控时钟：只记下要求的秒数，不真的等。"""
    calls: list[float] = []

    async def fake_sleep(seconds):
        calls.append(seconds)
        assert star_tools.committed_events == []

    monkeypatch.setattr(main.asyncio, "sleep", fake_sleep)
    return calls


def test_target_reply_is_written_to_the_thread_and_wakes_the_source(tmp_path, monkeypatch, sleeps):
    plugin, manager, context = _plugin(tmp_path, thread_reply_delay_seconds=7)
    _chat(manager, "200")
    reply_id = plugin.store.open_handoff_reply(PLATFORM, _umo("123"), _umo("200"))
    handoff = _handoff(wait_for_reply=True, thread_id="thread-1", turn=2)

    async def review(context, handoff, self_id, *, reply_id="", callback=None):
        event = FakeEvent(platform_id=PLATFORM, sender_id="200")
        event.set_extra(handoffs.EVENT_EXTRA, True)
        event.set_extra(handoffs.REPLY_IDS, {reply_id})
        assert "反馈已留" in await callback(event, reply_id, "我看到了")
        return handoffs.Decision("", "先不打扰"), "aiocqhttp"

    monkeypatch.setattr(handoffs, "review", review)
    run(plugin._review_handoff(handoff, reply_id))

    # 先等配置的间隔，再投递 A 的下一轮；内容、线程 ID 与轮次都带上。
    assert sleeps == [7]
    [message] = plugin.store.read_thread_messages("thread-1")
    assert (
        message.source_umo, message.target_umo, message.turn, message.content
    ) == (_umo("200"), _umo("123"), 3, "我看到了")
    [record] = star_tools.committed_events
    assert record.platform == PLATFORM
    assert record.abm.session_id == "123"
    assert record.abm.sender.user_id == "123"
    assert record.abm.message_str == (
        "（系统提醒）你发出的递话，小林回传了：我看到了。"
        "线程 ID：thread-1，当前第 2 轮。"
    )


def test_silent_target_notifies_the_source_without_a_thread_message(tmp_path, monkeypatch, sleeps):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    handoff = _handoff(wait_for_reply=True, thread_id="thread-2", turn=4)

    async def review(context, handoff, self_id):
        return handoffs.Decision("", "不想接"), "aiocqhttp"

    monkeypatch.setattr(handoffs, "review", review)
    run(plugin._review_handoff(handoff, ""))

    # 默认间隔 10 秒；B 没回传，就不写线程消息。
    assert sleeps == [10]
    assert plugin.store.read_thread_messages("thread-2") == []
    [record] = star_tools.committed_events
    assert record.abm.message_str == (
        "（系统提醒）你发出的递话，对方没有回应。线程 ID：thread-2。"
    )


def test_thread_wake_enters_the_pipeline_as_an_own_wake(tmp_path, monkeypatch, sleeps):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    handoff = _handoff(wait_for_reply=True, thread_id="thread-3", turn=1)

    async def review(context, handoff, self_id):
        return None, ""

    monkeypatch.setattr(handoffs, "review", review)
    run(plugin._review_handoff(handoff, ""))

    synthetic = wake_event(star_tools.committed_events[0])
    assert plugin._is_own_wake(synthetic) is True
    run(plugin.gate_blocked(synthetic))
    assert synthetic.is_stopped() is False
    # 线程唤醒没有未读快照，也要能通过 on_llm_request 的准入检查。
    run(plugin.prepare_wake_round(synthetic, FakeRequest("测试人格")))
    assert synthetic.is_stopped() is False


def test_thread_round_releases_the_target_reservation_before_waiting(tmp_path, monkeypatch):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    handoff = _handoff(wait_for_reply=True, thread_id="thread-5", turn=1)
    plugin.wake_runtime.reserve_proactive(PLATFORM, _umo("200"), token=handoff)
    assert plugin.wake_runtime.proactive_streak(PLATFORM, _umo("200")) == 1

    async def fake_sleep(seconds):
        # 等 A 的下一轮时，B 的主动消息名额已经还回去了。
        assert plugin.wake_runtime.proactive_streak(PLATFORM, _umo("200")) == 0

    async def review(context, handoff, self_id):
        return None, ""

    monkeypatch.setattr(main.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(handoffs, "review", review)
    run(plugin._review_handoff(handoff, ""))

    assert plugin.wake_runtime.proactive_streak(PLATFORM, _umo("200")) == 0
    assert len(star_tools.committed_events) == 1


def test_thread_wake_still_arrives_after_the_target_sends(tmp_path, monkeypatch, sleeps):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    handoff = _handoff(wait_for_reply=True, thread_id="thread-4", turn=1)

    async def review(context, handoff, self_id):
        return handoffs.Decision("你好呀", "想聊"), "aiocqhttp"

    monkeypatch.setattr(handoffs, "review", review)
    run(plugin._review_handoff(handoff, ""))

    # B 发不发都推进线程：发送照旧，A 也照样收到「没有回应」。
    assert context.sent_messages == [(_umo("200"), "你好呀")]
    [record] = star_tools.committed_events
    assert record.abm.message_str == (
        "（系统提醒）你发出的递话，对方没有回应。线程 ID：thread-4。"
    )


def test_one_way_handoff_does_not_advance_or_wake_the_source(tmp_path, monkeypatch, sleeps):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    reply_id = plugin.store.open_handoff_reply(PLATFORM, _umo("123"), _umo("200"))
    handoff = _handoff()

    async def review(context, handoff, self_id, *, reply_id="", callback=None):
        event = FakeEvent(platform_id=PLATFORM, sender_id="200")
        event.set_extra(handoffs.EVENT_EXTRA, True)
        event.set_extra(handoffs.REPLY_IDS, {reply_id})
        assert "反馈已留" in await callback(event, reply_id, "一次性反馈")
        return handoffs.Decision("", "不发了"), "aiocqhttp"

    monkeypatch.setattr(handoffs, "review", review)
    run(plugin._review_handoff(handoff, reply_id))

    assert sleeps == []
    assert star_tools.committed_events == []
    assert plugin.store.read_thread_messages("thread-1") == []


def _thread_message(index: int, source_id: str, content: str) -> store.ThreadMessage:
    return store.ThreadMessage(
        id=index,
        thread_id="thread-history",
        platform_id=PLATFORM,
        source_umo=_umo(source_id),
        target_umo=_umo("200" if source_id == "123" else "123"),
        turn=index,
        content=content,
        ts=float(index),
        expires_at=1e9,
    )


def test_thread_history_block_drops_the_oldest_rows_over_the_limit():
    oldest = "旧" * 900
    middle = "中" * 900
    newest = "新" * 900
    block = prompts.thread_history_block([
        _thread_message(1, "123", oldest),
        _thread_message(2, "200", middle),
        _thread_message(3, "123", newest),
    ])

    assert len(block) <= prompts.MAX_THREAD_HISTORY_CHARS
    assert oldest not in block
    assert middle in block and newest in block
    # 方向按第一条消息的来源判定，保留下来的仍按时间顺序排列。
    assert block.count("发起方 → 对方：") == 1
    assert block.count("对方 → 发起方：") == 1
    assert block.index(middle) < block.index(newest)
    assert block.startswith(prompts.THREAD_MARKER)


def test_thread_history_block_is_empty_without_messages():
    assert prompts.thread_history_block([]) == ""
    assert prompts.thread_history_block([_thread_message(1, "123", "   ")]) == ""


def test_review_guidance_asks_for_a_thread_reply_only_when_waiting():
    waiting = prompts.review_guidance(wait_for_reply=True)
    assert "对方在等你回" in waiting
    assert "thread_id" in waiting
    assert "300 字" in waiting
    assert "thread_id" not in prompts.review_guidance()
