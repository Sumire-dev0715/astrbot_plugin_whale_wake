"""提示词、工具说明与近况块合计不超过 1200 字（PLAN 3.13.1），并接进私聊提示词。"""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
from pathlib import Path

from scripts import prompt_sizes
from support import FakeEvent, FakeRequest, PluginClass, astrbot_stub, make_plugin, prompts, run, store

ROOT = Path(__file__).resolve().parent.parent


def test_collect_sizes_has_required_fields():
    sizes = prompt_sizes.collect_sizes()
    assert set(sizes["tools"]) == {
        "whale_skip_reply",
        "whale_block_contact",
        "whale_unblock_contact",
        "whale_handoff_to_chat",
        "whale_read_thread",
        "whale_list_actions",
        "whale_start_sleep",
        "whale_schedule_wakeup",
        "whale_cancel_wakeup",
    }
    assert sizes["guidance"] == len(prompts.guidance()) > 0
    assert sizes["recent"] == len(prompt_sizes.worst_case_recent()) > 0
    assert sizes["tool_total"] == sum(
        sum(item.values()) for item in sizes["tools"].values()
    )
    assert sizes["total"] == (
        sizes["guidance"] + sizes["tool_total"] + sizes["recent"]
    )
    assert sizes["within_limit"] is True
    assert sizes["total"] <= 1200
    assert sizes["limit"] == 1200
    assert sizes["review_guidance"] == max(
        len(prompts.review_guidance(allow_feedback=True)),
        len(prompts.review_guidance(handoff_strategy="immediate")),
    ) > 0
    assert sizes["review_guidance"] < sizes["review_total"] <= sizes["review_limit"] == 400
    assert sizes["review_within_limit"] is True
    # 回执与线程回传互斥，两种通道各自的最坏组合都要装进 400 字。
    handoff = astrbot_stub.import_core("handoff")
    for guidance, tool in (
        (prompts.review_guidance(allow_feedback=True), handoff.reply_tool(None)),
        (prompts.review_guidance(handoff_strategy="immediate"), handoff.thread_reply_tool(None)),
    ):
        tool_size = len(tool.name) + len(tool.description) + sum(
            len(prop["description"]) for prop in tool.parameters["properties"].values()
        )
        assert len(guidance) + tool_size <= sizes["review_limit"]


def test_prompt_budget_includes_optional_reason_for_all_action_tools():
    tools = prompt_sizes.collect_sizes()["tools"]
    # 只读的 whale_read_thread 没有 reason，但它的说明也要计入预算。
    assert tools["whale_read_thread"] == {
        "name": len("whale_read_thread"),
        "description": len("查回递话线程最近记录，上下文压缩后用。"),
        "parameters": len("递话线程 ID"),
    }
    for name in (
        "whale_skip_reply",
        "whale_block_contact",
        "whale_unblock_contact",
        "whale_handoff_to_chat",
        "whale_list_actions",
        "whale_start_sleep",
        "whale_schedule_wakeup",
        "whale_cancel_wakeup",
    ):
        method = getattr(PluginClass, name)
        assert inspect.signature(method).parameters["reason"].default == ""
        schema = prompt_sizes.tool_schema(method)["function"]["parameters"]
        assert schema["properties"]["reason"]["type"] == "string"
        assert schema["properties"]["reason"]["description"]
    read_schema = prompt_sizes.tool_schema(PluginClass.whale_read_thread)["function"]
    assert read_schema["parameters"] == {
        "type": "object",
        "properties": {
            "thread_id": {"type": "string", "description": "递话线程 ID"},
        },
    }


def test_recent_block_worst_case_is_really_the_upper_bound():
    """最长的完整 QQ 和次数必须计入近况块预算。"""
    worst = prompt_sizes.worst_case_recent()
    assert worst.startswith(prompts.RECENT_MARKER)
    assert "睡着，挂着 99+ 个唤醒" in worst
    action_lines = worst.splitlines()[2:]
    assert len(action_lines) == 5
    assert all(line.endswith(" QQ " + "9" * store.BRIEF_QQ_ID_CHARS) for line in action_lines)


def test_recent_block_is_shorter_when_there_is_nothing():
    block = prompts.recent_block("醒着，挂着 0 个唤醒", [])
    assert block.splitlines() == [prompts.RECENT_MARKER, "当前状态：醒着，挂着 0 个唤醒"]
    assert len(block) < len(prompt_sizes.worst_case_recent())


def test_cli_json_output():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "prompt_sizes.py"), "--json"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert set(payload) == {
        "total", "within_limit", "review_guidance", "review_total", "review_limit", "review_within_limit"
    }
    assert payload["total"] <= 1200
    assert payload["within_limit"] is True
    assert payload["review_guidance"] < payload["review_total"] <= payload["review_limit"] == 400
    assert payload["review_within_limit"] is True


def test_cli_returns_one_when_over_limit(monkeypatch, capsys):
    monkeypatch.setattr(prompt_sizes, "LIMIT", 1)

    code = prompt_sizes.main(["--json"])

    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["total"] > 1
    assert payload["within_limit"] is False
    assert payload["review_within_limit"] is True


def test_cli_returns_one_when_only_review_is_over_limit(monkeypatch, capsys):
    monkeypatch.setattr(prompt_sizes, "REVIEW_LIMIT", 1)

    assert prompt_sizes.main(["--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["within_limit"] is True
    assert payload["review_guidance"] > payload["review_limit"] == 1
    assert payload["review_within_limit"] is False


def test_guidance_injected_only_in_private_chat(tmp_path):
    plugin = make_plugin(tmp_path)
    private = FakeEvent()
    request = FakeRequest("你是小林")
    run(plugin.inject_private_guidance(private, request))
    assert request.system_prompt.startswith("你是小林")
    assert prompts.guidance() in request.system_prompt
    # 近况块放在召回块的位置：本轮附加内容、_no_save、不进历史
    assert len(request.extra_user_content_parts) == 1
    part = request.extra_user_content_parts[0]
    assert part["_no_save"] is True
    assert part["text"].startswith(prompts.RECENT_MARKER)
    assert "醒着" in part["text"]
    # 同一个请求再来一次不会重复追加
    run(plugin.inject_private_guidance(private, request))
    assert request.system_prompt.count(prompts.guidance()) == 1
    assert len(request.extra_user_content_parts) == 1

    group = FakeEvent(private=False)
    group_request = FakeRequest("")
    run(plugin.inject_private_guidance(group, group_request))
    assert group_request.system_prompt == ""
    assert group_request.extra_user_content_parts == []
