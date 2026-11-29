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
import inspect
import json
import sys
import types

from astrbot.api import FunctionTool, ToolSet
from astrbot.api.star import StarTools
from astrbot.core import astr_main_agent
from astrbot.core.pipeline.context_utils import call_event_hook
from astrbot.core.pipeline.process_stage.method.agent_sub_stages import (  # noqa: E402
    internal as internal_module,
)
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.star.star import star_map
from astrbot.core.star.star_handler import EventType, star_handlers_registry

package = types.ModuleType("astrbot_plugin_whale_wake")
package.__path__ = ["/plugin"]
sys.modules["astrbot_plugin_whale_wake"] = package
import astrbot_plugin_whale_wake.main as plugin_main  # noqa: E402
import astrbot_plugin_whale_wake.core.wake as wake_module  # noqa: E402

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


class Context:
    platform_manager = PlatformManager()

    def get_config(self, umo=None):
        return {"provider_settings": {}}


StarTools._context = Context()
plugin = plugin_main.WhaleWakePlugin(Context(), {})
for handler in star_handlers_registry.star_handlers_map.values():
    if handler.handler_module_path == "astrbot_plugin_whale_wake.main":
        handler.handler = types.MethodType(handler.handler, plugin)


class Request:
    def __init__(self):
        self.system_prompt = ""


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
    wake_round = wake_module.WakeRound(
        platform_id="Bot-A",
        umo="Bot-A:FriendMessage:123",
        sender_id="123",
        peer_name="小林",
        text="（系统提醒）你刚醒，这里有 1 条未读。",
    )
    delivered = await plugin._commit_wake_round(wake_round)
    event = COMMITTED[0]
    event.plugins_name = None
    request = Request()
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
    print(
        "WAKE_PIPELINE_JSON "
        + json.dumps(
            {
                "delivered": delivered,
                "message_id": event.message_obj.message_id,
                "sender": event.get_sender_id(),
                "session_id": event.message_obj.session_id,
                "own": plugin._is_own_wake(event),
                "forged_own": plugin._is_own_wake(forged),
                "guidance": "[鲸醒]" in request.system_prompt,
                "tools": tool_names,
                "strip_order": strip_order,
                "text": event.get_message_str(),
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
    assert payload["delivered"] is True
    assert payload["message_id"].startswith("whale-wake:")
    assert payload["sender"] == "123"
    assert payload["session_id"] == "123"
    assert payload["own"] is True
    assert payload["forged_own"] is False
    assert payload["guidance"] is True
    # 真实的 ToolSet 上摘掉内置工具，别的工具还在
    assert payload["tools"] == ["whale_skip_reply"]
    # 前提锁在镜像源码上：内置工具在 build_main_agent 里加，钩子在 build 之后
    assert payload["strip_order"] == {
        "build_adds_send_tool": True,
        "hook_after_build": True,
    }
    assert payload["text"].startswith("（系统提醒）")
