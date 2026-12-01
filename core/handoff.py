"""Run a private-chat review without enrolling it in the delivery pipeline."""

from __future__ import annotations

import asyncio
import json
from contextlib import aclosing
from dataclasses import dataclass

from astrbot.api import ToolSet
from astrbot.api.message_components import Plain
from astrbot.api.platform import MessageMember, MessageType
from astrbot.api.star import StarTools

from . import prompts

MAX_NOTE_CHARS = 500
MAX_MESSAGE_CHARS = 2000
EVENT_EXTRA = "whale_wake_handoff_review"
REAL_TURN = "whale_wake_handoff_real_turn"
DEFERRED_SEEN = "whale_wake_handoff_deferred_seen"
DEFERRED_CLAIM = "whale_wake_handoff_deferred_claim"
DEFERRED_SKIP = "whale_wake_handoff_deferred_skip"
TOOL_NAME = "whale_handoff_to_chat"
MEMORY_READY = "whale_wake_handoff_memory_ready"
MEMORY_PLUGIN = "astrbot_plugin_memory_pod"
LEGACY_MEMORY_PLUGIN = "astrbot_plugin_memory_beyond"
HANDOFF_STRATEGY_FEEDBACK = "feedback"
HANDOFF_STRATEGY_THREAD = "thread"
HANDOFF_STRATEGIES = (HANDOFF_STRATEGY_FEEDBACK, HANDOFF_STRATEGY_THREAD)
# 评估回合最多跑几个 LLM step（含工具调用）；受 HANDOFF_REVIEW_TIMEOUT 约束
REVIEW_MAX_STEPS = 8
# 评估是普通回合，工具开放但只保留只读工具。这些会改状态、发消息或写文件，
# 一律从评估回合的副本工具集里摘掉。
REVIEW_DENIED_TOOLS = (
    "send_message_to_user",
    "whale_handoff_to_chat",
    "whale_start_sleep",
    "whale_block_contact",
    "whale_unblock_contact",
    "whale_schedule_wakeup",
    "whale_cancel_wakeup",
    "whale_skip_reply",
    "astrbot_execute_shell",
    "astrbot_shell_session",
    "astrbot_execute_python",
    "astrbot_file_read_tool",
    "astrbot_file_write_tool",
    "astrbot_file_edit_tool",
    "astrbot_grep_tool",
)


@dataclass(frozen=True, slots=True)
class Handoff:
    platform_id: str
    source_umo: str
    target_umo: str
    sender_id: str
    peer_name: str
    intent: str
    handoff_strategy: str = HANDOFF_STRATEGY_FEEDBACK
    thread_id: str = ""
    turn: int = 0

    def __post_init__(self) -> None:
        # handoff_strategy 只决定建不建线程（THREAD）还是纯评估（FEEDBACK）；
        # 两种策略都不再有回传，是否开口由评估回合的 decision.message 决定。
        if (
            not isinstance(self.handoff_strategy, str)
            or self.handoff_strategy not in HANDOFF_STRATEGIES
        ):
            raise ValueError(
                f"handoff_strategy 只能是 {HANDOFF_STRATEGY_FEEDBACK} 或 "
                f"{HANDOFF_STRATEGY_THREAD}"
            )


@dataclass(frozen=True, slots=True)
class Decision:
    message: str
    reason: str


def _field(value, name):
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def discard_tool_history(run_context, begin, should_discard) -> None:
    """Remove the tool calls selected by ``should_discard`` and their results.

    ``should_discard(name, arguments)`` receives the decoded call fields; only
    messages created after ``begin`` are touched, so earlier history stays put.
    """
    messages = getattr(run_context, "messages", None)
    if not isinstance(messages, list) or begin is None:
        return
    original = {id(message) for message in begin.original}
    discarded_calls = set()
    retained = []
    for message in messages:
        if id(message) not in original and (calls := getattr(message, "tool_calls", None)):
            ordinary_calls = []
            for call in calls:
                function = _field(call, "function")
                if should_discard(_field(function, "name"), _field(function, "arguments")):
                    discarded_calls.add(_field(call, "id"))
                else:
                    ordinary_calls.append(call)
            if len(ordinary_calls) != len(calls):
                if not ordinary_calls:
                    continue
                message.tool_calls = ordinary_calls
                message.content = None
        elif getattr(message, "role", None) == "tool" and getattr(message, "tool_call_id", None) in discarded_calls:
            continue
        retained.append(message)
    messages[:] = retained


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate decision field")
    return fields


