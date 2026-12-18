"""Whether the services a worker starts after binding its port are up.

The worker binds once a first page can be served (``runner._before_bind``)
and starts the provider runtime, the channels' links and the Job runner
after that (``runner._after_bind``). Requests that need them wait here;
the first page's own requests do not.

A process that never calls :func:`begin` (a test, ``openprogram web``) is
ready from the start.
"""
from __future__ import annotations

import asyncio
import threading

_ready = threading.Event()
_ready.set()
_lock = threading.Lock()
_waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []


def begin() -> None:
    """The services are starting: requests that need them wait from now on."""
    with _lock:
        _ready.clear()


def mark_ready() -> None:
    """The services are up (or failed to start): every waiter goes on."""
    with _lock:
        _ready.set()
        waiters = list(_waiters)
        _waiters.clear()
    for loop, event in waiters:
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:  # its loop is closed
            pass


def is_ready() -> bool:
    return _ready.is_set()


def wait(timeout: float | None = None) -> bool:
    """Block this thread until ready; whether it is."""
    return _ready.wait(timeout)


async def ready(timeout: float | None = None) -> bool:
    """Wait on the event loop, without a thread, until ready; whether it is."""
    if _ready.is_set():
        return True
    event = asyncio.Event()
    with _lock:
        if _ready.is_set():
            return True
        _waiters.append((asyncio.get_running_loop(), event))
    try:
        await asyncio.wait_for(event.wait(), timeout)
    except asyncio.TimeoutError:
        return _ready.is_set()
    return True


__all__ = ["begin", "is_ready", "mark_ready", "ready", "wait"]
