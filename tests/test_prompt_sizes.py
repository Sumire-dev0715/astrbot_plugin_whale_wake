"""提示词与工具说明合计不超过 1200 字（PLAN 3.13.1），并接进私聊提示词。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from scripts import prompt_sizes
from support import FakeEvent, FakeRequest, make_plugin, prompts, run

ROOT = Path(__file__).resolve().parent.parent


def test_collect_sizes_has_required_fields():
    sizes = prompt_sizes.collect_sizes()
    assert set(sizes["tools"]) == {
        "wake_skip",
        "wake_block",
        "wake_unblock",
        "wake_log",
        "wake_sleep",
        "wake_later",
        "wake_cancel",
    }
    assert sizes["guidance"] == len(prompts.guidance()) > 0
    assert sizes["tool_total"] == sum(
        sum(item.values()) for item in sizes["tools"].values()
    )
    assert sizes["total"] == sizes["guidance"] + sizes["tool_total"]
    assert sizes["within_limit"] is True
    assert sizes["total"] <= 1200
    assert sizes["limit"] == 1200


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
    assert set(payload) == {"total", "within_limit"}
    assert payload["total"] <= 1200
    assert payload["within_limit"] is True


def test_cli_returns_one_when_over_limit(monkeypatch, capsys):
    monkeypatch.setattr(prompt_sizes, "LIMIT", 1)

    code = prompt_sizes.main(["--json"])

    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["total"] > 1
    assert payload["within_limit"] is False


def test_guidance_injected_only_in_private_chat(tmp_path):
    plugin = make_plugin(tmp_path)
    private = FakeEvent()
    request = FakeRequest("你是小林")
    run(plugin.inject_private_guidance(private, request))
    assert request.system_prompt.startswith("你是小林")
    assert prompts.guidance() in request.system_prompt
    # 同一个请求再来一次不会重复追加
    run(plugin.inject_private_guidance(private, request))
    assert request.system_prompt.count(prompts.guidance()) == 1

    group = FakeEvent(private=False)
    group_request = FakeRequest("")
    run(plugin.inject_private_guidance(group, group_request))
    assert group_request.system_prompt == ""
