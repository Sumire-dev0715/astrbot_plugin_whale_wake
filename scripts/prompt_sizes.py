"""鲸醒提示词、工具说明与近况块的体积（PLAN 3.13.1）。

统计模型每轮实际看到的固定文本：

- ``core/prompts.py`` 的鲸醒说明；
- 插件注册的全部 LLM 工具（含没有 reason 的只读工具）的名字、AstrBot
  实际发送的完整 description（短描述与长描述），以及参数说明（口径同
  AstrBot 4.29.4 的 ``register_llm_tool``）；
- 近况块的最坏情况：5 条行动都取可显示 QQ 的最长动作名及完整 QQ 的上限，
  状态取「睡着，挂着 99+ 个唤醒，有待处理的睡眠申请」。实际块不会比它更长。

``total`` = 说明 + 全部工具声明 + 近况块，上限 1200 字。
交接评估使用独立请求，其固定说明与回执工具声明合计上限 400 字。
任一预算超出时脚本返回 1。

用法：
    python scripts/prompt_sizes.py --json
"""

from __future__ import annotations

import argparse
import inspect
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import astrbot_stub  # noqa: E402

LIMIT = 1200
REVIEW_LIMIT = 400

_ARGS_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)\s*:\s*(.*)$")
_TYPE_MAP = {"string": "string", "int": "integer", "bool": "boolean", "float": "number"}


def tool_description(doc: str) -> str:
    """AstrBot 取工具 description 的口径：Args 之前的全部正文。"""
    text = inspect.cleandoc(doc or "")
    return text.split("Args:", 1)[0].strip()


def tool_schema(func) -> dict:
    """按 AstrBot register_llm_tool 的口径还原 OpenAI 工具声明。"""
    doc = inspect.cleandoc(func.__doc__ or "")
    properties: dict[str, dict] = {}
    in_args = False
    for line in doc.splitlines():
        stripped = line.strip()
        if stripped == "Args:":
            in_args = True
            continue
        if not in_args:
            continue
        match = _ARGS_LINE.match(line)
        if not match:
            continue
        name, type_name, arg_desc = match.groups()
        properties[name] = {
            "type": _TYPE_MAP.get(type_name, type_name),
            "description": arg_desc.strip(),
        }
    return {
        "type": "function",
        "function": {
            "name": func.__astrbot_llm_tool__,
            "description": tool_description(doc),
            "parameters": {"type": "object", "properties": properties},
        },
    }


def _tool_docs(plugin_cls) -> dict[str, dict]:
    """工具名 -> 名字/描述/参数说明的字数。"""
    result: dict[str, dict] = {}
    for value in vars(plugin_cls).values():
        name = getattr(value, "__astrbot_llm_tool__", None)
        if not name:
            continue
        schema = tool_schema(value)["function"]
        params = sum(
            len(item.get("description") or "")
            for item in schema["parameters"]["properties"].values()
        )
        result[name] = {
            "name": len(name),
            "description": len(schema["description"]),
            "parameters": params,
        }
    return result


def worst_case_recent() -> str:
    """近况块的最坏情况：长度固定，实际块不会超过它。"""
    store = astrbot_stub.import_core("store")
    prompts = astrbot_stub.import_core("prompts")
    base = 1_700_000_000.0
    redacted = (store.ACTION_SEND, store.ACTION_HANDOFF_SKIPPED)
    longest_action = max(
        (action for action in store.ACTION_LABELS if action not in (*store.CALL_ONLY_ACTIONS, *redacted)),
        key=lambda action: len(store.ACTION_LABELS[action]),
    )
    records = [
        store.ActionRecord(
            id=index + 1,
            ts=base + index * 60,
            action=longest_action,
            platform_id="platform",
            umo="platform:FriendMessage:123456789",
            peer_name="",
            target="",
            reason="",
            peer_id="9" * store.BRIEF_QQ_ID_CHARS,
        )
        for index in range(5)
    ]
    lines = [store.format_action_brief(record) for record in records]
    return prompts.recent_block("睡着，挂着 99+ 个唤醒，有待处理的睡眠申请", lines)


def collect_sizes(*, plugin_cls=None) -> dict:
    """测量提示词、工具说明与近况块的体积；不传插件类时从仓库里导入。"""
    if plugin_cls is None:
        _module, plugin_cls = astrbot_stub.load_plugin(REPO_ROOT)
    prompts = astrbot_stub.import_core("prompts")

    guidance = len(prompts.guidance())
    handoff = astrbot_stub.import_core("handoff")

    def review_tool_size(tool) -> int:
        return len(tool.name) + len(tool.description) + sum(
            len(prop["description"]) for prop in tool.parameters["properties"].values()
        )

    feedback_guidance = len(prompts.review_guidance(allow_feedback=True))
    immediate_guidance = len(prompts.review_guidance(handoff_strategy="immediate"))
    # 两种回传通道互斥：回执工具与线程回传工具各测一半，取较大的组合。
    feedback_total = feedback_guidance + review_tool_size(handoff.reply_tool(None))
    immediate_total = immediate_guidance + review_tool_size(handoff.thread_reply_tool(None))
    review_total = max(feedback_total, immediate_total)
    recent = len(worst_case_recent())
    tools = _tool_docs(plugin_cls)
    tool_total = sum(sum(item.values()) for item in tools.values())
    total = guidance + tool_total + recent
    return {
        "guidance": guidance,
        "recent": recent,
        "tools": tools,
        "tool_total": tool_total,
        "total": total,
        "within_limit": total <= LIMIT,
        "limit": LIMIT,
        "review_guidance": max(feedback_guidance, immediate_guidance),
        "review_total": review_total,
        "review_within_limit": review_total <= REVIEW_LIMIT,
        "review_limit": REVIEW_LIMIT,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="测量鲸醒提示词与工具说明的体积")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    sizes = collect_sizes()
    if args.json:
        print(
            json.dumps(
                {key: sizes[key] for key in (
                    "total", "within_limit", "review_guidance", "review_total", "review_limit", "review_within_limit"
                )},
                ensure_ascii=False,
            )
        )
    else:
        print(f"鲸醒说明：{sizes['guidance']} 字")
        print(f"近况块（最坏情况）：{sizes['recent']} 字")
        for name, item in sizes["tools"].items():
            print(
                f"工具 {name}：{item['description']} 字"
                f"（名字 {item['name']} 字，参数说明 {item['parameters']} 字）"
            )
        print(f"工具合计：{sizes['tool_total']} 字")
        print(
            f"总计：{sizes['total']} 字（上限 {sizes['limit']}，"
            f"{'通过' if sizes['within_limit'] else '超出'}）"
        )
        print(
            f"交接评估说明与回执工具：{sizes['review_total']} 字（上限 {sizes['review_limit']}，"
            f"{'通过' if sizes['review_within_limit'] else '超出'}）"
        )
    return 0 if sizes["within_limit"] and sizes["review_within_limit"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
