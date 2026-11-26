"""主动消息分段的纯逻辑：拆分、清理与间隔。

规则照抄 AstrBot 4.29.4：

- 拆分与清理：``core/pipeline/result_decorate/stage.py`` 的
  ``_split_text_by_words``（约 104 行）与 ``process`` 里的分段块（约 208 行）；
- 间隔：``core/pipeline/respond/stage.py`` 的 ``_word_cnt`` / ``_calc_comp_interval``
  （约 115 行）与 ``DEFAULT_LOG_BASE``（约 21 行）。

本模块不导入 AstrBot，测试和对照脚本都直接调用这些函数。
"""

from __future__ import annotations

import math
import random
import re
from dataclasses import dataclass
from typing import Any

DEFAULT_REGEX = r".*?[。？！~…]+|.+$"
DEFAULT_SPLIT_WORDS = ["。", "？", "！", "~", "…"]
DEFAULT_WORDS_COUNT_THRESHOLD = 150
DEFAULT_INTERVAL = [1.5, 3.5]
DEFAULT_LOG_BASE = 2.6

# AstrBot 的 result_decorate / respond 阶段都排除这些平台
EXCLUDED_PLATFORMS = frozenset(
    {"qq_official_webhook", "weixin_official_account", "dingtalk"}
)


@dataclass(frozen=True)
class PlannedSend:
    """一次要发出的分段：messages 为工具参数，delay 为发送前的停顿（秒）。"""

    messages: list[dict]
    delay: float


def normalize_settings(raw: Any) -> dict:
    """把 ``platform_settings.segmented_reply`` 整理成固定字段的字典。

    字段名和默认值与 AstrBot 4.29.4 的 ``core/config/default.py`` 一致。
    配置缺项或类型明显不对时退回默认值，避免主动消息因为配置损坏而发不出去。
    """
    if not isinstance(raw, dict):
        raw = {}

    threshold = raw.get("words_count_threshold", DEFAULT_WORDS_COUNT_THRESHOLD)
    try:
        threshold = int(threshold)
    except (TypeError, ValueError):
        threshold = DEFAULT_WORDS_COUNT_THRESHOLD

    split_words = raw.get("split_words", DEFAULT_SPLIT_WORDS)
    if split_words is None:
        split_words = []
    elif not isinstance(split_words, list):
        split_words = list(split_words)

    regex = raw.get("regex", DEFAULT_REGEX)
    if not isinstance(regex, str):
        regex = DEFAULT_REGEX

    cleanup_rule = raw.get("content_cleanup_rule", "")
    if not isinstance(cleanup_rule, str):
        cleanup_rule = ""

    return {
        "enable": bool(raw.get("enable", False)),
        "interval_method": str(raw.get("interval_method", "random")),
        "interval": raw.get("interval", "1.5,3.5"),
        "log_base": raw.get("log_base", DEFAULT_LOG_BASE),
        "words_count_threshold": threshold,
        "split_mode": str(raw.get("split_mode", "regex")),
        "regex": regex,
        "split_words": split_words,
        "content_cleanup_rule": cleanup_rule,
    }


def split_text(text: str, settings: Any) -> list[str]:
    """按 AstrBot 的规则拆分一段纯文本。

    返回清理后的分段列表；文本超过字数阈值、或拆不出内容时返回 ``[text]``，
    与 ``ResultDecorateStage.process`` 对单个 Plain 组件的处理一致。
    """
    normalized = normalize_settings(settings)
    if len(text) > normalized["words_count_threshold"]:
        return [text]

    if normalized["split_mode"] == "words":
        segments = _split_by_words(text, normalized["split_words"])
    else:
        segments = _split_by_regex(text, normalized["regex"])

    if not segments:
        return [text]
    return _clean_segments(segments, normalized["content_cleanup_rule"])


def split_messages(messages: Any, settings: Any) -> list[list[dict]] | None:
    """把 ``send_message_to_user`` 的 messages 参数拆成多段工具参数。

    返回 ``None`` 表示不需要改动、原样发送；返回空列表表示清理规则删掉了
    全部分段，AstrBot 那边会把结果链清空、整条消息都不发，调用方也必须
    照做而不是退回原句；返回非空列表时按列表逐段发送（只剩一段时也只发
    清理后的这一段）。

    - 有任何一个不是纯文本组件时返回 ``None``（有拆不了的组件，不分段）；
    - 分段结果与原文完全一致时返回 ``None``（不需要分段）。
    """
    if not isinstance(messages, list) or not messages:
        return None

    segments: list[str] = []
    changed = False
    for item in messages:
        if not isinstance(item, dict):
            return None
        if str(item.get("type") or "").strip().lower() != "plain":
            return None
        text = str(item.get("text") or "").strip()
        if not text:
            return None
        parts = split_text(text, settings)
        if parts != [text]:
            changed = True
        segments.extend(parts)

    if not changed:
        return None
    return [[{"type": "plain", "text": segment}] for segment in segments]


