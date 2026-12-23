"""Every ten minutes, one line per owner of what the Worker did on its own.

The performance log gets a ``background`` line for each owner counted in
``openprogram.host._platform.background_passes`` (passes, why they ran, wall time,
processor time). Processor time no pass counted is given to the thread that
used it, by the thread's name, and what no live thread explains to
``ended-threads``. So the lines of one ``background_total``
always add up to its process time, and the share the passes and threads have
of it says how much is known.

Requests and turns run in the same process, so only a stretch without either
is one at rest.
"""
from __future__ import annotations

import os
import threading
import time
from collections import Counter
from collections.abc import Callable
from typing import Any

from openprogram.host._platform import background_passes
from openprogram.host._platform.thread_times import thread_times
from openprogram.operations.diagnostics.performance_log import PerfLog

SUMMARY_SECONDS = 600.0
#: Less than this in ten minutes is not worth a line.
LEAST_SECONDS = 0.001
REST = "ended-threads"


class Summary:
    """Counts from one :meth:`write` to the next."""

    def __init__(self, record: Callable[..., Any], *, times: Callable[..., dict[int, float]] = thread_times,
                 process_time: Callable[[], float] = time.process_time, clock: Callable[[], float] = time.monotonic) -> None:
        self._record = record
        self._times = times
        self._process_time = process_time
        self._clock = clock
        background_passes.take()
        self._since, self._process, self._threads = self._read()

    def _read(self) -> tuple[float, float, dict[int, float]]:
        return (self._clock(), self._process_time(),
                self._times([thread.native_id for thread in threading.enumerate() if thread.native_id]))

    def write(self) -> None:
        names = {thread.native_id: background_passes.thread_label(thread.name) for thread in threading.enumerate()}
        since, process, threads = self._since, self._process, self._threads
        taken = background_passes.take()
        self._since, self._process, self._threads = self._read()
        used: Counter[str] = Counter()
        for thread, seconds in self._threads.items():
            own = seconds - threads.get(thread, 0.0) - taken.threads.get(thread, 0.0)
            used[names.get(thread, "unnamed")] += max(0.0, own)
        whole = self._process - process
        passes = sum(owner.cpu for owner in taken.owners.values())
        rest = max(0.0, whole - passes - sum(used.values()))
        for owner, done in sorted(taken.owners.items()):
            self._record("background", owner=owner, count=done.count, ms=round(done.wall * 1000, 1),
                         cpu_ms=round(done.cpu * 1000, 1), reasons=dict(done.reasons))
        for name, seconds in sorted([*used.items(), (REST, rest)]):
            if seconds >= LEAST_SECONDS:
                self._record("background", thread=name, cpu_ms=round(seconds * 1000, 1))
        try:
            load = {"load": round(os.getloadavg()[0], 2)}
        except (AttributeError, OSError):
            load = {}  # Windows has none.
        self._record("background_total", ms=round((self._since - since) * 1000), cpu_ms=round(whole * 1000, 1),
                     passes_cpu_ms=round(passes * 1000, 1), rest_cpu_ms=round(rest * 1000, 1), **load)


def write_regularly(log: PerfLog, *, every: float = SUMMARY_SECONDS) -> None:
    """Have the writer of ``log`` add a summary each ``every`` seconds; it needs no thread of its own."""
    log.regularly(every, Summary(log.record).write)
