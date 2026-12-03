"""用 AstrBot 4.30.3 的真实加载路径验证插件能实例化、注册 9 个工具。

仓库测试里的 ``__astrbot_llm_tool__`` 只是桩上的类属性；这里在
``--network none`` 的临时容器里导入插件并实例化，读取 AstrBot 自己的
``provider.register.llm_tools``，确认注册的正好是 9 个鲸醒工具，并且
加载完成时打了「[whale_wake] 已加载」。同一个进程里再用假的 ``turn`` 和
``present_turn`` 验证静默缓冲钩子挂在 ``internal.present_turn`` 上。
环境里没有 docker 或镜像时跳过；没有真实 AstrBot 时，进程内的钩子
用例也跳过。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "astrbot:4.30.3-dev"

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


from astrbot.core import agent_output  # noqa: E402
from astrbot.core.message.message_event_result import (  # noqa: E402
    MessageChain,
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.pipeline.process_stage.method.agent_sub_stages import (  # noqa: E402
    internal,
)
from astrbot.core.provider.entities import LLMResponse  # noqa: E402

# 插件构造时 install() 已经把 internal.present_turn 换成缓冲版
patched_on_load = internal.present_turn is not agent_output.present_turn
wrapped_real = internal.present_turn.__wrapped__ is agent_output.present_turn
plugin._silent_output.__exit__(None, None, None)
plugin._silent_output = None
restored_on_exit = internal.present_turn is agent_output.present_turn


# 用假的 turn/present_turn 跑一遍静默缓冲，返回实际发出去的链。
async def delivery_probe(mode, streaming=False):
    from astrbot_plugin_whale_wake.core import silent_output
    from astrbot_plugin_whale_wake.core.silent_output import ENABLED

    delivered = []
    seen = {}
    event = HookEvent()
    event.set_extra(ENABLED, mode != "pass")
    event.get_platform_id = event.get_platform_name = lambda: "webchat"
    event.get_sender_name = lambda: "测试用户"
    event.unified_msg_origin = "webchat:FriendMessage:001"
    event.is_stopped = lambda: False
    event.trace = types.SimpleNamespace(record=lambda *args, **kwargs: None)
    event.set_result = lambda result: setattr(event, "result", result)
    event.get_result = lambda: getattr(event, "result", None)
    event.clear_result = lambda: event.set_result(None)

    async def send(chain):
        delivered.append(chain.get_plain_text())

    event.send = send
    turn = types.SimpleNamespace(input=types.SimpleNamespace(event=event))

    async def present(turn, *args, **kwargs):
        # 真实 present_turn 的签名是 (turn, *, streaming, ...)
        assert turn.input.event is event
        assert args == ()
        seen["streaming"] = kwargs.get("streaming")
        if mode == "direct":
            # 发送工具在回合中间直接 event.send：必须等回合结束再发，
            # 占位链不能漏给用户
            await event.send(MessageChain().message("（这次也不回）"))
            await event.send(MessageChain().message("工具直发"))
            seen["delivered_mid"] = list(delivered)
            return
        if mode == "raise":
            yield MessageChain().message("草稿")
            raise RuntimeError("terminal-test-error")
        if mode == "placeholder":
            yield MessageChain().message("（这次")
            yield MessageChain().message("也不回）")
            run_context = types.SimpleNamespace(
                messages=[Message(role="user", content="再次打招呼")]
            )
            event.set_extra(
                skip_module.SKIP_BEGIN, skip_module.mark_begin(run_context)
            )
            run_context.messages.append(
                Message(role="assistant", content="（这次也不回）")
            )
            response = LLMResponse(role="assistant", completion_text="（这次也不回）")
            await plugin.rewrite_skip_turn(event, run_context, response)
            assert [message.role for message in run_context.messages] == ["user"]
            assert not response.completion_text and not response.result_chain
            seen["delivered_mid"] = list(delivered)
            return
        yield MessageChain().message("草稿")
        seen["delivered_mid"] = list(delivered)
        if mode == "skip":
            event.set_extra(skip_module.SUPPRESSED, True)
            return
        yield MessageChain().message("正式回复")

    terminal = MessageEventResult().set_result_content_type(
        ResultContentType.AGENT_RUNNER_ERROR
    )
    stream_result = None
    if streaming:
        # internal.py 在流式模式下先把整条异步流挂到事件结果上
        stream_result = MessageEventResult().set_result_content_type(
            ResultContentType.STREAMING_RESULT
        )
        stream_result.set_async_stream(iter(()))
        event.set_result(stream_result)
    elif mode == "terminal":
        # AstrBot 可能只在事件上留一个最终错误，不把错误当链发出来
        event.set_result(terminal)

    internal.present_turn = present
    error = None
    try:
        with silent_output.install():
            assert internal.present_turn is not present
            assert internal.present_turn.__wrapped__ is present
            async for chain in internal.present_turn(turn, streaming=streaming):
                if streaming:
                    delivered.append(chain.get_plain_text())
                    continue
                # 模拟 internal.py：结果由消费侧设置，再交给 respond 阶段发送
                event.set_result(
                    MessageEventResult(
                        chain=chain.chain,
                        result_content_type=ResultContentType.LLM_RESULT,
                    )
                )
                await event.send(chain)
                event.clear_result()
    except RuntimeError as exc:
        error = str(exc)
    finally:
        assert internal.present_turn is present
    assert event.send is send
    return {
        "delivered": delivered,
        "mid": seen.get("delivered_mid"),
        "streaming": seen.get("streaming"),
        "error": error,
        "terminal": (event.get_result() is terminal) if mode == "terminal" else None,
        "stream_result_kept": (event.get_result() is stream_result)
        if streaming
        else None,
    }


probe_pass = asyncio.run(delivery_probe("pass"))
probe_buffered = asyncio.run(delivery_probe("buffer"))
probe_streaming = asyncio.run(delivery_probe("buffer", streaming=True))
probe_skip = asyncio.run(delivery_probe("skip"))
probe_placeholder = asyncio.run(delivery_probe("placeholder"))
probe_direct = asyncio.run(delivery_probe("direct"))
probe_raise = asyncio.run(delivery_probe("raise"))
probe_terminal = asyncio.run(delivery_probe("terminal"))

# 关闭 ENABLED：链边产边发，不缓冲
assert probe_pass["delivered"] == ["草稿", "正式回复"]
assert probe_pass["mid"] == ["草稿"]
assert probe_pass["streaming"] is False
# 打开 ENABLED：回合跑完前一条都不发，跑完按原顺序补发
assert probe_buffered["delivered"] == ["草稿", "正式回复"]
assert probe_buffered["mid"] == []
assert probe_streaming["delivered"] == ["草稿", "正式回复"]
assert probe_streaming["mid"] == []
assert probe_streaming["streaming"] is True
assert probe_streaming["stream_result_kept"] is True
# 不回 / 占位链：一条都不发
assert probe_skip["delivered"] == []
assert probe_placeholder["delivered"] == []
# 回合中间的直发也压到回合结束后再发，占位链过滤掉
assert probe_direct["delivered"] == ["工具直发"]
assert probe_direct["mid"] == []
# present_turn 抛错时不把半截草稿漏出去，异常照常上抛
assert probe_raise["delivered"] == []
assert probe_raise["error"] == "terminal-test-error"
# 最终错误留在事件上，不被前面的草稿覆盖
assert probe_terminal["delivered"] == ["草稿", "正式回复"]
assert probe_terminal["terminal"] is True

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
            "silent_output": {
                "patched_on_load": patched_on_load,
                "wrapped_real": wrapped_real,
                "restored_on_exit": restored_on_exit,
                "pass": probe_pass,
                "buffered": probe_buffered,
                "streaming": probe_streaming,
                "skip": probe_skip,
                "placeholder": probe_placeholder,
                "direct": probe_direct,
                "raise": probe_raise,
                "terminal": probe_terminal,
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

# 没有 docker 的机器（比如 astrbot 容器内部）直接跑这段：只要真实的 AstrBot
# 能导入，就用假的 turn/present_turn 验证 install() 换的是 present_turn。
HOOK_PROBE = r"""
import asyncio
import json
import os
import sys
import types

