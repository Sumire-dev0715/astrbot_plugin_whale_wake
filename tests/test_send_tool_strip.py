"""摘掉内置的 send_message_to_user（PLAN 3.13.1）。

内置工具在 WebUI 里关不掉，鲸醒在 ``on_llm_request`` 里从这一轮的工具集
去掉，私聊和群聊都去；``func_tool`` 为 None 时不动。AstrBot 给每个请求
单独构造 ToolSet，但 ``event.get_extra("provider_request")`` 那条路径是
浅拷贝，所以这里确认实现复制后再删，不会改到别的请求共用的 ToolSet。
"""

from __future__ import annotations

import types

from scripts.astrbot_stub import ToolSet
from support import FakeEvent, FakeRequest, make_plugin, prompts, run


def _tool(name: str):
    return types.SimpleNamespace(name=name)


def _request(*names: str) -> FakeRequest:
    return FakeRequest(
        "你是小林", ToolSet(tools=[_tool(name) for name in names])
    )


def _names(request: FakeRequest) -> list[str]:
    return [tool.name for tool in request.func_tool.tools]


def test_private_request_loses_only_the_builtin_send_tool(tmp_path):
    plugin = make_plugin(tmp_path)
    request = _request(
        "send_message_to_user", "whale_skip_reply", "memory_read"
    )

    run(plugin.inject_private_guidance(FakeEvent(), request))

    assert _names(request) == ["whale_skip_reply", "memory_read"]
    assert "send_message_to_user" not in _names(request)
    assert prompts.guidance() in request.system_prompt


def test_group_request_loses_the_builtin_send_tool_too(tmp_path):
    """群聊不注入鲸醒说明，但同样摘掉 send_message_to_user。"""
    plugin = make_plugin(tmp_path)
    request = _request("send_message_to_user", "memory_search")

    run(plugin.inject_private_guidance(FakeEvent(private=False), request))

    assert _names(request) == ["memory_search"]
    assert request.system_prompt == "你是小林"  # 群聊不注入鲸醒说明
    assert request.extra_user_content_parts == []


def test_none_func_tool_is_left_alone(tmp_path):
    plugin = make_plugin(tmp_path)
    request = FakeRequest("你是小林", None)

    run(plugin.inject_private_guidance(FakeEvent(), request))

    assert request.func_tool is None
    assert prompts.guidance() in request.system_prompt


def test_copy_keeps_other_requests_toolset_intact(tmp_path):
    """共用同一个 ToolSet 的两个请求：只改当前这一轮，别的请求仍看得到工具。"""
    plugin = make_plugin(tmp_path)
    shared = ToolSet(
        tools=[_tool("send_message_to_user"), _tool("whale_handoff_to_chat")]
    )
    first = FakeRequest("你是小林", shared)
    second = FakeRequest("你是小林", shared)

    run(plugin.inject_private_guidance(FakeEvent(), first))

    assert first.func_tool is not shared
    assert _names(first) == ["whale_handoff_to_chat"]
    # 原 ToolSet 和另一个请求都没被改到
    assert shared.get_tool("send_message_to_user") is not None
    assert _names(second) == ["send_message_to_user", "whale_handoff_to_chat"]

    run(plugin.inject_private_guidance(FakeEvent(), second))
    assert _names(second) == ["whale_handoff_to_chat"]
    assert shared.get_tool("send_message_to_user") is not None


def test_request_without_the_tool_keeps_its_toolset(tmp_path):
    plugin = make_plugin(tmp_path)
    tool_set = ToolSet(tools=[_tool("whale_skip_reply")])
    request = FakeRequest("你是小林", tool_set)

    run(plugin.inject_private_guidance(FakeEvent(), request))

    assert request.func_tool is tool_set
    assert _names(request) == ["whale_skip_reply"]
