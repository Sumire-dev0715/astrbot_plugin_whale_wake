"""测量脚本与测试用的 AstrBot 4.29.4 最小替身。

只补插件导入与实例化用到的接口：Star / StarTools / Context、事件基类、
filter 装饰器、公开的消息组件与平台类型，以及 J0 允许的那一处非公开
``astrbot.core.utils.session_lock``。装饰器会把注册信息记在函数上，测试
据此检查钩子类型与优先级；``StarTools.create_message`` / ``create_event``
只把合成事件记下来，测试自己决定怎么派发。这个模块只在测试和
``scripts/prompt_sizes.py`` 里安装，不参与插件运行时的任何逻辑。
"""

from __future__ import annotations

import asyncio
import enum
import importlib
import importlib.machinery
import importlib.util
import logging
import sys
import tempfile
import types
import weakref
from contextlib import asynccontextmanager
from pathlib import Path

# 插件在测试进程里的包名；与仓库目录解耦，main.py 的相对导入照常工作。
PLUGIN_PACKAGE = "whale_wake_under_test"

_installed = False


class FunctionTool:
    def __init__(self, *, name, description, parameters, handler=None):
        self.name = name
        self.description = description
        self.parameters = parameters
        self.handler = handler


class ToolSet:
    """AstrBot ``ToolSet`` 的最小替身：按名字增删查工具。"""

    def __init__(self, tools=None):
        self.tools = list(tools or [])

    def add_tool(self, tool) -> None:
        for index, existing in enumerate(self.tools):
            if existing.name == tool.name:
                self.tools[index] = tool
                return
        self.tools.append(tool)

    def remove_tool(self, name: str) -> None:
        self.tools = [tool for tool in self.tools if tool.name != name]

    def get_tool(self, name: str):
        for tool in self.tools:
            if tool.name == name:
                return tool
        return None

    def empty(self) -> bool:
        return not self.tools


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

    def on_astrbot_loaded(self, **kwargs):
        return lambda func: self._mark(func, "on_astrbot_loaded", (), kwargs)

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
    if not hasattr(api, "ToolSet"):
        api.ToolSet = ToolSet
    if not hasattr(api, "FunctionTool"):
        api.FunctionTool = FunctionTool

    event_mod = sys.modules.get("astrbot.api.event")
    if event_mod is None:
        event_mod = types.ModuleType("astrbot.api.event")
        sys.modules["astrbot.api.event"] = event_mod

    class AstrMessageEvent:
        pass

    class MessageChain:
        """消息链替身：只保留 chain 列表，够断言发了几段、每段是什么。"""

        def __init__(self, chain=None, **kwargs):
            self.chain = list(chain or [])

    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.MessageChain = MessageChain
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
        """只实现鲸醒用到的部分：数据目录与合成私聊事件。"""

        created_messages: list = []
        committed_events: list = []
        create_event_error: Exception | None = None

        @staticmethod
        def get_data_dir(plugin_name: str | None = None) -> Path:
            return Path(tempfile.mkdtemp(prefix="whale_wake_test_data_"))

        @classmethod
        async def create_message(cls, **kwargs):
            abm = types.SimpleNamespace(**kwargs)
            cls.created_messages.append(abm)
            return abm

        @classmethod
        async def create_event(cls, abm, platform: str = "aiocqhttp", is_wake=True):
            if cls.create_event_error is not None:
                raise cls.create_event_error
            cls.committed_events.append(
                types.SimpleNamespace(abm=abm, platform=platform, is_wake=is_wake)
            )

        @classmethod
        def reset(cls) -> None:
            cls.created_messages.clear()
            cls.committed_events.clear()
            cls.create_event_error = None

    star_mod.Star = Star
    star_mod.Context = Context
    star_mod.StarTools = StarTools
    api.star = star_mod

    # astrbot.api.platform：合成事件要用的 MessageMember / MessageType
    platform_mod = sys.modules.get("astrbot.api.platform")
    if platform_mod is None:
        platform_mod = types.ModuleType("astrbot.api.platform")
        sys.modules["astrbot.api.platform"] = platform_mod

    class MessageMember:
        def __init__(self, user_id: str, nickname: str | None = None):
            self.user_id = str(user_id)
            self.nickname = nickname

    class MessageType(enum.Enum):
        GROUP_MESSAGE = "GroupMessage"
        FRIEND_MESSAGE = "FriendMessage"
        OTHER_MESSAGE = "OtherMessage"

    platform_mod.MessageMember = MessageMember
    platform_mod.MessageType = MessageType
    api.platform = platform_mod

    # astrbot.api.message_components：Plain
    components_mod = sys.modules.get("astrbot.api.message_components")
    if components_mod is None:
        components_mod = types.ModuleType("astrbot.api.message_components")
        sys.modules["astrbot.api.message_components"] = components_mod

    class Plain:
        def __init__(self, text: str = "", **kwargs):
            self.text = text

    components_mod.Plain = Plain
    api.message_components = components_mod

    # J0 允许的唯一一处非公开 import：目标会话锁
    core_mod = sys.modules.get("astrbot.core")
    if core_mod is None:
        core_mod = types.ModuleType("astrbot.core")
        core_mod.__path__ = []
        sys.modules["astrbot.core"] = core_mod
    session_llm_mod = types.ModuleType("astrbot.core.star.session_llm_manager")

    class SessionServiceManager:
        @staticmethod
        async def is_session_enabled(umo):
            return True

        @staticmethod
        async def is_llm_enabled_for_session(umo):
            return True

    session_llm_mod.SessionServiceManager = SessionServiceManager
    sys.modules.setdefault(session_llm_mod.__name__, session_llm_mod)

    utils_mod = sys.modules.get("astrbot.core.utils")
    if utils_mod is None:
        utils_mod = types.ModuleType("astrbot.core.utils")
        utils_mod.__path__ = []
        sys.modules["astrbot.core.utils"] = utils_mod
    session_lock_mod = sys.modules.get("astrbot.core.utils.session_lock")
    if session_lock_mod is None:
        session_lock_mod = types.ModuleType("astrbot.core.utils.session_lock")
        sys.modules["astrbot.core.utils.session_lock"] = session_lock_mod

    class _LockManager:
        """按会话给一把 asyncio.Lock。

        和真实 AstrBot 4.29.4 一样，``acquire_lock`` 是 ``@asynccontextmanager``
        而不是返回 ``asyncio.Lock``：这样 ``lock.acquire()`` 这类错误用法在
        测试里同样会失败，不会出现替身比真实接口宽松的问题。
        """

        def __init__(self):
            # 和真实 SessionLockManager 一样按事件循环隔离：测试里每个
            # asyncio.run() 都是一个新循环，不能把旧循环的 Lock 带过来。
            self._loops: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

        def _locks_for_loop(self) -> dict:
            loop = asyncio.get_running_loop()
            locks = self._loops.get(loop)
            if locks is None:
                locks = {}
                self._loops[loop] = locks
            return locks

        @asynccontextmanager
        async def acquire_lock(self, session_id: str):
            locks = self._locks_for_loop()
            lock = locks.get(session_id)
            if lock is None:
                lock = asyncio.Lock()
                locks[session_id] = lock
            async with lock:
                yield

    if not hasattr(session_lock_mod, "session_lock_manager"):
        session_lock_mod.session_lock_manager = _LockManager()
    utils_mod.session_lock = session_lock_mod
    core_mod.utils = utils_mod

    globals()["StarTools"] = StarTools
    globals()["ToolSet"] = ToolSet
    globals()["session_lock_manager"] = session_lock_mod.session_lock_manager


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
