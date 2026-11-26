"""用 AstrBot 4.29.4 的真实管道验证门卫挡在指令和空 mention 之前。

这里起一次性容器，把插件、AstrBot 内置的 handle_empty_mention 和一个假
指令 handler 都注册进真实的 ``star_handlers_registry``，再跑真实的
``WakingCheckStage`` / ``StarRequestSubStage``：

- 被拉黑者发指令：指令不执行、事件被停；
- 被拉黑者只发唤醒前缀：内置空 mention 处理器不会产生 ProviderRequest；
- 未拉黑者发同一条指令：照常执行。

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
from astrbot.core.message.components import Plain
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


class PluginContext:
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


def make_event(text, sender_id="123"):
    msg = AstrBotMessage()
    msg.self_id = "10000"
    msg.type = MessageType.FRIEND_MESSAGE
    msg.sender = MessageMember(user_id=sender_id, nickname="小林")
    msg.session_id = sender_id
    msg.message = [Plain(text)]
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
cfg["admins_id"] = []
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


async def run_event(text, sender_id):
    event = make_event(text, sender_id)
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
        "activated": [name for name in activated if name in ("gate_blocked", "probe_command", "handle_empty_mention")],
        "yielded": yielded,
        "stopped": event.is_stopped(),
        "command_runs": len(COMMAND_RUNS),
    }


async def main():
    blocked_command = await run_event("/wake_probe", "123")
    blocked_empty = await run_event("/", "123")
    allowed_command = await run_event("/wake_probe", "456")
    print(
        "GATE_JSON "
        + json.dumps(
            {
                "blocked_command": blocked_command,
                "blocked_empty": blocked_empty,
                "allowed_command": allowed_command,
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
