"""Log each time the Worker's event loop wakes more than 50 ms late.

Every reply and every socket push is served from one event loop, so a call
that holds it for 80 ms delays all of them by 80 ms. A task on the loop
sleeps :data:`INTERVAL` at a time and measures how late it woke. While it
is late, a thread outside the loop looks at what the loop thread is running
(at most :data:`SAMPLES` looks, when the wait passes each of
:data:`SAMPLE_AT`), so the line names the code that held the loop, not only
how long. A loop thread found waiting in its selector was not the one
working: another thread held the interpreter, and the line names those.

The lines go to the performance log (``openprogram.operations.diagnostics.
performance_log``); ``loop_stall`` still writes the Worker log for stalls of a
second or more.
"""
from __future__ import annotations

import asyncio
import sys
import threading
import time
from typing import Any, Callable

LAG_SECONDS = 0.05
INTERVAL = 0.1
#: The shortest the outside thread waits between two looks at the clock.
CHECK_SECONDS = 0.005
#: Look at the loop thread once the wait passes each of these.
SAMPLE_AT = (0.05, 0.25, 1.0)
SAMPLES = len(SAMPLE_AT)
_FRAMES = 10
# Innermost calls of a loop thread that waits for events instead of running.
_SELECTOR_CALLS = frozenset({"select", "poll", "control", "_poll", "kqueue"})


def _short(filename: str) -> str:
    """A file named from its package: ``openprogram/…``, ``starlette/…``, ``asyncio/…``."""
    filename = filename.replace("\\", "/")
    at = filename.rfind("/site-packages/")
    if at >= 0:
        return filename[at + len("/site-packages/"):]
    at = filename.rfind("/openprogram/")
    if at >= 0:
        return filename[at + 1:]
    at = filename.rfind("/lib/python")
    if at >= 0:
        return filename[at + 1:].split("/", 2)[-1]
    return filename.rsplit("/", 1)[-1]


def thread_calls(thread_id: int, frames: int = _FRAMES) -> list[str]:
    """The innermost calls of one thread, outermost first."""
    frame = sys._current_frames().get(thread_id)
    calls: list[str] = []
    while frame is not None and len(calls) < frames:
        code = frame.f_code
        calls.append(f"{_short(code.co_filename)}:{frame.f_lineno} {code.co_name}")
        frame = frame.f_back
    calls.reverse()
    return calls


def sample_loop(thread_id: int) -> dict[str, Any]:
    """One look at the loop thread, with the other threads when it only waits."""
    calls = thread_calls(thread_id)
    look: dict[str, Any] = {"stack": calls}
    innermost = calls[-1].rsplit(" ", 1)[-1] if calls else ""
    if innermost in _SELECTOR_CALLS:
        from openprogram.interfaces.server.server_runtime.loop_stall import busy_threads

        look["waiting"] = True
        look["others"] = busy_threads(thread_id)
    return look


class LoopLagMonitor:
    """A task that measures its own wake-up lateness, and a thread that looks while it is late."""

    def __init__(self, record: Callable[..., Any], loop_thread_id: int, *,
                 interval: float = INTERVAL, threshold: float = LAG_SECONDS,
                 sample_at: tuple[float, ...] = SAMPLE_AT,
                 clock: Callable[[], float] = time.monotonic,
                 sample: Callable[[int], dict[str, Any]] = sample_loop) -> None:
        self._record = record
        self._thread_id = loop_thread_id
        self._interval = interval
        self._threshold = threshold
        self._sample_at = sample_at
        self._clock = clock
        self._sample = sample
        #: When the task should wake next; None while it runs.
        self._due: float | None = None
        #: Looks taken while late, each tagged with the ``_due`` it belongs to.
        self._looks: list[tuple[float, float, dict[str, Any]]] = []
        self._stop = threading.Event()

    # --- the outside thread ---------------------------------------------------

    def check(self) -> None:
        """One look from outside: sample the loop if it is late past the next mark."""
        due = self._due
        if due is None:
            return
        late = self._clock() - due
        taken = sum(1 for look_due, _, _ in self._looks if look_due == due)
        if taken < len(self._sample_at) and late >= self._sample_at[taken]:
            try:
                look = self._sample(self._thread_id)
            except Exception:  # noqa: BLE001 - a failed look loses the look only
                return
            self._looks.append((due, round(late * 1000), look))

    def until_next_look(self) -> float:
        """How long until the loop would be late enough for a look, were it not to wake before."""
        due = self._due
        taken = sum(1 for look_due, _, _ in self._looks if look_due == due)
        if due is None or taken >= len(self._sample_at):
            return self._interval
        return max(CHECK_SECONDS, due + self._sample_at[taken] - self._clock())

    def _watch(self) -> None:
        while not self._stop.wait(self.until_next_look()):
            self.check()

    # --- the task on the loop -------------------------------------------------

    def woke(self, due: float) -> float | None:
        """The task woke for ``due``; log the lateness if over the threshold."""
        late = self._clock() - due
        self._due = None
        looks = [(at, look) for look_due, at, look in self._looks if look_due == due]
        self._looks = [entry for entry in self._looks if entry[0] > due]
        if late < self._threshold:
            return None
        fields: dict[str, Any] = {"ms": round(late * 1000)}
        if looks:
            fields["looks"] = [{"at_ms": at, **look} for at, look in looks]
        self._record("lag", **fields)
        return late

    async def run(self) -> None:
        while not self._stop.is_set():
            due = self._clock() + self._interval
            self._due = due
            await asyncio.sleep(self._interval)
            self.woke(due)

    def stop(self) -> None:
        self._stop.set()


class LoopLagWatch:
    """The running monitor: its task and its thread."""

    def __init__(self, monitor: LoopLagMonitor, task: asyncio.Task) -> None:
        self.monitor = monitor
        self.task = task

    def stop(self) -> None:
        self.monitor.stop()
        self.task.cancel()


def watch_running_loop(record: Callable[..., Any] | None = None) -> LoopLagWatch:
    """Start measuring the loop this is called from."""
    if record is None:
        from openprogram.operations.diagnostics.performance_log import record
    monitor = LoopLagMonitor(record, threading.get_ident())
    threading.Thread(target=monitor._watch, name="openprogram-loop-lag-watch", daemon=True).start()
    task = asyncio.get_running_loop().create_task(monitor.run(), name="openprogram-loop-lag")
    return LoopLagWatch(monitor, task)
