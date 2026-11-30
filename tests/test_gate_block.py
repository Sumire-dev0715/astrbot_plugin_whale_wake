"""门卫与拉黑（PLAN 3.13.6 R5.9）：被拉黑者一律拦下，只有她能解除。"""

from __future__ import annotations

import logging
import sys

from scripts.astrbot_stub import Filter
from support import (
    FakeContext,
    FakeEvent,
    FakeRequest,
    PluginClass,
    make_plugin,
    prompts,
    run,
    star_tools,
    wake,
    wake_event,
)


def test_gate_registered_private_above_core_empty_mention():
    """门卫要比 AstrBot 的空 mention 处理器（maxsize - 1）和指令都早。

    J0 的 priority=200 只能压过指令；只发一个唤醒前缀时，内置的
    handle_empty_mention 在 200 之前 yield ProviderRequest 并跑模型，
    所以门卫必须排到 maxsize。
    """
    records = [
        item
        for item in PluginClass.gate_blocked.__astrbot_filters__
        if item["kind"] == "event_message_type"
    ]
    assert len(records) == 1
    assert records[0]["args"] == (Filter.EventMessageType.PRIVATE_MESSAGE,)
    assert records[0]["kwargs"].get("priority") == sys.maxsize


def test_gate_stops_blocked_private_message(tmp_path):
    plugin = make_plugin(tmp_path)
    owner = FakeEvent(sender_id="123", name="小林")
    run(plugin.whale_block_contact(owner, "", "骚扰"))

    blocked = FakeEvent(sender_id="123", name="小林")
    run(plugin.gate_blocked(blocked))

    assert blocked.is_stopped()
    assert blocked.sent == []


def test_gate_blocks_admin_too(tmp_path):
    plugin = make_plugin(tmp_path)
    run(plugin.whale_block_contact(FakeEvent(sender_id="123"), "", ""))

    blocked_admin = FakeEvent(sender_id="123", admin=True)
    run(plugin.gate_blocked(blocked_admin))

    assert blocked_admin.is_stopped()


def test_gate_blocks_blocked_admin_wake_command(tmp_path):
    """被拉黑的管理员发 /wake 也停在门卫，不唤醒她（J0 问题 5）。"""
    plugin = make_plugin(tmp_path)
    run(plugin.whale_start_sleep(FakeEvent(sender_id="999"), ""))
    run(plugin.whale_block_contact(FakeEvent(sender_id="123"), "", ""))

    admin = FakeEvent(sender_id="123", admin=True, message_str="/wake")
    run(plugin.gate_blocked(admin))

    assert admin.is_stopped()
    assert plugin.wake_runtime.is_sleeping() is True
    assert plugin.store.list_unread() == []  # 拉黑的人不记未读


def test_gate_leaves_other_people_and_other_platforms(tmp_path):
    plugin = make_plugin(tmp_path)
    run(plugin.whale_block_contact(FakeEvent(platform_id="Bot-A", sender_id="123"), "", ""))

    other_person = FakeEvent(platform_id="Bot-A", sender_id="456")
    run(plugin.gate_blocked(other_person))
    assert not other_person.is_stopped()

    # 拉黑按机器人记，另一个机器人上的同一个 QQ 不受影响
    other_bot = FakeEvent(platform_id="Bot-B", sender_id="123")
    run(plugin.gate_blocked(other_bot))
    assert not other_bot.is_stopped()


def test_gate_passes_group_message(tmp_path):
    plugin = make_plugin(tmp_path)
    run(plugin.whale_block_contact(FakeEvent(sender_id="123"), "", ""))

    group_event = FakeEvent(sender_id="123", private=False)
    run(plugin.gate_blocked(group_event))

    assert not group_event.is_stopped()


def test_gate_stops_own_wake_event_for_blocked_person(tmp_path):
    """已排好的合成唤醒也要查黑名单：投递之后被拉黑的人不能再得到一轮。"""
    plugin = make_plugin(tmp_path)
    run(plugin.whale_block_contact(FakeEvent(sender_id="123"), "", ""))
    run(
        plugin._commit_wake_round(
            wake.WakeRound(
                "Bot-A",
                "Bot-A:FriendMessage:123",
                "123",
                "小林",
                "（系统提醒）测试",
            )
        )
    )
    synthetic = wake_event(star_tools.committed_events[0])

    run(plugin.gate_blocked(synthetic))

    assert synthetic.is_stopped()


