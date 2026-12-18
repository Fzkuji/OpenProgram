"""Run one conversation's blocking store work off the event loop, in its lane.

A request handled on the Worker's event loop that reads or writes a
conversation waits for that conversation's lock (:mod:`session_lock`),
which a turn, a cold load or another process may hold for a while. Waiting
on the loop would stall every connection, so the work runs in a thread.
Waiting in the loop's thread pool unbounded would let one held
conversation take every thread: forty requests queued on it would leave
none for the next conversation's load.

:func:`run_for_conversation` bounds that per conversation. Each
conversation has a lane of :data:`LANE_WIDTH` threads of the lanes' pool;
a request beyond it waits on the loop (an ``asyncio`` wait, holding no
thread) for its turn in that lane, so a held conversation keeps at most
that many threads and the others keep the rest. A lane admits its
requests in the order they arrived.

Counting what a conversation's context holds takes seconds in a long one
and nothing waits to see it, so it runs in a second lane of that
conversation (:func:`run_beside_conversation`) and leaves the first to the
reads a person waits for.

The lanes of a loop share a pool of their own (:data:`POOL_SIZE`
threads), not the loop's default one: requests elsewhere that wait in
``asyncio.to_thread`` (on a conversation or anything else) can fill the
default pool without holding up a lane, and lanes never take the default
pool's threads. The pool lives while the loop has lane work and is shut
down when the last lane empties, so an idle loop, a closed one or a forked
child keeps no threads of it.
"""
from __future__ import annotations

import asyncio
import atexit
import contextvars
import functools
import logging
import os
import threading
import time
import weakref
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, TypeVar

_log = logging.getLogger(__name__)
T = TypeVar("T")

#: Optional per-task timing observer: called with
#: ``(lane_wait_s, executor_wait_s, work_s, lane_depth, pool_threads)`` when set.
_timing_observer: contextvars.ContextVar[Callable[[float, float, float, int, int], None] | None] = (
    contextvars.ContextVar("conversation_work_timing_observer", default=None)
)

#: Threads one conversation may occupy at once. Its store work is
#: serialised by its lock, so a wider lane would only park threads.
LANE_WIDTH = 2

#: Threads all lanes of a loop share. Each held conversation keeps at most
#: :data:`LANE_WIDTH` of them, so this many conversations would have to be
#: held at once, each with requests waiting, before another one waits.
POOL_SIZE = 64

#: Seconds a loop's pool stays warm after its last lane empties before
#: being shut down. Keeps bursty serial requests from recreating threads
#: while ensuring idle loops reclaim worker threads promptly.
IDLE_RECLAIM_SECONDS = 30.0

# Keyed by the loop. Touched only on the loop's own thread, or after the
# loop closed.
_pools: dict[int, ThreadPoolExecutor] = {}
_reclaim_handles: dict[int, asyncio.TimerHandle] = {}
_loop_finalizers: dict[int, weakref.finalize] = {}


def _cancel_reclaim(loop_id: int) -> None:
    handle = _reclaim_handles.pop(loop_id, None)
    if handle is not None:
        handle.cancel()


def _shutdown_pool(loop_id: int, pool: ThreadPoolExecutor) -> None:
    if _pools.get(loop_id) is pool:
        _pools.pop(loop_id, None)
    _cancel_reclaim(loop_id)
    fin = _loop_finalizers.pop(loop_id, None)
    if fin is not None:
        fin.detach()
    pool.shutdown(wait=False)


def _reclaim_on_loop_gc(loop_id: int, pool: ThreadPoolExecutor) -> None:
    if _pools.get(loop_id) is pool:
        _pools.pop(loop_id, None)
    _reclaim_handles.pop(loop_id, None)
    _loop_finalizers.pop(loop_id, None)
    pool.shutdown(wait=False)


def _reclaim_if_idle(loop_id: int, pool: ThreadPoolExecutor) -> None:
    _reclaim_handles.pop(loop_id, None)
    if _pools.get(loop_id) is not pool:
        return
    if any(other[0] == loop_id for other in tuple(_lanes)):
        return
    _shutdown_pool(loop_id, pool)


