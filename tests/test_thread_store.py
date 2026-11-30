"""递话线程、行动记录清理与旧睡眠迁移标记（PLAN 3.14）。

全部用临时目录里的合成数据，不碰真实状态库。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from support import make_plugin, run, store, wake

PLATFORM = "Bot-A"
SOURCE = f"{PLATFORM}:FriendMessage:111"
TARGET = f"{PLATFORM}:FriendMessage:222"


def _state(tmp_path):
    state = store.StateStore(tmp_path / "state.sqlite3")
    state.init()
    return state


def _write(state, thread_id, turn, content, *, ts, source=SOURCE, target=TARGET):
    return state.write_thread_message(
        thread_id, PLATFORM, source, target, turn, content, ts=ts
    )


def test_thread_messages_write_and_read_in_turn_order(tmp_path):
    state = _state(tmp_path)
    now = 1_800_000_000.0
    second = _write(state, "thread-1", 2, "第二句", ts=now + 1, source=TARGET, target=SOURCE)
    first = _write(state, "thread-1", 1, "第一句", ts=now)
    _write(state, "thread-2", 1, "别的线程", ts=now)

    assert first and second and first != second
    messages = state.read_thread_messages("thread-1")
    assert [(item.turn, item.content, item.source_umo, item.target_umo) for item in messages] == [
        (1, "第一句", SOURCE, TARGET),
        (2, "第二句", TARGET, SOURCE),
    ]
    assert all(
        item.expires_at == item.ts + store.THREAD_TTL_SECONDS for item in messages
    )
    assert state.read_thread_messages("没有这条线程") == []


def test_count_thread_turns_counts_both_directions(tmp_path):
    state = _state(tmp_path)
    assert state.count_thread_turns("thread-1") == 0

    for turn in range(1, 4):
        source, target = (SOURCE, TARGET) if turn % 2 else (TARGET, SOURCE)
        _write(state, "thread-1", turn, str(turn), ts=1_000 + turn, source=source, target=target)
    _write(state, "thread-2", 1, "另一条", ts=2_000)

    assert state.count_thread_turns("thread-1") == 3
    assert state.count_thread_turns("thread-2") == 1


def test_prune_thread_messages_removes_only_expired(tmp_path):
    state = _state(tmp_path)
    now = 1_800_000_000.0
    _write(state, "expired", 1, "已经到期", ts=now - store.THREAD_TTL_SECONDS)
    _write(state, "alive", 1, "还没到期", ts=now - 1)

    assert state.prune_thread_messages(now) == 1
    assert state.read_thread_messages("expired") == []
    assert [item.content for item in state.read_thread_messages("alive")] == ["还没到期"]


def test_handoff_prune_also_removes_expired_thread_messages(tmp_path):
    state = _state(tmp_path)
    now = time.time()
    _write(state, "expired", 1, "已经到期", ts=now - store.THREAD_TTL_SECONDS - 1)
    _write(state, "alive", 1, "还没到期", ts=now)

    # claim_handoffs 会先调 _prune_handoffs
    assert state.claim_handoffs(PLATFORM, TARGET) == ("", [])
    assert state.read_thread_messages("expired") == []
    assert len(state.read_thread_messages("alive")) == 1


def _legacy_sleep_state(tmp_path):
    state = store.StateStore(tmp_path / "whale_wake.sqlite3")
    state.init()
    state.set_meta("sleeping", "1")
    state.set_meta("sleep_platform", "Bot-A")
    state.set_meta("sleep_until", repr(1_000_120.0))
    return state


def test_legacy_sleep_migration_is_skipped_when_marker_exists(tmp_path):
    state = _legacy_sleep_state(tmp_path)
    state.set_meta(wake.META_LEGACY_SLEEP_MIGRATED, "1")

    plugin = make_plugin(tmp_path)

    assert plugin.store.get_meta(wake.META_LEGACY_SLEEP_MIGRATED) == "1"
    assert plugin.store.get_meta("sleeping") == "1"
    assert plugin.store.get_meta(f"{wake.SLEEPING_PREFIX}Bot-A") == ""
    assert plugin.wake_runtime.is_sleeping("Bot-A") is False


def test_legacy_sleep_migration_runs_and_writes_marker(tmp_path):
    state = _legacy_sleep_state(tmp_path)
    assert state.get_meta(wake.META_LEGACY_SLEEP_MIGRATED) == ""

    plugin = make_plugin(tmp_path)

    assert plugin.store.get_meta(wake.META_LEGACY_SLEEP_MIGRATED) == "1"
    assert plugin.store.get_meta("sleeping") == ""
    assert plugin.store.get_meta(f"{wake.SLEEPING_PREFIX}Bot-A") == "1"
    assert plugin.wake_runtime.is_sleeping("Bot-A") is True


def test_clean_database_is_marked_as_migrated(tmp_path):
    # 没有旧键时也算处理完成，之后每次加载不用再查一遍
    plugin = make_plugin(tmp_path)
    assert plugin.store.get_meta(wake.META_LEGACY_SLEEP_MIGRATED) == "1"


def test_purge_old_actions_keeps_everything_when_forever(tmp_path):
    state = _state(tmp_path)
    state.record_action(store.ACTION_SKIP, ts=1_000_000.0, umo=SOURCE)

    assert run(state.purge_old_actions(0)) == 0
    assert run(state.purge_old_actions(-1)) == 0
    assert [record.action for record in state.query_actions()] == [store.ACTION_SKIP]


def test_purge_old_actions_removes_only_records_older_than_limit(tmp_path):
    state = _state(tmp_path)
    now = time.time()
    state.record_action(store.ACTION_SKIP, ts=now - 400 * 24 * 60 * 60, umo=SOURCE)
    fresh = state.record_action(store.ACTION_BLOCK, ts=now - 10 * 24 * 60 * 60, umo=SOURCE)

    assert run(state.purge_old_actions(365)) == 1
    assert [record.id for record in state.query_actions()] == [fresh]


def test_config_readers_use_defaults_and_clamp_out_of_range():
    assert store.read_max_handoff_turns({}) == store.DEFAULT_MAX_HANDOFF_TURNS
    assert store.read_max_handoff_turns({"max_handoff_turns": 0}) == 1
    assert store.read_max_handoff_turns({"max_handoff_turns": 99}) == 20
    assert store.read_max_handoff_turns({"max_handoff_turns": "看不懂"}) == 10

    assert (
        store.read_thread_reply_delay_seconds({})
        == store.DEFAULT_THREAD_REPLY_DELAY_SECONDS
    )
    assert store.read_thread_reply_delay_seconds({"thread_reply_delay_seconds": -5}) == 0
    assert store.read_thread_reply_delay_seconds({"thread_reply_delay_seconds": 500}) == 120

    assert store.read_action_keep_days({}) == store.DEFAULT_ACTION_KEEP_DAYS
    assert store.read_action_keep_days({"action_keep_days": 0}) == 0
    assert store.read_action_keep_days({"action_keep_days": -3}) == 0


def test_config_readers_accept_the_wake_group():
    config = {
        "wake": {
            "max_handoff_turns": 5,
            "thread_reply_delay_seconds": 0,
            "action_keep_days": 30,
        }
    }
    assert store.read_max_handoff_turns(config) == 5
    assert store.read_thread_reply_delay_seconds(config) == 0
    assert store.read_action_keep_days(config) == 30


def test_conf_schema_declares_new_options():
    schema = json.loads(
        (Path(__file__).resolve().parent.parent / "_conf_schema.json").read_text("utf-8")
    )
    items = schema["wake"]["items"]
    assert items["max_handoff_turns"]["default"] == store.DEFAULT_MAX_HANDOFF_TURNS
    assert items["max_handoff_turns"]["slider"] == {"min": 1, "max": 20, "step": 1}
    assert (
        items["thread_reply_delay_seconds"]["default"]
        == store.DEFAULT_THREAD_REPLY_DELAY_SECONDS
    )
    assert items["thread_reply_delay_seconds"]["slider"] == {
        "min": 0,
        "max": 120,
        "step": 1,
    }
    assert items["action_keep_days"]["default"] == store.DEFAULT_ACTION_KEEP_DAYS
