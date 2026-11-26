"""拆分、清理、间隔的纯函数测试。"""

from __future__ import annotations

import math
import random

import pytest

from support import segmentation


def test_default_regex_splits_chinese_punctuation():
    assert segmentation.split_text("你好。今天天气不错！", {}) == [
        "你好。",
        "今天天气不错！",
    ]


def test_single_segment_returns_original_text():
    assert segmentation.split_text("只有一句。", {}) == ["只有一句。"]


def test_long_text_over_threshold_is_not_split():
    text = "长" * 151
    assert segmentation.split_text(text, {"words_count_threshold": 150}) == [text]


def test_text_exactly_at_threshold_is_split():
    text = "甲" * 74 + "。" + "乙" * 74 + "！"
    assert len(text) == 150
    assert segmentation.split_text(text, {"words_count_threshold": 150}) == [
        "甲" * 74 + "。",
        "乙" * 74 + "！",
    ]


def test_words_mode():
    settings = {"split_mode": "words", "split_words": ["。", "！"]}
    assert segmentation.split_text("一。二！三", settings) == ["一", "二", "三"]


def test_words_mode_without_split_words_returns_text():
    settings = {"split_mode": "words", "split_words": []}
    assert segmentation.split_text("一。二", settings) == ["一。二"]


def test_content_cleanup_rule():
    settings = {"content_cleanup_rule": "[。！]"}
    assert segmentation.split_text("你好。今天！", settings) == ["你好", "今天"]


def test_invalid_regex_falls_back_to_default():
    assert segmentation.split_text("你好。再见！", {"regex": "(["}) == [
        "你好。",
        "再见！",
    ]


def test_invalid_cleanup_rule_is_skipped():
    assert segmentation.split_text("你好。再见！", {"content_cleanup_rule": "(["}) == [
        "你好。",
        "再见！",
    ]


def test_emoji_is_kept_in_segments():
    assert segmentation.split_text("开心😊。难过😢！", {}) == [
        "开心😊。",
        "难过😢！",
    ]


def test_mixed_language_and_newline():
    assert segmentation.split_text("我今天 run 了 5km。\n累！", {}) == [
        "我今天 run 了 5km。",
        "累！",
    ]


def test_whitespace_is_stripped_from_segments():
    assert segmentation.split_text("  你好。 再见！  ", {}) == ["你好。", "再见！"]


def test_split_messages_rejects_non_plain_component():
    messages = [
        {"type": "plain", "text": "一。二！"},
        {"type": "image", "path": "/tmp/x.png"},
    ]
    assert segmentation.split_messages(messages, {}) is None


def test_split_messages_rejects_less_than_two_segments():
    messages = [{"type": "plain", "text": "只有一句。"}]
    assert segmentation.split_messages(messages, {}) is None


def test_split_messages_handles_multiple_plain_items():
    messages = [
        {"type": "plain", "text": "一。二！"},
        {"type": "plain", "text": "三。四？"},
    ]
    assert segmentation.split_messages(messages, {}) == [
        [{"type": "plain", "text": "一。"}],
        [{"type": "plain", "text": "二！"}],
        [{"type": "plain", "text": "三。"}],
        [{"type": "plain", "text": "四？"}],
    ]


def test_split_messages_rejects_empty_plain_text():
    messages = [{"type": "plain", "text": "   "}]
    assert segmentation.split_messages(messages, {}) is None


def test_cleanup_removing_every_segment_returns_empty_list():
    # AstrBot 的 result chain 会被清空、整条不发；这里必须保住"发了零段"，
    # 不能让调用方把未清理的原句当成"不需要分段"发出去。
    settings = {"enable": True, "content_cleanup_rule": ".*"}
    assert segmentation.split_text("你好。", settings) == []
    messages = [{"type": "plain", "text": "你好。"}]
    assert segmentation.split_messages(messages, settings) == []
    assert segmentation.plan_sends(messages, settings) == []


def test_cleanup_leaving_one_segment_returns_cleaned_text():
    settings = {"enable": True, "content_cleanup_rule": "SECRET"}
    messages = [{"type": "plain", "text": "你好。SECRET"}]
    assert segmentation.split_messages(messages, settings) == [
        [{"type": "plain", "text": "你好。"}]
    ]
    plan = segmentation.plan_sends(messages, settings)
    assert plan is not None and len(plan) == 1
    assert plan[0].messages == [{"type": "plain", "text": "你好。"}]


def test_no_cleanup_change_still_returns_none():
    messages = [{"type": "plain", "text": "只有一句。"}]
    assert segmentation.split_messages(messages, {}) is None
    assert segmentation.plan_sends(messages, {}) is None


def test_plan_sends_disabled():
    messages = [{"type": "plain", "text": "一。二！"}]
    assert segmentation.plan_sends(messages, {"enable": False}) is None


def test_plan_sends_random_delays_are_between_configured_values():
    messages = [{"type": "plain", "text": "一。二！三？"}]
    settings = {
        "enable": True,
        "interval_method": "random",
        "interval": "1.5,3.5",
    }
    plan = segmentation.plan_sends(messages, settings, random.Random(7))
    assert plan is not None
    assert len(plan) == 3
    # 第一段之前也停顿，和 AstrBot 4.29.4 的 RespondStage 一致
    for item in plan:
        assert 1.5 <= item.delay <= 3.5


def test_plan_sends_log_delays_follow_word_count():
    messages = [{"type": "plain", "text": "你好。世界！"}]
    settings = {
        "enable": True,
        "interval_method": "log",
        "log_base": 2.6,
    }
    plan = segmentation.plan_sends(messages, settings, random.Random(1))
    assert plan is not None
    for item in plan:
        expected = math.log(segmentation.word_count(item.messages[0]["text"]) + 1, 2.6)
        assert expected <= item.delay <= expected + 0.5


def test_calc_interval_uses_fixed_random_interval():
    settings = {"interval_method": "random", "interval": "2,2"}
    assert segmentation.calc_interval_seconds("随便", settings) == 2.0


def test_word_count_ascii_uses_split():
    assert segmentation.word_count("hello world") == 2


def test_word_count_non_ascii_counts_alnum():
    assert segmentation.word_count("你好，world！") == 7


def test_word_count_emoji_is_zero():
    assert segmentation.word_count("😊😊") == 0


def test_parse_interval_falls_back_on_garbage():
    assert segmentation.parse_interval("不是数字") == segmentation.DEFAULT_INTERVAL


def test_parse_interval_keeps_values():
    assert segmentation.parse_interval("1.5, 3.5") == [1.5, 3.5]


@pytest.mark.parametrize("value", [None, "abc", 1, float("nan"), float("inf")])
def test_resolve_log_base_rejects_unusable_values(value):
    assert segmentation.resolve_log_base(value) == 2.6


def test_full_plain_text_joins_with_space():
    messages = [
        {"type": "plain", "text": " 第一段。 "},
        {"type": "plain", "text": "第二段！"},
    ]
    assert segmentation.full_plain_text(messages) == "第一段。 第二段！"


def test_full_plain_text_ignores_non_plain():
    messages = [
        {"type": "plain", "text": "第一段。"},
        {"type": "image", "path": "/tmp/x.png"},
    ]
    assert segmentation.full_plain_text(messages) == "第一段。"
