"""不回（PLAN 3.13.6 R5.1、R5.2、R5.4）：不发消息、历史改写、连续两轮之后能回。"""

from __future__ import annotations

import logging

from support import (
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


def test_wake_skip_sets_stop_flag_and_records_action(tmp_path):
    plugin = make_plugin(tmp_path)
    event = FakeEvent(sender_id="123", name="小林")

    result = run(plugin.wake_skip(event, "今天不想说话"))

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
    """3.13.2 重跑复核：同一个响应里先说了话，历史保留那段文字，不追加标记。"""
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    run_context, begin = new_run_context(sent_text="我已经说出口了")
    event.set_extra(skip.SKIP_BEGIN, begin)
    event.set_extra(skip.SKIP_FLAG, True)

    run(plugin.rewrite_skip_turn(event, run_context, None))

    assert len(run_context.messages) == 6
    texts = "".join(message_text(m) for m in run_context.messages)
    assert "我已经说出口了" in texts
    assert skip.SKIP_MARKER not in texts


def test_two_skips_then_third_round_replies(tmp_path):
    plugin = make_plugin(tmp_path)
    histories = []

    for index, skip_it in enumerate((True, True, False), start=1):
        event = FakeEvent(sender_id="123")
        run_context, begin = new_run_context(with_tool_scaffold=skip_it)
        event.set_extra(skip.SKIP_BEGIN, begin)
        if skip_it:
            run(plugin.wake_skip(event, f"第 {index} 次不回"))
            run(plugin.rewrite_skip_turn(event, run_context, None))
        else:
            run_context.messages.append(
                StubMessage("assistant", [StubPart("这次我在呢")])
            )
            # 没调 wake_skip 时这个钩子什么都不改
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

    run(plugin.wake_skip(event, reason))
    run(plugin.rewrite_skip_turn(event, run_context, None))

    history_text = "".join(message_text(m) for m in run_context.messages)
    assert reason not in history_text
    assert skip.SKIP_MARKER in history_text
    assert plugin.store.query_actions()[0].reason == reason


def test_skip_in_group_is_refused(tmp_path):
    plugin = make_plugin(tmp_path)
    event = FakeEvent(private=False)

    result = run(plugin.wake_skip(event, "不想说"))

    assert "私聊" in result
    assert event.get_extra(skip.SKIP_FLAG) is None
    assert event.get_extra("agent_stop_requested") is None
    assert plugin.store.query_actions() == []


def test_begin_from_another_run_is_ignored(tmp_path):
    plugin = make_plugin(tmp_path)
    event = FakeEvent()
    run_context, _begin = new_run_context()
    event.set_extra(skip.SKIP_BEGIN, (0, 2))  # id 对不上
    event.set_extra(skip.SKIP_FLAG, True)

    run(plugin.rewrite_skip_turn(event, run_context, None))

    # 不能按别的运行上下文的位置乱截
    assert len(run_context.messages) == 6
    assert skip.SKIP_MARKER not in "".join(
        message_text(m) for m in run_context.messages
    )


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
