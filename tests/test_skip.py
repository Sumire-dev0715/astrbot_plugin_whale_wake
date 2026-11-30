"""不回（PLAN 3.13.6 R5.1、R5.2、R5.4）：不发消息、历史改写、连续两轮之后能回。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import types

from support import (
    SKIP_REASON_TEXT,
    FakeRequest,
    FakeEvent,
    StubMessage,
    StubPart,
    make_plugin,
    message_text,
    new_run_context,
    run,
    skip,
)


def test_whale_skip_reply_sets_stop_flag_and_records_action(tmp_path):
    plugin = make_plugin(tmp_path)
    event = FakeEvent(sender_id="123", name="小林")

    result = run(plugin.whale_skip_reply(event, "今天不想说话"))

    assert "已记录" in result
    assert event.get_extra("agent_stop_requested") is True
    assert event.get_extra(skip.SKIP_FLAG) is True
    assert event.sent == []  # 这轮什么都没发
    records = plugin.store.query_actions()
    assert len(records) == 1
    assert records[0].action == "skip"
    assert records[0].reason == "今天不想说话"
    assert records[0].peer_name == "小林"
    assert records[0].umo == event.unified_msg_origin


def test_skip_preserves_only_user_message(tmp_path):
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    run_context, begin = new_run_context()
    event.set_extra(skip.SKIP_BEGIN, begin)
    event.set_extra(skip.SKIP_FLAG, True)

    run(plugin.rewrite_skip_turn(event, run_context, None))

    assert [m.role for m in run_context.messages] == ["system", "user"]
    assert message_text(run_context.messages[-1]) == "你好"
    assert event.get_extra(skip.SUPPRESSED) is True
    # 处理完就清标记，下一轮不会误改历史
    assert event.get_extra(skip.SKIP_FLAG) is False
    assert event.get_extra(skip.SKIP_BEGIN) is None


def test_skip_discards_draft_text(tmp_path):
    """同一响应里带了草稿和工具调用，草稿和工具调用都不进历史。"""
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    run_context, begin = new_run_context(sent_text="我已经说出口了")
    event.set_extra(skip.SKIP_BEGIN, begin)
    event.set_extra(skip.SKIP_FLAG, True)

    run(plugin.rewrite_skip_turn(event, run_context, None))

    assert [m.role for m in run_context.messages] == ["system", "user"]
    assert message_text(run_context.messages[-1]) == "你好"
    texts = "".join(message_text(m) for m in run_context.messages)
    assert skip.SKIP_MARKER not in texts
    assert "Stop output." not in texts
    assert "Output stopped." not in texts
    # tool_calls 脚手架（带 whale_skip_reply 的 reason）也不能留在历史里
    assert all(not getattr(m, "tool_calls", None) for m in run_context.messages)
    assert all(
        SKIP_REASON_TEXT not in str(getattr(m, "tool_calls", None))
        for m in run_context.messages
    )


def test_two_skips_then_third_round_replies(tmp_path):
    plugin = make_plugin(tmp_path)
    histories = []

    for index, skip_it in enumerate((True, True, False), start=1):
        event = FakeEvent(sender_id="123")
        run_context, begin = new_run_context(with_tool_scaffold=skip_it)
        event.set_extra(skip.SKIP_BEGIN, begin)
        if skip_it:
            run(plugin.whale_skip_reply(event, f"第 {index} 次不回"))
            run(plugin.rewrite_skip_turn(event, run_context, None))
        else:
            run_context.messages.append(
                StubMessage("assistant", [StubPart("这次我在呢")])
            )
            # 没调 whale_skip_reply 时这个钩子什么都不改
            run(plugin.rewrite_skip_turn(event, run_context, None))
        histories.append(run_context)

    assert message_text(histories[0].messages[-1]) == "你好"
    assert message_text(histories[1].messages[-1]) == "你好"
    assert message_text(histories[2].messages[-1]) == "这次我在呢"
    assert skip.SKIP_MARKER not in "".join(
        message_text(m) for m in histories[2].messages
    )
    assert len(plugin.store.query_actions()) == 2


def test_skip_reason_only_goes_to_action_log(tmp_path):
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    reason = "因为对方说了 AAA 这句话"
    run_context, begin = new_run_context()
    event.set_extra(skip.SKIP_BEGIN, begin)

    run(plugin.whale_skip_reply(event, reason))
    run(plugin.rewrite_skip_turn(event, run_context, None))

    history_text = "".join(message_text(m) for m in run_context.messages)
    assert reason not in history_text
    assert skip.SKIP_MARKER not in history_text
    assert plugin.store.query_actions()[0].reason == reason


def test_skip_in_group_is_refused(tmp_path):
    plugin = make_plugin(tmp_path)
    event = FakeEvent(private=False)

    result = run(plugin.whale_skip_reply(event, "不想说"))

    assert "私聊" in result
    assert event.get_extra(skip.SKIP_FLAG) is None
    assert event.get_extra("agent_stop_requested") is None
    assert plugin.store.query_actions() == []


def test_begin_from_another_run_is_ignored(tmp_path):
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    run_context, _begin = new_run_context()
    event.set_extra(
        skip.SKIP_BEGIN,
        skip.SkipBegin(run_id=0, anchor=None, anchor_key=("", ""), index=2),
    )
    event.set_extra(skip.SKIP_FLAG, True)

    run(plugin.rewrite_skip_turn(event, run_context, None))

    # 不能按别的运行上下文的位置乱截
    assert len(run_context.messages) == 6
    assert skip.SKIP_MARKER not in "".join(
        message_text(m) for m in run_context.messages
    )


def test_skip_finds_anchor_after_context_compression(tmp_path):
    """on_agent_begin 后 AstrBot 会整段替换 messages；按当前用户消息重新定位。"""
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    system = StubMessage("system", "人设")
    old_user = StubMessage("user", [StubPart("旧消息")])
    old_reply = StubMessage("assistant", [StubPart("旧回复")])
    anchor = StubMessage("user", [StubPart("这条要回")])
    run_context = types.SimpleNamespace(
        messages=[system, old_user, old_reply, anchor]
    )
    begin = skip.mark_begin(run_context)
    event.set_extra(skip.SKIP_BEGIN, begin)
    event.set_extra(skip.SKIP_FLAG, True)

    # 模拟按轮截断：只留 system 和同一个当前用户消息对象
    run_context.messages = [
        system,
        anchor,
        StubMessage("assistant", None, tool_calls=[{"id": "call-1"}]),
        StubMessage("tool", "（工具结果）"),
        StubMessage("user", [StubPart("Stop output.")]),
        StubMessage("assistant", [StubPart("Output stopped.")]),
    ]
    run(plugin.rewrite_skip_turn(event, run_context, None))

    assert [m.role for m in run_context.messages] == ["system", "user"]
    assert run_context.messages[1] is anchor
    assert message_text(run_context.messages[-1]) == "这条要回"


def test_skip_finds_anchor_by_fingerprint_when_object_replaced(tmp_path):
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    system = StubMessage("system", "人设")
    run_context = types.SimpleNamespace(
        messages=[system, StubMessage("user", [StubPart("这条要回")])]
    )
    begin = skip.mark_begin(run_context)
    event.set_extra(skip.SKIP_BEGIN, begin)
    event.set_extra(skip.SKIP_FLAG, True)

    # 压缩器重建了消息对象：身份对不上，但角色 + 文字一致
    run_context.messages = [
        system,
        StubMessage("user", [StubPart("这条要回")]),
        StubMessage("assistant", None, tool_calls=[{"id": "call-1"}]),
        StubMessage("tool", "（工具结果）"),
        StubMessage("user", [StubPart("Stop output.")]),
        StubMessage("assistant", [StubPart("Output stopped.")]),
    ]
    run(plugin.rewrite_skip_turn(event, run_context, None))

    assert [m.role for m in run_context.messages] == ["system", "user"]
    assert message_text(run_context.messages[-1]) == "这条要回"


def test_skip_restores_current_user_when_compression_replaces_anchor(tmp_path):
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    context, begin = new_run_context()
    event.set_extra(skip.SKIP_BEGIN, begin)
    event.set_extra(skip.SKIP_FLAG, True)
    context.messages = [StubMessage("system", "压缩替换了原来的消息")]
    run(plugin.rewrite_skip_turn(event, context, None))
    assert [m.role for m in context.messages] == ["system", "user"]
    assert message_text(context.messages[-1]) == "你好"


@pytest.mark.parametrize("marker", [
    "（不回）", "（这条我选择不回）", "（这次我选择不回）",
    "（这次也不回）", "（这次我也不回复。）", " (这轮还是不回) ",
])
def test_model_output_of_standalone_placeholder_is_silent(tmp_path, marker):
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    context, begin = new_run_context(with_tool_scaffold=False)
    event.set_extra(skip.SKIP_BEGIN, begin)
    context.messages.append(StubMessage("assistant", marker))
    response = SimpleNamespace(role="assistant", completion_text=marker)
    run(plugin.rewrite_skip_turn(event, context, response))
    assert event.get_extra(skip.SUPPRESSED)
    assert response.completion_text == "" and response.result_chain is None
    assert [m.role for m in context.messages] == ["system", "user"]
    assert plugin.store.query_actions()[0].action == "skip"


def test_legacy_assistant_placeholders_are_removed_from_model_context(tmp_path):
    plugin = make_plugin(tmp_path)
    request = FakeRequest()
    request.contexts = [
        {"role": "assistant", "content": [{"type": "text", "text": "（不回）"}]},
        {"role": "assistant", "content": "（这次也不回）"},
        {"role": "assistant", "content": "是说（这次也不回）吗？"},
        {"role": "user", "content": "（不回）"},
    ]
    run(plugin.inject_private_guidance(FakeEvent(), request))
    assert [entry["role"] for entry in request.contexts] == ["assistant", "user"]
