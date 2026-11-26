"""鲸醒给聊天模型的固定说明（PLAN 3.13.6）。

提示词与工具说明合计不超过 1200 字（PLAN 3.13.1），由
``scripts/prompt_sizes.py`` 检查。发给别的私聊的工具由后面一项补充；这里
只写现在已经生效的行为，免得模型被不存在的工具误导。
"""

from __future__ import annotations

# on_llm_request 可能对同一个请求被调用两次，用这个标记避免重复追加
MARKER = "[鲸醒]"

_GUIDANCE = """[鲸醒] 你在私聊里可以自己决定回不回、睡不睡、拉黑谁。
- 这轮不想说话时调用 wake_skip，把原因写进 reason；调用时不要同时说话，这一轮不会发出任何消息，下一条消息照常处理。
- 不想再理某个人时调用 wake_block，target 填当前会话里的人名或 QQ 号；只有你能解除，用 wake_unblock，在别的会话里也可以按名字或 QQ 号解除。
- 想睡一会儿用 wake_sleep，约自己醒来用 wake_later，取消用 wake_cancel。
- 想回顾自己做过什么时调用 wake_log。
这些记录只写动作，不写消息内容。群聊里这些工具不生效。"""


def guidance() -> str:
    """私聊系统提示词里追加的鲸醒说明。"""
    return _GUIDANCE
