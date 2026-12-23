"""Run git for a WebSocket action, off the event loop.

A git command takes milliseconds on an idle machine and seconds on a busy
one, and a push or ``gh`` waits for the network. In the event loop's
default thread pool a few of them would hold every thread the Worker's
other requests need (each WebSocket frame is authorized there), so git
runs in the lanes of :func:`run_for_conversation`, a separate pool: two
threads for each ``place`` (a folder's reads, its changes, its requests to
GitHub, one conversation's worktrees).
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable, Hashable, TypeVar

T = TypeVar("T")

#: How long a read waits for others that ask the same: the pills of one
#: folder in several windows ask within a few milliseconds of each other.
GATHER_SECONDS = 0.02

# Keyed by the loop and what is read. Touched only on the loop's own thread.
_gathering: dict[tuple, asyncio.Task] = {}
_newest: dict[tuple, asyncio.Task] = {}


async def run_git(place: str, fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """``fn(*args, **kwargs)`` in a thread of ``place``'s git lane."""
    from openprogram.state.store.session.conversation_work import run_for_conversation

    return await run_for_conversation(f"git:{place}", fn, *args, **kwargs)


async def shared_git_read(what: tuple[Hashable, ...], place: str, fn: Callable[[], T]) -> T:
    """``fn()``, once for all who ask for ``what`` before it begins.

    One read of ``what`` runs at a time. A request that arrives while it
    runs may follow a change the read did not see (a branch switched, a file
    saved), so it is answered by the next one, which all such requests share.
    """
    key = (id(asyncio.get_running_loop()), *what)
    read = _gathering.get(key)
    if read is None or read.done():
        read = asyncio.create_task(_read_after(_newest.get(key), key, place, fn))
        _gathering[key] = _newest[key] = read

        def forget(done: asyncio.Task) -> None:
            for tasks in (_gathering, _newest):
                if tasks.get(key) is done:
                    del tasks[key]

        read.add_done_callback(forget)
    # A connection that ends takes its request back, not the others' answer.
    return await asyncio.shield(read)


async def _read_after(previous: asyncio.Task | None, key: tuple, place: str, fn: Callable[[], T]) -> T:
    if previous is not None:
        await asyncio.wait([previous])
    else:
        await asyncio.sleep(GATHER_SECONDS)
    _gathering.pop(key, None)
    return await run_git(place, fn)
