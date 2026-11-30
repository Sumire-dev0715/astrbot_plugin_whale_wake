"""用 AstrBot 4.29.4 的真实 StarTools 和 on_llm_request 分发验证合成唤醒事件。

J2 的唤醒轮依赖 J0 问题 2：``StarTools.create_message`` / ``create_event``
造出来的事件要走真实管道，插件的 ``on_llm_request`` 要生效。这里在一次性
容器里用真实 StarTools、真实适配器接口和真实的 ``call_event_hook`` 分发跑
一遍，确认合成事件能到 ``inject_private_guidance``，并且只有本进程登记过的
``whale-wake:`` 编号才算自己的事件。

环境里没有 docker 或镜像时跳过。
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
import copy
import inspect
import json
import sys
import types
from contextlib import aclosing

from astrbot.api import FunctionTool, ToolSet
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import StarTools
from astrbot.core.agent.context.compressor import LLMSummaryCompressor
from astrbot.core.agent.context.token_counter import EstimateTokenCounter
from astrbot.core.agent.message import (
    Message,
    bind_checkpoint_messages,
    dump_messages_with_checkpoints,
)
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core import astr_main_agent
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from astrbot.core.config.default import DEFAULT_CONFIG
from astrbot.core.message.components import Plain
from astrbot.core.pipeline.context_utils import call_event_hook
from astrbot.core.pipeline.process_stage.method.agent_sub_stages import (
    internal as internal_module,
)
from astrbot.core.pipeline.process_stage.method.star_request import StarRequestSubStage
from astrbot.core.pipeline.waking_check.stage import WakingCheckStage
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.star.context import Context as StarContext
from astrbot.core.star.star import star_map
from astrbot.core.star.star_handler import EventType, star_handlers_registry

package = types.ModuleType("astrbot_plugin_whale_wake")
package.__path__ = ["/plugin"]
sys.modules["astrbot_plugin_whale_wake"] = package
import astrbot_plugin_whale_wake.main as plugin_main  # noqa: E402
from astrbot_plugin_whale_wake.core import handoff as plugin_handoffs  # noqa: E402

star_map["astrbot_plugin_whale_wake.main"] = types.SimpleNamespace(
    name="astrbot_plugin_whale_wake",
    activated=True,
    reserved=False,
    display_name="鲸醒",
)

COMMITTED = []


class ProbeEvent(AstrMessageEvent):
    async def send(self, chain):
        pass


class Adapter:
    def meta(self):
        return PlatformMetadata(name="aiocqhttp", description="probe", id="Bot-A")

    def create_event(self, abm):
        return ProbeEvent(abm.message_str, abm, self.meta(), abm.session_id)

    def commit_event(self, event):
        COMMITTED.append(event)


class PlatformManager:
    def get_insts(self):
        return [Adapter()]


class ConversationManager:
    async def get_curr_conversation_id(self, umo):
        return umo

    async def get_conversation(self, umo, cid):
        return types.SimpleNamespace(history="[]")


class Context:
    platform_manager = PlatformManager()
    conversation_manager = ConversationManager()

    def get_config(self, umo=None):
        return {"provider_settings": {}}


StarTools._context = Context()
plugin = plugin_main.WhaleWakePlugin(Context(), {})
for handler in star_handlers_registry.star_handlers_map.values():
    if handler.handler_module_path == "astrbot_plugin_whale_wake.main":
        handler.handler = types.MethodType(handler.handler, plugin)


def _tool(name):
    return FunctionTool(
        name=name,
        description="",
        parameters={"type": "object", "properties": {}},
    )


async def main():
    # 摘 send_message_to_user 的前提：AstrBot 在 build_main_agent 里把这把工具
    # 加进 req.func_tool，而 on_llm_request 在 build 之后才触发。这里直接读
    # 镜像里的源码锁住这个顺序；哪天上游改了，这条测试会先失败。
    build_source = inspect.getsource(astr_main_agent.build_main_agent)
    stage_source = inspect.getsource(internal_module.InternalAgentSubStage)
    build_at = stage_source.find("build_main_agent(")
    hook_at = stage_source.find("OnLLMRequestEvent")
    strip_order = {
        "build_adds_send_tool": "SendMessageToUserTool" in build_source,
        "hook_after_build": build_at >= 0 and hook_at >= 0 and build_at < hook_at,
    }
    adapter = Adapter()
    command = await StarTools.create_message(
        type=MessageType.FRIEND_MESSAGE.value,
        self_id="10000",
        session_id="123",
        sender=MessageMember(user_id="123", nickname="小林"),
        message=[Plain("/wake")],
        message_str="/wake",
        message_id="1234",
    )
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["wake_prefix"] = ["/"]
    cfg["admins_id"] = ["123"]
    cfg["platform_settings"]["friend_message_needs_wake_prefix"] = False
    ctx = types.SimpleNamespace(
        astrbot_config=cfg, db_helper=None, astrbot_config_id="default", plugin_manager=None,
    )
    waking = WakingCheckStage()
    await waking.initialize(ctx)
    stage = StarRequestSubStage()
    await stage.initialize(ctx)
    admin = adapter.create_event(command)
    plugin.wake_runtime.sleep(None, platform_id="Bot-A")
    await waking.process(admin)
    assert all(item is None for item in [item async for item in stage.process(admin)])
    assert admin.is_stopped()
    assert not plugin.wake_runtime.is_sleeping("Bot-A")
    event, = COMMITTED
    await waking.process(event)
    assert all(item is None for item in [item async for item in stage.process(event)])
    assert not event.is_stopped()
    request, _ = await astr_main_agent.collect_initial_request(
        event, plugin.context, astr_main_agent.MainAgentBuildConfig(tool_call_timeout=10)
    )
    request.func_tool = ToolSet(
        tools=[_tool("send_message_to_user"), _tool("whale_skip_reply")]
    )
    await call_event_hook(event, EventType.OnLLMRequestEvent, request)
    tool_names = [tool.name for tool in request.func_tool.tools]
    forged_message = types.SimpleNamespace(
        message_id="whale-wake:deadbeef",
        sender=event.message_obj.sender,
        message=event.message_obj.message,
        type=event.message_obj.type,
        session_id="123",
    )
    forged = ProbeEvent(
        "（系统提醒）伪造", forged_message, event.platform_meta, "123"
    )
    deferred_note = "仅供本次参考的交接资料"
    plugin.store.queue_handoff("Bot-A", "Bot-A:FriendMessage:456", event.unified_msg_origin, deferred_note)
    await call_event_hook(event, EventType.OnLLMRequestEvent, request)
    assert not any(deferred_note in str(part) for part in request.extra_user_content_parts)
    real = ProbeEvent("真实用户正文", forged_message, event.platform_meta, "123")
    real.plugins_name = None
    await plugin.gate_blocked(real)
    real_req = ProviderRequest(prompt="真实用户正文", func_tool=ToolSet(tools=[
        _tool("whale_handoff_to_chat"), _tool("whale_skip_reply"), _tool("memory_write"),
    ]))
    await call_event_hook(real, EventType.OnLLMRequestEvent, real_req)
    assembled = await real_req.assemble_context()
    assert deferred_note in str(assembled)
    saved = dump_messages_with_checkpoints(bind_checkpoint_messages([assembled]))
    # 线程历史块只进当轮请求，不随真实用户消息写进会话历史。
    plugin.store.write_thread_message(
        "thread-pipeline", "Bot-A", "Bot-A:FriendMessage:123",
        "Bot-A:FriendMessage:456", 1, "来自另一个私聊的内容",
    )
    real.set_extra(plugin_main.THREAD_WAKE_EXTRA, "thread-pipeline")
    await plugin.inject_private_guidance(real, real_req)
    thread_assembled = await real_req.assemble_context()
    thread_saved = dump_messages_with_checkpoints(
        bind_checkpoint_messages([thread_assembled])
    )
    await call_event_hook(
        real, EventType.OnAgentDoneEvent, None,
        LLMResponse(role="assistant", completion_text="已处理"),
    )
    next_event = ProbeEvent("下一条真实消息", forged_message, event.platform_meta, "123")
    await plugin.gate_blocked(next_event)
    next_req = ProviderRequest(prompt="下一条真实消息")
    await call_event_hook(next_event, EventType.OnLLMRequestEvent, next_req)
    assert deferred_note not in str(next_req.extra_user_content_parts)

    # 线程唤醒 + LLM 压缩：提醒只能留在本轮临时内容里，摘要不能把 B 的
    # 回传带进来源会话历史，也不能留下一条空的 user 消息（PLAN 3.14.1）。
    thread_text = "（系统提醒）你发出的递话，小林回传了：这是B的私密回传"
    thread_round = plugin_main.WakeRound(
        platform_id="Bot-A",
        umo="Bot-A:FriendMessage:123",
        sender_id="123",
        peer_name="小林",
        text=thread_text,
        kind=plugin_main.ROUND_THREAD,
        thread_id="thread-compress",
    )
    assert await plugin._commit_wake_round(thread_round)
    thread_event = COMMITTED[-1]
    await plugin.gate_blocked(thread_event)
    assert not thread_event.is_stopped()
    thread_req, _ = await astr_main_agent.collect_initial_request(
        thread_event, plugin.context, astr_main_agent.MainAgentBuildConfig(tool_call_timeout=10)
    )
    thread_req.func_tool = ToolSet(tools=[_tool("whale_skip_reply")])
    await call_event_hook(thread_event, EventType.OnLLMRequestEvent, thread_req)
    thread_context_clean = thread_text not in json.dumps(
        thread_req.contexts or [], ensure_ascii=False
    )
    thread_prompt_none = thread_req.prompt is None
    thread_run = types.SimpleNamespace(messages=[
        Message(role="system", content="人格"),
        Message(role="user", content="旧问题"),
        Message(role="assistant", content="旧回答"),
        Message.model_validate(await thread_req.assemble_context()),
    ])
    await plugin.remember_turn_start(thread_event, thread_run)
    thread_message_unsaved = bool(thread_run.messages[-1]._no_save)

    class EchoSummaryProvider:
        provider_config = {"modalities": None}

        async def text_chat(self, contexts=None, request_max_retries=1):
            blob = json.dumps(
                [getattr(item, "content", item) for item in (contexts or [])],
                ensure_ascii=False,
                default=str,
            )
            if "私密回传" in blob:
                return types.SimpleNamespace(
                    completion_text="摘要：B说这是B的私密回传，其它省略"
                )
            return types.SimpleNamespace(completion_text="摘要：普通旧对话")

    compressor = LLMSummaryCompressor(
        provider=EchoSummaryProvider(),
        keep_recent_ratio=0.15,
        token_counter=EstimateTokenCounter(),
    )
    thread_run.messages = await compressor(thread_run.messages)
    await plugin.rewrite_skip_turn(
        thread_event, thread_run,
        LLMResponse(role="assistant", completion_text="线程回合"),
    )
    thread_kept = []
    skipped_initial_system = False
    for message in thread_run.messages:
        if message.role == "system" and not skipped_initial_system:
            skipped_initial_system = True
            continue
        if message.role in ["assistant", "user"] and message._no_save:
            continue
        thread_kept.append(message)
    saved_thread = dump_messages_with_checkpoints(thread_kept)

    # 线程回传工具走一次真实 FunctionToolExecutor：执行器按
    # handler(event, **tool_args) 调用，thread_id 是可选参数。
    executor_called = {}

    async def executor_callback(event, reply_to_handoff="", intent="", thread_id=""):
        executor_called.update(
            {
                "sender": event.get_sender_id(),
                "reply": reply_to_handoff,
                "intent": intent,
                "thread": thread_id,
            }
        )
        return "已回传"

    executor_tool = plugin_handoffs.thread_reply_tool(executor_callback)
    agent_context = ContextWrapper(
        context=AstrAgentContext(
            context=StarContext.__new__(StarContext), event=thread_event
        )
    )
    async with aclosing(
        FunctionToolExecutor.execute(
            executor_tool,
            agent_context,
            thread_id="thread-compress",
            intent="真实执行器回传",
        )
    ) as results:
        async for _ in results:
            pass
    print(
        "WAKE_PIPELINE_JSON "
        + json.dumps(
            {
                "message_id": event.message_obj.message_id,
                "sender": event.get_sender_id(),
                "session_id": event.message_obj.session_id,
                "own": plugin._is_own_wake(event),
                "forged_own": plugin._is_own_wake(forged),
                "guidance": "[鲸醒]" in request.system_prompt,
                "tools": tool_names,
                "strip_order": strip_order,
                "prompt": request.prompt,
                "deferred_tools": real_req.func_tool.names(),
                "saved": saved,
                "thread_assembled": "来自另一个私聊的内容" in json.dumps(
                    thread_assembled, ensure_ascii=False
                ),
                "thread_saved": "来自另一个私聊的内容" in json.dumps(
                    thread_saved, ensure_ascii=False
                ),
                "thread_context_clean": thread_context_clean,
                "thread_prompt_none": thread_prompt_none,
                "thread_message_unsaved": thread_message_unsaved,
                "thread_compressed": saved_thread,
                "executor_called": executor_called,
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
def test_synthetic_wake_round_reaches_on_llm_request():
    completed = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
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
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    lines = [
        line
        for line in completed.stdout.splitlines()
        if line.startswith("WAKE_PIPELINE_JSON ")
    ]
    assert lines, completed.stdout + completed.stderr
    payload = json.loads(lines[-1][len("WAKE_PIPELINE_JSON ") :])
    assert payload["message_id"].startswith("whale-wake:")
    assert payload["sender"] == "123"
    assert payload["session_id"] == "123"
    assert payload["own"] is True
    assert payload["forged_own"] is False
    assert payload["guidance"] is True
    # 真实的 ToolSet 上摘掉内置工具，别的工具还在
    assert payload["tools"] == ["whale_skip_reply"]
    assert payload["deferred_tools"] == ["whale_handoff_to_chat", "whale_skip_reply", "memory_write"]
    assert payload["saved"][0]["content"] == [{"type": "text", "text": "真实用户正文"}]
    # 线程历史进当轮上下文，但 _no_save 让它不落会话历史
    assert payload["thread_assembled"] is True
    assert payload["thread_saved"] is False
    # 线程唤醒提醒不塞 req.contexts；本轮用户消息整条 _no_save；LLM 压缩
    # 后 B 的回传既不能被摘要带进历史，也不能留下空的 user 消息。
    assert payload["thread_context_clean"] is True
    assert payload["thread_prompt_none"] is True
    assert payload["thread_message_unsaved"] is True
    saved_thread = json.dumps(payload["thread_compressed"], ensure_ascii=False)
    assert "Our previous history conversation summary" in saved_thread
    assert "私密回传" not in saved_thread
    assert '"content": []' not in saved_thread
    assert payload["executor_called"] == {
        "sender": "123",
        "reply": "",
        "intent": "真实执行器回传",
        "thread": "thread-compress",
    }
    # 前提锁在镜像源码上：内置工具在 build_main_agent 里加，钩子在 build 之后
    assert payload["strip_order"] == {
        "build_adds_send_tool": True,
        "hook_after_build": True,
    }
    assert payload["prompt"] == "（系统提醒）小林把你从睡眠中叫醒了。"
