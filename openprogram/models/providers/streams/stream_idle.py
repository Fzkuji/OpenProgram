"""The idle bound of a streamed model request: no event for N seconds ends the attempt.

A reply that stops arriving without the connection failing (a stalled
upstream, a proxy holding a half-open socket) would otherwise be waited on
until the socket's own read timeout, minutes later, or forever when the
transport keeps the socket alive. Every streamed request is therefore read
under one bound: when no event arrives for :func:`event_idle_timeout_s`
seconds, the attempt ends with :class:`StreamIdleTimeout`, a transport error
the retry policy re-sends (``stream_retry`` and ``errors.classify_error``
both list it as transport).

The bound counts events, not bytes: keepalive pings and comment lines keep
a socket alive without saying anything, so they do not reset it. The value
follows the peers that read the same backends (Codex CLI's
``stream_idle_timeout_ms`` and Claude Code's event-level stream watchdog,
both 300 s) and stays above the longest silence a healthy reply shows (see
``docs/reference/design/providers/reliability/error-and-timeout-mechanism.html``).

The pending read is never cancelled to poll: cancelling and restarting an
SDK's stream read breaks its iterator. An explicit stop releases the reader
immediately but allows the provider to finish closing its socket. Deadlines
and other cancellations interrupt the pending read at once.
"""

from __future__ import annotations

import asyncio
import math
import os
from collections.abc import AsyncGenerator, Callable
from typing import Any

from ..failures.errors import ExecInterrupt
from ..failures.recovery import current_recovery
from ..http_transport.deadline import expired, remaining
from .cancelable_stream import CANCEL_POLL_S
from .event_stream import close_stream, leave_unwinding
from .stream_retry import check_dispatch
from .waiting import Read

# How long events that are already there are handed on before the other tasks
# of the loop get a turn.
_BURST_S = 0.01
# Maximum wait after an idle timeout.
_UNWIND_S = 1.0
# What a read gets to end by itself on Stop. An adapter looks for one every
# CANCEL_POLL_S; a read still waiting after that does not look for it (a
# reply's headers have not come) and is cancelled, so that the server sees the
# Stop within a quarter of a second in every state of a request.
_STOP_GRACE_S = CANCEL_POLL_S + 0.05


class StreamIdleTimeout(Exception):
    """Nothing, or nothing but keepalives, arrived within the stream's idle bound."""


def event_idle_timeout_s() -> float:
    """Seconds a streamed reply may go without an event (``OPENPROGRAM_STREAM_IDLE_TIMEOUT_S``).

    ``0`` or a negative value turns the bound off.
    """
    raw = os.environ.get("OPENPROGRAM_STREAM_IDLE_TIMEOUT_S", "")
    try:
        return float(raw) if raw.strip() else 300.0
    except ValueError:
        return 300.0


def bounds_own_stream_idle(provider: Any) -> bool:
    """Whether ``provider`` reads each attempt under its own idle bound.

    Such a provider (the Codex transport, whose budget sits inside its retry
    loop) is not bounded a second time from outside.
    """
    return bool(getattr(provider, "bounds_own_stream_idle", False))


