"""Buffer the AstrBot runner's output until a private turn decides whether to reply."""

from __future__ import annotations

from contextlib import aclosing, contextmanager
from functools import wraps

from . import skip

ENABLED = "_whale_buffer_output"


def _buffer_runner(run_agent):
    @wraps(run_agent)
    async def buffered(runner, *args, **kwargs):
        event = runner.run_context.context.event
        if not event.get_extra(ENABLED):
            async with aclosing(run_agent(runner, *args, **kwargs)) as output:
                async for chain in output:
                    yield chain
            return

        deliveries = []
        send = event.send
        instance_send = vars(event).get("send")

        async def queue_send(chain):
            deliveries.append((True, chain, None))

        event.send = queue_send
        try:
            async with aclosing(run_agent(runner, *args, **kwargs)) as output:
                async for chain in output:
                    deliveries.append((False, chain, event.get_result()))
        finally:
            if instance_send is None:
                del event.send
            else:
                event.send = instance_send

        if event.get_extra(skip.SKIP_FLAG) or event.get_extra(skip.SUPPRESSED):
            event.clear_result()
            return
        for direct, chain, result in deliveries:
            if event.is_stopped():
                break
            if direct and skip.is_placeholder_chain(chain):
                continue
            if direct:
                await send(chain)
            else:
                if result is not None:
                    event.set_result(result)
                yield chain
                if result is not None:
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
