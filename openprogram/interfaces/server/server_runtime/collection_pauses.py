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
(``gc.freeze``), so no collection walks it again, and once more when the
gateway and the Programs are loaded (:meth:`FullCollections.set_aside`). The
young generations are collected as before; they cost the same however much
the process holds. :class:`FullCollections` then runs one full collection
every :data:`FULL_EVERY_SECONDS`, at a moment the process is quiet, unless
fewer than :data:`PENDING_FLOOR` collections of the middle generation passed
since the last: then next to nothing reached the oldest one, and there is
nothing to free. It runs one at once when :data:`PENDING_LIMIT` have passed,
so garbage that only a full collection frees cannot pile up. Its thread
sleeps until one of these is due. A process forked from the Worker has no
such thread and gets the collector's own rule back.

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
import queue
import threading
import time
from typing import Any, Callable

from openprogram.host._platform import background_passes

PAUSE_SECONDS = 0.02
#: Measured collections that wait to be recorded; further ones are not kept.
MEASURED_LIMIT = 1000
#: Seconds between two full collections.
FULL_EVERY_SECONDS = 300.0
#: How long a due full collection waits for a quiet moment before it runs anyway.
QUIET_WAIT_SECONDS = 120.0
#: The process is quiet when it used less than this share of one core since the last look.
QUIET_CPU_SHARE = 0.1
#: Collections of the middle generation since the last full one that call for one now.
#: Each stands for about 7,000 containers made and still held, or garbage in a cycle.
PENDING_LIMIT = 300
#: Below this many, a full collection by time is left out.
PENDING_FLOOR = 10
#: Between two looks for a quiet moment.
LOOK_SECONDS = 1.0
#: A full-collection threshold the collector never reaches by itself.
_NEVER = 1_000_000_000


class PauseLog:
    """The collector's callback: times each collection and has the long ones recorded.

    The collector calls it in whichever thread made it run, at any line, also in
    one that holds the lock of the performance log or of its queue. Waiting for
    that lock would be the end of every later collection: the thread waits for
    itself inside this one. So the callback takes no lock, it only puts what it
    measured on a ``SimpleQueue``; a thread of its own records it.
    """

    def __init__(self, record: Callable[..., Any], *, threshold: float = PAUSE_SECONDS,
                 clock: Callable[[], float] = time.perf_counter) -> None:
        self._record = record
        self._threshold = threshold
        self._clock = clock
        self._started: float | None = None
        #: The fields of a line each; None ends the thread that records them.
        self._measured: queue.SimpleQueue[dict[str, Any] | None] = queue.SimpleQueue()

    def __call__(self, phase: str, info: dict[str, Any]) -> None:
        if phase == "start":
            self._started = self._clock()
            return
        started, self._started = self._started, None
        if started is None:
            return
        took = self._clock() - started
        # The bound is for a forked child, which has no thread that takes them away.
        if took < self._threshold or self._measured.qsize() >= MEASURED_LIMIT:
            return
        self._measured.put({"ms": round(took * 1000), "generation": info.get("generation"),
                            "collected": info.get("collected")})

    def run(self) -> None:
        """Record what is measured until :meth:`stop`."""
        while (fields := self._measured.get()) is not None:
            with contextlib.suppress(Exception):  # a line that cannot be recorded is lost alone
                self._record("gc", **fields)

    def stop(self) -> None:
        with contextlib.suppress(ValueError):
            gc.callbacks.remove(self)
        self._measured.put(None)


