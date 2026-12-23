"""Read a provider's stream until it ends, is stopped or falls silent.

A Stop must not wait for the provider's next event: while a model thinks
that can take minutes. The read is ended by the Stop itself, never by a
timeout that starts it again: cancelling and restarting a read breaks the
iterators of the SDKs, and a pause longer than the poll looked like the end
of the reply.
"""

from __future__ import annotations

import math
import time
from typing import Any, AsyncIterator, Callable

from .waiting import read_while

#: How often a waiting read looks for a Stop. With the time the connection
#: gets to end (``http_transport/connections.py``), the server sees a Stop
#: within a quarter of a second.
CANCEL_POLL_S = 0.1


class _Stopped(Exception):
    """The read ends because of a Stop, not of an error."""


async def iter_until_cancelled(
    stream: Any,
    cancelled: Callable[[], bool],
    *,
    poll_s: float = CANCEL_POLL_S,
    idle_s: float | None = None,
    label: str = "model stream",
) -> AsyncIterator[Any]:
    """Yield events from ``stream`` until it ends or ``cancelled()`` is true.

    On a Stop it returns, so the caller's ``async with`` closes the stream.
    With ``idle_s``, a silence that long raises ``StreamIdleTimeout``.
    """
    iterator = stream.__aiter__()
    until = math.inf

    def check() -> float:
        if cancelled():
            raise _Stopped()
        left = until - time.monotonic()
        if left <= 0:
            from .stream_idle import StreamIdleTimeout

            raise StreamIdleTimeout(f"no {label} event for {idle_s:g}s")
        return min(poll_s, left)

    while not cancelled():
        if idle_s and math.isfinite(idle_s) and idle_s > 0:
            until = time.monotonic() + idle_s
        try:
            event = await read_while(iterator.__anext__(), check)
        except (StopAsyncIteration, _Stopped):
            return
        yield event
