"""Remove silent-turn artifacts while retaining the incoming user message."""

from __future__ import annotations

import re
from dataclasses import dataclass

SKIP_FLAG = "_whale_skip"
SKIP_BEGIN = "_whale_skip_begin"
SUPPRESSED = "_whale_suppressed"
SKIP_MARKER = "（这次我选择不回）"
# Match complete stage directions only, including the wording used after repeated skips.
_PLACEHOLDER = re.compile(
    r"[（(]\s*(?:这(?:次|条|轮)\s*)?(?:我\s*)?"
    r"(?:(?:也|还是|仍然|依然|选择|决定)\s*){0,2}不回(?:复)?\s*[。！!]?\s*[）)]"
    r"[。！!]?"
)
# AstrBot 的 abort 收尾固定追加的两条脚手架消息
# （tool_loop_agent_runner.py 的 USER_INTERRUPTION_REQUEST / _MESSAGE）
ABORT_REQUEST = "Stop output."
ABORT_MESSAGE = "Output stopped."

OUTCOME_REWRITTEN = "rewritten"
OUTCOME_UNAVAILABLE = "unavailable"


@dataclass(frozen=True, eq=False)
class SkipBegin:
    """on_agent_begin 时的边界：运行上下文身份、锚点消息与指纹。"""

    run_id: int
    anchor: object | None
    anchor_key: tuple[str, str]
    index: int
    original: tuple = ()


def mark_begin(run_context) -> SkipBegin:
    """记下本轮开始的位置；锚点取最后一次消息（当前用户消息）。"""
    messages = getattr(run_context, "messages", None)
    messages = messages if isinstance(messages, list) else []
    anchor = messages[-1] if messages else None
    return SkipBegin(
        run_id=id(run_context),
        anchor=anchor,
        anchor_key=(str(getattr(anchor, "role", "")), _text_of(anchor)),
        index=len(messages),
        original=tuple(messages),
    )


def apply(run_context, begin) -> str:
    """按回不回的标记改写本轮历史，返回 OUTCOME_* 之一。"""
    messages = getattr(run_context, "messages", None)
    if not isinstance(messages, list) or not isinstance(begin, SkipBegin):
        return OUTCOME_UNAVAILABLE
    if begin.run_id != id(run_context):
        return OUTCOME_UNAVAILABLE
    index = _locate_anchor(messages, begin)
    if index is None:
        # Compression may replace the current user message with a summary.
        # Restore the pre-turn context rather than guessing where old replies end.
        if not begin.original or begin.anchor_key[0] != "user":
            return OUTCOME_UNAVAILABLE
        messages[:] = begin.original
    else:
        del messages[index:]
    return OUTCOME_REWRITTEN


def _locate_anchor(messages: list, begin: SkipBegin) -> int | None:
    """找本轮边界：先按对象身份，压缩重建过就按角色 + 文字指纹。"""
    if begin.anchor is not None:
        for position in range(len(messages) - 1, -1, -1):
            if messages[position] is begin.anchor:
                return position + 1
    if begin.anchor_key[0] or begin.anchor_key[1]:
        for position in range(len(messages) - 1, -1, -1):
            message = messages[position]
            if (
                str(getattr(message, "role", "")),
                _text_of(message),
            ) == begin.anchor_key:
                return position + 1
    return None


def _text_of(message) -> str:
    """取一条消息里的文字，兼容 AstrBot 的 str / 内容块列表两种写法。"""
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "".join(
            text for text in (getattr(part, "text", "") for part in content) if text
        ).strip()
    return ""



def is_placeholder(text: object) -> bool:
    return isinstance(text, str) and bool(_PLACEHOLDER.fullmatch(text.strip()))


def is_placeholder_chain(chain) -> bool:
    parts = getattr(chain, "chain", None)
    return bool(parts) and all(isinstance(getattr(p, "text", None), str) for p in parts) and is_placeholder(
        "".join(p.text for p in parts)
    )


def is_legacy_entry(entry: object) -> bool:
    if not isinstance(entry, dict) or entry.get("role") != "assistant" or entry.get("tool_calls"):
        return False
    content = entry.get("content")
    if isinstance(content, list) and all(
        isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        for part in content
    ):
        content = "".join(part["text"] for part in content)
    return is_placeholder(content)
