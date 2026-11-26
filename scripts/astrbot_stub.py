"""测量脚本与测试用的 AstrBot 4.29.4 最小替身。

只补插件导入与实例化用到的公开接口：Star / StarTools / Context、事件基类
和 filter 装饰器。装饰器会把注册信息记在函数上，测试据此检查钩子类型与
优先级。这个模块只在测试和 scripts/prompt_sizes.py 里安装，不参与插件
运行时的任何逻辑。
"""

from __future__ import annotations

import importlib
import importlib.machinery
import importlib.util
import logging
import sys
import tempfile
import types
from pathlib import Path

# 插件在测试进程里的包名；与仓库目录解耦，main.py 的相对导入照常工作。
PLUGIN_PACKAGE = "whale_wake_under_test"

_installed = False


class Filter:
    """@filter 装饰器替身，把注册信息记到函数上供测试检查。"""

    class PermissionType:
        ADMIN = "admin"

    class EventMessageType:
        GROUP_MESSAGE = "group"
        PRIVATE_MESSAGE = "private"
        OTHER_MESSAGE = "other"
        ALL = "all"

    @staticmethod
    def _mark(func, kind: str, args: tuple, kwargs: dict):
        records = list(getattr(func, "__astrbot_filters__", []))
        records.append({"kind": kind, "args": args, "kwargs": dict(kwargs)})
        func.__astrbot_filters__ = records
        return func

    def llm_tool(self, name: str | None = None, **kwargs):
        def decorator(func):
            func.__astrbot_llm_tool__ = name or func.__name__
            return self._mark(func, "llm_tool", (), {"name": name, **kwargs})

        return decorator

    def on_llm_request(self, **kwargs):
        return lambda func: self._mark(func, "on_llm_request", (), kwargs)

    def on_llm_response(self, **kwargs):
        return lambda func: self._mark(func, "on_llm_response", (), kwargs)

    def on_agent_begin(self, **kwargs):
        return lambda func: self._mark(func, "on_agent_begin", (), kwargs)

    def on_agent_done(self, **kwargs):
        return lambda func: self._mark(func, "on_agent_done", (), kwargs)

    def on_waiting_llm_request(self, **kwargs):
        return lambda func: self._mark(func, "on_waiting_llm_request", (), kwargs)

    def after_message_sent(self, **kwargs):
        return lambda func: self._mark(func, "after_message_sent", (), kwargs)

    def event_message_type(self, event_message_type, **kwargs):
        return lambda func: self._mark(
            func, "event_message_type", (event_message_type,), kwargs
        )

    def permission_type(self, permission, **kwargs):
        return lambda func: self._mark(func, "permission_type", (permission,), kwargs)

    def command(self, name: str, **kwargs):
        def decorator(func):
            func.__astrbot_command__ = name
            return self._mark(func, "command", (name,), kwargs)

        return decorator


def _build_modules() -> None:
    astrbot = sys.modules.get("astrbot")
    if astrbot is None:
        astrbot = types.ModuleType("astrbot")
        sys.modules["astrbot"] = astrbot

    api = sys.modules.get("astrbot.api")
    if api is None:
        api = types.ModuleType("astrbot.api")
        sys.modules["astrbot.api"] = api
    astrbot.api = api
    if not hasattr(api, "logger"):
        test_logger = logging.getLogger("whale_wake_test")
        test_logger.addHandler(logging.NullHandler())
        test_logger.setLevel(logging.DEBUG)
        api.logger = test_logger
    if not hasattr(api, "AstrBotConfig"):
        api.AstrBotConfig = dict

    event_mod = sys.modules.get("astrbot.api.event")
    if event_mod is None:
        event_mod = types.ModuleType("astrbot.api.event")
        sys.modules["astrbot.api.event"] = event_mod

    class AstrMessageEvent:
        pass

    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.filter = Filter()
    api.event = event_mod

    provider_mod = sys.modules.get("astrbot.api.provider")
    if provider_mod is None:
        provider_mod = types.ModuleType("astrbot.api.provider")
        sys.modules["astrbot.api.provider"] = provider_mod
    if not hasattr(provider_mod, "LLMResponse"):
        provider_mod.LLMResponse = type("LLMResponse", (), {})
    if not hasattr(provider_mod, "ProviderRequest"):
        provider_mod.ProviderRequest = type("ProviderRequest", (), {})
    api.provider = provider_mod

    star_mod = sys.modules.get("astrbot.api.star")
    if star_mod is None:
        star_mod = types.ModuleType("astrbot.api.star")
        sys.modules["astrbot.api.star"] = star_mod

    class Star:
        def __init__(self, context=None, config=None):
            self.context = context
            self.config = config
            self.logger = logging.getLogger("whale_wake_test")

    class Context:
        pass

    class StarTools:
        @staticmethod
        def get_data_dir(plugin_name: str | None = None) -> Path:
            return Path(tempfile.mkdtemp(prefix="whale_wake_test_data_"))

    star_mod.Star = Star
    star_mod.Context = Context
    star_mod.StarTools = StarTools
    api.star = star_mod


def install() -> None:
    """安装替身模块；重复调用无副作用。"""
    global _installed
    if _installed:
        return
    _build_modules()
    _installed = True


def load_plugin(root: Path):
    """按包名导入仓库里的插件，返回 (main 模块, 插件类)。"""
    install()
    if PLUGIN_PACKAGE not in sys.modules:
        spec = importlib.machinery.ModuleSpec(PLUGIN_PACKAGE, None, is_package=True)
        package = importlib.util.module_from_spec(spec)
        package.__path__ = [str(root)]
        sys.modules[PLUGIN_PACKAGE] = package
    module = importlib.import_module(f"{PLUGIN_PACKAGE}.main")
    return module, module.WhaleWakePlugin


def import_core(name: str):
    """导入插件包里的 core 模块（测试用）。"""
    install()
    return importlib.import_module(f"{PLUGIN_PACKAGE}.core.{name}")