def _hook_loop_close(loop: asyncio.AbstractEventLoop) -> None:
    """Shut down this loop's conversation-work pool as soon as ``loop.close()`` runs."""
    if getattr(loop, "_openprogram_conv_pool_close_hooked", False):
        return
    original_close = getattr(loop, "close", None)
    if not callable(original_close):
        return
    loop_id = id(loop)

    def _close_and_reclaim() -> None:
        try:
            pool = _pools.get(loop_id)
            if pool is not None:
                _shutdown_pool(loop_id, pool)
            try:
                delattr(loop, "close")
            except (AttributeError, TypeError):
                pass
            try:
                delattr(loop, "_openprogram_conv_pool_close_hooked")
            except (AttributeError, TypeError):
                pass
        finally:
            original_close()

    try:
        setattr(loop, "_openprogram_conv_pool_close_hooked", True)
        setattr(loop, "close", _close_and_reclaim)
    except (AttributeError, TypeError):
        pass


def _executor(loop: asyncio.AbstractEventLoop) -> ThreadPoolExecutor:
    loop_id = id(loop)
    _cancel_reclaim(loop_id)
    pool = _pools.get(loop_id)
    if pool is None:
        pool = _pools[loop_id] = ThreadPoolExecutor(
            max_workers=POOL_SIZE, thread_name_prefix="conversation-work")
        _loop_finalizers[loop_id] = weakref.finalize(loop, _reclaim_on_loop_gc, loop_id, pool)
        _hook_loop_close(loop)
    return pool


def _drop_lane(key: tuple[int, str], loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Forget an empty lane; schedule delayed pool reclaim when the last lane empties."""
    _lanes.pop(key, None)
    loop_id = key[0]
    if any(other[0] == loop_id for other in tuple(_lanes)):
        return
    pool = _pools.get(loop_id)
    if pool is None:
        return
    if loop is None or loop.is_closed() or IDLE_RECLAIM_SECONDS <= 0:
        _shutdown_pool(loop_id, pool)
        return
    _cancel_reclaim(loop_id)
    try:
        _reclaim_handles[loop_id] = loop.call_later(
            IDLE_RECLAIM_SECONDS, _reclaim_if_idle, loop_id, pool)
    except RuntimeError:
        _shutdown_pool(loop_id, pool)


def shutdown_loop_pool(loop: asyncio.AbstractEventLoop) -> None:
    """Shut down the conversation-work pool bound to ``loop`` without blocking."""
    loop_id = id(loop)
    pool = _pools.get(loop_id)
    if pool is not None:
        _shutdown_pool(loop_id, pool)


def shutdown_all_pools() -> None:
    """Shut down every loop's conversation-work pool without blocking."""
    for loop_id, pool in list(_pools.items()):
        _shutdown_pool(loop_id, pool)


atexit.register(shutdown_all_pools)


def _forget_after_fork() -> None:
    # The child has none of the parent's threads; its first request starts
    # a pool of its own.
    for fin in list(_loop_finalizers.values()):
        fin.detach()
    _loop_finalizers.clear()
    _reclaim_handles.clear()
    _pools.clear()
    _lanes.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_after_fork)


class _Lane:
    """One conversation's lane on one loop: threads in use and who waits."""

    __slots__ = ("busy", "waiting")

    def __init__(self) -> None:
        self.busy = 0
        self.waiting: deque[asyncio.Future] = deque()


# Keyed by (loop, conversation). Touched only on the loop's own thread.
_lanes: dict[tuple[int, str], _Lane] = {}


def _holds_a_conversation_lock() -> bool:
    from .files import session_lock

    return session_lock.current_thread_lock_depth() > 0


def _release(loop: asyncio.AbstractEventLoop, key: tuple[int, str]) -> None:
    lane = _lanes.get(key)
    if lane is None:
        return
    lane.busy -= 1
    while lane.waiting:
        nxt = lane.waiting.popleft()
        if not nxt.done():
            lane.busy += 1
            nxt.set_result(None)
            return
    if lane.busy <= 0 and not lane.waiting:
        _drop_lane(key, loop)


