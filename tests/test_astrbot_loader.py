"""用 AstrBot 4.29.4 的真实加载路径验证插件能实例化、注册 4 个工具。

仓库测试里的 ``__astrbot_llm_tool__`` 只是桩上的类属性；这里在
``--network none`` 的临时容器里导入插件并实例化，读取 AstrBot 自己的
``provider.register.llm_tools``，确认注册的正好是 4 个鲸醒工具，并且
加载完成时打了「[whale_wake] 已加载」。环境里没有 docker 或镜像时跳过。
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
import json
import logging
import sys
import types

captured = []


class Capture(logging.Handler):
    def emit(self, record):
        try:
            message = record.getMessage()
        except Exception:
            return
        if "[whale_wake] 已加载" in message:
            captured.append(message)


base = logging.getLogger("astrbot")
base.setLevel(logging.INFO)
base.addHandler(Capture())

package = types.ModuleType("astrbot_plugin_whale_wake")
package.__path__ = ["/plugin"]
sys.modules["astrbot_plugin_whale_wake"] = package

import astrbot_plugin_whale_wake.main as main_module  # noqa: E402


class FakeContext:
    def get_config(self, umo=None):
        return {"provider_settings": {}}


main_module.WhaleWakePlugin(FakeContext(), {})

from astrbot.core.agent.message import Message, TextPart  # noqa: E402
from astrbot.core.provider.register import llm_tools  # noqa: E402
from astrbot.core.star.filter.event_message_type import (  # noqa: E402
    EventMessageType,
    EventMessageTypeFilter,
)
from astrbot.core.star.star_handler import (  # noqa: E402
    star_handlers_registry,
)

import astrbot_plugin_whale_wake.core.skip as skip_module  # noqa: E402

TOOL_CALL = [
    {"id": "call-1", "function": {"name": "wake_skip", "arguments": "{}"}}
]


def make_run_context(sent_text=""):
    context = types.SimpleNamespace(
        messages=[
            Message(role="system", content="测试人设"),
            Message(role="user", content=[TextPart(text="你好")]),
        ]
    )
    begin = skip_module.mark_begin(context)
    context.messages.extend(
        [
            Message(
                role="assistant",
                content=[TextPart(text=sent_text)] if sent_text else None,
                tool_calls=TOOL_CALL,
            ),
            Message(role="tool", content="已执行", tool_call_id="call-1"),
            Message(role="user", content=[TextPart(text="Stop output.")]),
            Message(role="assistant", content=[TextPart(text="Output stopped.")]),
        ]
    )
    return context, begin


rewritten, rewritten_begin = make_run_context()
rewritten_outcome = skip_module.apply(rewritten, rewritten_begin)

kept, kept_begin = make_run_context("已经说出口的话")
kept_outcome = skip_module.apply(kept, kept_begin)

ours = [
    handler
    for handler in star_handlers_registry.star_handlers_map.values()
    if handler.handler_module_path == "astrbot_plugin_whale_wake.main"
]
gate = next(handler for handler in ours if handler.handler_name == "gate_blocked")
gate_filters = [
    item for item in gate.event_filters if isinstance(item, EventMessageTypeFilter)
]

print(
    "LOAD_JSON "
    + json.dumps(
        {
            "tools": sorted(tool.name for tool in llm_tools.func_list),
            "loaded": bool(captured),
            "hooks": sorted(handler.handler_name for handler in ours),
            "gate": {
                "priority": gate.extras_configs.get("priority"),
                "private": bool(
                    gate_filters
                    and gate_filters[0].event_message_type
                    == EventMessageType.PRIVATE_MESSAGE
                ),
            },
            "skip": {
                "rewritten": rewritten_outcome,
                "rewritten_roles": [m.role for m in rewritten.messages],
                "marker": rewritten.messages[-1].model_dump(),
                "kept": kept_outcome,
                "kept_len": len(kept.messages),
            },
        }
    )
)
"""

EXPECTED = ["wake_block", "wake_log", "wake_skip", "wake_unblock"]
EXPECTED_HOOKS = [
    "gate_blocked",
    "inject_private_guidance",
    "queue_private_turn",
    "remember_turn_start",
    "rewrite_skip_turn",
    "wake_block",
    "wake_log",
    "wake_skip",
    "wake_unblock",
]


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
def test_astrbot_loads_plugin_and_registers_four_tools():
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
        if line.startswith("LOAD_JSON ")
    ]
    assert lines, completed.stdout + completed.stderr
    payload = json.loads(lines[-1][len("LOAD_JSON ") :])
    assert payload["tools"] == EXPECTED
    assert payload["loaded"] is True
    assert payload["hooks"] == EXPECTED_HOOKS
    assert payload["gate"] == {"priority": 200, "private": True}
    # 不回的历史改写用真实的 Message / TextPart 跑一遍
    assert payload["skip"]["rewritten"] == "rewritten"
    assert payload["skip"]["rewritten_roles"] == ["system", "user", "assistant"]
    assert payload["skip"]["marker"] == {
        "role": "assistant",
        "content": [{"type": "text", "text": "（这次我选择不回）"}],
    }
    assert payload["skip"]["kept"] == "kept_text"
    assert payload["skip"]["kept_len"] == 6
