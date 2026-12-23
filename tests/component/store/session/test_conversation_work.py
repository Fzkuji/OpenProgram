"""A conversation's blocking work runs in its own lane of the loop's pool.

Requests waiting on one held conversation take at most ``LANE_WIDTH``
threads, in the order they came; the others queue on the event loop
holding no thread, so another conversation's work starts at once.
"""
from __future__ import annotations

import asyncio
import contextvars
import os
import threading
import time

import pytest

from openprogram.state.store.session import conversation_work
from openprogram.state.store.session.conversation_work import LANE_WIDTH, run_for_conversation


def test_one_conversation_takes_at_most_its_lane_and_keeps_the_order():
    gates = [threading.Event() for _ in range(12)]
    running = 0
    peak = 0
    started: list[int] = []
    guard = threading.Lock()

    def work(index: int) -> int:
        nonlocal running, peak
        with guard:
            running += 1
            peak = max(peak, running)
            started.append(index)
        gates[index].wait(5)
        with guard:
            running -= 1
        return index

    async def scenario():
        tasks = [asyncio.create_task(run_for_conversation("held", work, i)) for i in range(12)]
        await asyncio.sleep(0.1)
        busy_then = running
        other_start = time.monotonic()
        other = await run_for_conversation("other", lambda: "free")
        other_took = time.monotonic() - other_start
        for gate in gates:  # one finishes, the next in line starts
            gate.set()
            await asyncio.sleep(0.02)
        return busy_then, other, other_took, await asyncio.gather(*tasks)

    busy_then, other, other_took, results = asyncio.run(scenario())
    assert busy_then == LANE_WIDTH
    assert peak == LANE_WIDTH
    assert other == "free" and other_took < 0.5
    assert results == list(range(12))
    assert sorted(started[:LANE_WIDTH]) == list(range(LANE_WIDTH))
    assert started[LANE_WIDTH:] == list(range(LANE_WIDTH, 12))
    assert conversation_work._lanes == {}
    # The lanes' pool ended with its last lane: an idle loop keeps no thread.
    assert conversation_work._pools == {}


def test_a_cancelled_request_frees_its_place_only_once_its_thread_is_done():
    first_release = threading.Event()
    ran: list[str] = []

    def blocking(name: str) -> str:
        ran.append(name)
        if name.startswith("first"):
            first_release.wait(5)
        return name

    async def scenario():
        firsts = [asyncio.create_task(run_for_conversation("c", blocking, f"first-{i}"))
                  for i in range(LANE_WIDTH)]
        queued = asyncio.create_task(run_for_conversation("c", blocking, "queued"))
        last = asyncio.create_task(run_for_conversation("c", blocking, "last"))
        await asyncio.sleep(0.05)
        queued.cancel()
        firsts[0].cancel()
        await asyncio.sleep(0.1)
        # The cancelled first one still runs in its thread: the lane is full.
        assert ran == [f"first-{i}" for i in range(LANE_WIDTH)]
        first_release.set()
        assert await asyncio.wait_for(last, 5) == "last"
        await asyncio.gather(*firsts, return_exceptions=True)
        return queued.cancelled()

    assert asyncio.run(scenario())
    assert "queued" not in ran
    assert conversation_work._lanes == {}


def test_work_keeps_the_callers_context():
    var: contextvars.ContextVar[str] = contextvars.ContextVar("var", default="unset")

    async def scenario():
        var.set("caller")
        return await run_for_conversation("c", var.get)

    assert asyncio.run(scenario()) == "caller"


def test_a_thread_holding_a_conversation_lock_runs_the_work_in_place(tmp_path, monkeypatch):
    """Handing the work to another thread would have that thread wait for
    the lock this one holds."""
    from openprogram.state.store.session.files.session_lock import conversation_lock

    lock = conversation_lock("mine", tmp_path)

    async def scenario():
        with lock:
            return await run_for_conversation("other", threading.get_ident)

    assert asyncio.run(scenario()) == threading.get_ident()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork only")
def test_a_forked_child_still_runs_conversation_work():
    """A child inherits none of the parent's threads; work handed to a
    pool the parent started would never run."""
    asyncio.run(run_for_conversation("c", lambda: None))
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - the child reports through the pipe
        try:
            answer = asyncio.run(asyncio.wait_for(run_for_conversation("c", lambda: "ran"), 5))
            os.write(write, answer.encode())
        finally:
            os._exit(0)
    os.close(write)
    os.waitpid(pid, 0)
    with os.fdopen(read) as pipe:
        assert pipe.read() == "ran"


def test_a_full_default_pool_does_not_hold_up_a_lane():
    """Requests elsewhere waiting in ``asyncio.to_thread`` can fill the
    loop's default pool; a conversation's lane still starts at once, and
    lanes leave the default pool alone."""
    from concurrent.futures import ThreadPoolExecutor

    release = threading.Event()
    lane_threads: list[str] = []

    async def scenario():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=2))
        stuck = [asyncio.create_task(asyncio.to_thread(release.wait, 5)) for _ in range(4)]
        await asyncio.sleep(0.05)
        start = time.monotonic()
        answer = await asyncio.wait_for(run_for_conversation(
            "other", lambda: lane_threads.append(threading.current_thread().name) or "ran"), 2)
        took = time.monotonic() - start
        release.set()
        await asyncio.gather(*stuck)
        return answer, took

    answer, took = asyncio.run(scenario())
    assert answer == "ran" and took < 0.5
    assert lane_threads[0].startswith("conversation-work")
    assert conversation_work._pools == {}