def accepted_decision(response) -> Decision | None:
    """Accept only an explicit plain-text decision with bounded fields.

    字段：``decision``（send/skip，可与 message 二选一为空串）、``message``
    （给当前用户，可空）、``reason``（可空）。出现 ``reply`` 等未知字段时
    整条拒绝，严格保持 JSON 形状固定。
    """
    if getattr(response, "role", None) != "assistant" or getattr(response, "tools_call_name", None):
        return None
    chain = getattr(response, "result_chain", None)
    if chain is not None:
        parts = getattr(chain, "chain", chain)
        if not isinstance(parts, (list, tuple)) or any(not isinstance(part, Plain) for part in parts):
            return None
    raw = getattr(response, "completion_text", None)
    if not isinstance(raw, str) or len(raw) > (MAX_MESSAGE_CHARS + 200) * 12 + 128:
        return None
    try:
        fields = json.loads(raw, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        return None
    if not isinstance(fields, dict) or not set(fields) <= {
        "decision", "message", "reason",
    }:
        return None
    choice = fields.get("decision", "")
    message = fields.get("message", "")
    reason = fields.get("reason", "")
    if not all(isinstance(value, str) for value in (choice, message, reason)):
        return None
    choice, message, reason = choice.strip(), message.strip(), reason.strip()
    if choice not in ("", "send", "skip"):
        return None
    if not choice and not message:
        return None
    if len(reason) > 200 or len(message) > MAX_MESSAGE_CHARS:
        return None
    if (choice == "send" and not message) or (choice == "skip" and message):
        return None
    return Decision(message, reason)


def allowed_by_config(config, target_umo: str) -> bool:
    if config.get("provider_settings", {}).get("enable", True) is False:
        return False
    settings = config.get("platform_settings", {})
    allowlist = {str(entry).strip() for entry in settings.get("id_whitelist", [])} - {""}
    return not settings.get("enable_id_white_list") or not allowlist or target_umo in allowlist


def uses_local_runner(config) -> bool:
    runner = config.get("agent_runner") or {}
    return (runner.get("runner_type") or "local") == "local"


async def session_allows_model(target_umo: str) -> bool:
    from astrbot.core.star.session_llm_manager import SessionServiceManager

    return bool(
        await SessionServiceManager.is_session_enabled(target_umo)
        and await SessionServiceManager.is_llm_enabled_for_session(target_umo)
    )


def cancellation_requested() -> bool:
    task = asyncio.current_task()
    return task is not None and bool(task.cancelling())


def prepare_review_request(
    req, handoff: Handoff, *, thread_history: str = "",
) -> None:
    """把评估 payload 和线程历史放进请求。

    评估回合不再有回传通道：payload 只带来源与来意，线程历史按需注入。
    """
    payload = {
        "handoff_intent": handoff.intent,
        "handoff_from": handoff.sender_id,
        "handoff_from_name": handoff.peer_name or "",
    }
    req.prompt = json.dumps(payload, ensure_ascii=False)
    if thread_history:
        parts = list(getattr(req, "extra_user_content_parts", None) or [])
        parts.append({"type": "text", "text": thread_history, "_no_save": True})
        req.extra_user_content_parts = parts


def filter_review_tools(req) -> None:
    """复制并收紧评估回合的工具集：只留下只读工具。

    ``build_main_agent`` 在 persona 未配置工具时会放入全部已注册工具，本地
    runner 还会加 shell/python/文件工具；评估是自动发起的回合，不能让它获得
    发消息、睡觉、拉黑或写文件的能力。先复制再删，别改到别的请求共用的
    ToolSet。
    """
    tool_set = getattr(req, "func_tool", None)
    tools = getattr(tool_set, "tools", None)
    if tool_set is None or not isinstance(tools, list):
        return
    req.func_tool = ToolSet(
        tools=[
            tool for tool in tools
            if getattr(tool, "name", "") not in REVIEW_DENIED_TOOLS
        ]
    )


async def review(
    context, handoff: Handoff, self_id: str, *, thread_history: str = "",
) -> tuple[Decision | None, str]:
    # These framework services are isolated here so a runtime API change cannot
    # affect ordinary chat, scheduled wake-ups, or plugin loading.
    from astrbot.core.astr_agent_hooks import EmptyAgentHooks
    from astrbot.core.astr_main_agent import MainAgentBuildConfig, build_main_agent
    from astrbot.core.config.agent_runner import resolve_context_compression_config
    from astrbot.core.pipeline.context import call_event_hook
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import decoded_blocked
    from astrbot.core.platform.astr_message_event import event_context
    from astrbot.core.star.session_plugin_manager import SessionPluginManager
    from astrbot.core.star.star_handler import EventType

    adapter = context.get_platform_inst(handoff.platform_id)
    if adapter is None or adapter.meta().id != handoff.platform_id:
        return None, ""
    placeholder = "鲸醒主动联系评估"
    abm = await StarTools.create_message(
        type=MessageType.FRIEND_MESSAGE.value,
        self_id=self_id,
        session_id=handoff.sender_id,
        sender=MessageMember(user_id=handoff.sender_id, nickname=handoff.peer_name or None),
        message=[Plain(text=placeholder)],
        message_str=placeholder,
    )
    event = adapter.create_event(abm)
    if event.unified_msg_origin != handoff.target_umo:
        return None, ""
    event.set_extra(EVENT_EXTRA, True)
    event.set_extra("enable_streaming", False)
    event.set_extra("enable_reasoning", False)
    event.set_extra("_api_key_allow_admin_role", False)
    # The event supplies identity to request hooks only. Adapters must never
    # publish a hook error or a draft from this detached round.
    async def discard_output(*args, **kwargs):
        pass

    async def discard_stream(stream, *args, **kwargs):
        await stream.aclose()

    event.send = discard_output
    event.send_streaming = discard_stream
    event.send_typing = discard_output

    async def may_evaluate() -> bool:
        umo = handoff.target_umo
        return (
            await session_allows_model(umo)
            and not cancellation_requested()
            and allowed_by_config(context.get_config(umo=umo), umo)
        )

    if not await may_evaluate():
        return None, ""
    conf = context.get_config(umo=handoff.target_umo)
    settings = conf.get("provider_settings", {})
    plugins = conf.get("plugin_set", ["*"])
    event.plugins_name = [
        star.name for star in context.get_all_stars()
        if star.name and star.activated
        and (plugins == ["*"] or star.name in plugins)
        and await SessionPluginManager.is_plugin_enabled_for_session(handoff.target_umo, star.name)
    ]
    memory_expected = any(
        name in event.plugins_name for name in (MEMORY_PLUGIN, LEGACY_MEMORY_PLUGIN)
    )
    runner_config = conf.get("agent_runner", {}).get("config", {})
    persona = runner_config.get("persona", {})
    model = runner_config.get("model", {})
    misc = runner_config.get("misc", {})
    cfg = MainAgentBuildConfig(
        tool_call_timeout=20,
        streaming_response=False,
        sanitize_context_by_modalities=misc.get("sanitize_context_by_modalities", False),
        **resolve_context_compression_config(runner_config.get("compression", {})),
        llm_safety_mode=persona.get("safety_mode", True),
        safety_mode_strategy=persona.get("safety_mode_strategy", "system_prompt"),
        add_cron_tools=False,
        provider_settings={**settings, "default_personality": persona.get("persona_id", "default")},
        fallback_provider_ids=model.get("fallback_provider_ids", []),
        request_max_retries=1,
        timezone=conf.get("timezone"),
    )
    with event_context(event):
        built = await build_main_agent(
            event=event, plugin_context=context, config=cfg, apply_reset=False
        )
        if built is None or built.reset_coro is None:
            return None, ""
        req = built.provider_request
        try:
            api_base = built.provider.provider_config.get("api_base") or ""
            if any(host in api_base for host in decoded_blocked):
                return None, ""
            # The target memory hook uses the intent as a retrieval query.
            req.prompt = handoff.intent
            stopped = await call_event_hook(event, EventType.OnLLMRequestEvent, req)
            # The framework hook dispatcher can swallow cancellation.
            if cancellation_requested():
                raise asyncio.CancelledError
            if stopped or (memory_expected and not event.get_extra(MEMORY_READY)):
                return None, ""
            prepare_review_request(req, handoff, thread_history=thread_history)
            # 钩子可能重新加回内置工具；在真正跑模型前再收紧一次。
            filter_review_tools(req)
            guidance = prompts.review_guidance()
            req.system_prompt = f"{req.system_prompt}\n\n{guidance}"
            await built.reset_coro
        finally:
            built.reset_coro.close()
        if event.is_stopped() or not await may_evaluate():
            return None, ""
        runner = built.agent_runner
        runner.fallback_providers = [
            provider for provider in runner.fallback_providers
            if not any(host in (provider.provider_config.get("api_base") or "") for host in decoded_blocked)
        ]
        runner.agent_hooks = EmptyAgentHooks()
        # 评估是普通回合：模型可以先调工具再给结论，必须跑到 done 为止；
        # 只跑一个 step 时，工具结果写回上下文后 done() 仍是 False。
        async with aclosing(runner.step_until_done(REVIEW_MAX_STEPS)) as steps:
            async for _ in steps:
                pass
        if not runner.done() or runner.was_aborted():
            return None, ""
        decision = accepted_decision(runner.get_final_llm_resp())
        return decision, event.get_platform_name()
