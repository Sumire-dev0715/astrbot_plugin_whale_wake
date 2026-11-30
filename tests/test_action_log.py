"""行动记录（PLAN 3.13.6）：只记动作、不记内容，全量保留，whale_list_actions 最多 50 条。"""

from __future__ import annotations

import logging
import sqlite3
import time

import pytest

from support import FakeClock, FakeEvent, StubMessage, StubPart, make_plugin, run, store


def _count_rows(plugin) -> int:
    conn = sqlite3.connect(plugin.data_dir / "whale_wake.sqlite3")
    try:
        return int(conn.execute("SELECT COUNT(*) FROM actions").fetchone()[0])
    finally:
        conn.close()


def test_schema_covers_all_state_and_version(tmp_path):
    plugin = make_plugin(tmp_path)
    conn = sqlite3.connect(plugin.data_dir / "whale_wake.sqlite3")
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        version = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()[0]
        columns = {
            table: {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            for table in ("pending_wakes", "unread", "send_streaks", "blocks")
        }
    finally:
        conn.close()
    assert {
        "meta",
        "actions",
        "pending_wakes",
        "unread",
        "blocks",
        "send_streaks",
    } <= tables
    assert version == str(store.SCHEMA_VERSION)
    # 后面两项（睡眠/唤醒、发给别的私聊）要用的列先留好
    assert {
        "platform_id",
        "umo",
        "kind",
        "due_at",
        "window_end",
        "repeat_total",
        "repeat_done",
        "note",
        "created_at",
    } <= columns["pending_wakes"]
    assert {
        "platform_id",
        "umo",
        "peer_name",
        "count",
        "first_at",
        "last_at",
    } <= columns["unread"]
    assert {"platform_id", "umo", "streak", "last_sent_at"} <= columns[
        "send_streaks"
    ]
    assert {"platform_id", "sender_id", "peer_name", "reason", "created_at"} <= (
        columns["blocks"]
    )


def test_actions_table_has_no_content_columns(tmp_path):
    plugin = make_plugin(tmp_path)
    conn = sqlite3.connect(plugin.data_dir / "whale_wake.sqlite3")
    try:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(actions)")]
    finally:
        conn.close()
    assert set(columns) == {
        "id",
        "ts",
        "action",
        "platform_id",
        "umo",
        "peer_name",
        "target",
        "reason",
    }


def test_action_log_has_no_message_or_memory_content(tmp_path):
    import types

    from support import skip

    plugin = make_plugin(tmp_path)
    message_text = "这条消息正文不该进状态库-AAAA"
    memory_text = "这段记忆正文不该进状态库-BBBB"
    event = FakeEvent(sender_id="123", name="小林")
    # 合成一轮：消息正文只存在于本轮运行上下文里
    run_context = types.SimpleNamespace(
        messages=[StubMessage("user", [StubPart(message_text)])]
    )
    event.set_extra(skip.SKIP_BEGIN, skip.mark_begin(run_context))

    run(plugin.whale_skip_reply(event, "今天累了"))
    run(plugin.rewrite_skip_turn(event, run_context, None))
    run(plugin.whale_block_contact(event, "", "骚扰"))
    run(plugin.whale_unblock_contact(event, "123", reason="给对方一次机会"))

    raw = (plugin.data_dir / "whale_wake.sqlite3").read_bytes()
    assert message_text.encode() not in raw
    assert memory_text.encode() not in raw
    records = plugin.store.query_actions()
    assert [(record.action, record.reason) for record in records] == [
        ("unblock", "给对方一次机会"), ("block", "骚扰"), ("skip", "今天累了"),
    ]
    assert all(record.umo and record.peer_name for record in records)
    assert all(record.ts > 0 for record in records)


def test_reason_is_bounded_and_kept_on_one_line(tmp_path):
    plugin = make_plugin(tmp_path)
    reason = "  需要\n\t稍等\x00\u202e\ud800 [标记] <结束>  " + "字" * 300
    expected_prefix = "需要 稍等 ［标记］ ＜结束＞ "
    event = FakeEvent()

    assert "已拉黑" in run(plugin.whale_block_contact(event, reason=reason))

    record = plugin.store.query_actions()[0]
    assert record.reason.startswith(expected_prefix)
    assert record.reason[len(expected_prefix):] == "字" * (
        store.MAX_ACTION_REASON_CHARS - len(expected_prefix)
    )
    assert plugin.store.get_block(event.get_platform_id(), event.get_sender_id()).reason == record.reason
    assert store.format_action_reason(None) == ""


def test_wakeup_tools_log_reasons_and_keep_time_summaries(tmp_path):
    plugin = make_plugin(tmp_path)
    clock = FakeClock(1_800_000_000)
    plugin.wake_runtime.clock = clock
    event = FakeEvent()
    note = "仅在唤醒时使用的提醒正文"

    assert "已经过了" in run(plugin.whale_start_sleep(event, str(int(clock() - 60)), "忽略"))
    assert "睡下了" in run(plugin.whale_start_sleep(event, reason="休息"))
    assert "醒来时间已更新" in run(plugin.whale_start_sleep(event, str(int(clock() + 120))))
    assert "只能给一个" in run(plugin.whale_schedule_wakeup(event, at="明天", minutes=1))
    assert "约好了" in run(plugin.whale_schedule_wakeup(event, minutes=5, note=note, reason="稍后再看"))
    pending = plugin.store.list_pending()[0]
    assert pending.note == note
    assert "没有这个" in run(plugin.whale_cancel_wakeup(FakeEvent(platform_id="Bot-B"), pending.id))
    assert "已取消" in run(plugin.whale_cancel_wakeup(event, pending.id, "计划有变"))
    assert "没有这个" in run(plugin.whale_cancel_wakeup(event, pending.id, "忽略"))

    records = plugin.store.query_actions()
    assert [(record.action, record.reason) for record in records] == [
        ("wake_cancel", "计划有变"),
        ("wake_later", f"约在 {store.format_ts(clock() + 300)}；稍后再看"),
        ("sleep", f"睡到 {store.format_ts(clock() + 120)}"),
        ("sleep", "等叫醒；休息"),
    ]
    assert records[0].target == records[1].target == str(pending.id)
    assert all(note not in store.format_action(record) for record in records)


def test_actions_are_kept_and_whale_list_actions_caps_at_50(tmp_path):
    plugin = make_plugin(tmp_path)
    base = 1_700_000_000.0
    for index in range(60):
        plugin.store.record_action(
            store.ACTION_SKIP,
            ts=base + index,
            platform_id="Bot-A",
            umo=f"Bot-A:FriendMessage:{index}",
            peer_name=f"人{index}",
        )

    assert _count_rows(plugin) == 60  # 全量保留，没有自动清理
    assert len(plugin.store.query_actions()) == store.DEFAULT_LOG_LIMIT
    assert len(plugin.store.query_actions(limit=999)) == store.MAX_LOG_LIMIT

    event = FakeEvent()
    lines = run(plugin.whale_list_actions(event, "", "", 999)).splitlines()
    assert len(lines) == 50
    assert "人59" in lines[0]  # 从新到旧


def test_whale_list_actions_filters_by_time(tmp_path):
    plugin = make_plugin(tmp_path)
    base = 1_700_000_000.0
    for offset in (0, 60, 120):
        plugin.store.record_action(
            store.ACTION_BLOCK,
            ts=base + offset,
            platform_id="Bot-A",
            umo="Bot-A:FriendMessage:1",
            peer_name=f"人{offset}",
        )
    start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(base + 30))
    end = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(base + 90))

    text = run(plugin.whale_list_actions(FakeEvent(), start, end))

    assert "人60" in text
    assert "人0" not in text
    assert "人120" not in text
    assert len(text.splitlines()) == 1