async def run_for_conversation(session_id: str | None, fn: Callable[..., T],
                               /, *args: Any, **kwargs: Any) -> T:
    """``fn(*args, **kwargs)`` in a thread of ``session_id``'s lane.

    Awaited on the event loop. The call keeps the caller's context
    variables, as :func:`asyncio.to_thread` does. Cancelling the awaiting
    task gives the lane back once the thread is done (or at once when no
    thread took the work yet), so a lane never runs more than
    :data:`LANE_WIDTH` threads.

    A caller whose thread already holds a conversation's lock runs ``fn``
    in place: the lock is reentrant only in its own thread, and handing the
    work to another one would have that thread wait for this one."""
    observer = _timing_observer.get()
    if _holds_a_conversation_lock():
        if observer is not None:
            started = time.monotonic()
            try:
                return fn(*args, **kwargs)
            finally:
                observer(0.0, 0.0, time.monotonic() - started, 0, 0)
        return fn(*args, **kwargs)
    loop = asyncio.get_running_loop()
    key = (id(loop), str(session_id or ""))
    lane = _lanes.get(key)
    if lane is None:
        lane = _lanes[key] = _Lane()
    lane_depth = lane.busy + len(lane.waiting)
    wait_start = time.monotonic() if observer is not None else 0.0
    if lane.busy >= LANE_WIDTH or lane.waiting:
        turn = loop.create_future()
        lane.waiting.append(turn)
        try:
            await turn
        except BaseException:
            if turn.done() and not turn.cancelled():
                # The lane was handed over just as this request gave up.
                _release(loop, key)
            else:
                try:
                    lane.waiting.remove(turn)
                except ValueError:
                    pass
                if not lane.busy and not lane.waiting:
                    _drop_lane(key, loop)
            raise
    else:
        lane.busy += 1
    lane_wait_s = (time.monotonic() - wait_start) if observer is not None else 0.0
    context = contextvars.copy_context()
    call = functools.partial(fn, *args, **kwargs)
    # The lane is given back once the thread is done with the work, or, when
    # the request is cancelled before a thread took it, at once.
    state = {"phase": "queued"}
    guard = threading.Lock()
    submit_at = time.monotonic() if observer is not None else 0.0

    def give_back() -> None:
        try:
            loop.call_soon_threadsafe(_release, loop, key)
        except RuntimeError:
            # The loop is closed; nothing waits on its lanes any more.
            _drop_lane(key)

    pool = _executor(loop)

    def run() -> T:
        with guard:
            if state["phase"] == "abandoned":
                raise asyncio.CancelledError()
            state["phase"] = "running"
        run_start = time.monotonic() if observer is not None else 0.0
        try:
            return context.run(call)
        finally:
            if observer is not None:
                work_s = time.monotonic() - run_start
                exec_wait_s = max(0.0, run_start - submit_at)
                pool_threads = len(getattr(pool, "_threads", ()))
                try:
                    observer(lane_wait_s, exec_wait_s, work_s, lane_depth, pool_threads)
                except Exception:  # noqa: BLE001 - timing hook must never disrupt lane work
                    _log.debug("conversation work timing observer failed", exc_info=True)
            give_back()

    try:
        future = loop.run_in_executor(pool, run)
    except BaseException:
        _release(loop, key)
        raise
    try:
        return await future
    except asyncio.CancelledError:
        with guard:
            queued = state["phase"] == "queued"
            if queued:
                state["phase"] = "abandoned"
        if queued:
            _release(loop, key)
        raise


async def run_beside_conversation(session_id: str | None, fn: Callable[..., T],
                                  /, *args: Any, **kwargs: Any) -> T:
    """``fn(*args, **kwargs)`` in a lane of its own beside ``session_id``'s.

    For work that reads a conversation for seconds and that nothing waits to
    see: counting what its context holds. In the conversation's own lane two
    such counts fill it, and opening the conversation or paging through it
    waits until one ends. This lane is as wide and keeps the same order."""
    return await run_for_conversation(f"{session_id or ''}\x00beside", fn, *args, **kwargs)


__all__ = [
    "IDLE_RECLAIM_SECONDS",
    "LANE_WIDTH",
    "POOL_SIZE",
    "run_beside_conversation",
    "run_for_conversation",
    "shutdown_all_pools",
    "shutdown_loop_pool",
]
