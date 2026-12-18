"""Keep full garbage collections away from the moments the Worker is used, and log the long ones.

A collection runs with every thread stopped: the event loop serves nothing
until it ends, and the thread that watches the loop for lag cannot look
either, so a lag line names no code for it. A full collection walks every
container the process holds. A Worker that keeps a few long conversations
in memory holds about a million of them, so one takes 0.2 to 0.6 s, and
left to itself the collector runs one every few seconds while conversations
are read: each frees a few hundred objects.

:func:`schedule` therefore takes full collections away from the collector.
What the process holds when it starts (its modules) is set aside for good
(``gc.freeze``), so no collection walks it again. The young generations are
collected as before; they cost the same however much the process holds.
:class:`FullCollections` then runs one full collection every
:data:`FULL_EVERY_SECONDS`, at a moment the process is quiet, and one at
once when :data:`PENDING_LIMIT` young collections have passed without one,
so garbage that only a full collection frees cannot pile up. A process
forked from the Worker has no such thread and gets the collector's own
rule back.

:class:`PauseLog` is the collector's callback. A collection that took
:data:`PAUSE_SECONDS` or more becomes a ``gc`` line in the performance log
(``openprogram.operations.diagnostics.performance_log``): how long it took,
which generation it collected (2 is a full collection), and how many
objects it freed.
"""
from __future__ import annotations

import contextlib
import gc
import os
import sys
import threading
import time
from typing import Any, Callable

PAUSE_SECONDS = 0.02
#: Seconds between two full collections.
FULL_EVERY_SECONDS = 300.0
#: How long a due full collection waits for a quiet moment before it runs anyway.
QUIET_WAIT_SECONDS = 120.0
#: The process is quiet when it used less than this share of one core since the last look.
QUIET_CPU_SHARE = 0.1
#: Collections of the middle generation since the last full one that call for one now.
#: Each stands for about 7,000 containers made and still held, or garbage in a cycle.
PENDING_LIMIT = 300
LOOK_SECONDS = 1.0
#: A full-collection threshold the collector never reaches by itself.
_NEVER = 1_000_000_000


class PauseLog:
    """The collector's callback: times each collection and records the long ones."""

    def __init__(self, record: Callable[..., Any], *, threshold: float = PAUSE_SECONDS,
                 clock: Callable[[], float] = time.perf_counter) -> None:
        self._record = record
        self._threshold = threshold
        self._clock = clock
        self._started: float | None = None

    def __call__(self, phase: str, info: dict[str, Any]) -> None:
        if phase == "start":
            self._started = self._clock()
            return
        started, self._started = self._started, None
        if started is None:
            return
        took = self._clock() - started
        if took < self._threshold:
            return
        with contextlib.suppress(Exception):  # the log must never break a collection
            self._record("gc", ms=round(took * 1000), generation=info.get("generation"),
                         collected=info.get("collected"))

    def stop(self) -> None:
        with contextlib.suppress(ValueError):
            gc.callbacks.remove(self)


def watch(record: Callable[..., Any] | None = None) -> PauseLog:
    """Start logging this process's long collections."""
    if record is None:
        from openprogram.operations.diagnostics.performance_log import record
    log = PauseLog(record)
    gc.callbacks.append(log)
    return log


def _pending() -> int:
    return gc.get_count()[2]


class FullCollections:
    """Decides, one look at a time, whether to run a full collection now."""

    def __init__(self, *, collect: Callable[[], Any] = gc.collect,
                 pending: Callable[[], int] = _pending,
                 clock: Callable[[], float] = time.monotonic,
                 cpu: Callable[[], float] = time.process_time,
                 every: float = FULL_EVERY_SECONDS, quiet_wait: float = QUIET_WAIT_SECONDS,
                 quiet_share: float = QUIET_CPU_SHARE, limit: int = PENDING_LIMIT) -> None:
        self._collect = collect
        self._pending = pending
        self._clock = clock
        self._cpu = cpu
        self._every = every
        self._quiet_wait = quiet_wait
        self._quiet_share = quiet_share
        self._limit = limit
        self._collected_at = self._looked_at = clock()
        self._cpu_at = cpu()
        self._stop = threading.Event()
        self._thresholds: tuple[int, int, int] | None = None

    def look(self) -> bool:
        """Run a full collection if one is called for; whether one ran."""
        now, used = self._clock(), self._cpu()
        share = (used - self._cpu_at) / max(now - self._looked_at, 1e-9)
        self._looked_at, self._cpu_at = now, used
        waited = now - self._collected_at
        due = waited >= self._every and (share < self._quiet_share
                                         or waited >= self._every + self._quiet_wait)
        if not due and self._pending() < self._limit:
            return False
        self._collect()
        self._collected_at = self._looked_at = self._clock()
        self._cpu_at = self._cpu()
        return True

    def _run(self) -> None:
        while not self._stop.wait(LOOK_SECONDS):
            with contextlib.suppress(Exception):  # a failed look loses the look only
                self.look()

    def stop(self) -> None:
        """Stop looking and hand full collections back to the collector."""
        self._stop.set()
        if self._thresholds is not None:
            gc.set_threshold(*self._thresholds)
            self._thresholds = None


_child_thresholds: list[tuple[int, int, int]] = []


def _restore_in_children(thresholds: tuple[int, int, int]) -> None:
    """A forked child has no thread that runs full collections, so it gets the collector's own rule back."""
    first = not _child_thresholds
    _child_thresholds[:] = [thresholds]
    if first and hasattr(os, "register_at_fork"):
        os.register_at_fork(after_in_child=lambda: gc.set_threshold(*_child_thresholds[0]))


def schedule() -> FullCollections | None:
    """Take full collections over for this process; None where the collector needs no help.

    From Python 3.14 the collector works through the old objects a slice at
    a time, so it has no long pause to move.
    """
    if sys.version_info >= (3, 14) or not gc.isenabled():
        return None
    gc.freeze()
    collections = FullCollections()
    collections._thresholds = gc.get_threshold()
    gc.set_threshold(collections._thresholds[0], collections._thresholds[1], _NEVER)
    _restore_in_children(collections._thresholds)
    threading.Thread(target=collections._run, name="openprogram-full-collections", daemon=True).start()
    return collections
