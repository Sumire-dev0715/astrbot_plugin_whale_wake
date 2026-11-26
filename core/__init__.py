"""鲸醒的纯逻辑：状态库、全局回合锁、不回的历史改写、提示词。

这里不 import AstrBot 的代码，方便单独测试；平台适配在 main.py。
"""

from __future__ import annotations
