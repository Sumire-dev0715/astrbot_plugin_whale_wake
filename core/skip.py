"""不回（PLAN 3.13.6 R5.1、R5.2、R5.4）的运行时改写。

J0 结论（ROUND7-J0-VERIFY.md 问题 1）：工具里置
``event.set_extra("agent_stop_requested", True)`` 结束工具循环；
``on_agent_begin`` 记下本轮开始时的消息位置，``on_agent_done`` 把
``run_context.messages`` 截回这个位置，再追加一条 assistant 消息
“（这次我选择不回）”。这样只调用一次模型、一条消息都不发，历史里留下
用户消息和标记，已经有的历史原样保留。

两处按审查补的：

- 位置不能只记 ``len(messages)``：runner 在 ``on_agent_begin`` 之后马上按
  上下文策略截断/压缩，并把 ``run_context.messages`` 整个换成更短的列表。
  这里改为记住本轮最后一条消息（当前用户消息）的对象与指纹，收尾时按
  对象身份、再按指纹找边界；找不到就不乱截，但会单独清掉 AstrBot abort
  收尾追加的两条脚手架消息并补上「（这次我选择不回）」，免得用户没说过
  的话进历史。
- 模型如果在调用 whale_skip_reply 的同一个响应里带了文字，这段文字会在工具执行
  前先发出去（PLAN 3.13.2 的重跑复核）。这时保留发出的文字，不再追加
  标记；同时把 AstrBot 的 abort 脚手架（Stop output. / Output stopped.）
  和 tool_calls 脚手架去掉，免得下一轮重放用户没发过的消息，也免得
  whale_skip_reply 的 reason 留在历史里。

公开 API 没有导出 ``astrbot.core.agent.message`` 的 Message / TextPart，
这里不 import 非公开模块：新消息用本轮已有消息对象的类构造，形状与
AstrBot 自己追加的 assistant 消息一致。
"""

from __future__ import annotations

from dataclasses import dataclass

SKIP_FLAG = "_whale_skip"
SKIP_BEGIN = "_whale_skip_begin"
SKIP_MARKER = "（这次我选择不回）"
# AstrBot 的 abort 收尾固定追加的两条脚手架消息
# （tool_loop_agent_runner.py 的 USER_INTERRUPTION_REQUEST / _MESSAGE）
ABORT_REQUEST = "Stop output."
ABORT_MESSAGE = "Output stopped."

OUTCOME_REWRITTEN = "rewritten"
OUTCOME_KEPT_TEXT = "kept_text"
OUTCOME_UNAVAILABLE = "unavailable"


@dataclass(frozen=True, eq=False)
class SkipBegin:
    """on_agent_begin 时的边界：运行上下文身份、锚点消息与指纹。"""

    run_id: int
    anchor: object | None
    anchor_key: tuple[str, str]
    index: int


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
        # 锚点被压缩换掉了：不知道本轮从哪里开始，不能乱截旧消息；但
        # AstrBot 已经追加的 abort 脚手架必须清掉，否则用户没说过的话
        # 会进历史，而「这次我选择不回」又没补上。
        return _clean_abort_scaffold(messages)

    tail = list(messages[index:])
    sent_texts = _sent_assistant_texts(tail)
    if sent_texts:
        # 文字已经发出去了：保留文字，去掉 abort 脚手架和 tool_calls
        cleaned = _build_assistant("\n".join(sent_texts), tail)
        if cleaned is None:
            return OUTCOME_UNAVAILABLE
        messages[:] = messages[:index]
        messages.append(cleaned)
        return OUTCOME_KEPT_TEXT

    marker = _build_assistant(SKIP_MARKER, tail or messages)
    if marker is None:
        return OUTCOME_UNAVAILABLE
    messages[:] = messages[:index]
    messages.append(marker)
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


def _dropped_scaffold(tail: list) -> list:
    """去掉 AstrBot abort 收尾追加的“用户打断 / Output stopped.”两条消息。

    只在文字与固定文案都对得上时才去，避免把真实的一问一答误当成脚手架。
    """
    if len(tail) >= 2:
        request, response = tail[-2], tail[-1]
        if (
            getattr(request, "role", "") == "user"
            and _text_of(request) == ABORT_REQUEST
            and getattr(response, "role", "") == "assistant"
            and _text_of(response) == ABORT_MESSAGE
        ):
            return tail[:-2]
    return tail


def _clean_abort_scaffold(messages: list) -> str:
    """锚点找不到时只清理 abort 脚手架并补上标记，不动更早的历史。"""
    cleaned = _dropped_scaffold(messages)
    if len(cleaned) == len(messages):
        # 没有 AstrBot 的脚手架：不乱动历史
        return OUTCOME_UNAVAILABLE
    marker = _build_assistant(SKIP_MARKER, cleaned or messages)
    if marker is None:
        return OUTCOME_UNAVAILABLE
    messages[:] = cleaned
    messages.append(marker)
    return OUTCOME_REWRITTEN


def _sent_assistant_texts(tail: list) -> list[str]:
    """本轮在调用 whale_skip_reply 之前已经说出口的文字。

    AstrBot 在工具执行前就发出了同一个响应里的文字（先 yield llm_result，
    再执行工具），并把这段文字记进 assistant(tool_calls) 消息。工具循环
    结束时 AstrBot 还会在末尾补两条“用户打断”脚手架，它们不算她说过的话。
    """
    texts: list[str] = []
    for message in _dropped_scaffold(tail):
        if getattr(message, "role", "") != "assistant":
            continue
        text = _text_of(message)
        if text:
            texts.append(text)
    return texts


def _build_assistant(text: str, sample: list):
    """用运行时已有消息的类构造一条干净的 assistant 消息。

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
                        content=[type(part)(text=text)],
                    )
                except Exception:  # noqa: BLE001 - 换下一种样本继续试
                    continue
        try:
            return type(message)(role="assistant", content=text)
        except Exception:  # noqa: BLE001 - 不是能当 assistant 用的消息类
            continue
    return None