def test_gate_blocks_forged_wake_message_id(tmp_path):
    """webchat/OpenAPI 的 message_id 由客户端给，伪造前缀不能绕过门卫。"""
    plugin = make_plugin(tmp_path)
    run(plugin.whale_block_contact(FakeEvent(sender_id="123"), "", ""))

    forged = FakeEvent(sender_id="123", message_id="whale-wake:deadbeef")
    run(plugin.gate_blocked(forged))

    assert forged.is_stopped()


def test_sleeping_gate_does_not_trust_forged_wake_message_id(tmp_path):
    plugin = make_plugin(tmp_path)
    run(plugin.whale_start_sleep(FakeEvent(sender_id="999"), ""))

    forged = FakeEvent(
        sender_id="123",
        message_id="whale-wake:deadbeef",
        message_str="这条要补进历史",
    )
    run(plugin.gate_blocked(forged))

    assert forged.is_stopped()
    assert plugin.store.list_unread()[0].count == 1
    history = plugin.context.conversation_manager.history(
        forged.unified_msg_origin
    )
    assert history == [
        {
            "role": "user",
            "content": [{"type": "text", "text": "这条要补进历史"}],
        }
    ]


def test_block_other_qq_by_number(tmp_path):
    plugin = make_plugin(tmp_path)
    owner = FakeEvent(sender_id="999")

    result = run(plugin.whale_block_contact(owner, "123", "不想理"))

    assert "已拉黑" in result
    blocked = FakeEvent(sender_id="123")
    run(plugin.gate_blocked(blocked))
    assert blocked.is_stopped()


def test_block_only_private_and_only_known_targets(tmp_path):
    plugin = make_plugin(tmp_path)
    group_event = FakeEvent(private=False)
    assert "私聊" in run(plugin.whale_block_contact(group_event, "123", ""))

    stranger_name = FakeEvent(sender_id="999", name="小林")
    result = run(plugin.whale_block_contact(stranger_name, "小王", ""))
    assert "只能拉黑" in result
    assert plugin.store.is_blocked("Bot-A", "123") is False


def test_unblock_from_another_session(tmp_path):
    plugin = make_plugin(tmp_path)
    run(plugin.whale_block_contact(FakeEvent(sender_id="123", name="小林"), "", ""))

    elsewhere = FakeEvent(sender_id="999", name="另一个人")
    result = run(plugin.whale_unblock_contact(elsewhere, "123"))

    assert "已解除" in result
    assert plugin.store.is_blocked("Bot-A", "123") is False
    assert [r.action for r in plugin.store.query_actions()] == ["unblock", "block"]
    allowed = FakeEvent(sender_id="123")
    run(plugin.gate_blocked(allowed))
    assert not allowed.is_stopped()


def test_unblock_by_name_from_another_session(tmp_path):
    plugin = make_plugin(tmp_path)
    run(plugin.whale_block_contact(FakeEvent(sender_id="123", name="小林"), "", ""))

    result = run(plugin.whale_unblock_contact(FakeEvent(sender_id="999"), "小林"))

    assert "已解除" in result
    assert plugin.store.is_blocked("Bot-A", "123") is False


def test_unblock_ambiguous_name_asks_for_qq(tmp_path):
    plugin = make_plugin(tmp_path)
    run(plugin.whale_block_contact(FakeEvent(sender_id="123", name="小林"), "", ""))
    run(plugin.whale_block_contact(FakeEvent(sender_id="456", name="小林"), "", ""))

    result = run(plugin.whale_unblock_contact(FakeEvent(sender_id="999"), "小林"))

    assert "不止一个" in result
    assert plugin.store.is_blocked("Bot-A", "123")
    assert plugin.store.is_blocked("Bot-A", "456")


def test_unblock_unknown_person(tmp_path):
    plugin = make_plugin(tmp_path)

    assert "没有这个人" in run(plugin.whale_unblock_contact(FakeEvent(), "456"))
    assert "没有这个人" in run(plugin.whale_unblock_contact(FakeEvent(), "查无此人"))
    assert plugin.store.query_actions() == []


def test_no_unblock_command_in_chat(tmp_path):
    """只有工具能解除，聊天里没有解封指令。"""
    commands = [
        getattr(value, "__astrbot_command__")
        for value in vars(PluginClass).values()
        if getattr(value, "__astrbot_command__", None)
    ]
    assert commands == []
    assert PluginClass.whale_unblock_contact.__astrbot_llm_tool__ == "whale_unblock_contact"