try:
    import astrbot  # noqa: F401
except ImportError:
    raise SystemExit(86)

package = types.ModuleType("whale_wake_hook_probe")
package.__path__ = [os.getcwd()]
sys.modules["whale_wake_hook_probe"] = package

from astrbot.core import agent_output
from astrbot.core.message.message_event_result import (
    MessageChain,
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal
from whale_wake_hook_probe.core import silent_output, skip
from whale_wake_hook_probe.core.silent_output import ENABLED, ON_REPLY_SENT


class Event:
    def __init__(self):
        self._extras = {}
        self._result = None
        self.sent = []

    def get_extra(self, key=None, default=None):
        if key is None:
            return dict(self._extras)
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def is_stopped(self):
        return False

    def get_result(self):
        return self._result

    def set_result(self, result):
        self._result = result

    def clear_result(self):
        self._result = None

    async def send(self, chain):
        self.sent.append(chain.get_plain_text())


async def run(enabled, skip_turn=False, direct=False):
    event = Event()
    event.set_extra(ENABLED, enabled)
    turn = types.SimpleNamespace(input=types.SimpleNamespace(event=event))
    seen = {}

    async def present(turn, *args, **kwargs):
        assert turn.input.event is event
        if direct:
            await event.send(MessageChain().message("（这次也不回）"))
            await event.send(MessageChain().message("工具直发"))
            seen["mid"] = list(event.sent)
            return
        yield MessageChain().message("草稿")
        seen["mid"] = list(event.sent)
        if skip_turn:
            event.set_extra(skip.SUPPRESSED, True)
            return
        yield MessageChain().message("正式回复")

    internal.present_turn = present
    with silent_output.install():
        assert internal.present_turn is not present
        assert internal.present_turn.__wrapped__ is present
        async for chain in internal.present_turn(turn, streaming=False):
            # 结果由消费侧设置，和 internal.py 的收尾一样
            event.set_result(
                MessageEventResult(
                    chain=chain.chain,
                    result_content_type=ResultContentType.LLM_RESULT,
                )
            )
            await event.send(chain)
            event.clear_result()
    assert internal.present_turn is present
    assert event.get_result() is None
    return {"sent": event.sent, "mid": seen.get("mid")}


async def run_confirm():
    event = Event()
    event.set_extra(ENABLED, True)
    calls = []
    event.set_extra(ON_REPLY_SENT, lambda: calls.append(True))
    turn = types.SimpleNamespace(input=types.SimpleNamespace(event=event))

    async def present(turn, *args, **kwargs):
        yield MessageChain().message("草稿")
        yield MessageChain().message("正式回复")

    internal.present_turn = present
    with silent_output.install():
        async for chain in internal.present_turn(turn, streaming=False):
            # internal.py 的非流式分支：消费完链之后才设置结果
            event.set_result(
                MessageEventResult(
                    chain=chain.chain,
                    result_content_type=ResultContentType.LLM_RESULT,
                )
            )
            await event.send(chain)
            event.clear_result()
    return {
        "calls": len(calls),
        "sent": event.sent,
        "extra": event.get_extra(ON_REPLY_SENT),
    }


async def run_streaming_only():
    event = Event()
    event.set_extra(ENABLED, True)
    calls = []
    event.set_extra(ON_REPLY_SENT, lambda: calls.append(True))
    turn = types.SimpleNamespace(input=types.SimpleNamespace(event=event))

    async def present(turn, *args, **kwargs):
        yield MessageChain().message("正文")

    internal.present_turn = present
    with silent_output.install():
        async for chain in internal.present_turn(turn, streaming=True):
            # 流式中间态：结果链为空，不算发出正文
            event.set_result(
                MessageEventResult().set_result_content_type(
                    ResultContentType.STREAMING_RESULT
                )
            )
            await event.send(chain)
    return {"calls": len(calls)}


async def run_discarded():
    event = Event()
    event.set_extra(ENABLED, True)
    calls = []
    event.set_extra(ON_REPLY_SENT, lambda: calls.append(True))
    turn = types.SimpleNamespace(input=types.SimpleNamespace(event=event))

    async def present(turn, *args, **kwargs):
        yield MessageChain().message("正文")
        event.set_extra(skip.SUPPRESSED, True)

    internal.present_turn = present
    with silent_output.install():
        async for chain in internal.present_turn(turn, streaming=False):
            event.set_result(
                MessageEventResult(
                    chain=chain.chain,
                    result_content_type=ResultContentType.LLM_RESULT,
                )
            )
            await event.send(chain)
    # 被丢弃的轮次不能留下 set_result 包装
    event.set_result(MessageEventResult(chain=MessageChain().message("正文").chain))
    return {"calls": len(calls), "sent": event.sent}


async def main():
    original = internal.present_turn
    with silent_output.install():
        assert internal.present_turn is not original
        assert internal.present_turn.__wrapped__ is original
    assert internal.present_turn is original
    return {
        "buffered": await run(True),
        "passthrough": await run(False),
        "skipped": await run(True, skip_turn=True),
        "direct": await run(True, direct=True),
        "confirm": await run_confirm(),
        "streaming_only": await run_streaming_only(),
        "discarded": await run_discarded(),
    }


print("HOOK_JSON " + json.dumps(asyncio.run(main()), ensure_ascii=False))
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
    not _docker_ready(), reason="需要 docker 与 astrbot:4.30.3-dev 镜像"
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
        "target": "string",
        "intent": "string",
        "reason": "string",
        "wait_for_reply": "boolean",
    }
    assert "wait_for_reply" not in parameters["whale_handoff_to_chat"].get("required", [])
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
    # 静默缓冲钩子挂在 internal.present_turn 上：install 替换、退出恢复
    silent = payload["silent_output"]
    assert silent["patched_on_load"] is True
    assert silent["wrapped_real"] is True
    assert silent["restored_on_exit"] is True
    # 关闭 ENABLED 边产边发；打开后整轮跑完再按原顺序补发
    assert silent["pass"] == {
        "delivered": ["草稿", "正式回复"],
        "mid": ["草稿"],
        "streaming": False,
        "error": None,
        "terminal": None,
        "stream_result_kept": None,
    }
    assert silent["buffered"]["delivered"] == ["草稿", "正式回复"]
    assert silent["buffered"]["mid"] == []
    assert silent["streaming"]["delivered"] == ["草稿", "正式回复"]
    assert silent["streaming"]["mid"] == []
    assert silent["streaming"]["stream_result_kept"] is True
    # 不回 / 占位链一条都不发；回合中间的直发压到回合结束后，占位链过滤
    assert silent["skip"]["delivered"] == []
    assert silent["placeholder"]["delivered"] == []
    assert silent["direct"]["delivered"] == ["工具直发"]
    # present_turn 抛错时半截草稿不外漏；最终错误不被草稿覆盖
    assert silent["raise"]["delivered"] == []
    assert silent["raise"]["error"] == "terminal-test-error"
    assert silent["terminal"]["delivered"] == ["草稿", "正式回复"]
    assert silent["terminal"]["terminal"] is True


