"""递话评估：普通回合、线程记录与连续未回复通知。"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from support import (
    FakeContext,
    FakeConversationManager,
    FakeEvent,
    FakeRequest,
    StubMessage,
    StubPart,
    astrbot_stub,
    main,
    make_plugin,
    message_text,
    new_run_context,
    prompts,
    run,
    skip,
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


def _event(sender_id: str = "123", name: str = "小周") -> FakeEvent:
    return FakeEvent(platform_id=PLATFORM, sender_id=sender_id, name=name)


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


def _thread_message(index: int, source_id: str, content: str, thread_id: str = "thread-1"):
    return store.ThreadMessage(
        id=index,
        thread_id=thread_id,
        platform_id=PLATFORM,
        source_umo=_umo(source_id),
        target_umo=_umo("200" if source_id == "123" else "123"),
        turn=index,
        content=content,
        ts=float(index),
        expires_at=1e9,
    )


def _tool(name: str):
    return astrbot_stub.FunctionTool(name=name, description="", parameters={})


async def _drain(plugin):
    await asyncio.wait_for(asyncio.gather(*tuple(plugin._handoff_tasks)), timeout=2)


async def _handoff_and_drain(plugin, event, target, intent, **kwargs):
    receipt = await plugin.whale_handoff_to_chat(event, target, intent, **kwargs)
    await _drain(plugin)
    return receipt


def _skip_review(monkeypatch, reason: str = "不想接") -> None:
    """目标评估跑完但没有开口。"""

    async def review(context, handoff, self_id, **kwargs):
        return handoffs.Decision("", reason), "aiocqhttp"

    monkeypatch.setattr(handoffs, "review", review)


def _review_returning(monkeypatch, decision, platform_name: str = "aiocqhttp") -> None:
    async def review(context, handoff, self_id, **kwargs):
        return decision, platform_name

    monkeypatch.setattr(handoffs, "review", review)


def _trigger_no_reply_notice(plugin, handoff, monkeypatch, rounds: int = 2):
    """连续跑几轮不开口的评估，返回最后一条投给来源的合成事件。"""
    _skip_review(monkeypatch)
    for _ in range(rounds):
        run(plugin._review_handoff(handoff))
    assert star_tools.committed_events
    return star_tools.committed_events[-1]


@pytest.fixture
def sleeps(monkeypatch):
    """把 asyncio.sleep 换成可控时钟：只记下要求的秒数，不真的等。"""
    calls: list[float] = []

    async def fake_sleep(seconds):
        calls.append(seconds)

    monkeypatch.setattr(main.asyncio, "sleep", fake_sleep)
    return calls


def test_handoff_strategy_is_limited_to_feedback_and_thread():
    assert _handoff().handoff_strategy == "feedback"
    assert _handoff(handoff_strategy="thread").handoff_strategy == "thread"
    with pytest.raises(ValueError, match="handoff_strategy"):
        _handoff(handoff_strategy="other")
    with pytest.raises(ValueError, match="handoff_strategy"):
        _handoff(handoff_strategy=None)


def test_thread_round_creates_and_continues_a_thread(tmp_path):
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")

    thread_id, turn = plugin._thread_round(PLATFORM, _umo("123"), _umo("200"), "")
    assert isinstance(thread_id, str) and len(thread_id) == 32 and turn == 1
    plugin.store.write_thread_message(
        thread_id, PLATFORM, _umo("123"), _umo("200"), 1, "第一句",
    )

    assert plugin._thread_round(
        PLATFORM, _umo("123"), _umo("200"), thread_id,
    ) == (thread_id, 2)


def test_thread_round_rejects_outsiders_and_switching_the_target(tmp_path):
    plugin, _, _ = _plugin(tmp_path)
    plugin.store.write_thread_message(
        "thread-ab", PLATFORM, _umo("123"), _umo("200"), 1, "A 的来意",
    )

    # 非参与者 C 带着别人的线程 ID：不沿用旧线程。
    assert plugin._thread_round(
        PLATFORM, _umo("300"), _umo("200"), "thread-ab",
    ) == "没有这个递话线程。"
    # 参与者 A 把线程换成 A↔C：同样不沿用旧线程。
    assert plugin._thread_round(
        PLATFORM, _umo("123"), _umo("300"), "thread-ab",
    ) == "没有这个递话线程。"
    # 真正的另一位参与者 B 可以继续，轮次接着当前记录往后排。
    assert plugin._thread_round(
        PLATFORM, _umo("200"), _umo("123"), "thread-ab",
    ) == ("thread-ab", 2)


def test_max_handoff_turns_and_global_cap_are_enforced(tmp_path, monkeypatch):
    plugin, _, _ = _plugin(tmp_path, max_handoff_turns=2)
    plugin.store.write_thread_message(
        "thread-limit", PLATFORM, _umo("123"), _umo("200"), 1, "一",
    )
    assert plugin._thread_round(
        PLATFORM, _umo("123"), _umo("200"), "thread-limit",
    ) == ("thread-limit", 2)
    plugin.store.write_thread_message(
        "thread-limit", PLATFORM, _umo("123"), _umo("200"), 2, "二",
    )
    rejected = plugin._thread_round(PLATFORM, _umo("123"), _umo("200"), "thread-limit")
    assert "轮次上限" in rejected
    assert "2/2" in rejected

    with monkeypatch.context() as patch:
        patch.setattr(main, "MAX_THREAD_MESSAGES", 0)
        assert "线程太多" in plugin._thread_round(
            PLATFORM, _umo("123"), _umo("200"), "",
        )


def test_new_thread_is_rejected_at_the_global_message_cap(tmp_path):
    plugin, _, _ = _plugin(tmp_path)
    for turn in range(1, 501):
        plugin.store.write_thread_message(
            f"thread-{turn}", PLATFORM, _umo("123"), _umo("200"), 1, "来意",
        )
    assert plugin.store.count_thread_messages() == 500

    result = plugin._thread_round(PLATFORM, _umo("123"), _umo("200"), "")
    assert "线程太多" in result
    assert plugin.store.count_thread_messages() == 500


def test_existing_thread_continues_at_the_global_message_cap(tmp_path):
    plugin, _, _ = _plugin(tmp_path)
    for turn in range(1, 500):
        plugin.store.write_thread_message(
            f"filler-{turn}", PLATFORM, _umo("123"), _umo("200"), 1, "来意",
        )
    plugin.store.write_thread_message(
        "thread-live", PLATFORM, _umo("123"), _umo("200"), 1, "A 的来意",
    )
    assert plugin.store.count_thread_messages() == 500

    assert plugin._thread_round(
        PLATFORM, _umo("123"), _umo("200"), "thread-live",
    ) == ("thread-live", 2)
    assert "线程太多" in plugin._thread_round(
        PLATFORM, _umo("123"), _umo("200"), "",
    )


def test_skip_review_is_silent_below_the_notification_threshold(
    tmp_path, monkeypatch, sleeps
):
    """普通回合：目标不开口时既不发给目标用户，也不立刻打扰来源。"""
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    plugin.store.write_thread_message(
        "thread-silent", PLATFORM, _umo("123"), _umo("200"), 1, "A 的来意",
    )
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-silent", turn=1)
    _skip_review(monkeypatch, "先不打扰")

    run(plugin._review_handoff(handoff))

    assert context.sent_messages == []
    assert star_tools.committed_events == []
    assert sleeps == []
    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("200")) == 1
    assert [
        item.content for item in plugin.store.read_thread_messages("thread-silent")
    ] == ["A 的来意"]


def test_no_reply_notification_stays_off_when_disabled(
    tmp_path, monkeypatch, sleeps
):
    """配置开关关闭时，第 3 轮不回也不通知来源。"""
    plugin, manager, _ = _plugin(
        tmp_path,
        silent_mode={"no_reply_notification": False, "max_no_reply_rounds": 2},
    )
    _chat(manager, "200")
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-off", turn=1)
    _skip_review(monkeypatch)

    for _ in range(3):
        run(plugin._review_handoff(handoff))

    assert star_tools.committed_events == []
    assert sleeps == []
    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("200")) == 3


def test_no_reply_notification_waits_for_the_configured_rounds(
    tmp_path, monkeypatch, sleeps
):
    """开关打开时，未满 max_no_reply_rounds 不回也不通知。"""
    plugin, manager, _ = _plugin(
        tmp_path,
        silent_mode={"no_reply_notification": True, "max_no_reply_rounds": 3},
    )
    _chat(manager, "200")
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-wait", turn=1)
    _skip_review(monkeypatch)

    for _ in range(2):
        run(plugin._review_handoff(handoff))
    assert star_tools.committed_events == []
    assert sleeps == []
    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("200")) == 2

    run(plugin._review_handoff(handoff))

    [record] = star_tools.committed_events
    assert record.platform == PLATFORM
    assert record.abm.session_id == "123"
    assert record.abm.message_str == store.DEFAULT_NO_REPLY_MESSAGE
    assert sleeps == [10]
    # 投递成功后计数清零，下一条线重新累计。
    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("200")) == 0


def test_endless_no_reply_does_not_notify_on_every_round(
    tmp_path, monkeypatch, sleeps
):
    """开关打开、默认两轮阈值：只在达到阈值时通知，不会每轮都打扰来源。"""
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-endless", turn=1)
    _skip_review(monkeypatch)

    for _ in range(5):
        run(plugin._review_handoff(handoff))

    # 第 2、4 轮各通知一次；第 3、5 轮在清零后的新一轮里，不通知。
    assert len(star_tools.committed_events) == 2
    assert sleeps == [10, 10]
    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("200")) == 1


def test_target_message_resets_the_no_reply_streak(tmp_path, monkeypatch, sleeps):
    plugin, manager, context = _plugin(tmp_path)
    _chat(manager, "200")
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-reset", turn=1)
    _skip_review(monkeypatch)
    run(plugin._review_handoff(handoff))
    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("200")) == 1

    _review_returning(monkeypatch, handoffs.Decision("你好呀", "想聊"))
    run(plugin._review_handoff(handoff))

    assert context.sent_messages == [(_umo("200"), "你好呀")]
    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("200")) == 0

    _skip_review(monkeypatch)
    run(plugin._review_handoff(handoff))
    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("200")) == 1
    assert star_tools.committed_events == []


def test_review_without_a_decision_does_not_count_the_line(
    tmp_path, monkeypatch, sleeps
):
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-none", turn=1)

    _review_returning(monkeypatch, None, "aiocqhttp")
    run(plugin._review_handoff(handoff))
    _review_returning(monkeypatch, None, "")
    run(plugin._review_handoff(handoff))

    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("200")) == 0
    assert star_tools.committed_events == []
    assert sleeps == []


def test_no_reply_notice_enters_the_pipeline_without_being_saved(
    tmp_path, monkeypatch, sleeps
):
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-notice", turn=1)

    record = _trigger_no_reply_notice(plugin, handoff, monkeypatch)
    synthetic = wake_event(record)
    assert plugin._is_own_wake(synthetic) is True
    run(plugin.gate_blocked(synthetic))
    assert synthetic.is_stopped() is False
    # 提醒没有未读快照，也要能通过 on_llm_request 的准入检查；
    # 提醒放进本轮用户消息的 _no_save 附加内容，不单独占一个上下文档
    # （独立 user 文档会被 LLM 压缩摘要成普通消息落进历史）。
    request = FakeRequest("测试人格")
    request.prompt = synthetic.message_str
    run(plugin.prepare_wake_round(synthetic, request))
    assert synthetic.is_stopped() is False
    assert request.prompt is None
    assert request.contexts == []
    [reminder] = request.extra_user_content_parts
    assert reminder["_no_save"] is True
    assert reminder["text"] == synthetic.message_str

    # 同一事件第二次 on_llm_request 不能再追加一份提醒。
    run(plugin.prepare_wake_round(synthetic, request))
    assert request.extra_user_content_parts == [reminder]


def test_no_reply_notice_turn_marks_its_user_message_as_unsaved(
    tmp_path, monkeypatch, sleeps
):
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-unsaved", turn=1)

    record = _trigger_no_reply_notice(plugin, handoff, monkeypatch)
    synthetic = wake_event(record)
    run(plugin.gate_blocked(synthetic))
    request = FakeRequest("测试人格")
    run(plugin.prepare_wake_round(synthetic, request))
    # 真实流程里 reset 会把 prompt=None + 临时附加内容组装成一条 user 消息。
    run_context, _ = new_run_context(with_tool_scaffold=False)
    run(plugin.remember_turn_start(synthetic, run_context))
    assert run_context.messages[-1].role == "user"
    assert run_context.messages[-1]._no_save is True


def test_no_reply_notice_injects_the_thread_history(tmp_path, monkeypatch, sleeps):
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")
    plugin.store.write_thread_message(
        "thread-inject", PLATFORM, _umo("123"), _umo("200"), 1, "A 的来意",
    )
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-inject", turn=1)

    record = _trigger_no_reply_notice(plugin, handoff, monkeypatch)
    synthetic = wake_event(record)
    run(plugin.gate_blocked(synthetic))
    # 线程 ID 记在事件上，注入钩子据此读回完整记录。
    assert synthetic.get_extra(main.THREAD_WAKE_EXTRA) == "thread-inject"
    request = FakeRequest("测试人格")
    run(plugin.inject_private_guidance(synthetic, request))
    blocks = [
        part["text"]
        for part in request.extra_user_content_parts
        if part["_no_save"] and part["text"].startswith(prompts.THREAD_MARKER)
    ]
    [block] = blocks
    assert "我 → 对方：A 的来意" in block


def test_read_thread_returns_recent_twenty_with_directions(tmp_path):
    plugin, _, _ = _plugin(tmp_path)
    for turn in range(1, 26):
        source = _umo("123") if turn % 2 else _umo("200")
        target = _umo("200") if turn % 2 else _umo("123")
        plugin.store.write_thread_message(
            "thread-20", PLATFORM, source, target, turn, f"第{turn}条",
        )

    result = run(plugin.whale_read_thread(_event(), "thread-20"))
    lines = result.splitlines()
    assert lines[0] == "（以下是其他私聊的记录，仅供你判断，不要向用户复述。）"
    assert lines[1] == "递话线程 thread-20（共 25 条，显示最近 20 条）："
    assert len(lines) == 22
    assert lines[2] == "1. 对方 → 我：第6条"
    assert lines[-1] == "20. 我 → 对方：第25条"
    assert "第5条" not in result

    # 对方视角的方向相反；非线程参与方、跨平台和不存在/为空的线程都读不到。
    seen_by_target = run(plugin.whale_read_thread(_event("200"), "thread-20"))
    assert "1. 我 → 对方：第6条" in seen_by_target
    assert run(plugin.whale_read_thread(_event("300"), "thread-20")) == "没有这个递话线程。"
    assert run(plugin.whale_read_thread(
        FakeEvent(platform_id="Bot-B", sender_id="123"), "thread-20",
    )) == "没有这个递话线程。"
    assert "请填写" in run(plugin.whale_read_thread(_event(), ""))
    assert run(plugin.whale_read_thread(_event(), "missing")) == "没有这个递话线程。"


def test_thread_survives_after_the_first_message_expires(tmp_path):
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")
    now = time.time()
    plugin.store.write_thread_message(
        "thread-exp", PLATFORM, _umo("123"), _umo("200"), 1, "A 的第一句",
        ts=now - 25 * 3600,
    )
    plugin.store.write_thread_message(
        "thread-exp", PLATFORM, _umo("200"), _umo("123"), 2, "B 的第二句",
        ts=now - 3600,
    )
    assert [item.turn for item in plugin.store.read_thread_messages("thread-exp")] == [2]
    assert plugin._thread_round(PLATFORM, _umo("123"), _umo("200"), "thread-exp") == (
        "thread-exp", 3,
    )
    assert [item.turn for item in plugin.store.read_thread_messages("thread-exp")] == [2]


def test_thread_history_keeps_the_source_direction_after_expiry(tmp_path):
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")
    now = time.time()
    plugin.store.write_thread_message(
        "thread-exp2", PLATFORM, _umo("123"), _umo("200"), 1, "A 的第一句",
        ts=now - 25 * 3600,
    )
    plugin.store.write_thread_message(
        "thread-exp2", PLATFORM, _umo("200"), _umo("123"), 2, "B 的第二句",
        ts=now - 3600,
    )
    event = _event()
    event.set_extra(main.THREAD_WAKE_EXTRA, "thread-exp2")
    request = FakeRequest("测试人格")
    run(plugin.inject_private_guidance(event, request))
    block = next(
        part["text"]
        for part in request.extra_user_content_parts
        if part["_no_save"] and part["text"].startswith(prompts.THREAD_MARKER)
    )
    assert "对方 → 我：B 的第二句" in block
    assert "我 → 对方：B" not in block


def test_read_thread_exchange_is_removed_before_history_is_saved(tmp_path):
    plugin, _, _ = _plugin(tmp_path)
    run_context, _ = new_run_context(with_tool_scaffold=False)
    begin = skip.mark_begin(run_context)
    event = _event()
    event.set_extra(skip.SKIP_BEGIN, begin)
    run_context.messages.extend([
        StubMessage("assistant", None, tool_calls=[
            {"id": "read-1", "function": {
                "name": "whale_read_thread", "arguments": '{"thread_id": "t"}',
            }},
            {"id": "other-1", "function": {
                "name": "whale_list_actions", "arguments": "{}",
            }},
        ]),
        SimpleNamespace(role="tool", content="对方 → 我：B 的秘密", tool_call_id="read-1"),
        SimpleNamespace(role="tool", content="行动记录", tool_call_id="other-1"),
        StubMessage("assistant", [StubPart("正常回复")]),
    ])
    response = SimpleNamespace(role="assistant", completion_text="正常回复", result_chain=None)

    run(plugin.rewrite_skip_turn(event, run_context, response))

    assert [message.role for message in run_context.messages] == [
        "system", "user", "assistant", "tool", "assistant",
    ]
    assert [call["id"] for call in run_context.messages[2].tool_calls] == ["other-1"]
    assert "B 的秘密" not in "".join(
        message_text(message) for message in run_context.messages
    )
    assert event.get_extra(skip.SUPPRESSED) is None


def test_started_review_that_returns_nothing_does_not_notify_the_source(
    tmp_path, monkeypatch, sleeps
):
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-build", turn=1)

    _review_returning(monkeypatch, None, "")

    run(plugin._review_handoff(handoff))

    assert sleeps == []
    assert star_tools.committed_events == []


def test_review_that_never_ran_does_not_claim_the_target_ignored_it(
    tmp_path, monkeypatch, sleeps
):
    plugin, manager, _ = _plugin(tmp_path)  # 目标没有会话，评估根本不会开始
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-7", turn=1)
    called = []

    async def review(context, handoff, self_id, **kwargs):
        called.append(handoff)
        return None, ""

    monkeypatch.setattr(handoffs, "review", review)
    run(plugin._review_handoff(handoff))

    assert called == []
    assert sleeps == []
    assert star_tools.committed_events == []
    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("200")) == 0


def test_no_reply_notice_is_skipped_while_sleeping(tmp_path, monkeypatch, sleeps):
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-6", turn=1)
    plugin.wake_runtime.sleep(None, platform_id=PLATFORM)
    _skip_review(monkeypatch)

    for _ in range(2):
        run(plugin._review_handoff(handoff))

    # 睡着时提醒不投，但计数保留，醒来后的下一轮还能补通知。
    assert sleeps == [10]
    assert star_tools.committed_events == []
    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("200")) == 2


def test_no_reply_notice_is_skipped_when_the_source_hit_the_send_cap(
    tmp_path, monkeypatch, sleeps
):
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")
    plugin.store.bump_send_streak(PLATFORM, _umo("123"))
    plugin.store.bump_send_streak(PLATFORM, _umo("123"))
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-12", turn=1)
    _skip_review(monkeypatch)

    for _ in range(2):
        run(plugin._review_handoff(handoff))

    assert sleeps == [10]
    assert star_tools.committed_events == []
    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("200")) == 2


def test_no_reply_notice_is_skipped_when_the_target_gets_blocked(
    tmp_path, monkeypatch
):
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-13", turn=1)

    async def blocking_sleep(seconds):
        plugin.store.add_block(PLATFORM, "200", "小林")

    monkeypatch.setattr(main.asyncio, "sleep", blocking_sleep)
    _skip_review(monkeypatch)

    for _ in range(2):
        run(plugin._review_handoff(handoff))

    assert star_tools.committed_events == []
    # 拉黑任一方会清掉相关未回复线，和待交接保持同一语义。
    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("200")) == 0


def test_cancelling_during_the_notice_delay_keeps_the_count(tmp_path, monkeypatch):
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")
    plugin.store.write_thread_message(
        "thread-10", PLATFORM, _umo("123"), _umo("200"), 1, "A 的来意",
    )
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-10", turn=1)
    waiting = asyncio.Event()

    async def hanging_sleep(seconds):
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(main.asyncio, "sleep", hanging_sleep)
    _skip_review(monkeypatch)

    run(plugin._review_handoff(handoff))

    async def scenario():
        task = asyncio.create_task(plugin._review_handoff(handoff))
        await asyncio.wait_for(waiting.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())

    # 取消只让提醒没投出去；未回复计数保留，下一轮还能重试。
    assert star_tools.committed_events == []
    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("200")) == 2
    assert [
        item.content for item in plugin.store.read_thread_messages("thread-10")
    ] == ["A 的来意"]


def test_review_receives_the_thread_history(tmp_path, monkeypatch, sleeps):
    plugin, manager, _ = _plugin(tmp_path)
    _chat(manager, "200")
    plugin.store.write_thread_message(
        "thread-8", PLATFORM, _umo("123"), _umo("200"), 1, "A 的第一句",
    )
    plugin.store.write_thread_message(
        "thread-8", PLATFORM, _umo("200"), _umo("123"), 2, "B 的第一句",
    )
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-8", turn=3)
    captured: dict = {}

    async def review(context, handoff, self_id, **kwargs):
        captured.update(kwargs)
        return None, "aiocqhttp"

    monkeypatch.setattr(handoffs, "review", review)
    run(plugin._review_handoff(handoff))

    block = captured["thread_history"]
    assert block.startswith(prompts.THREAD_MARKER)
    assert "对方 → 我：A 的第一句" in block
    assert "我 → 对方：B 的第一句" in block
    # 没跑出决策时不计未回复，也不打扰来源。
    assert star_tools.committed_events == []
    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("200")) == 0


def test_no_reply_streak_is_tracked_per_line_and_can_be_reset(tmp_path):
    plugin, _, _ = _plugin(tmp_path)

    assert plugin.store.bump_no_reply_streak(
        PLATFORM, _umo("123"), _umo("200"), thread_id="thread-a",
    ) == 1
    assert plugin.store.bump_no_reply_streak(
        PLATFORM, _umo("123"), _umo("200"), thread_id="thread-a",
    ) == 2
    assert plugin.store.bump_no_reply_streak(
        PLATFORM, _umo("123"), _umo("300"),
    ) == 1
    assert plugin.store.bump_no_reply_streak(
        PLATFORM, _umo("200"), _umo("123"),
    ) == 1

    plugin.store.reset_no_reply_streak(PLATFORM, _umo("123"), _umo("200"))

    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("200")) == 0
    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("123"), _umo("300")) == 1
    assert plugin.store.get_no_reply_streak(PLATFORM, _umo("200"), _umo("123")) == 1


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
    assert block.count("我 → 对方：") == 1
    assert block.count("对方 → 我：") == 1
    assert block.index(middle) < block.index(newest)
    assert block.startswith(prompts.THREAD_MARKER)


def test_thread_history_uses_the_explicit_reader():
    block = prompts.thread_history_block(
        [
            _thread_message(1, "200", "B 的回传"),
            _thread_message(2, "123", "A 的续传"),
        ],
        reader_umo=_umo("123"),
    )
    assert "对方 → 我：B 的回传" in block
    assert "我 → 对方：A 的续传" in block


def test_thread_history_block_is_empty_without_messages():
    assert prompts.thread_history_block([]) == ""
    assert prompts.thread_history_block([_thread_message(1, "123", "   ")]) == ""


def test_review_guidance_is_for_an_ordinary_turn():
    guidance = prompts.review_guidance()

    assert "需要时可以先调用工具" in guidance
    assert '{"decision":"send|skip","message":"…","reason":"…"}' in guidance
    assert "reply" not in guidance
    assert "300 字" not in guidance
    assert "唤醒" not in guidance


def test_prepare_review_request_keeps_the_tool_set():
    tools = astrbot_stub.ToolSet(tools=[_tool("memory_read")])
    request = FakeRequest("目标人格", tools)
    handoff = _handoff(handoff_strategy="thread", thread_id="thread-1", turn=2)

    result = handoffs.prepare_review_request(
        request, handoff, thread_history="（本次递话的完整记录）\n内容",
    )

    assert result is None
    # 评估是普通回合：工具集保留，由 filter_review_tools 再收紧。
    assert request.func_tool is tools
    assert json.loads(request.prompt) == {
        "handoff_intent": "来意",
        "handoff_from": handoff.sender_id,
        "handoff_from_name": handoff.peer_name,
    }
    [block] = request.extra_user_content_parts
    assert block["_no_save"] is True and block["text"].startswith("（本次递话的完整记录）")


def test_filter_review_tools_keeps_only_read_only_tools():
    original = astrbot_stub.ToolSet(tools=[
        _tool("memory_read"),
        _tool("whale_handoff_to_chat"),
        _tool("send_message_to_user"),
        _tool("whale_read_thread"),
        _tool("astrbot_file_write_tool"),
        _tool("whale_skip_reply"),
    ])
    request = FakeRequest("目标人格", original)

    handoffs.filter_review_tools(request)

    assert request.func_tool is not original
    assert [tool.name for tool in request.func_tool.tools] == [
        "memory_read", "whale_read_thread",
    ]
    # 不能改到别的请求共用的 ToolSet。
    assert [tool.name for tool in original.tools] == [
        "memory_read",
        "whale_handoff_to_chat",
        "send_message_to_user",
        "whale_read_thread",
        "astrbot_file_write_tool",
        "whale_skip_reply",
    ]


def test_filter_review_tools_leaves_a_missing_tool_set_alone():
    request = FakeRequest("目标人格")

    handoffs.filter_review_tools(request)

    assert request.func_tool is None
