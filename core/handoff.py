"""Run a private-chat review without enrolling it in the delivery pipeline."""

from __future__ import annotations

import asyncio
import json
from contextlib import aclosing
from dataclasses import dataclass

from astrbot.api.message_components import Plain
from astrbot.api.platform import MessageMember, MessageType
from astrbot.api.star import StarTools

from . import prompts

MAX_NOTE_CHARS = 500
MAX_REPLY_CHARS = 2000
EVENT_EXTRA = "whale_wake_handoff_review"
MEMORY_READY = "whale_wake_handoff_memory_ready"
MEMORY_PLUGIN = "astrbot_plugin_memory_pod"
LEGACY_MEMORY_PLUGIN = "astrbot_plugin_memory_beyond"


@dataclass(frozen=True, slots=True)
class Handoff:
    platform_id: str
    source_umo: str
    target_umo: str
    sender_id: str
    peer_name: str
    intent: str


def accepted_reply(response) -> str:
    """Only a complete, explicitly approved plain-text decision can be published."""
    if getattr(response, "role", None) != "assistant":
        return ""
    if getattr(response, "tools_call_name", None):
        return ""
    chain = getattr(response, "result_chain", None)
    if chain is not None:
        parts = getattr(chain, "chain", chain)
        if not isinstance(parts, (list, tuple)) or any(
            not isinstance(part, Plain) for part in parts
        ):
            return ""
    raw = getattr(response, "completion_text", None)
    if not isinstance(raw, str) or len(raw) > MAX_REPLY_CHARS * 6 + 128:
        return ""
    try:
        decision = json.loads(raw)
    except (ValueError, RecursionError):
        return ""
    if not isinstance(decision, dict) or set(decision) != {"decision", "message"}:
        return ""
    text = decision["message"]
    if decision["decision"] != "send" or not isinstance(text, str):
        return ""
    text = text.strip()
    return text if 0 < len(text) <= MAX_REPLY_CHARS else ""



def allowed_by_config(config, target_umo: str) -> bool:
    if config.get("provider_settings", {}).get("enable", True) is False:
        return False
    settings = config.get("platform_settings", {})
    allowlist = {str(entry).strip() for entry in settings.get("id_whitelist", [])} - {""}
    return not settings.get("enable_id_white_list") or not allowlist or target_umo in allowlist


async def review(context, handoff: Handoff, self_id: str) -> tuple[str, str]:
    # These framework services are isolated here so a runtime API change cannot
    # affect ordinary chat, scheduled wake-ups, or plugin loading.
    from astrbot.core.astr_agent_hooks import EmptyAgentHooks
    from astrbot.core.astr_main_agent import MainAgentBuildConfig, build_main_agent
    from astrbot.core.config.agent_runner import resolve_context_compression_config
    from astrbot.core.pipeline.context import call_event_hook
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import decoded_blocked
    from astrbot.core.platform.astr_message_event import event_context
    from astrbot.core.star.session_llm_manager import SessionServiceManager
    from astrbot.core.star.session_plugin_manager import SessionPluginManager
    from astrbot.core.star.star_handler import EventType

    adapter = context.get_platform_inst(handoff.platform_id)
    if adapter is None or adapter.meta().id != handoff.platform_id:
        return "", ""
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
        return "", ""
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

    conf = context.get_config(umo=handoff.target_umo)
    settings = conf.get("provider_settings", {})
    if not allowed_by_config(conf, handoff.target_umo) or not await SessionServiceManager.should_process_llm_request(event):
        return "", ""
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
            return "", ""
        req = built.provider_request
        try:
            api_base = built.provider.provider_config.get("api_base") or ""
            if any(host in api_base for host in decoded_blocked):
                return "", ""
            req.func_tool = None
            # The target memory hook uses the intent as a retrieval query.
            req.prompt = handoff.intent
            stopped = await call_event_hook(event, EventType.OnLLMRequestEvent, req)
            # The framework hook dispatcher can swallow cancellation.
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError
            if stopped or (memory_expected and not event.get_extra(MEMORY_READY)):
                return "", ""
            req.func_tool = None
            req.prompt = json.dumps({"handoff_intent": handoff.intent}, ensure_ascii=False)
            req.system_prompt = f"{req.system_prompt}\n\n{prompts.review_guidance()}"
            await built.reset_coro
        finally:
            built.reset_coro.close()
        runner = built.agent_runner
        runner.fallback_providers = [
            provider for provider in runner.fallback_providers
            if not any(host in (provider.provider_config.get("api_base") or "") for host in decoded_blocked)
        ]
        runner.agent_hooks = EmptyAgentHooks()
        async with aclosing(runner.step()) as steps:
            async for _ in steps:
                pass
        if not runner.done() or runner.was_aborted():
            return "", ""
        return accepted_reply(runner.get_final_llm_resp()), event.get_platform_name()
