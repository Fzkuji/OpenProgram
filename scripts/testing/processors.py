"""How many test processes the computer has room for, before they start and while they run.

A run takes minutes, and a computer in use goes from idle to busy and back within seconds. A
number found once at the start would keep a run at three processes on a computer that is idle a
minute later. ``Processes`` therefore goes on looking and writes the number down whenever it
changes; ``run_order.py`` starts and ends processes of the pytest accordingly, and
``affected_tests.py`` starts its other commands within half of it.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import sys
from threading import Event, Lock, Thread
import time

#: So many processors stay idle for the computer's owner.
LEFT_FREE = 2
#: On a busy and on an idle machine. Scales up to 12 on high-core hosts (e.g. 14-core Macs).
LEAST, MOST = 3, max(8, min(12, (os.cpu_count() or 1) - LEFT_FREE))
#: Seconds: how long the first number is measured, between two looks, and how long a change is judged by.
FIRST, LOOK, JUDGED_BY = 0.4, 3.0, 15.0


def spread(text: str) -> tuple[int, int]:
    """The least and the most of ``OPENPROGRAM_TEST_PROCESSES``: ``3-8``, or one number that is kept to."""
    least, _, most = text.partition("-")
    return int(least), int(most or least)


def fitting(running: int, idle: float, limits: tuple[int, int]) -> int:
    """How many test processes there is room for beside the owner's work, when ``running`` of them already run.

    Each keeps a quarter to 0.6 of a processor busy, and affected_tests.py gives the other commands half
    as many processors as there are test processes: together about as many as are idle, less two. They run
    at low priority, but each also takes up to 0.6 gigabytes of memory.
    """
    least, most = limits
    return max(least, min(most, running + round(idle) - LEFT_FREE))


def ticks() -> tuple[int, int]:
    """Processor time so far, of all processors together: (idle, all).

    The load average counts whatever waits for its turn, threads that give way
    to the tests as well: with half of 14 processors idle it stood at 27.
    """
    if sys.platform == "darwin":
        import ctypes

        system = ctypes.CDLL("/usr/lib/libSystem.dylib", use_errno=True)
        spent, count = (ctypes.c_uint32 * 4)(), ctypes.c_uint32(4)
        HOST_CPU_LOAD_INFO = 3
        if system.host_statistics(system.mach_host_self(), HOST_CPU_LOAD_INFO, spent, ctypes.byref(count)):
            raise OSError("the system does not say what its processors did")
        return spent[2], sum(spent)
    with open("/proc/stat", encoding="ascii") as stat:
        fields = [int(field) for field in stat.readline().split()[1:9]]
    return fields[3] + fields[4], sum(fields)


def idle_between(before: tuple[int, int], after: tuple[int, int]) -> float:
    """How many processors had nothing to do between two looks."""
    # macOS counts in 32 bits, which 14 processors fill in 35 days.
    idle, spent = ((late - early) % 2 ** 32 for early, late in zip(before, after))
    return (os.cpu_count() or 1) * idle / spent if spent else 0.0


class Processes:
    """The number of test processes: a fixed one, or one that follows the processors that are idle."""

    def __init__(self, text: str, note: Path, changed: Callable[[], None] = lambda: None) -> None:
        self.limits = spread(text)
        self.follows = self.limits[0] != self.limits[1]
        self.note, self.changed = note, changed
        self.number = self.limits[0]
        self._in_use = False  # whether a pytest runs with this number now
        self._ended = Event()
        self._looks: deque[tuple[float, tuple[int, int]]] = deque()
        self._lock = Lock()

    def __enter__(self) -> Processes:
        if self.follows:
            before = ticks()
            time.sleep(FIRST)
            self._take(fitting(0, idle := idle_between(before, ticks()), self.limits), idle)
            Thread(target=self._follow, daemon=True).start()
        return self

    def __exit__(self, *_error: object) -> None:
        self._ended.set()

    @contextmanager
    def in_use(self) -> Iterator[None]:
        """While a pytest runs with this number: what it uses is no longer idle."""
        with self._lock:
            self._in_use = True
            self._looks.clear()
        try:
            yield
        finally:
            self._in_use = False

    def _take(self, number: int, idle: float) -> None:
        self.number = number
        partial = self.note.with_suffix(".partial")
        partial.write_text(str(number), encoding="ascii")
        partial.replace(self.note)
        print(f"test processes: {number}, {idle:.1f} processors were idle", flush=True)
        self.changed()

    def _follow(self) -> None:
        while not self._ended.wait(LOOK):
            with self._lock:
                self.look(time.monotonic(), ticks())

    def look(self, now: float, spent: tuple[int, int]) -> None:
        """Another number when the last seconds say so; what a change brings shows only after it."""
        self._looks.append((now, spent))
        while len(self._looks) > 1 and self._looks[1][0] <= now - JUDGED_BY:
            self._looks.popleft()
        if self._looks[0][0] > now - JUDGED_BY:
            return
        idle = idle_between(self._looks[0][1], spent)
        if self._in_use and LEFT_FREE - 1 <= idle < LEFT_FREE + 1:
            return
        number = fitting(self.number if self._in_use else 0, idle, self.limits)
        if number != self.number:
            self._take(number, idle)
            self._looks.clear()
