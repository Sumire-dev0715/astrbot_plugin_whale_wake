"""门卫与拉黑（PLAN 3.13.6 R5.9）：被拉黑者一律拦下，只有她能解除。"""

from __future__ import annotations

from scripts.astrbot_stub import Filter
from support import FakeEvent, PluginClass, make_plugin, run


def test_gate_registered_as_private_priority_200():
    """J0：必须用 PRIVATE_MESSAGE 监听器 + priority=200，否则指令会先执行。"""
    records = [
        item
        for item in PluginClass.gate_blocked.__astrbot_filters__
        if item["kind"] == "event_message_type"
    ]
    assert len(records) == 1
    assert records[0]["args"] == (Filter.EventMessageType.PRIVATE_MESSAGE,)
    assert records[0]["kwargs"].get("priority") == 200


def test_gate_stops_blocked_private_message(tmp_path):
    plugin = make_plugin(tmp_path)
    owner = FakeEvent(sender_id="123", name="小林")
    run(plugin.wake_block(owner, "", "骚扰"))

    blocked = FakeEvent(sender_id="123", name="小林")
    run(plugin.gate_blocked(blocked))

    assert blocked.is_stopped()
    assert blocked.sent == []


def test_gate_blocks_admin_too(tmp_path):
    plugin = make_plugin(tmp_path)
    run(plugin.wake_block(FakeEvent(sender_id="123"), "", ""))

    blocked_admin = FakeEvent(sender_id="123", admin=True)
    run(plugin.gate_blocked(blocked_admin))

    assert blocked_admin.is_stopped()


def test_gate_leaves_other_people_and_other_platforms(tmp_path):
    plugin = make_plugin(tmp_path)
    run(plugin.wake_block(FakeEvent(platform_id="Bot-A", sender_id="123"), "", ""))

    other_person = FakeEvent(platform_id="Bot-A", sender_id="456")
    run(plugin.gate_blocked(other_person))
    assert not other_person.is_stopped()

    # 拉黑按机器人记，另一个机器人上的同一个 QQ 不受影响
    other_bot = FakeEvent(platform_id="Bot-B", sender_id="123")
    run(plugin.gate_blocked(other_bot))
    assert not other_bot.is_stopped()


def test_gate_passes_group_message(tmp_path):
    plugin = make_plugin(tmp_path)
    run(plugin.wake_block(FakeEvent(sender_id="123"), "", ""))

    group_event = FakeEvent(sender_id="123", private=False)
    run(plugin.gate_blocked(group_event))

    assert not group_event.is_stopped()


def test_gate_passes_own_wake_event(tmp_path):
    """以后唤醒用的合成事件是我们自己投的，不算对方发来的消息。"""
    plugin = make_plugin(tmp_path)
    run(plugin.wake_block(FakeEvent(sender_id="123"), "", ""))

    wake_event = FakeEvent(sender_id="123", message_id="whale-wake:abc")
    run(plugin.gate_blocked(wake_event))

    assert not wake_event.is_stopped()


def test_block_other_qq_by_number(tmp_path):
    plugin = make_plugin(tmp_path)
    owner = FakeEvent(sender_id="999")

    result = run(plugin.wake_block(owner, "123", "不想理"))

    assert "已拉黑" in result
    blocked = FakeEvent(sender_id="123")
    run(plugin.gate_blocked(blocked))
    assert blocked.is_stopped()


def test_block_only_private_and_only_known_targets(tmp_path):
    plugin = make_plugin(tmp_path)
    group_event = FakeEvent(private=False)
    assert "私聊" in run(plugin.wake_block(group_event, "123", ""))

    stranger_name = FakeEvent(sender_id="999", name="小林")
    result = run(plugin.wake_block(stranger_name, "小王", ""))
    assert "只能拉黑" in result
    assert plugin.store.is_blocked("Bot-A", "123") is False


def test_unblock_from_another_session(tmp_path):
    plugin = make_plugin(tmp_path)
    run(plugin.wake_block(FakeEvent(sender_id="123", name="小林"), "", ""))

    elsewhere = FakeEvent(sender_id="999", name="另一个人")
    result = run(plugin.wake_unblock(elsewhere, "123"))

    assert "已解除" in result
    assert plugin.store.is_blocked("Bot-A", "123") is False
    assert [r.action for r in plugin.store.query_actions()] == ["unblock", "block"]
    allowed = FakeEvent(sender_id="123")
    run(plugin.gate_blocked(allowed))
    assert not allowed.is_stopped()


def test_unblock_by_name_from_another_session(tmp_path):
    plugin = make_plugin(tmp_path)
    run(plugin.wake_block(FakeEvent(sender_id="123", name="小林"), "", ""))

    result = run(plugin.wake_unblock(FakeEvent(sender_id="999"), "小林"))

    assert "已解除" in result
    assert plugin.store.is_blocked("Bot-A", "123") is False


def test_unblock_ambiguous_name_asks_for_qq(tmp_path):
    plugin = make_plugin(tmp_path)
    run(plugin.wake_block(FakeEvent(sender_id="123", name="小林"), "", ""))
    run(plugin.wake_block(FakeEvent(sender_id="456", name="小林"), "", ""))

    result = run(plugin.wake_unblock(FakeEvent(sender_id="999"), "小林"))

    assert "不止一个" in result
    assert plugin.store.is_blocked("Bot-A", "123")
    assert plugin.store.is_blocked("Bot-A", "456")


def test_unblock_unknown_person(tmp_path):
    plugin = make_plugin(tmp_path)

    assert "没有这个人" in run(plugin.wake_unblock(FakeEvent(), "456"))
    assert "没有这个人" in run(plugin.wake_unblock(FakeEvent(), "查无此人"))
    assert plugin.store.query_actions() == []


def test_no_unblock_command_in_chat(tmp_path):
    """只有工具能解除，聊天里没有解封指令。"""
    commands = [
        getattr(value, "__astrbot_command__")
        for value in vars(PluginClass).values()
        if getattr(value, "__astrbot_command__", None)
    ]
    assert commands == []
    assert PluginClass.wake_unblock.__astrbot_llm_tool__ == "wake_unblock"
