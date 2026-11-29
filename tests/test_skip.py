"""不回（PLAN 3.13.6 R5.1、R5.2、R5.4）：不发消息、历史改写、连续两轮之后能回。"""

from __future__ import annotations

import logging
import types

from support import (
    SKIP_REASON_TEXT,
    FakeContext,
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


def test_skip_rewrites_history_to_marker(tmp_path):
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    run_context, begin = new_run_context()
    event.set_extra(skip.SKIP_BEGIN, begin)
    event.set_extra(skip.SKIP_FLAG, True)

    run(plugin.rewrite_skip_turn(event, run_context, None))

    assert [m.role for m in run_context.messages] == ["system", "user", "assistant"]
    marker = run_context.messages[-1]
    assert isinstance(marker.content, list) and len(marker.content) == 1
    assert message_text(marker) == skip.SKIP_MARKER
    # 处理完就清标记，下一轮不会误改历史
    assert event.get_extra(skip.SKIP_FLAG) is False
    assert event.get_extra(skip.SKIP_BEGIN) is None


def test_skip_keeps_text_that_was_already_sent(tmp_path):
    """3.13.2：同一响应里先说了话，保留那段文字，不追加标记，也不留脚手架。"""
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    run_context, begin = new_run_context(sent_text="我已经说出口了")
    event.set_extra(skip.SKIP_BEGIN, begin)
    event.set_extra(skip.SKIP_FLAG, True)

    run(plugin.rewrite_skip_turn(event, run_context, None))

    assert [m.role for m in run_context.messages] == ["system", "user", "assistant"]
    assert message_text(run_context.messages[-1]) == "我已经说出口了"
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

    assert message_text(histories[0].messages[-1]) == skip.SKIP_MARKER
    assert message_text(histories[1].messages[-1]) == skip.SKIP_MARKER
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
    assert skip.SKIP_MARKER in history_text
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

    assert [m.role for m in run_context.messages] == ["system", "user", "assistant"]
    assert run_context.messages[1] is anchor
    assert message_text(run_context.messages[-1]) == skip.SKIP_MARKER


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

    assert [m.role for m in run_context.messages] == ["system", "user", "assistant"]
    assert message_text(run_context.messages[-1]) == skip.SKIP_MARKER


def test_skip_does_not_guess_when_anchor_disappeared(tmp_path):
    """找不到边界就不动历史，免得把旧消息截掉。"""
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    run_context, begin = new_run_context()
    event.set_extra(skip.SKIP_BEGIN, begin)
    event.set_extra(skip.SKIP_FLAG, True)

    run_context.messages = [StubMessage("system", "人设")]
    run(plugin.rewrite_skip_turn(event, run_context, None))

    assert len(run_context.messages) == 1
    assert skip.SKIP_MARKER not in message_text(run_context.messages[0])


def test_load_warns_when_astrbot_switches_are_on(tmp_path, caplog):
    """J0：流式响应或工具状态开着时，「这轮什么都不发」不成立。"""
    plugin = make_plugin(tmp_path)
    plugin.context = FakeContext(
        {
            "provider_settings": {
                "streaming_response": True,
                "show_tool_use_status": True,
            }
        }
    )
    caplog.set_level(logging.WARNING)

    plugin._check_astrbot_switches()

    assert "流式响应" in caplog.text
    assert "工具调用状态" in caplog.text


def test_load_warns_about_webchat_platform(tmp_path, caplog):
    """webchat 会直接发工具状态，whale_skip_reply 在那个平台保证不了完全静默。"""
    plugin = make_plugin(tmp_path)
    plugin.context = FakeContext({"platform": [{"type": "webchat"}]})
    caplog.set_level(logging.WARNING)

    plugin._check_astrbot_switches()

    assert "webchat" in caplog.text

def test_skip_cleans_abort_scaffold_when_anchor_missing(tmp_path):
    """锚点被压缩换掉时不乱截，但 AstrBot 的两条打断脚手架和标记要处理好。"""
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    run_context, begin = new_run_context()
    event.set_extra(skip.SKIP_BEGIN, begin)
    event.set_extra(skip.SKIP_FLAG, True)
    system = run_context.messages[0]
    tool_calls = run_context.messages[2]
    tool = run_context.messages[3]
    # 模拟压缩把当前用户消息也换掉：锚点对象与指纹都不在了
    run_context.messages = [
        system,
        tool_calls,
        tool,
        StubMessage("user", [StubPart("Stop output.")]),
        StubMessage("assistant", [StubPart("Output stopped.")]),
    ]

    run(plugin.rewrite_skip_turn(event, run_context, None))

    assert [m.role for m in run_context.messages] == [
        "system",
        "assistant",
        "tool",
        "assistant",
    ]
    assert message_text(run_context.messages[-1]) == skip.SKIP_MARKER
    texts = "".join(message_text(m) for m in run_context.messages)
    assert "Stop output." not in texts
    assert "Output stopped." not in texts