def full_plain_text(messages: Any) -> str:
    """按 ``MessageChain.get_plain_text()`` 的口径拼出完整文字（空格分隔）。"""
    if not isinstance(messages, list):
        return ""
    texts = [
        str(item.get("text") or "").strip()
        for item in messages
        if isinstance(item, dict)
        and str(item.get("type") or "").strip().lower() == "plain"
    ]
    return " ".join(text for text in texts if text).strip()


def word_count(text: str) -> int:
    """AstrBot 的字数统计：纯 ASCII 按分词，其他按字母数字字符数。"""
    if all(ord(char) < 128 for char in text):
        return len(text.split())
    return len([char for char in text if char.isalnum()])


def resolve_log_base(value: Any) -> float:
    """对数间隔的底数；不可用时退回 AstrBot 的默认值 2.6。"""
    try:
        base = float(value)
    except (TypeError, ValueError):
        return DEFAULT_LOG_BASE
    if not math.isfinite(base) or base <= 1:
        return DEFAULT_LOG_BASE
    return base


def parse_interval(value: Any) -> list[float]:
    """解析 ``1.5,3.5`` 形式的随机间隔；解析失败时退回默认值。"""
    if not isinstance(value, str):
        return list(DEFAULT_INTERVAL)
    try:
        return [float(part) for part in value.replace(" ", "").split(",")]
    except (TypeError, ValueError):
        return list(DEFAULT_INTERVAL)


def calc_interval_seconds(text: str, settings: Any, rng: Any = None) -> float:
    """算出一段文字发送前的停顿，规则同 ``RespondStage._calc_comp_interval``。"""
    normalized = normalize_settings(settings)
    rng = rng if rng is not None else random
    if normalized["interval_method"] == "log":
        base = resolve_log_base(normalized["log_base"])
        interval = math.log(word_count(text) + 1, base)
        return rng.uniform(interval, interval + 0.5)
    interval = parse_interval(normalized["interval"])
    return rng.uniform(interval[0], interval[1])


def plan_sends(messages: Any, settings: Any, rng: Any = None) -> list[PlannedSend] | None:
    """生成分段发送计划；返回 ``None`` 表示按原来的整条参数发送。

    返回空列表表示清理规则删掉了全部分段，照 AstrBot 的行为什么也不发。
    每一段（包括第一段）发送前都停顿一次，与 AstrBot 4.29.4 的
    ``RespondStage.process`` 一致；间隔在真正发送之前算好，配置有问题时
    可以在还没发出任何内容前退回整条发送。
    """
    normalized = normalize_settings(settings)
    if not normalized["enable"]:
        return None
    segments = split_messages(messages, normalized)
    if segments is None:
        return None

    plan: list[PlannedSend] = []
    for segment in segments:
        delay = calc_interval_seconds(segment[0]["text"], normalized, rng)
        plan.append(PlannedSend(messages=segment, delay=delay))
    return plan


def _split_by_words(text: str, split_words: list) -> list[str]:
    """``ResultDecorateStage._split_text_by_words`` 的纯函数版。"""
    if not split_words:
        return [text]
    escaped_words = sorted(
        [re.escape(word) for word in split_words], key=len, reverse=True
    )
    pattern = re.compile(f"(.*?({'|'.join(escaped_words)})|.+$)", re.DOTALL)
    segments = pattern.findall(text)
    result: list[str] = []
    for segment in segments:
        if isinstance(segment, tuple):
            content = segment[0]
            if not isinstance(content, str):
                continue
            for word in split_words:
                if content.endswith(word):
                    content = content[: -len(word)]
                    break
            if content.strip():
                result.append(content)
        elif segment and segment.strip():
            result.append(segment)
    return result if result else [text]


def _split_by_regex(text: str, regex: str) -> list[str]:
    """``ResultDecorateStage.process`` 里的正则分段，含非法正则的兜底。"""
    try:
        return re.findall(regex, text, re.DOTALL | re.MULTILINE)
    except re.error:
        return re.findall(DEFAULT_REGEX, text, re.DOTALL | re.MULTILINE)


def _clean_segments(segments: list, cleanup_rule: str) -> list[str]:
    """逐段套用内容清理正则，再去空白、丢空段。

    清理正则本身非法时跳过清理（与 AstrBot 同一轮里的行为一致）。
    """
    rule = cleanup_rule or None
    cleaned: list[str] = []
    for segment in segments:
        if rule:
            try:
                segment = re.sub(rule, "", segment)
            except re.error:
                rule = None
        segment = segment.strip()
        if segment:
            cleaned.append(segment)
    return cleaned
