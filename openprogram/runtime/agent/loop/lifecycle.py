"""Agent event stream lifecycle: stream creation, job activity heartbeats, interruption and cancellable producers."""
from __future__ import annotations

import asyncio
from openprogram.host._platform.asyncio import run_in_background
from openprogram.models.providers.streams.event_stream import EventStream
from openprogram.runtime.agent.loop.types import (
    AgentEvent,
    AgentMessage,
    nothing_stops_it,
)
import logging

_log = logging.getLogger(__name__)


class _AgentStream(EventStream[AgentEvent, list[AgentMessage]]):
    """Observe the typed events on the producer, before the reader can lag."""

    def __init__(self):
        from openprogram.runtime.events.turn_performance import AgentStreamTiming
        self._timing = AgentStreamTiming()
        super().__init__(
            is_done=lambda e: e.type == "agent_end",
            get_result=lambda e: e.messages if e.type == "agent_end" else [],
        )

    def push(self, event: AgentEvent) -> None:
        super().push(event)
        try:
            self._timing.observe(event)
        except Exception:
            return  # Diagnostics are observational, including for custom event producers.


def _create_agent_stream() -> EventStream[AgentEvent, list[AgentMessage]]:
    return _AgentStream()


def _record_job_activity(kind: str) -> None:
    try:
        from openprogram.runtime.agent.engine_link import record_job_activity
        record_job_activity(kind)
    except Exception:
        # Job activity is best-effort bookkeeping for the idle watchdog.
        _log.debug("job activity %r not recorded", kind, exc_info=True)


def _job_operation_timeout(declared: float | None) -> float | None:
    from openprogram.runtime.agent.engine_link import job_operation_timeout
    return job_operation_timeout(declared)


def _finish_interrupted_stream(stream, exc, messages, cancel_event, raise_if_stopped=nothing_stops_it) -> None:
    """End the stream of a run that something other than an ``Exception`` ended.

    A run that was stopped ends without an answer. One that nobody stopped,
    whose provider connection or compaction was cancelled, has failed.
    """
    from openprogram.host.cancellation import Cancelled, OwnWorkCancelled, run_was_stopped
    from openprogram.models.providers.failures.errors import ExecInterrupt

    cancelled = isinstance(exc, (Cancelled, asyncio.CancelledError))
    ended = stream._result_event.is_set()
    if not cancelled and not isinstance(exc, ExecInterrupt):
        # Any other BaseException (SystemExit, KeyboardInterrupt, a test's
        # failure) still ends the stream, so its reader sees the error instead
        # of waiting forever on a producer that is gone.
        if not ended:
            stream.fail(exc)
        raise exc
    if ended:
        return
    if not cancelled and not (cancel_event is not None and cancel_event.is_set()):
        from openprogram.runtime.agent.engine_link import worker_stopping
        if worker_stopping():
            stream.fail(exc)
            return
    # Asked of the run itself: a synchronous callback can observe the owner's
    # stop before this event loop has delivered its bridged signal.
    if run_was_stopped(cancel_event, raise_if_stopped):
        stream.end(messages)
    elif cancelled:
        stream.fail(OwnWorkCancelled("The reply was cut off: work the run had started itself was cancelled."))
    else:
        stream.fail(exc)



def _attach_cancellable_producer(stream, coroutine, cancel_event):
    """Interrupt pending I/O even when a provider/tool emits no events."""
    producer = asyncio.ensure_future(coroutine)
    if cancel_event is None:
        stream.attach_producer(producer)
        return

    from openprogram.runtime.execution.run_control import wakeups

    def cut() -> None:
        if not producer.done():
            producer.cancel()

    async def finish_cut() -> None:
        # A producer that ignored its first cancel gets a second one.
        done, _ = await asyncio.wait({producer}, timeout=1.0)
        if not done:
            producer.cancel()

    # A second notification or the Event backstop may run during async
    # cleanup. Only the owner's timeout may interrupt that cleanup again.
    stopping = False

    def on_stop() -> None:
        nonlocal stopping
        if stopping or producer.done():
            return
        stopping = True
        cut()
        run_in_background(finish_cut(), what="cancelling a stopped provider stream")

    # The signal is part of request option snapshots, so nothing is attached
    # to it (deep-copying a pending Event is invalid): the producer's cut is
    # registered beside it and runs when it is fired (``run_control.wakeups``).
    handle = wakeups.register(cancel_event, on_stop, loop=asyncio.get_running_loop())

    async def backstop() -> None:
        # Only for code that sets the signal without firing it.
        while not cancel_event.is_set():  # noqa: ASYNC110 - a threading.Event set without firing its wakeup
            await asyncio.sleep(_STOP_BACKSTOP_S)
        on_stop()

    watcher = asyncio.create_task(backstop())
    if cancel_event.is_set():
        on_stop()

    def done(task):
        wakeups.unregister(handle)
        watcher.cancel()
        ended = getattr(stream, "_result_event", None)
        if task.cancelled() and cancel_event.is_set() and ended is not None and not ended.is_set():
            # A stop before the first step bypasses the agent's own handler.
            stream.end([])

    # Done callbacks run in registration order. Settle an explicit stop
    # before EventStream reports any other unfinished producer as a failure.
    producer.add_done_callback(done)
    stream.attach_producer(producer)


#: A stop cuts the producer when it is fired; this check catches only code
#: that sets the signal without firing it.
_STOP_BACKSTOP_S = 0.5
