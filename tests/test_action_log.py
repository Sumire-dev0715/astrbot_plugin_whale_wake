"""行动记录（PLAN 3.13.6）：只记动作、不记内容，全量保留，wake_log 最多 50 条。"""

from __future__ import annotations

import sqlite3
import time

from support import FakeEvent, StubMessage, StubPart, make_plugin, run, store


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

    run(plugin.wake_skip(event, "今天累了"))
    run(plugin.rewrite_skip_turn(event, run_context, None))
    run(plugin.wake_block(event, "", "骚扰"))
    run(plugin.wake_unblock(event, "123"))

    raw = (plugin.data_dir / "whale_wake.sqlite3").read_bytes()
    assert message_text.encode() not in raw
    assert memory_text.encode() not in raw
    records = plugin.store.query_actions()
    assert [record.action for record in records] == ["unblock", "block", "skip"]
    assert all(record.umo and record.peer_name for record in records)
    assert all(record.ts > 0 for record in records)


def test_actions_are_kept_and_wake_log_caps_at_50(tmp_path):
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
    lines = run(plugin.wake_log(event, "", "", 999)).splitlines()
    assert len(lines) == 50
    assert "人59" in lines[0]  # 从新到旧


def test_wake_log_filters_by_time(tmp_path):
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

    text = run(plugin.wake_log(FakeEvent(), start, end))

    assert "人60" in text
    assert "人0" not in text
    assert "人120" not in text
    assert len(text.splitlines()) == 1


def test_wake_log_date_only_end_includes_whole_day(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin.store.record_action(store.ACTION_UNBLOCK, ts=time.time())
    today = time.strftime("%Y-%m-%d", time.localtime())

    text = run(plugin.wake_log(FakeEvent(), today, today))

    assert "解除拉黑" in text


def test_wake_log_rejects_bad_time_and_empty_range(tmp_path):
    plugin = make_plugin(tmp_path)

    bad = run(plugin.wake_log(FakeEvent(), "昨天", ""))
    assert "看不懂" in bad
    reversed_range = run(plugin.wake_log(FakeEvent(), "2026-11-28", "2026-11-27"))
    assert "晚于" in reversed_range
    empty = run(plugin.wake_log(FakeEvent(), "", ""))
    assert "没有行动记录" in empty


def test_tools_refuse_group_chat(tmp_path):
    plugin = make_plugin(tmp_path)
    group_event = FakeEvent(private=False)

    assert "私聊" in run(plugin.wake_skip(group_event, "x"))
    assert "私聊" in run(plugin.wake_block(group_event, "123", "x"))
    assert "私聊" in run(plugin.wake_unblock(group_event, "123"))
    assert "私聊" in run(plugin.wake_log(group_event))
    assert plugin.store.query_actions() == []
