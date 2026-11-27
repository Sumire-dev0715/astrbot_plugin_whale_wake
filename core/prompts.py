"""鲸醒给聊天模型的固定说明与近况块（PLAN 3.13.6）。

提示词、工具说明与近况块合计不超过 1200 字（PLAN 3.13.1），由
``scripts/prompt_sizes.py`` 检查。近况块每轮都变，作为本轮用户消息的
``_no_save`` 附加内容放在召回块的位置：不进历史、不被压缩（同 3.13.4）。
"""

from __future__ import annotations

# on_llm_request 可能对同一个请求被调用两次，用这个标记避免重复追加
MARKER = "[鲸醒]"
# 近况块的开头；main.py 按它去重，prompt_sizes 按它算最坏体积
RECENT_MARKER = "[鲸醒近况]"

_GUIDANCE = """[鲸醒] 私聊里你能决定回不回、睡不睡、拉黑谁。
- 不回：wake_skip，reason 只进行动记录；别同时说话，这轮不发。
- 拉黑/解除：wake_block / wake_unblock。
- 睡/约醒/取消：wake_sleep / wake_later / wake_cancel。
- 回顾：wake_log；主动发：wake_send，只能发私聊过的人，对方没回最多 2 条。
群聊里不生效。"""


def guidance() -> str:
    """私聊系统提示词里追加的鲸醒说明。"""
    return _GUIDANCE


def recent_block(status: str, lines: list[str]) -> str:
    """拼出「醒着/睡着、挂着几个唤醒 + 最近 5 条行动」的近况块。

    ``status`` 形如「睡着，挂着 2 个唤醒」；``lines`` 是已经截断好的
    行动摘要。最多显示 5 条，长度因此有固定上限。
    """
    head = f"{RECENT_MARKER}现在{status}。"
    shown = [str(line) for line in lines[:5] if str(line).strip()]
    if not shown:
        return head + "最近没有行动记录。"
    return head + "最近：" + "；".join(shown)
