"""用 AstrBot 4.29.4 的真实加载路径验证插件能实例化、注册 9 个工具。

仓库测试里的 ``__astrbot_llm_tool__`` 只是桩上的类属性；这里在
``--network none`` 的临时容器里导入插件并实例化，读取 AstrBot 自己的
``provider.register.llm_tools``，确认注册的正好是 9 个鲸醒工具，并且
加载完成时打了「[whale_wake] 已加载」。环境里没有 docker 或镜像时跳过。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "astrbot:4.29.4-dev"

DRIVER = r"""
import asyncio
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


plugin = main_module.WhaleWakePlugin(FakeContext(), {})

from astrbot.core.agent.message import Message, TextPart  # noqa: E402
from astrbot.core.provider.register import llm_tools  # noqa: E402
from astrbot.core.star.filter.event_message_type import (  # noqa: E402
    EventMessageType,
    EventMessageTypeFilter,
)
from astrbot.core.star.star_handler import (  # noqa: E402
    star_handlers_registry,
)

import astrbot.builtin_stars.astrbot.main as builtin_main  # noqa: E402,F401
import astrbot_plugin_whale_wake.core.handoff as handoff_module  # noqa: E402
import astrbot_plugin_whale_wake.core.skip as skip_module  # noqa: E402

REASON = "对方说了 AAA 这句原文"
TOOL_CALL = [
    {
        "id": "call-1",
        "function": {
            "name": "whale_skip_reply",
            "arguments": json.dumps({"reason": REASON}, ensure_ascii=False),
        },
    }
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


def scaffold():
    return [
        Message(role="assistant", content=None, tool_calls=TOOL_CALL),
        Message(role="tool", content="已执行", tool_call_id="call-1"),
        Message(role="user", content=[TextPart(text="Stop output.")]),
        Message(role="assistant", content=[TextPart(text="Output stopped.")]),
    ]


rewritten, rewritten_begin = make_run_context()
rewritten_outcome = skip_module.apply(rewritten, rewritten_begin)

kept, kept_begin = make_run_context("已经说出口的话")
kept_outcome = skip_module.apply(kept, kept_begin)
kept_dump = json.dumps(
    [message.model_dump() for message in kept.messages], ensure_ascii=False
)

# on_agent_begin 之后 AstrBot 会按上下文策略整段替换 messages：按同一个
# 当前用户消息对象重新定位边界
compressed = types.SimpleNamespace(
    messages=[
        Message(role="system", content="测试人设"),
        Message(role="user", content=[TextPart(text="旧消息")]),
        Message(role="assistant", content=[TextPart(text="旧回复")]),
        Message(role="user", content=[TextPart(text="你好")]),
    ]
)
compressed_begin = skip_module.mark_begin(compressed)
anchor = compressed.messages[-1]
compressed.messages = [compressed.messages[0], anchor] + scaffold()
compressed_outcome = skip_module.apply(compressed, compressed_begin)


class HookEvent:
    def __init__(self):
        self._extras = {}

    def get_extra(self, key=None, default=None):
        if key is None:
            return dict(self._extras)
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def is_private_chat(self):
        return True

    def get_platform_name(self):
        return "aiocqhttp"


hook_context = types.SimpleNamespace(
    messages=[
        Message(role="system", content="测试人设"),
        Message(role="user", content=[TextPart(text="你好")]),
    ]
)
hook_event = HookEvent()
# 走真实的 on_agent_begin 钩子记位置，再走 on_agent_done 改写
asyncio.run(plugin.remember_turn_start(hook_event, hook_context))
hook_context.messages.extend(scaffold())
hook_event.set_extra(skip_module.SKIP_FLAG, True)
asyncio.run(plugin.rewrite_skip_turn(hook_event, hook_context, None))

# 读线程的工具交换在真实 Message 结构上也要能整组摘掉，结果不进历史。
read_context = types.SimpleNamespace(
    messages=[
        Message(role="system", content="测试人设"),
        Message(role="user", content=[TextPart(text="你好")]),
        Message(
            role="assistant",
            content=None,
            tool_calls=[{
                "id": "read-1",
                "function": {"name": "whale_read_thread", "arguments": "{}"},
            }],
        ),
        Message(role="tool", content="其他私聊的内容", tool_call_id="read-1"),
        Message(role="assistant", content=[TextPart(text="正式回复")]),
    ]
)
handoff_module.discard_tool_history(
    read_context,
    types.SimpleNamespace(original=tuple(read_context.messages[:2])),
    lambda name, arguments: name == "whale_read_thread",
)
read_roles = [message.role for message in read_context.messages]
read_dump = json.dumps(
    [message.model_dump() for message in read_context.messages], ensure_ascii=False
)


async def delivery_probe(should_skip, streaming, *, fail=False, fail_send=False, placeholder=False):
    from astrbot.core.astr_agent_run_util import run_agent
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal
    from astrbot.core.message.message_event_result import MessageChain
    from astrbot.core.provider.entities import LLMResponse
    from astrbot_plugin_whale_wake.core.silent_output import ENABLED, ON_REPLY_SENT

    assert internal.run_agent is not run_agent or hasattr(run_agent, "__wrapped__")
    output = []
    event = HookEvent()
    event.set_extra(ENABLED, True)
    event.get_platform_id = event.get_platform_name = lambda: "webchat"
    event.get_sender_name = lambda: "测试用户"
    event.unified_msg_origin = "webchat:FriendMessage:001"
    event.is_stopped = lambda: False
    event.trace = types.SimpleNamespace(record=lambda *args, **kwargs: None)
    event.set_result = lambda result: setattr(event, "result", result)
    event.get_result = lambda: getattr(event, "result", None)
    event.clear_result = lambda: event.set_result(None)

    async def send(chain):
        output.append(chain.get_plain_text())

    event.send = send
    confirmed = []
    event.set_extra(ON_REPLY_SENT, lambda: confirmed.append(True))

    async def ignore_completion(*args):
        pass

    class Runner:
        agent_hooks = types.SimpleNamespace(on_agent_done=ignore_completion)
        run_context = types.SimpleNamespace(context=types.SimpleNamespace(event=event))
        finished = False
        def done(self):
            return self.finished
        def request_stop(self):
            pass
        async def step(self):
            if placeholder:
                text = "（这次也不回）"
                if streaming:
                    for part in ("（这次", "也不回）"):
                        yield types.SimpleNamespace(
                            type="streaming_delta", data={"chain": MessageChain().message(part)}
                        )
                turn = types.SimpleNamespace(messages=[Message(role="user", content="再次打招呼")])
                event.set_extra(skip_module.SKIP_BEGIN, skip_module.mark_begin(turn))
                turn.messages.append(Message(role="assistant", content=text))
                response = LLMResponse(role="assistant", completion_text=text)
                await plugin.rewrite_skip_turn(event, turn, response)
                assert [message.role for message in turn.messages] == ["user"]
                assert not response.completion_text and not response.result_chain
                self.finished = True
                return
            yield types.SimpleNamespace(
                type="streaming_delta" if streaming else "llm_result",
                data={"chain": MessageChain().message("草稿")},
            )
            yield types.SimpleNamespace(type="tool_call", data={"chain": MessageChain().message("工具状态")})
            assert output == []
            self.finished = True
            if fail:
                raise RuntimeError("terminal-test-error")
            if should_skip:
                event.set_extra(skip_module.SUPPRESSED, True)
                yield types.SimpleNamespace(type="aborted", data={})
            else:
                yield types.SimpleNamespace(
                    type="streaming_delta" if streaming else "llm_result",
                    data={"chain": MessageChain().message("正式回复")},
                )

    runner = Runner()
    runner.streaming = streaming
    async for chain in internal.run_agent(runner):
        if chain.chain:
            if not streaming:
                assert event.get_result().chain == chain.chain
            if not streaming:
                if fail_send:
                    continue
                await event.send(chain)
            else:
                output.append(chain.get_plain_text())
    assert event.send is send
    if fail:
        assert "terminal-test-error" in event.get_result().get_plain_text()
    assert len(confirmed) == (0 if streaming or should_skip or fail_send or placeholder else 1 if fail else 2)
    return output

assert asyncio.run(delivery_probe(True, False)) == []
assert asyncio.run(delivery_probe(True, True)) == []
for _ in range(3):
    assert asyncio.run(delivery_probe(False, False, placeholder=True)) == []
    assert asyncio.run(delivery_probe(False, True, placeholder=True)) == []
assert asyncio.run(delivery_probe(False, False)) == ["草稿", "工具状态", "正式回复"]
assert asyncio.run(delivery_probe(False, True)) == ["草稿", "工具状态", "正式回复"]
assert asyncio.run(delivery_probe(False, False, fail=True)) == ["草稿", "工具状态"]
assert asyncio.run(delivery_probe(False, False, fail_send=True)) == ["工具状态"]

ours = [
    handler
    for handler in star_handlers_registry.star_handlers_map.values()
    if handler.handler_module_path == "astrbot_plugin_whale_wake.main"
]
gate = next(handler for handler in ours if handler.handler_name == "gate_blocked")
gate_filters = [
    item for item in gate.event_filters if isinstance(item, EventMessageTypeFilter)
]
builtin = next(
    handler
    for handler in star_handlers_registry.star_handlers_map.values()
    if handler.handler_name == "handle_empty_mention"
)

print(
    "LOAD_JSON "
    + json.dumps(
        {
            "tools": sorted(tool.name for tool in llm_tools.func_list),
            "tool_parameters": {
                tool.name: tool.parameters for tool in llm_tools.func_list
            },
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
            "builtin_priority": builtin.extras_configs.get("priority"),
            "skip": {
                "rewritten": rewritten_outcome,
                "rewritten_roles": [m.role for m in rewritten.messages],
                "last_user": rewritten.messages[-1].model_dump(),
                "kept": kept_outcome,
                "kept_roles": [m.role for m in kept.messages],
                "kept_text": kept.messages[-1].content[0].text,
                "kept_has_reason": REASON in kept_dump,
                "kept_has_tool_calls": any(m.tool_calls for m in kept.messages),
                "compressed": compressed_outcome,
                "compressed_roles": [m.role for m in compressed.messages],
                "hook_roles": [m.role for m in hook_context.messages],
                "hook_marker": hook_context.messages[-1].model_dump(),
            },
            "read_history": {
                "roles": read_roles,
                "has_content": "其他私聊的内容" in read_dump,
            },
        }
    )
)
"""

EXPECTED = [
    "whale_block_contact",
    "whale_cancel_wakeup",
    "whale_handoff_to_chat",
    "whale_list_actions",
    "whale_read_thread",
    "whale_schedule_wakeup",
    "whale_skip_reply",
    "whale_start_sleep",
    "whale_unblock_contact",
]
EXPECTED_HOOKS = [
    "admin_wake",
    "gate_blocked",
    "inject_deferred_handoffs",
    "inject_private_guidance",
    "prepare_wake_round",
    "queue_private_turn",
    "release_after_message",
    "remember_turn_start",
    "rewrite_skip_turn",
    "settle_deferred_handoffs",
    "start_wake_runtime",
    "whale_block_contact",
    "whale_cancel_wakeup",
    "whale_handoff_to_chat",
    "whale_list_actions",
    "whale_read_thread",
    "whale_schedule_wakeup",
    "whale_skip_reply",
    "whale_start_sleep",
    "whale_unblock_contact",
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
def test_astrbot_loads_plugin_and_registers_nine_tools():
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
    parameters = payload["tool_parameters"]
    assert parameters["whale_read_thread"]["properties"] == {
        "thread_id": {"type": "string", "description": "递话线程 ID"},
    }
    for name in EXPECTED:
        if name == "whale_read_thread":
            continue
        assert parameters[name]["properties"]["reason"]["type"] == "string"
        assert "reason" not in parameters[name].get("required", [])
    sleep_schema = parameters["whale_start_sleep"]
    assert sleep_schema["properties"]["choice"]["type"] == "string"
    assert "choice" not in sleep_schema.get("required", [])
    properties = parameters["whale_handoff_to_chat"]["properties"]
    assert {name: spec["type"] for name, spec in properties.items()} == {
        "target": "string", "intent": "string", "reason": "string",
        "mode": "string", "reply_to_source": "boolean", "reply_to_handoff": "string",
        "wait_for_reply": "boolean", "thread_id": "string",
    }
    for optional in (
        "mode", "reply_to_source", "reply_to_handoff", "wait_for_reply", "thread_id",
    ):
        assert optional not in parameters["whale_handoff_to_chat"].get("required", [])
    assert "ASCII 数字 0–9" in properties["target"]["description"]
    assert payload["loaded"] is True
    assert payload["hooks"] == EXPECTED_HOOKS
    # 门卫必须排在 AstrBot 内置的空 mention 处理器前面
    assert payload["gate"] == {"priority": sys.maxsize, "private": True}
    assert payload["gate"]["priority"] > payload["builtin_priority"]
    assert payload["builtin_priority"] == sys.maxsize - 1
    # 不回的历史改写用真实的 Message / TextPart 跑一遍
    assert payload["skip"]["rewritten"] == "rewritten"
    assert payload["skip"]["rewritten_roles"] == ["system", "user"]
    # 已经说出文字：保留文字，去掉 abort 脚手架、tool_calls 和 reason
    assert payload["skip"]["kept"] == "rewritten"
    assert payload["skip"]["kept_roles"] == ["system", "user"]
    assert payload["skip"]["kept_text"] == "你好"
    assert payload["skip"]["kept_has_reason"] is False
    assert payload["skip"]["kept_has_tool_calls"] is False
    # 压缩替换 messages 后仍按当前用户消息找到边界
    assert payload["skip"]["compressed"] == "rewritten"
    assert payload["skip"]["compressed_roles"] == ["system", "user"]
    # 真实的 on_agent_done 钩子走一遍
    assert payload["skip"]["hook_roles"] == ["system", "user"]
    # 读线程的工具交换从历史里摘掉，正文不留下
    assert payload["read_history"] == {
        "roles": ["system", "user", "assistant"],
        "has_content": False,
    }
