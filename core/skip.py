"""不回（PLAN 3.13.6 R5.1、R5.2、R5.4）的运行时改写。

J0 结论（ROUND7-J0-VERIFY.md 问题 1）：工具里置
``event.set_extra("agent_stop_requested", True)`` 结束工具循环；
``on_agent_begin`` 记下本轮开始时的消息位置，``on_agent_done`` 把
``run_context.messages`` 截回这个位置，再追加一条 assistant 消息
“（这次我选择不回）”。这样只调用一次模型、一条消息都不发，历史里留下
用户消息和标记，已经有的历史原样保留。

模型如果在调用 wake_skip 的同一个响应里带了文字，那段文字会在工具执行
前先发出去（PLAN 3.13.2 的重跑复核）。这时保留 AstrBot 记下的历史，不再
追加标记，免得历史与实际不符。

公开 API 没有导出 ``astrbot.core.agent.message`` 的 Message / TextPart，
这里不 import 非公开模块：标记消息用本轮已有消息对象的类构造，形状与
AstrBot 自己追加的 assistant 消息一致。
"""

from __future__ import annotations

SKIP_FLAG = "_whale_skip"
SKIP_BEGIN = "_whale_skip_begin"
SKIP_MARKER = "（这次我选择不回）"

OUTCOME_REWRITTEN = "rewritten"
OUTCOME_KEPT_TEXT = "kept_text"
OUTCOME_UNAVAILABLE = "unavailable"


def mark_begin(run_context) -> tuple[int, int]:
    """记下本轮开始的位置：运行上下文身份与消息条数。"""
    return id(run_context), len(run_context.messages)


def apply(run_context, begin) -> str:
    """按回不回的标记改写本轮历史，返回 OUTCOME_* 之一。"""
    messages = getattr(run_context, "messages", None)
    if not isinstance(messages, list):
        return OUTCOME_UNAVAILABLE
    if not isinstance(begin, tuple) or len(begin) != 2:
        return OUTCOME_UNAVAILABLE
    run_id, index = begin
    if run_id != id(run_context):
        return OUTCOME_UNAVAILABLE
    if not isinstance(index, int) or index < 0 or index > len(messages):
        return OUTCOME_UNAVAILABLE

    tail = list(messages[index:])
    if _assistant_text_sent(tail):
        return OUTCOME_KEPT_TEXT
    marker = _build_marker(tail or messages)
    if marker is None:
        return OUTCOME_UNAVAILABLE
    messages[:] = messages[:index]
    messages.append(marker)
    return OUTCOME_REWRITTEN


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


def _assistant_text_sent(tail: list) -> bool:
    """本轮在调用 wake_skip 之前是否已经说过话。

    AstrBot 在工具执行前就发出了同一个响应里的文字（先 yield llm_result，
    再执行工具），并把这段文字记进 assistant(tool_calls) 消息。工具循环
    结束时 AstrBot 还会在末尾补两条“用户打断”脚手架（Stop output. /
    Output stopped.），它们不算她说过的话，先去掉再看。
    """
    body = tail
    if len(body) >= 2:
        roles = [getattr(message, "role", "") for message in body[-2:]]
        if roles == ["user", "assistant"]:
            body = body[:-2]
    return any(
        getattr(message, "role", "") == "assistant" and _text_of(message)
        for message in body
    )


def _build_marker(sample: list):
    """用运行时已有消息的类构造一条 assistant 标记消息。

    优先复用内容块（TextPart）的类，让新消息与正常 assistant 历史同形；
    拿不到内容块时退回字符串 content。
    """
    for message in reversed(sample):
        content = getattr(message, "content", None)
        if isinstance(content, list):
            for part in content:
                if not isinstance(getattr(part, "text", None), str):
                    continue
                try:
                    return type(message)(
                        role="assistant",
                        content=[type(part)(text=SKIP_MARKER)],
                    )
                except Exception:  # noqa: BLE001 - 换下一种样本继续试
                    continue
        try:
            return type(message)(role="assistant", content=SKIP_MARKER)
        except Exception:  # noqa: BLE001 - 不是能当 assistant 用的消息类
            continue
    return None
