"""测试用的最小 AstrBot 替身与插件工厂。

用真实的事件循环驱动 main.py 的钩子与工具方法，行动记录、拉黑等全部
落在临时目录的合成数据上。这里只补插件实际用到的公开接口，不
monkey-patch 生产代码。
"""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import astrbot_stub  # noqa: E402

main, PluginClass = astrbot_stub.load_plugin(ROOT)
store = astrbot_stub.import_core("store")
skip = astrbot_stub.import_core("skip")
turn_lock = astrbot_stub.import_core("turn_lock")
prompts = astrbot_stub.import_core("prompts")
wake = astrbot_stub.import_core("wake")
segmentation = astrbot_stub.import_core("segmentation")
star_tools = astrbot_stub.StarTools
session_lock_manager = astrbot_stub.session_lock_manager


class FakeConversation:
    """会话管理器返回的对话：history 用 JSON 字符串，与 AstrBot 一致。"""

    def __init__(self, cid: str, history: list[dict]):
        self.cid = cid
        self.history = json.dumps(history, ensure_ascii=False)


class FakeConversationManager:
    """只实现鲸醒补历史、查私聊对象用到的几个方法。"""

    def __init__(self):
        self._current: dict[str, str] = {}
        self._histories: dict[str, list[dict]] = {}
        self._counter = 0

    async def get_curr_conversation_id(self, umo: str) -> str | None:
        return self._current.get(umo)

    async def new_conversation(
        self,
        umo: str,
        platform_id: str | None = None,
        content: list[dict] | None = None,
        title: str | None = None,
        persona_id: str | None = None,
    ) -> str:
        self._counter += 1
        cid = f"conv-{self._counter}"
        self._current[umo] = cid
        self._histories[cid] = list(content or [])
        return cid

    async def get_conversation(self, umo: str, cid: str):
        if cid not in self._histories:
            return None
        return FakeConversation(cid, self._histories[cid])

    async def get_conversations(
        self, unified_msg_origin: str | None = None, platform_id: str | None = None
    ):
        """按会话或平台列出对话；whale_handoff_to_chat 用它确认对方私聊过。"""
        if unified_msg_origin is not None:
            cid = self._current.get(unified_msg_origin)
            if cid is None:
                return []
            return [FakeConversation(cid, self._histories.get(cid, []))]
        result = []
        for umo, cid in self._current.items():
            if platform_id is not None and not umo.startswith(platform_id + ":"):
                continue
            result.append(FakeConversation(cid, self._histories.get(cid, [])))
        return result

    async def update_conversation(
        self,
        umo: str,
        conversation_id: str | None = None,
        history: list[dict] | None = None,
        **kwargs,
    ) -> None:
        cid = conversation_id or self._current.get(umo)
        if cid is not None and history is not None:
            self._histories[cid] = list(history)

    def history(self, umo: str) -> list[dict]:
        cid = self._current.get(umo)
        return list(self._histories.get(cid, [])) if cid else []


class FakePlatformManager:
    """只有 get_insts；测试用来模拟平台适配器有没有初始化。"""

    def __init__(self, insts: list | None = None):
        self._insts = list(insts or [])

    def get_insts(self):
        return list(self._insts)


class FakeContext:
    """插件读 AstrBot 全局配置、发消息、补会话历史用的最小上下文。"""

    def __init__(
        self,
        config: dict | None = None,
        conversation_manager: FakeConversationManager | None = None,
        platform_manager: FakePlatformManager | None = None,
        configs: dict[str, dict] | None = None,
    ):
        self._config = config or {}
        # 目标会话单独的配置（context.get_config(umo=...)）
        self._configs = dict(configs or {})
        self.conversation_manager = (
            conversation_manager
            if conversation_manager is not None
            else FakeConversationManager()
        )
        self.platform_manager = platform_manager
        # whale_handoff_to_chat 发出的消息：(umo, 纯文字)
        self.sent_messages: list[tuple[str, str]] = []
        # 发送顺序与历史写入顺序可以放进同一个列表里断言
        self.journal: list[str] = []
        self.send_ok = True
        self.send_error: Exception | None = None
        self.registered_web_apis: list = []

    def get_config(self, umo: str | None = None):
        if umo and umo in self._configs:
            return self._configs[umo]
        return self._config

    async def send_message(self, session: str, message_chain):
        if self.send_error is not None:
            raise self.send_error
        text = "".join(
            str(getattr(item, "text", "") or "")
            for item in getattr(message_chain, "chain", [])
        )
        self.journal.append("send")
        if not self.send_ok:
            return False
        self.sent_messages.append((session, text))
        return True

    def register_web_api(self, route, view, methods, desc):
        self.registered_web_apis.append((route, view, methods, desc))


class FakeMessageObj:
    def __init__(self, message_id: str = "1001", message_str: str = ""):
        self.message_id = message_id
        self.message_str = message_str


class FakeComponent:
    """模仿 AstrBot 的消息组件：type 是带 value 的枚举。"""

    def __init__(self, kind: str, text: str = ""):
        self.type = types.SimpleNamespace(value=kind, name=kind)
        self.text = text


