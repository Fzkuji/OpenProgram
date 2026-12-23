"""Run a P2P transport's coroutines on the event loop that owns its sockets."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import functools
from typing import Any


def on_transport_loop(method: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Run *method* of a transport on ``self._loop``, whichever running loop awaits it.

    The Worker's server and its control-plane daemon use one transport from two
    event loops. asyncio transports, events and locks belong to one loop: on
    Windows a datagram sent from another one can close the socket, because the
    Proactor loop may complete the write before the sender has recorded it. A
    transport that is not started, or whose loop has ended, runs the coroutine
    where it is awaited.
    """
    @functools.wraps(method)
    async def run(self: Any, *args: Any, **kwargs: Any) -> Any:
        owner: asyncio.AbstractEventLoop | None = self._loop
        if owner is None or owner is asyncio.get_running_loop() or not owner.is_running():
            return await method(self, *args, **kwargs)
        return await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(method(self, *args, **kwargs), owner))

    return run


__all__ = ["on_transport_loop"]
