"""在离线 AstrBot 4.29.4 镜像中跑真实目标锁、请求钩子和 Agent 运行器。

模型、消息发送和会话数据使用本地替身。容器无网络，插件挂载为只读。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "astrbot:4.29.4-dev"

DRIVER = r"""
import asyncio
import json
import sys
import types

from astrbot.api.event import MessageChain, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.provider.register import llm_tools
from astrbot.core.star.session_llm_manager import SessionServiceManager
from astrbot.core.star.session_plugin_manager import SessionPluginManager
from astrbot.core.star.star import StarMetadata, star_map

package = types.ModuleType("astrbot_plugin_whale_wake")
package.__path__ = ["/plugin"]
sys.modules["astrbot_plugin_whale_wake"] = package

from astrbot_plugin_whale_wake.core import handoff, prompts
from astrbot_plugin_whale_wake.core.session_lock import hold_lock
from astrbot_plugin_whale_wake.main import WhaleWakePlugin

TARGET = "aiocqhttp:FriendMessage:200"
SOURCE = "aiocqhttp:FriendMessage:123"
INTENT = "有一件可分享的事"
REPLY = "你好。再见！"
TARGET_HISTORY = "目标私聊的既有历史"
SOURCE_HISTORY = "来源私聊的保密历史"
MEMORY = "目标私聊的合成召回"
seen_hooks = []
mark_memory_ready = True


@filter.on_llm_request()
async def synthetic_memory(event, request):
    seen_hooks.append([event.unified_msg_origin, request.prompt, request.func_tool is None])
    request.extra_user_content_parts.append({"type": "text", "text": MEMORY})
    # Even a tool enabled by a real request hook must be stripped before reset.
    request.func_tool = llm_tools.get_full_tool_set()
    await event.send(MessageChain(chain=[Plain(text="模拟钩子输出")]))
    if mark_memory_ready:
        event.set_extra(handoff.MEMORY_READY, True)


class FakeAdapter:
    meta = lambda self: PlatformMetadata(
        name="aiocqhttp", description="offline probe", id="aiocqhttp",
        support_proactive_message=False,
    )

    def __init__(self):
        self.outputs = []

    def create_event(self, message):
        event = AstrMessageEvent(message.message_str, message, self.meta(), message.session_id)

        async def send(chain):
            self.outputs.append(chain)

        event.send = send
        return event


class OfflineProvider:
    def __init__(self):
        self.provider_config = {"id": "offline", "max_context_tokens": 32000}
        self.calls = []
        self.decision = "send"

    async def text_chat(self, *, contexts, func_tool, session_id, **kwargs):
        self.calls.append({
            "session_id": session_id,
            "without_tools": func_tool is None or not func_tool.tools,
            "contexts": [part.model_dump() for part in contexts],
        })
        raw = json.dumps({
            "decision": self.decision, "message": REPLY if self.decision == "send" else "",
            "reason": "目标模型的决定原因",
        }, ensure_ascii=False)
        return LLMResponse(role="assistant", completion_text=raw, result_chain=MessageChain(chain=[Plain(text=raw)]))


class FakeConversation:
    persona_id = "target-persona"
    token_usage = 0

    def __init__(self, cid, history):
        self.cid = cid
        self.history = json.dumps(history, ensure_ascii=False)


class FakeConversationManager:
    def __init__(self):
        self.history = {
            TARGET: [{"role": "user", "content": TARGET_HISTORY}],
            SOURCE: [{"role": "user", "content": SOURCE_HISTORY}],
        }

    async def get_conversations(self, unified_msg_origin=None, platform_id=None):
        return [object()] if unified_msg_origin in self.history else []

    async def get_curr_conversation_id(self, umo):
        return umo if umo in self.history else None

    async def get_conversation(self, umo, cid):
        assert umo == cid
        return FakeConversation(cid, self.history[umo])

    async def update_conversation(self, umo, conversation_id=None, history=None, **kwargs):
        self.history[umo] = list(history or [])


class FakeContext(Context):
    def __init__(self):
        self.conversation_manager = FakeConversationManager()
        self.platform_manager = None
        self.sent = []
        self.routes = []
        self.adapter = FakeAdapter()
        self.provider = OfflineProvider()
        self.persona_manager = self
        self.kb_manager = None
        self.subagent_orchestrator = None
        self.memory = StarMetadata(name=handoff.MEMORY_PLUGIN, activated=True)
        star_map[__name__] = self.memory

    def get_platform_inst(self, platform_id):
        assert platform_id == "aiocqhttp"
        return self.adapter

    def get_all_stars(self):
        return [self.memory]

    def get_llm_tool_manager(self):
        return llm_tools

    async def get_using_provider_async(self, *, umo):
        assert umo == TARGET
        return self.provider

    async def resolve_selected_persona(self, *, umo, **kwargs):
        assert umo == TARGET
        return "target-persona", {"prompt": "目标私聊的人设"}, None, False

    def get_config(self, umo=None):
        return {
            "provider_settings": {},
            "platform_settings": {"segmented_reply": {"enable": False}},
        }

    async def send_message(self, session, message_chain):
        self.sent.append(
            (str(session), "".join(part.text for part in message_chain.chain))
        )
        return True

    def register_web_api(self, route, view, methods, desc):
        self.routes.append(route)


