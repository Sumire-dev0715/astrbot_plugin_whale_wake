"""Hold a private turn's deliveries until the runner has decided whether to reply."""

from __future__ import annotations

from contextlib import aclosing, contextmanager
from dataclasses import dataclass
from functools import wraps

from . import handoff, skip

ENABLED = "_whale_buffer_output"
ON_REPLY_SENT = "_whale_on_reply_sent"


@dataclass(frozen=True)
class Delivery:
    chain: object
    result: object = None
    direct: bool = False


@contextmanager
def _override_send(event, send):
    original = vars(event).get("send")
    event.send = send
    try:
        yield
    finally:
        if original is None:
            del event.send
        else:
            event.send = original


def _discard_turn(event) -> bool:
    return bool(event.get_extra(skip.SKIP_FLAG) or event.get_extra(skip.SUPPRESSED))


@contextmanager
def _hide_feedback_steps(runner, event):
    if not event.get_extra(handoff.REPLY_IDS):
        yield
        return

    original = vars(runner).get("step")
    step = runner.step

    async def private_step():
        # AstrBot yields draft text before it yields the tool call for that step.
        # Drop both together, and let the final tool-free reply run normally.
        responses = []
        used_tool = False
        async with aclosing(step()) as output:
            async for response in output:
                if response.type in ("tool_call", "tool_call_result"):
                    used_tool = True
                else:
                    responses.append(response)
        for response in responses:
            is_draft = response.type in ("llm_result", "streaming_delta")
            chain = response.data.get("chain") if is_draft else None
            if not is_draft or (not used_tool and getattr(chain, "type", None) != "reasoning"):
                yield response

    runner.step = private_step
    try:
        yield
    finally:
        if original is None:
            del runner.step
        else:
            runner.step = original


def _buffer_runner(run_agent):
    @wraps(run_agent)
    async def buffered(runner, *args, **kwargs):
        event = runner.run_context.context.event
        async with aclosing(run_agent(runner, *args, **kwargs)) as output:
            if not event.get_extra(ENABLED):
                async for chain in output:
                    yield chain
                return

            deliveries: list[Delivery] = []
            send = event.send

            async def queue_send(chain):
                deliveries.append(Delivery(chain, direct=True))

            with _override_send(event, queue_send), _hide_feedback_steps(runner, event):
                async for chain in output:
                    deliveries.append(Delivery(chain, event.get_result()))

            terminal_result = event.get_result()
            if _discard_turn(event):
                event.clear_result()
                return

            # AstrBot may set a final error without yielding it. Keep it out of
            # replay so a preceding draft cannot overwrite it.
            async def send_reply(chain):
                await send(chain)
                callback = event.get_extra(ON_REPLY_SENT)
                if callback and getattr(chain, "chain", None):
                    callback()

            try:
                for delivery in deliveries:
                    if event.is_stopped():
                        break
                    if delivery.direct:
                        if not skip.is_placeholder_chain(delivery.chain):
                            await send(delivery.chain)
                        continue
                    if delivery.result is None:
                        yield delivery.chain
                        continue
                    event.set_result(delivery.result)
                    if getattr(delivery.result, "is_llm_result", lambda: False)():
                        with _override_send(event, send_reply):
                            yield delivery.chain
                    else:
                        yield delivery.chain
            finally:
                if terminal_result is not None:
                    event.set_result(terminal_result)
                else:
                    event.clear_result()

    return buffered


@contextmanager
def install():
    # The internal stage imports run_agent directly. Live mode uses the same
    # function through the feeder in astr_agent_run_util.
    from astrbot.core import astr_agent_run_util as util
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal

    originals = [(module, module.run_agent) for module in (util, internal)]
    wrappers = [(module, _buffer_runner(original)) for module, original in originals]
    for module, wrapper in wrappers:
        module.run_agent = wrapper
    try:
        yield
    finally:
        for (module, original), (_, wrapper) in zip(originals, wrappers):
            if module.run_agent is wrapper:
                module.run_agent = original