def test_serial_tasks_reuse_pool_and_reclaim_after_idle(monkeypatch):
    # Long while the calls follow each other: on a loaded machine two of them
    # can be further apart than the short time the reclaim below waits for.
    monkeypatch.setattr(conversation_work, "IDLE_RECLAIM_SECONDS", 60)

    async def scenario():
        loop_id = id(asyncio.get_running_loop())
        seen_threads: set[int] = set()
        seen_pools: set[int] = set()
        for _ in range(100):
            tid = await run_for_conversation("reuse", threading.get_ident)
            seen_threads.add(tid)
            seen_pools.add(id(conversation_work._pools[loop_id]))
        assert len(seen_pools) == 1
        # The pool adds a second thread when a call arrives after the previous
        # result was handed over and before that thread counts as idle. A thread
        # for each call is what must not happen.
        assert len(seen_threads) <= 3
        first_pool = conversation_work._pools[loop_id]

        # Arriving before idle reclaim cancels the timer and keeps the exact same pool.
        await asyncio.sleep(0.03)
        monkeypatch.setattr(conversation_work, "IDLE_RECLAIM_SECONDS", 0.08)
        await run_for_conversation("reuse", threading.get_ident)
        assert conversation_work._pools.get(loop_id) is first_pool

        # Once idle past IDLE_RECLAIM_SECONDS, the pool is reclaimed cleanly.
        await asyncio.sleep(0.14)
        assert loop_id not in conversation_work._pools

        # Subsequent work creates a fresh pool seamlessly.
        await run_for_conversation("reuse", threading.get_ident)
        assert loop_id in conversation_work._pools
        assert conversation_work._pools[loop_id] is not first_pool

    asyncio.run(scenario())
    assert conversation_work._pools == {}
    assert conversation_work._reclaim_handles == {}


def test_submission_does_not_scan_lock_registry(monkeypatch):
    from openprogram.state.store.session.files import session_lock

    class CountingDict(dict):
        def __init__(self):
            super().__init__()
            self.scans = 0

        def values(self):
            self.scans += 1
            return super().values()

    counting = CountingDict()
    monkeypatch.setattr(session_lock, "_registry", counting)

    async def scenario():
        for _ in range(20):
            await run_for_conversation("scan-check", lambda: "ok")

    asyncio.run(scenario())
    assert counting.scans == 0


def test_thread_local_lock_depth_tracks_reentry_nesting_failures_and_exceptions(tmp_path):
    from openprogram.state.store.session.files.session_lock import (
        SessionLockTimeout,
        conversation_lock,
        current_thread_lock_depth,
    )

    assert current_thread_lock_depth() == 0
    lock_a = conversation_lock("depth-a", tmp_path)
    lock_b = conversation_lock("depth-b", tmp_path)

    # Reentrant + cross-session nesting
    with lock_a:
        assert current_thread_lock_depth() == 1
        with lock_a:
            assert current_thread_lock_depth() == 2
            with lock_b:
                assert current_thread_lock_depth() == 3
            assert current_thread_lock_depth() == 2
        assert current_thread_lock_depth() == 1
    assert current_thread_lock_depth() == 0

    # Exception unwinds lock depth cleanly
    with pytest.raises(RuntimeError):
        with lock_a:
            assert current_thread_lock_depth() == 1
            raise RuntimeError("boom")
    assert current_thread_lock_depth() == 0

    # Failed acquire (non-blocking & timeout) from another thread never increments depth
    entered = threading.Event()
    release = threading.Event()
    other_depths: list[int] = []

    def holder():
        with lock_a:
            entered.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert entered.wait(5)
        with pytest.raises(BlockingIOError):
            lock_a.acquire(blocking=False)
        other_depths.append(current_thread_lock_depth())
        with pytest.raises(SessionLockTimeout):
            lock_a.acquire(timeout=0.02)
        other_depths.append(current_thread_lock_depth())
    finally:
        release.set()
        t.join(5)
    assert other_depths == [0, 0]


def test_cancel_and_reclaim_race_and_close_with_inflight_work(monkeypatch):
    monkeypatch.setattr(conversation_work, "IDLE_RECLAIM_SECONDS", 0.03)
    gate = threading.Event()

    async def scenario():
        loop_id = id(asyncio.get_running_loop())
        t1 = asyncio.create_task(run_for_conversation("race", lambda: gate.wait(5)))
        t2 = asyncio.create_task(run_for_conversation("race", lambda: "never"))
        await asyncio.sleep(0.02)
        t2.cancel()
        await asyncio.gather(t2, return_exceptions=True)
        # Pool must stay alive while t1 is still executing
        await asyncio.sleep(0.06)
        assert loop_id in conversation_work._pools
        gate.set()
        await t1
        # After t1 completes, idle timer reclaims the pool
        await asyncio.sleep(0.08)
        assert loop_id not in conversation_work._pools

    asyncio.run(scenario())
    assert conversation_work._pools == {}

    # Closing a loop while work is still in flight shuts down without blocking
    slow = threading.Event()
    started = threading.Event()

    async def close_while_busy():
        def work():
            started.set()
            slow.wait(1)
        task = asyncio.create_task(run_for_conversation("closing", work))
        await asyncio.to_thread(started.wait, 2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    try:
        asyncio.run(close_while_busy())
        assert conversation_work._pools == {}
    finally:
        slow.set()