class FakeEvent:
    unified_msg_origin = "aiocqhttp:FriendMessage:123"
    message_obj = types.SimpleNamespace(message_id="1")
    role = "member"

    def get_extra(self, key=None, default=None):
        return default

    def is_private_chat(self):
        return True

    def is_stopped(self):
        return False

    def get_platform_name(self):
        return "aiocqhttp"

    def get_platform_id(self):
        return "aiocqhttp"

    def get_sender_id(self):
        return "123"

    def get_sender_name(self):
        return "小周"

    def get_self_id(self):
        return "10000"

    def get_message_str(self):
        return ""


async def probe_lock_timeout():
    started = asyncio.Event()
    release = asyncio.Event()

    async def holder():
        async with hold_lock("aiocqhttp:FriendMessage:200", 5):
            started.set()
            await release.wait()

    task = asyncio.create_task(holder())
    await started.wait()
    try:
        async with hold_lock("aiocqhttp:FriendMessage:200", 0.1):
            return "acquired"
    except TimeoutError:
        return "timeout"
    finally:
        release.set()
        await task


async def main():
    global mark_memory_ready
    context = FakeContext()
    plugin = WhaleWakePlugin(context, {})

    async def llm_enabled(umo):
        assert umo == TARGET
        return True

    async def plugin_enabled(umo, name):
        assert (umo, name) == (TARGET, handoff.MEMORY_PLUGIN)
        return True

    SessionServiceManager.is_session_enabled = staticmethod(llm_enabled)
    SessionServiceManager.is_llm_enabled_for_session = staticmethod(llm_enabled)
    SessionPluginManager.is_plugin_enabled_for_session = staticmethod(plugin_enabled)

    async def submit():
        receipt = await plugin.whale_handoff_to_chat(FakeEvent(), "200", INTENT)
        await asyncio.wait_for(asyncio.gather(*tuple(plugin._handoff_tasks)), 5)
        return receipt

    reply = await submit()
    context.provider.decision = "skip"
    assert "已交接" in await submit()
    mark_memory_ready = False
    assert "已交接" in await submit()
    history = context.conversation_manager.history
    for call in context.provider.calls:
        assert any(
            prompts.review_guidance() in message["content"]
            for message in call["contexts"] if message["role"] == "system"
        )
    print(
        "WAKE_JSON "
        + json.dumps(
            {
                "reply": reply,
                "sent": context.sent,
                "history": history[TARGET],
                "source_history": history[SOURCE],
                "provider_calls": context.provider.calls,
                "hooks": seen_hooks,
                "adapter_outputs": len(context.adapter.outputs),
                "streak": plugin.wake_runtime.proactive_streak("aiocqhttp", TARGET),
                "routes": context.routes,
                "timeout": await probe_lock_timeout(),
            },
            ensure_ascii=False,
        )
    )


asyncio.run(main())
"""


def _docker_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        completed = subprocess.run(
            ["docker", "image", "inspect", IMAGE],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


@pytest.mark.skipif(
    not _docker_ready(), reason="需要 docker 与 astrbot:4.29.4-dev 镜像"
)
def test_whale_handoff_to_chat_with_real_session_lock():
    completed = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            "none",
            "-v",
            f"{ROOT}:/plugin:ro",
            "--entrypoint",
            "python",
            IMAGE,
            "-c",
            DRIVER,
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    lines = [
        line
        for line in completed.stdout.splitlines()
        if line.startswith("WAKE_JSON ")
    ]
    assert lines, completed.stdout + completed.stderr
    payload = json.loads(lines[-1][len("WAKE_JSON ") :])

    assert "已交接" in payload["reply"], payload
    target = "aiocqhttp:FriendMessage:200"
    assert payload["sent"] == [[target, "你好。再见！"]], completed.stdout + completed.stderr
    assert payload["history"] == [
        {"role": "user", "content": "目标私聊的既有历史"},
        {"role": "assistant", "content": [{"type": "text", "text": "（主动发的）你好。再见！"}]},
    ]
    assert payload["source_history"] == [{"role": "user", "content": "来源私聊的保密历史"}]
    assert payload["hooks"] == [[target, "有一件可分享的事", True]] * 3
    assert payload["adapter_outputs"] == 0
    assert payload["streak"] == 1
    assert len(payload["provider_calls"]) == 2
    for call in payload["provider_calls"]:
        assert call["session_id"] == target
        assert call["without_tools"] is True
        rendered = json.dumps(call["contexts"], ensure_ascii=False)
        assert "目标私聊的既有历史" in rendered
        assert "目标私聊的人设" in rendered
        assert "目标私聊的合成召回" in rendered
        assert "handoff_intent" in rendered
        assert "来源私聊的保密历史" not in rendered
    assert len(payload["routes"]) == 4
    assert payload["timeout"] == "timeout"