def watch(record: Callable[..., Any] | None = None) -> PauseLog:
    """Start logging this process's long collections."""
    if record is None:
        from openprogram.operations.diagnostics.performance_log import record
    log = PauseLog(record)
    threading.Thread(target=log.run, name="openprogram-collection-log", daemon=True).start()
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
                 quiet_share: float = QUIET_CPU_SHARE, limit: int = PENDING_LIMIT,
                 floor: int = PENDING_FLOOR) -> None:
        self._collect = collect
        self._pending = pending
        self._clock = clock
        self._cpu = cpu
        self._every = every
        self._quiet_wait = quiet_wait
        self._quiet_share = quiet_share
        self._limit = limit
        self._floor = floor
        self._collected_at = self._looked_at = clock()
        self._cpu_at = cpu()
        self._stopped = False
        #: Filled to look before the next one is due by time. The collector's callback fills it
        #: from any thread at any line, also from the one that waits here: ``SimpleQueue`` allows
        #: that, a ``threading.Event`` would wait for its own lock.
        self._look_now: queue.SimpleQueue[None] = queue.SimpleQueue()
        self._freeze = False
        self._thresholds: tuple[int, int, int] | None = None

    def look(self) -> bool:
        """Run a full collection if one is called for; whether one ran."""
        if self._freeze:
            self._freeze = False
            self._full()
            gc.freeze()
            return True
        now, used = self._clock(), self._cpu()
        share = (used - self._cpu_at) / max(now - self._looked_at, 1e-9)
        self._looked_at, self._cpu_at = now, used
        waited = now - self._collected_at
        due = waited >= self._every and (share < self._quiet_share
                                         or waited >= self._every + self._quiet_wait)
        pending = self._pending()
        if waited >= self._every and pending < self._floor:
            self._collected_at = now  # Nothing to free: asked again a whole interval later.
            return False
        if not due and pending < self._limit:
            return False
        self._full()
        return True

    def _full(self) -> None:
        self._collect()
        self._collected_at = self._looked_at = self._clock()
        self._cpu_at = self._cpu()

    def until_next_look(self) -> float:
        """How long nothing can be due, unless :meth:`collected` says otherwise."""
        return max(LOOK_SECONDS, self._collected_at + self._every - self._clock())

    def collected(self, phase: str, info: dict[str, Any]) -> None:
        """The collector's callback: have a full collection run at once when enough have passed."""
        if (phase == "stop" and info.get("generation") == 1 and self._look_now.empty()
                and self._pending() >= self._limit):
            self._look_now.put(None)

    def set_aside(self) -> None:
        """Collect once and leave what the process holds now out of every later collection."""
        self._freeze = True
        self._look_now.put(None)

    def _run(self) -> None:
        while not self._stopped:
            background_passes.rest()
            asked = False
            with contextlib.suppress(queue.Empty):
                self._look_now.get(timeout=self.until_next_look())
                asked = True
            background_passes.woke("signal" if asked else "interval")
            if self._stopped:
                return
            with contextlib.suppress(Exception):  # a failed look loses the look only
                self.look()

    def stop(self) -> None:
        """Stop looking and hand full collections back to the collector."""
        self._stopped = True
        self._look_now.put(None)
        with contextlib.suppress(ValueError):
            gc.callbacks.remove(self.collected)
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


def collects_by_generations(collect: Callable[[int], Any] = gc.collect,
                            pending: Callable[[], int] = _pending) -> bool:
    """Whether this interpreter's collector walks the whole oldest generation at once.

    Python 3.14.0 went through the old objects a slice at a time, later
    releases do not, and the free-threaded build has one generation: the
    version does not tell. Where the oldest generation waits for a full
    collection, one of the middle generation is counted for it.
    """
    before = pending()
    collect(1)
    return pending() > before


def schedule() -> FullCollections | None:
    """Take full collections over for this process; None where the collector needs no help."""
    if not gc.isenabled() or not collects_by_generations():
        return None
    gc.freeze()
    collections = FullCollections()
    collections._thresholds = gc.get_threshold()
    gc.set_threshold(collections._thresholds[0], collections._thresholds[1], _NEVER)
    gc.callbacks.append(collections.collected)
    _restore_in_children(collections._thresholds)
    threading.Thread(target=collections._run, name="openprogram-full-collections", daemon=True).start()
    return collections