def test_whale_list_actions_date_only_end_includes_whole_day(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin.store.record_action(
        store.ACTION_UNBLOCK, ts=time.time(), platform_id="Bot-A"
    )
    today = time.strftime("%Y-%m-%d", time.localtime())

    text = run(plugin.whale_list_actions(FakeEvent(), today, today))

    assert "解除拉黑" in text


def test_whale_list_actions_records_only_valid_queries(tmp_path):
    plugin = make_plugin(tmp_path)

    event = FakeEvent()
    bad = run(plugin.whale_list_actions(event, "昨天", ""))
    assert "看不懂" in bad
    reversed_range = run(plugin.whale_list_actions(event, "2026-11-28", "2026-11-27"))
    assert "晚于" in reversed_range
    assert plugin.store.query_actions() == []

    empty = run(plugin.whale_list_actions(event, reason="回看近况"))
    assert "没有行动记录" in empty
    record, = plugin.store.query_actions()
    assert (record.action, record.reason) == ("list_actions", "回看近况")
    assert (record.platform_id, record.umo) == (event.get_platform_id(), event.unified_msg_origin)

    plugin.store.record_action(
        store.ACTION_HANDOFF_QUEUED, platform_id=event.get_platform_id(), target="200"
    )
    past = run(plugin.whale_list_actions(event, end="2000-01-01", reason="再次查询"))
    assert "没有行动记录" in past
    handoff, = plugin.store.query_actions(action=store.ACTION_HANDOFF_QUEUED)
    assert run(plugin.whale_list_actions(event, limit=1)) == store.format_action(handoff)
    assert len(plugin.store.query_actions(action=store.ACTION_LIST_ACTIONS)) == 3


def test_tools_refuse_group_chat(tmp_path):
    plugin = make_plugin(tmp_path)
    group_event = FakeEvent(private=False)

    assert "私聊" in run(plugin.whale_skip_reply(group_event, "x"))
    assert "私聊" in run(plugin.whale_block_contact(group_event, "123", "x"))
    assert "私聊" in run(plugin.whale_unblock_contact(group_event, "123"))
    assert "私聊" in run(plugin.whale_handoff_to_chat(group_event, "123", "你好"))
    assert "私聊" in run(plugin.whale_list_actions(group_event))
    assert "私聊" in run(plugin.whale_start_sleep(group_event, ""))
    assert "私聊" in run(plugin.whale_schedule_wakeup(group_event, minutes=5))
    assert "私聊" in run(plugin.whale_cancel_wakeup(group_event, 1))
    assert plugin.store.query_actions() == []
    assert plugin.store.list_pending() == []


def test_block_and_unblock_actions_name_the_blocked_person(tmp_path):
    """按 QQ 拉黑别人时，行动记录不能把当前对话者写成被拉黑对象。"""
    plugin = make_plugin(tmp_path)
    current = FakeEvent(sender_id="999", name="当前人")
    run(plugin.whale_block_contact(current, "123", "骚扰"))
    run(plugin.whale_unblock_contact(current, "123"))

    records = plugin.store.query_actions()
    assert [record.action for record in records] == ["unblock", "block"]
    for record in records:
        assert record.target == "123"
        assert record.peer_name == ""  # 只在别的会话按 QQ 操作，不知道对方名字
    assert "当前人" not in {record.peer_name for record in records}


def test_unblock_action_uses_stored_blocked_name(tmp_path):
    plugin = make_plugin(tmp_path)
    run(plugin.whale_block_contact(FakeEvent(sender_id="123", name="小林"), "", ""))
    run(plugin.whale_unblock_contact(FakeEvent(sender_id="999", name="另一个人"), "小林"))

    unblock = plugin.store.query_actions()[0]
    assert unblock.action == "unblock"
    assert unblock.peer_name == "小林"
    assert unblock.target == "123"


def test_numeric_time_arguments(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin.store.record_action(
        store.ACTION_SKIP,
        ts=1_700_000_050.0,
        platform_id="Bot-A",
        umo="Bot-A:FriendMessage:1",
        peer_name="甲",
    )

    text = run(plugin.whale_list_actions(FakeEvent(), 1_700_000_000, 1_700_000_100))

    assert "甲" in text
    assert store.parse_time(1_700_000_000) == 1_700_000_000.0


def test_action_log_failures_do_not_break_the_turn(tmp_path, caplog):
    plugin = make_plugin(tmp_path)
    event = FakeEvent()

    def boom(*args, **kwargs):
        raise RuntimeError("database is locked")

    plugin.store.record_action = boom
    caplog.set_level(logging.WARNING)

    assert "已记录" in run(plugin.whale_skip_reply(event, "x"))
    assert event.get_extra("agent_stop_requested") is True
    assert "行动记录写入失败" in caplog.text

    plugin.store.query_actions = boom
    assert "读不出来" in run(plugin.whale_list_actions(event))

    plugin.store.add_block = boom
    assert "写不进去" in run(plugin.whale_block_contact(event, "", ""))


def test_schema_version_mismatch_keeps_data(tmp_path):
    """版本对不上时拒绝加载，但不改库、不删行动记录。"""
    plugin = make_plugin(tmp_path)
    plugin.store.record_action(
        store.ACTION_SKIP, ts=time.time(), umo="Bot-A:FriendMessage:1", peer_name="甲"
    )
    db_path = plugin.data_dir / "whale_wake.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(RuntimeError) as excinfo:
        store.StateStore(db_path).init()
    assert "备份" in str(excinfo.value)

    conn = sqlite3.connect(db_path)
    try:
        count = conn.execute("SELECT COUNT(*) FROM actions").fetchone()[0]
        version = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 1
    assert version == "99"


def test_whale_list_actions_only_shows_current_platform(tmp_path):
    """whale_list_actions 只返回当前机器人的记录，别把另一台机器人的联系人与原因带进来。"""
    plugin = make_plugin(tmp_path)
    base = 1_700_000_000.0
    plugin.store.record_action(
        store.ACTION_BLOCK,
        ts=base,
        platform_id="Bot-A",
        umo="Bot-A:FriendMessage:1",
        peer_name="甲",
        target="1",
        reason="甲的原因",
    )
    plugin.store.record_action(
        store.ACTION_BLOCK,
        ts=base + 1,
        platform_id="Bot-B",
        umo="Bot-B:FriendMessage:2",
        peer_name="乙",
        target="2",
        reason="乙的原因",
    )

    text = run(plugin.whale_list_actions(FakeEvent(platform_id="Bot-A")))

    assert "甲" in text and "甲的原因" in text
    assert "乙" not in text and "乙的原因" not in text