_HOOK_PAYLOAD: dict | None = None


def _hook_probe_payload() -> dict:
    """跑一次 HOOK_PROBE，多个用例共用结果。"""
    global _HOOK_PAYLOAD
    if _HOOK_PAYLOAD is not None:
        return _HOOK_PAYLOAD
    completed = subprocess.run(
        [sys.executable, "-c", HOOK_PROBE],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if completed.returncode == 86:
        pytest.skip("当前环境没有可导入的 AstrBot")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    lines = [
        line
        for line in completed.stdout.splitlines()
        if line.startswith("HOOK_JSON ")
    ]
    assert lines, completed.stdout + completed.stderr
    _HOOK_PAYLOAD = json.loads(lines[-1][len("HOOK_JSON ") :])
    return _HOOK_PAYLOAD


def test_silent_output_hook_uses_present_turn():
    """在真实 AstrBot 里用假 turn 验证 install() 与缓冲语义。"""
    payload = _hook_probe_payload()
    assert payload["buffered"] == {"sent": ["草稿", "正式回复"], "mid": []}
    assert payload["passthrough"] == {"sent": ["草稿", "正式回复"], "mid": ["草稿"]}
    assert payload["skipped"] == {"sent": [], "mid": []}
    assert payload["direct"] == {"sent": ["工具直发"], "mid": []}


def test_silent_output_confirms_send_once():
    """消费方给带正文的结果时，发送确认回调恰好触发一次。"""
    payload = _hook_probe_payload()
    assert payload["confirm"] == {
        "calls": 1,
        "sent": ["草稿", "正式回复"],
        "extra": None,
    }


def test_silent_output_skips_confirm_without_body():
    """只有流式中间态或整轮被丢弃时，不能触发发送确认回调。"""
    payload = _hook_probe_payload()
    assert payload["streaming_only"] == {"calls": 0}
    assert payload["discarded"] == {"calls": 0, "sent": []}