def test_blocked_message_does_not_reach_command_handler(tmp_path):
    """AstrBot 在每个 handler 前检查 is_stopped；门卫停掉后指令不会执行。"""
    plugin = make_plugin(tmp_path)
    run(plugin.whale_block_contact(FakeEvent(sender_id="123"), "", "骚扰"))
    calls: list[str] = []

    async def command_handler():
        calls.append("command")

    async def dispatch(event):
        for step in (plugin.gate_blocked, command_handler):
            if event.is_stopped():
                break
            if step is command_handler:
                await step()
            else:
                await step(event)

    blocked = FakeEvent(sender_id="123")
    run(dispatch(blocked))
    assert blocked.is_stopped()
    assert calls == []

    allowed = FakeEvent(sender_id="456")
    run(dispatch(allowed))
    assert not allowed.is_stopped()
    assert calls == ["command"]


def test_gate_fails_open_when_blacklist_cannot_be_read(tmp_path, caplog):
    plugin = make_plugin(tmp_path)
    event = FakeEvent(sender_id="123")

    def boom(*args, **kwargs):
        raise RuntimeError("database is locked")

    plugin.store.is_blocked = boom
    caplog.set_level(logging.WARNING)

    run(plugin.gate_blocked(event))

    assert not event.is_stopped()  # 状态库坏了也不能把消息丢掉
    assert "黑名单" in caplog.text


def test_cron_events_are_not_handled_or_recorded(tmp_path):
    """cron 合成事件虽然也算私聊，但鲸醒一律放行、不记账。"""
    plugin = make_plugin(tmp_path)
    cron = FakeEvent(platform_name="cron", private=True)

    assert "cron" in run(plugin.whale_skip_reply(cron, "x"))
    assert "cron" in run(plugin.whale_block_contact(cron, "123", "x"))
    assert "cron" in run(plugin.whale_unblock_contact(cron, "123"))
    assert "cron" in run(plugin.whale_list_actions(cron))
    assert "cron" in run(plugin.whale_start_sleep(cron, ""))
    assert "cron" in run(plugin.whale_schedule_wakeup(cron, minutes=5))
    assert "cron" in run(plugin.whale_cancel_wakeup(cron, 1))
    assert plugin.store.query_actions() == []
    assert plugin.store.list_pending() == []
    assert plugin.store.is_blocked("Bot-A", "123") is False

    # 被拉黑的人由 cron 代跑时，门卫也放行
    run(plugin.whale_block_contact(FakeEvent(sender_id="123"), "", ""))
    cron_blocked = FakeEvent(platform_name="cron", sender_id="123")
    run(plugin.gate_blocked(cron_blocked))
    assert not cron_blocked.is_stopped()


def test_numeric_targets_do_not_raise(tmp_path):
    plugin = make_plugin(tmp_path)
    owner = FakeEvent(sender_id="999", name="当前人")

    assert "已拉黑" in run(plugin.whale_block_contact(owner, 123, ""))
    assert plugin.store.is_blocked("Bot-A", "123")
    assert "已解除" in run(plugin.whale_unblock_contact(owner, 123))
    assert plugin.store.is_blocked("Bot-A", "123") is False


def test_blocking_admin_logs_warning(tmp_path, caplog):
    """拉黑管理员要留一条 warning，部署前能看到；管理页另有解封逃生口。"""
    plugin = make_plugin(tmp_path)
    plugin.context = FakeContext({"admins_id": ["123"]})
    caplog.set_level(logging.WARNING)

    assert "已拉黑" in run(plugin.whale_block_contact(FakeEvent(sender_id="123"), "", ""))

    assert "管理员" in caplog.text


def test_llm_request_rechecks_block_after_queue(tmp_path):
    """消息在全局队列里等过之后被拉黑：进模型前再查一次，不能照常回复。"""
    plugin = make_plugin(tmp_path)
    event = FakeEvent(sender_id="123", message_str="排队时被拉黑")
    run(plugin.gate_blocked(event))
    assert not event.is_stopped()

    run(plugin.whale_block_contact(FakeEvent(sender_id="999"), "123", "排队期间拉黑"))
    request = FakeRequest("")

    run(plugin.inject_private_guidance(event, request))

    assert event.is_stopped()
    assert prompts.guidance() not in request.system_prompt
    assert request.extra_user_content_parts == []