async def idle_bounded(
    events: Any,
    idle_s: float | None,
    *,
    label: str = "model stream",
    signal: Any = None,
    close_on_exit: bool = False,
    acknowledge_stop: Callable[[Any], Any | None] | None = None,
) -> AsyncGenerator[Any, None]:
    """Bound silence, total duration and cancellation with a single read in flight.

    The outer provider attempt can recognize an acknowledgment already
    read at Stop and transfers ownership with `close_on_exit`.
    Inner chunk readers leave closure to their transport's context manager.
    """
    iterator = events.__aiter__()
    idle = idle_s if idle_s and math.isfinite(idle_s) and idle_s > 0 else None
    poll = signal is not None or current_recovery.get() is not None
    pending: Read | None = None
    acknowledgment = None
    signalled = getattr(signal, "is_set", None)
    stalled = False
    loop = asyncio.get_running_loop()
    waited = loop.time()
    try:
        if idle is None and not poll and remaining() is None:
            async for event in iterator:
                yield event
            return
        while True:
            check_dispatch(signal)
            now = loop.time()
            if now - waited > _BURST_S:
                await asyncio.sleep(0)
                waited = now
            until = now + idle if idle is not None else math.inf
            pending = Read(iterator.__anext__())
            while not pending.task.done():
                budget = remaining()
                timeout = min(until - loop.time(), budget if budget is not None else math.inf)
                ended = await pending.wait(min(0.05, timeout) if poll else timeout)
                waited = loop.time()
                if ended:
                    break
                check_dispatch(signal)
                if loop.time() >= until:
                    stalled = True
                    raise StreamIdleTimeout(f"no {label} event for {idle_s:g}s")
            try:
                check_dispatch(signal)
            except ExecInterrupt:
                # Do not wait for an acknowledgment. Only the provider owner
                # can recognize one in the read that just completed.
                if (
                    acknowledge_stop is None or not callable(signalled) or not signalled()
                    or expired() or pending.task.cancelled() or pending.task.exception() is not None
                ):
                    raise
                acknowledgment = acknowledge_stop(pending.task.result())
                if acknowledgment is None:
                    raise
                pending = None
                break
            try:
                event = pending.task.result()
            except StopAsyncIteration:
                return
            finally:
                pending = None
            yield event
    finally:
        left = remaining()
        stopped = not stalled and callable(signalled) and signalled()
        bound = _UNWIND_S if left is None else min(_UNWIND_S, max(0.0, left))
        wait = bound if stalled else min(0.5, bound)
        if pending is not None:
            # Never close a generator while its __anext__ is still running.
            # A signalled adapter may already be inside its own __aexit__.
            cleanup = _retire_read(pending.task, events if close_on_exit else None,
                                   min(_STOP_GRACE_S, bound) if stopped else 0.0)
            if not stopped and (stalled or close_on_exit) and wait > 0:
                await asyncio.wait({cleanup}, timeout=wait)
        elif close_on_exit:
            await close_stream(events, timeout=0.0 if stopped else wait)

    # A terminal event can be the last thing the caller reads. Hand the
    # connection back first so a loop shutdown never closes it twice.
    if acknowledgment is not None:
        check_dispatch()  # Independent cancellation and the deadline still win.
        yield acknowledgment


def _retire_read(read: asyncio.Future, stream: Any, grace: float) -> asyncio.Future:
    """The loop owns the final read and the following close, including late failures."""
    if grace > 0:
        cut = read.get_loop().call_later(grace, read.cancel)
        read.add_done_callback(lambda _: cut.cancel())
    else:
        read.cancel()
    leave_unwinding(read)
    if stream is None:
        return read

    async def after_read():
        # A cancellation of this waiter must not cancel the read a second time.
        await asyncio.wait({read})
        await close_stream(stream)

    cleanup = asyncio.create_task(after_read())
    leave_unwinding(cleanup)
    return cleanup


async def idle_bounded_open(
    awaitable: Any,
    idle_s: float | None,
    *,
    label: str = "model stream",
) -> Any:
    """Await the opening of a streamed request; raise :class:`StreamIdleTimeout` after ``idle_s``.

    The wait for the response headers is silence too: a gateway that takes
    the request and never answers is cut at the same bound as one that stops
    mid-reply. On expiry the open is cancelled, closing its connection.
    """
    if not idle_s or not math.isfinite(idle_s) or idle_s <= 0:
        return await awaitable
    timeout = asyncio.timeout(idle_s)
    try:
        async with timeout:
            return await awaitable
    except TimeoutError:
        if not timeout.expired():
            raise
        raise StreamIdleTimeout(f"no {label} response for {idle_s:g}s") from None


__all__ = [
    "StreamIdleTimeout",
    "bounds_own_stream_idle",
    "event_idle_timeout_s",
    "idle_bounded",
    "idle_bounded_open",
]
