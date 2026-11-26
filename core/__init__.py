"""鲸醒的逻辑：状态库、全局回合锁、不回的历史改写、睡眠与唤醒、提示词。

除了 ``core/session_lock.py`` 里按 J0 结论包的唯一一处非公开
``session_lock_manager``，这里不 import AstrBot 的代码，方便单独测试；
平台适配、钩子与工具在 main.py。
"""

from __future__ import annotations
