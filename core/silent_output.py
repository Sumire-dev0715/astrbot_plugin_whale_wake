"""Hold a private turn's deliveries until the turn has decided whether to reply."""

from __future__ import annotations

import logging
from contextlib import aclosing, contextmanager
from dataclasses import dataclass
from functools import wraps

from . import skip

logger = logging.getLogger(__name__)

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


def _buffer_present(present_turn):
    @wraps(present_turn)
    async def buffered(turn, *args, **kwargs):
        event = turn.input.event
        async with aclosing(present_turn(turn, *args, **kwargs)) as output:
            if not event.get_extra(ENABLED):
                async for chain in output:
                    yield chain
                return

            deliveries: list[Delivery] = []
            send = event.send

            async def queue_send(chain):
                deliveries.append(Delivery(chain, direct=True))

            with _override_send(event, queue_send):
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

            # AstrBot sets the result for each replayed chain only after it has
            # consumed it, so a non-empty result chain means the reply is about
            # to go out: confirm the turn once, then let the caller's result
            # through untouched.
            original_set_result = event.set_result
            confirmed = False

            def mark_sent(result):
                nonlocal confirmed
                if not confirmed and getattr(result, "chain", None):
                    confirmed = True
                    callback = event.get_extra(ON_REPLY_SENT)
                    event.set_extra(ON_REPLY_SENT, None)
                    if callback:
                        try:
                            callback()
                        except Exception:
                            logger.debug(
                                "ON_REPLY_SENT callback failed", exc_info=True
                            )
                return original_set_result(result)

            event.set_result = mark_sent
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
                if event.set_result is mark_sent:
                    event.set_result = original_set_result
                if terminal_result is not None:
                    event.set_result(terminal_result)
                else:
                    event.clear_result()

    return buffered


@contextmanager
def install():
    # The internal stage imports present_turn as a module-level name, so
    # replacing it there routes every private turn through the buffer.
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal

    original = internal.present_turn
    wrapper = _buffer_present(original)
    internal.present_turn = wrapper
    try:
        yield
    finally:
        if internal.present_turn is wrapper:
            internal.present_turn = original
