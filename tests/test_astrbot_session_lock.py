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

from astrbot.api import FunctionTool
from astrbot.api.event import MessageChain, filter
from astrbot.api.message_components import Plain
from astrbot.api.platform import MessageMember
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, StarTools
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
        self.answer = False
        self.later = False
        self.later_calls = 0

    async def text_chat(self, *, contexts, func_tool, session_id, **kwargs):
        self.calls.append({
            "session_id": session_id,
            "without_tools": func_tool is None or not func_tool.tools,
            "contexts": [part.model_dump() for part in contexts],
        })
        if self.later:
            assert {"whale_skip_reply", "whale_handoff_to_chat", "memory_write"} <= set(func_tool.names())
            self.later_calls += 1
            if self.later_calls == 1:
                parts = self.calls[-1]["contexts"][-1]["content"]
                data = next(json.loads(p["text"].split("\n", 1)[1]) for p in parts
                            if p.get("text", "").startswith(prompts.DEFERRED_MARKER))
                [note] = data
                return LLMResponse(
                    role="assistant", completion_text="工具轮草稿不发送",
                    tools_call_name=["memory_write", "whale_handoff_to_chat"],
                    tools_call_args=[{"content": "来自当前用户的新笔记"},
                                     {"reply_to_handoff": note["reply_to_handoff"], "intent": "延迟反馈"}],
                    tools_call_ids=["ordinary-write", "later-reply"],
                )
            return LLMResponse(role="assistant", completion_text="给目标的正常回复")
        if self.answer and func_tool:
            [tool] = func_tool.tools
            assert tool.name == "whale_handoff_to_chat"
            assert set(tool.parameters["properties"]) == {"reply_to_handoff", "intent"}
            parts = self.calls[-1]["contexts"][-1]["content"]
            data = next(json.loads(p["text"]) for p in parts if p.get("text", "").startswith('{"handoff_intent"'))
            reply_id = data["reply_to_handoff"]
            assert len(reply_id) == 32
            return LLMResponse(
                role="assistant", completion_text="工具轮草稿不发送",
                tools_call_name=[tool.name, tool.name, "send_message_to_user"],
                tools_call_args=[{"reply_to_handoff": reply_id, "intent": "给来源的反馈"},
                                 {"reply_to_handoff": reply_id, "intent": "重复尝试"},
                                 {"message": "越权发送"}],
                tools_call_ids=["first", "duplicate", "foreign"],
            )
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


async def deferred_probe(plugin, context):
    from astrbot.core.astr_agent_run_util import run_agent
    from astrbot.core.astr_main_agent import MainAgentBuildConfig, build_main_agent
    from astrbot.core.agent.message import dump_messages_with_checkpoints
    from astrbot.core.platform.astr_message_event import event_context

    receipt = await plugin.whale_handoff_to_chat(
        FakeEvent(), "200", INTENT, mode="later", handoff_strategy="deferred",
    )
    assert "已交接" in receipt
    assert not plugin._handoff_tasks
    target = await StarTools.create_message(
        type="FriendMessage", self_id="10000", session_id="200",
        sender=MessageMember(user_id="200"),
        message=[Plain(text="目标的真实消息")], message_str="目标的真实消息",
    )
    event = context.adapter.create_event(target)
    sent = []

    async def send(chain):
        sent.append(chain.get_plain_text())

    context.provider.later = True
    event.send = send
    await plugin.gate_blocked(event)
    with event_context(event):
        built = await build_main_agent(
            event=event, plugin_context=context,
            config=MainAgentBuildConfig(tool_call_timeout=10, streaming_response=False),
            apply_reset=False,
        )
        req = built.provider_request
        req.func_tool = llm_tools.get_full_tool_set()
        # This fixture constructs the plugin directly, bypassing handler binding.
        handoff_tool = req.func_tool.get_tool(handoff.TOOL_NAME)
        req.func_tool.add_tool(FunctionTool(
            name=handoff_tool.name, description=handoff_tool.description,
            parameters=handoff_tool.parameters, handler=plugin.whale_handoff_to_chat,
        ))
        writes = []

        async def memory_write(event, content):
            writes.append(content)
            return "已写入当前会话笔记"

        req.func_tool.add_tool(FunctionTool(
            name="memory_write", description="记录当前用户的笔记",
            parameters={"type": "object", "properties": {"content": {"type": "string"}}},
            handler=memory_write,
        ))
        await plugin.inject_private_guidance(event, req)
        await plugin.inject_deferred_handoffs(event, req)
        await built.reset_coro
        runner = built.agent_runner

        class DirectHooks:
            async def on_agent_begin(self, run_context):
                await plugin.remember_turn_start(event, run_context)

            async def on_agent_done(self, run_context, response):
                await plugin.settle_deferred_handoffs(event, run_context, response)
                await plugin.rewrite_skip_turn(event, run_context, response)

            async def on_tool_start(self, *args):
                pass

            async def on_tool_end(self, *args):
                pass

        runner.agent_hooks = DirectHooks()
        async for chain in run_agent(runner, show_tool_use=True, show_tool_call_result=True):
            if chain:
                await event.send(chain)
    assert writes == ["来自当前用户的新笔记"]
    assert sent[-1] == "给目标的正常回复"
    assert all("延迟反馈" not in message and "工具轮草稿" not in message and "whale_handoff_to_chat" not in message for message in sent)
    saved = str(dump_messages_with_checkpoints(runner.run_context.messages))
    assert "延迟反馈" not in saved and "工具轮草稿" not in saved and "reply_to_handoff" not in saved
    assert "memory_write" in saved and "已写入当前会话笔记" in saved
    _, notes = plugin.store.claim_handoffs("aiocqhttp", SOURCE)
    assert [(n.note, n.is_feedback, n.reply_to_handoff) for n in notes] == [("延迟反馈", True, "")]
    assert not plugin._handoff_tasks
    del context.provider.calls[-2:]