class FakeEvent:
    """一个私聊/群聊事件的替身。"""

    def __init__(
        self,
        platform_id: str = "Bot-A",
        sender_id: str = "123",
        umo: str | None = None,
        *,
        private: bool = True,
        admin: bool = False,
        name: str = "测试用户",
        message_id: str = "1001",
        message_str: str = "",
        group_id: str = "9",
        platform_name: str = "aiocqhttp",
        self_id: str = "10000",
        components: list | None = None,
    ):
        self._platform_id = platform_id
        self._sender_id = sender_id
        self._name = name
        self._private = private
        self._platform_name = platform_name
        self._self_id = self_id
        # AstrBot 事件上的 role 由 admins_id 算；门卫不看它，管理员也一样拦
        self.role = "admin" if admin else "member"
        self.unified_msg_origin = umo or (
            f"{platform_id}:FriendMessage:{sender_id}"
            if private
            else f"{platform_id}:GroupMessage:{group_id}"
        )
        self.message_str = message_str
        self.message_obj = FakeMessageObj(message_id, message_str)
        self._components = list(components or [])
        self._extras: dict = {}
        self._stopped = False
        self.sent: list = []

    def get_platform_id(self):
        return self._platform_id

    def get_platform_name(self):
        return self._platform_name

    def get_sender_id(self):
        return self._sender_id

    def get_sender_name(self):
        return self._name

    def get_self_id(self):
        return self._self_id

    def get_message_str(self):
        return self.message_str

    def get_messages(self):
        return list(self._components)

    def is_private_chat(self):
        return self._private

    def is_admin(self):
        return self.role == "admin"

    def get_message_type(self):
        return "private" if self._private else "group"

    def get_extra(self, key=None, default=None):
        if key is None:
            return dict(self._extras)
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def stop_event(self):
        self._stopped = True

    def is_stopped(self):
        return self._stopped

    async def send(self, chain):
        self.sent.append(chain)


class FakeClock:
    """可控时钟；测试直接改 value 或调 advance。"""

    def __init__(self, value: float = 1_000_000.0):
        self.value = float(value)

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += float(seconds)


class StubPart:
    """模仿 AstrBot 的 TextPart：只有 text 字段。"""

    def __init__(self, text: str = ""):
        self.text = text


class StubMessage:
    """模仿 AstrBot 的 Message：role / content / tool_calls。"""

    def __init__(self, role: str, content=None, tool_calls=None):
        self.role = role
        self.content = content
        self.tool_calls = tool_calls


class FakeRequest:
    def __init__(self, system_prompt: str = "", func_tool=None):
        self.system_prompt = system_prompt
        self.prompt: str | None = ""
        self.extra_user_content_parts: list = []
        self.func_tool = func_tool
        # ProviderRequest 的 OpenAI 格式上下文；线程唤醒靠它放不存历史的提醒。
        self.contexts: list = []


def make_plugin(tmp_path: Path, *, context=None, **config) -> PluginClass:
    """搭一个插件实例：绕过 __init__ 的数据目录解析，其余照常建库。"""
    plugin = object.__new__(PluginClass)
    plugin.context = context if context is not None else FakeContext()
    plugin.config = config
    plugin._init_state(tmp_path)
    return plugin


def run(coro):
    return asyncio.run(coro)


def wake_event(record) -> FakeEvent:
    """把 StarTools 记下的合成事件还原成 FakeEvent，供钩子断言。"""
    abm = record.abm
    return FakeEvent(
        platform_id=record.platform,
        sender_id=abm.sender.user_id,
        umo=f"{record.platform}:FriendMessage:{abm.session_id}",
        message_id=abm.message_id,
        message_str=abm.message_str,
    )


async def start_wake_rounds(plugin, records) -> None:
    """模拟合成唤醒真的进了 agent：on_agent_begin 现在会清未读。"""
    for record in records:
        await plugin.remember_turn_start(
            wake_event(record), types.SimpleNamespace(messages=[])
        )


def message_text(message) -> str:
    """把 StubMessage 的 content 摊平成文字，便于断言历史内容。"""
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(getattr(part, "text", "") or "" for part in content)
    return ""


SKIP_REASON_TEXT = "对方说了 AAA 这句原文"


def new_run_context(*, with_tool_scaffold: bool = True, sent_text: str = ""):
    """搭一份和 J0 探针同形的本轮消息：system、user，然后工具循环脚手架。

    返回 (run_context, begin_index)。begin_index 对应真实流程里
    on_agent_begin 被调用时的位置（system + user）。
    """
    run_context = types.SimpleNamespace(
        messages=[
            StubMessage("system", "你是测试用的人设"),
            StubMessage("user", [StubPart("你好")]),
        ]
    )
    begin = skip.mark_begin(run_context)
    if with_tool_scaffold:
        parts = [StubPart(sent_text)] if sent_text else None
        tool_calls = [
            {
                "id": "call-1",
                "function": {
                    "name": "whale_skip_reply",
                    "arguments": '{"reason": "%s"}' % SKIP_REASON_TEXT,
                },
            }
        ]
        run_context.messages.extend(
            [
                StubMessage("assistant", parts, tool_calls=tool_calls),
                StubMessage("tool", "（工具结果）", tool_calls=None),
                StubMessage("user", [StubPart("Stop output.")]),
                StubMessage("assistant", [StubPart("Output stopped.")]),
            ]
        )
    return run_context, begin
