"""用 AstrBot 4.29.4 的真实管道验证门卫挡在指令和空 mention 之前。

这里起一次性容器，把插件、AstrBot 内置的 handle_empty_mention 和一个假
指令 handler 都注册进真实的 ``star_handlers_registry``，再跑真实的
``WakingCheckStage`` / ``StarRequestSubStage``：

- 被拉黑者发指令：指令不执行、事件被停；
- 被拉黑者只发唤醒前缀：内置空 mention 处理器不会产生 ProviderRequest；
- 未拉黑者发同一条指令：照常执行；
- 睡着时只接受管理员发来的完整原始唤醒指令，普通私聊仍记未读。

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
import json
import sys
import types

from astrbot.core.config.default import DEFAULT_CONFIG
from astrbot.core.message.components import Image, Plain
from astrbot.core.pipeline.process_stage.method.star_request import StarRequestSubStage
from astrbot.core.pipeline.waking_check.stage import WakingCheckStage
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.star.star import star_map
from astrbot.core.star.star_handler import star_handlers_registry
from astrbot.api.event import filter

package = types.ModuleType("astrbot_plugin_whale_wake")
package.__path__ = ["/plugin"]
sys.modules["astrbot_plugin_whale_wake"] = package
import astrbot_plugin_whale_wake.main as plugin_main  # noqa: E402
import astrbot.builtin_stars.astrbot.main  # noqa: E402,F401


class Event(AstrMessageEvent):
    async def send(self, chain):
        pass


class ConversationManager:
    def __init__(self):
        self.history = {}

    async def get_curr_conversation_id(self, umo):
        return umo

    async def get_conversation(self, umo, cid):
        return types.SimpleNamespace(history=json.dumps(self.history.get(umo, [])))

    async def update_conversation(self, umo, cid, *, history):
        self.history[umo] = history


class PluginContext:
    conversation_manager = ConversationManager()

    def get_config(self, umo=None):
        return {"provider_settings": {}}


star_map["astrbot_plugin_whale_wake.main"] = types.SimpleNamespace(
    name="astrbot_plugin_whale_wake",
    activated=True,
    reserved=False,
    display_name="鲸醒",
)
star_map["astrbot.builtin_stars.astrbot.main"] = types.SimpleNamespace(
    name="astrbot",
    activated=True,
    reserved=True,
    display_name="astrbot",
)
star_map["__main__"] = types.SimpleNamespace(
    name="probe_command",
    activated=True,
    reserved=False,
    display_name="probe",
)

COMMAND_RUNS = []


@filter.command("wake_probe")
async def probe_command(event):
    COMMAND_RUNS.append(1)


plugin = plugin_main.WhaleWakePlugin(PluginContext(), {})
plugin.store.add_block("Bot-A", "123", "小林", "骚扰")

for handler in star_handlers_registry.star_handlers_map.values():
    if handler.handler_module_path == "astrbot_plugin_whale_wake.main":
        handler.handler = types.MethodType(handler.handler, plugin)


def make_event(text, sender_id="123", attachment=False):
    msg = AstrBotMessage()
    msg.self_id = "10000"
    msg.type = MessageType.FRIEND_MESSAGE
    msg.sender = MessageMember(user_id=sender_id, nickname="小林")
    msg.session_id = sender_id
    msg.message = [Plain(text)]
    if attachment:
        msg.message.append(Image(file="https://example.invalid/attachment.png"))
    msg.message_str = text
    msg.message_id = "1001"
    return Event(
        text,
        msg,
        PlatformMetadata(name="aiocqhttp", description="probe", id="Bot-A"),
        sender_id,
    )


cfg = copy.deepcopy(DEFAULT_CONFIG)
cfg["wake_prefix"] = ["/"]
cfg["admins_id"] = ["123", "999"]
cfg["plugin_set"] = ["*"]
cfg["platform_settings"]["empty_mention_waiting"] = True
cfg["platform_settings"]["empty_mention_waiting_need_reply"] = True
cfg["platform_settings"]["friend_message_needs_wake_prefix"] = False
ctx = types.SimpleNamespace(
    astrbot_config=cfg,
    db_helper=None,
    astrbot_config_id="default",
    plugin_manager=None,
)


async def run_event(text, sender_id, attachment=False):
    event = make_event(text, sender_id, attachment)
    waking = WakingCheckStage()
    await waking.initialize(ctx)
    await waking.process(event)
    activated = [h.handler_name for h in event.get_extra("activated_handlers") or []]

    request_stage = StarRequestSubStage()
    await request_stage.initialize(ctx)
    yielded = []
    async for item in request_stage.process(event):
        yielded.append(type(item).__name__)
    return {
        "activated": [
            name for name in activated
            if name in ("gate_blocked", "admin_wake", "probe_command", "handle_empty_mention")
        ],
        "yielded": yielded,
        "stopped": event.is_stopped(),
        "command_runs": len(COMMAND_RUNS),
        "unread": sum(item.count for item in plugin.store.list_unread()),
        "sleeping": plugin.wake_runtime.is_sleeping("Bot-A"),
        "raw": event.message_obj.message_str,
        "rewritten": event.message_str,
    }


async def main():
    blocked_command = await run_event("/wake_probe", "123")
    blocked_empty = await run_event("/", "123")
    allowed_command = await run_event("/wake_probe", "456")
    plugin.wake_runtime.sleep(None, platform_id="Bot-A")
    wake_commands = [
        await run_event(*args)
        for args in (
            ("wake", "999"),
            ("wake up", "999"),
            ("/wake up", "999"),
            ("/wake", "456"),  # 非管理员
            ("/wake", "123"),  # 拉黑的管理员
            ("/wake", "999", True),  # 文字匹配，但消息带附件
            ("  /wake  ", "999"),
        )
    ]
    plugin.config = {"wake": {"wake_command": "/wake up"}}
    plugin.wake_runtime.sleep(None, platform_id="Bot-A")
    configured_wake = await run_event("/wake up", "999")
    print(
        "GATE_JSON "
        + json.dumps(
            {
                "blocked_command": blocked_command,
                "blocked_empty": blocked_empty,
                "allowed_command": allowed_command,
                "wake_commands": wake_commands,
                "configured_wake": configured_wake,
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
def test_gate_runs_before_commands_and_empty_mention():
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
        if line.startswith("GATE_JSON ")
    ]
    assert lines, completed.stdout + completed.stderr
    payload = json.loads(lines[-1][len("GATE_JSON ") :])

    blocked_command = payload["blocked_command"]
    assert blocked_command["stopped"] is True
    assert "probe_command" in blocked_command["activated"]
    assert blocked_command["command_runs"] == 0  # 指令不执行
    assert blocked_command["activated"][0] == "gate_blocked"

    blocked_empty = payload["blocked_empty"]
    assert blocked_empty["stopped"] is True
    assert "handle_empty_mention" in blocked_empty["activated"]
    assert blocked_empty["activated"][0] == "gate_blocked"
    # 内置空 mention 处理器没机会 yield ProviderRequest，也就不会跑模型
    assert "ProviderRequest" not in blocked_empty["yielded"]

    allowed_command = payload["allowed_command"]
    assert allowed_command["command_runs"] == 1  # 没拉黑的人照常执行

    commands = payload["wake_commands"]
    assert all(item["stopped"] for item in commands)
    assert [item["sleeping"] for item in commands] == [True] * 6 + [False]
    assert [item["unread"] for item in commands] == [1, 2, 3, 4, 4, 5, 5]
    assert commands[-2]["raw"] == "/wake"
    assert commands[0]["raw"] == commands[0]["rewritten"] == "wake"
    assert commands[2]["raw"] == "/wake up"
    assert commands[2]["rewritten"] == "wake up"
    assert commands[-1]["raw"] == "  /wake  "
    assert commands[-1]["rewritten"] == "wake"
    assert "admin_wake" not in commands[3]["activated"]
    assert payload["configured_wake"]["sleeping"] is False
    assert payload["configured_wake"]["rewritten"] == "wake up"