async def main():
    global mark_memory_ready
    context = FakeContext()
    plugin = WhaleWakePlugin(context, {})

    async def llm_enabled(umo):
        assert umo in (TARGET, SOURCE)
        return True

    async def plugin_enabled(umo, name):
        assert (umo, name) == (TARGET, handoff.MEMORY_PLUGIN)
        return True

    SessionServiceManager.is_session_enabled = staticmethod(llm_enabled)
    SessionServiceManager.is_llm_enabled_for_session = staticmethod(llm_enabled)
    SessionPluginManager.is_plugin_enabled_for_session = staticmethod(plugin_enabled)

    async def submit(*, handoff_strategy=""):
        receipt = await plugin.whale_handoff_to_chat(
            FakeEvent(), "200", INTENT, handoff_strategy=handoff_strategy,
        )
        await asyncio.wait_for(asyncio.gather(*tuple(plugin._handoff_tasks)), 5)
        return receipt

    reply = await submit()
    context.provider.decision = "skip"
    assert "已交接" in await submit()
    mark_memory_ready = False
    assert "已交接" in await submit()
    mark_memory_ready = True
    context.provider.answer = True
    for decision in ("skip", "send"):
        context.provider.decision = decision
        assert "已交接" in await submit(handoff_strategy="deferred")
        source = await StarTools.create_message(
            type="FriendMessage", self_id="10000", session_id="123",
            sender=MessageMember(user_id="123"),
            message=[Plain(text="下一条")], message_str="下一条",
        )
        event = context.adapter.create_event(source)
        request = ProviderRequest(prompt="下一条")
        assert plugin.store.claim_handoffs("aiocqhttp", TARGET) == ("", [])
        await plugin.inject_deferred_handoffs(event, request)
        assert not request.extra_user_content_parts
        await plugin.gate_blocked(event)
        await plugin.inject_deferred_handoffs(event, request)
        [part] = request.extra_user_content_parts
        assert part["_no_save"] and "给来源的反馈" in part["text"] and "重复尝试" not in part["text"]
        assert "reply_to_handoff" not in part["text"]
        await plugin.settle_deferred_handoffs(event, None, LLMResponse(role="assistant", completion_text="处理完成"))
    assert len(context.sent) == 2
    streak = plugin.wake_runtime.proactive_streak("aiocqhttp", TARGET)
    await deferred_probe(plugin, context)
    history = context.conversation_manager.history
    for index, call in enumerate(context.provider.calls):
        assert any(
            prompts.review_guidance(allow_feedback=index >= 2) in message["content"]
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
                "streak": streak,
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
    assert payload["sent"] == [[target, "你好。再见！"]] * 2, completed.stdout + completed.stderr
    assert payload["history"] == [{"role": "user", "content": "目标私聊的既有历史"}] + [
        {"role": "assistant", "content": [{"type": "text", "text": "（主动发的）你好。再见！"}]},
    ] * 2
    assert payload["source_history"] == [{"role": "user", "content": "来源私聊的保密历史"}]
    assert payload["hooks"] == [[target, "有一件可分享的事", True]] * 5
    assert payload["adapter_outputs"] == 0
    assert payload["streak"] == 2
    assert [call["without_tools"] for call in payload["provider_calls"]] == [True, True, False, True, False, True]
    for call in payload["provider_calls"]:
        assert call["session_id"] == target
        rendered = json.dumps(call["contexts"], ensure_ascii=False)
        assert "目标私聊的既有历史" in rendered
        assert "目标私聊的人设" in rendered
        assert "目标私聊的合成召回" in rendered
        assert "handoff_intent" in rendered
        assert "来源私聊的保密历史" not in rendered
    assert len(payload["routes"]) == 4
    assert payload["timeout"] == "timeout"
