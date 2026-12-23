"""Time in which the tests could run: wall time without the time spent waiting for a processor.

The operating system records for every process how long its threads were ready
to run and how long they ran (``ri_runnable_time`` on macOS,
``/proc/<pid>/task/*/schedstat`` on Linux). The difference is time in which the
machine was busy with something else. ``WorkingTime`` subtracts it, for this
process and every process below it, from the wall clock:

* on an idle machine nothing waits, and the clock equals the wall clock;
* on a busy machine a computation gets the processor time it was meant to have,
  however long that takes;
* a test that is blocked has nothing ready to run, so the clock runs at full
  speed and the test is ended as soon as on an idle machine.

Processes that a test starts beyond the number of processors would wait on an
idle machine too: that part of their waiting is not subtracted.

Where the system keeps no such record (Windows), the clock subtracts how much
too late its own thread was woken, without the time in which this process ran:
then a thread of the test held the interpreter.
"""
from __future__ import annotations

import _thread
from collections.abc import Callable
import ctypes
import os
import sys
import time
import traceback
from typing import NamedTuple

#: Kept here, before a test replaces them or counts the calls of the product.
_monotonic, _sleep, _process_time = time.monotonic, time.sleep, time.process_time
_open, _read_file, _close, _listdir = os.open, os.read, os.close, os.listdir

#: How often the clock's thread looks, so that a process that lives shorter than a wait is seen.
TICK = 0.1
#: A reading may be this old, and longer when looking is expensive (many threads, on Linux).
_FRESH = 0.005
#: The processes below this one are listed at most this often.
_LISTED = 0.05


class Used(NamedTuple):
    """What one process, or one thread on Linux, had since it began, in seconds."""

    ran: float
    waited: float
    #: Processor time of the children it has collected.
    children: float = 0.0


class _MacProcesses:
    """Read with ``libproc``; about a microsecond for each process."""

    def __init__(self) -> None:
        names = ("user system idle_wakeups interrupts pageins wired resident footprint start exit "
                 "child_user child_system child_idle child_interrupts child_pageins child_elapsed "
                 "read written qos0 qos1 qos2 qos3 qos4 qos5 qos6 billed serviced logical peak "
                 "instructions cycles billed_energy serviced_energy interval_peak runnable").split()

        class Usage(ctypes.Structure):  # struct rusage_info_v4
            _fields_ = [("uuid", ctypes.c_uint8 * 16), *((name, ctypes.c_uint64) for name in names)]

        class Timebase(ctypes.Structure):
            _fields_ = [("numerator", ctypes.c_uint32), ("denominator", ctypes.c_uint32)]

        library = ctypes.CDLL("/usr/lib/libproc.dylib")
        timebase = Timebase()
        ctypes.CDLL(None).mach_timebase_info(ctypes.byref(timebase))
        self._second = 1e9 * timebase.denominator / timebase.numerator
        self._usage = Usage
        self._read = library.proc_pid_rusage
        self._children = library.proc_listchildpids
        self._buffer = (ctypes.c_int32 * 1024)()

    def children(self, pid: int) -> list[int]:
        count = self._children(pid, self._buffer, ctypes.sizeof(self._buffer))
        return [child for child in self._buffer[:max(0, min(count, 1024))] if child > 0]

    def used(self, pid: int) -> dict[object, Used]:
        usage = self._usage()
        if self._read(pid, 4, ctypes.byref(usage)) != 0:
            return {}
        ran = usage.user + usage.system
        return {(pid, usage.start): Used(
            ran / self._second, max(0, usage.runnable - ran) / self._second,
            (usage.child_user + usage.child_system) / self._second)}


def _content(path: str) -> bytes:
    file = _open(path, os.O_RDONLY)
    try:
        parts = []
        while part := _read_file(file, 65536):
            parts.append(part)
        return b"".join(parts)
    finally:
        _close(file)


class _LinuxProcesses:
    """Read from ``/proc``: one record for each thread."""

    def __init__(self, proc: str = "/proc") -> None:
        self._proc = proc
        self._clock_ticks = os.sysconf("SC_CLK_TCK")
        _content(f"{proc}/self/schedstat")  # OSError: this kernel does not record scheduling

    def children(self, pid: int) -> list[int]:
        found: list[int] = []
        for thread in self._threads(pid):
            try:
                found += [int(child) for child in _content(f"{self._proc}/{pid}/task/{thread}/children").split()]
            except OSError:
                pass  # ended meanwhile
        return found

    def used(self, pid: int) -> dict[object, Used]:
        found: dict[object, Used] = {}
        children = 0.0
        try:
            # After the command's name, which may contain spaces: state is field 3, cutime and cstime 16 and 17.
            fields = _content(f"{self._proc}/{pid}/stat").rpartition(b")")[2].split()
            children = (int(fields[13]) + int(fields[14])) / self._clock_ticks
        except (OSError, IndexError):
            pass
        for thread in self._threads(pid):
            try:
                ran, waited, _slices = _content(f"{self._proc}/{pid}/task/{thread}/schedstat").split()
            except (OSError, ValueError):
                continue
            found[(pid, thread)] = Used(int(ran) / 1e9, int(waited) / 1e9, children)
            children = 0.0  # belongs to the process: counted with its first thread
        return found

    def _threads(self, pid: int) -> list[str]:
        try:
            return _listdir(f"{self._proc}/{pid}/task")
        except OSError:
            return []


def _system_processes():
    try:
        if sys.platform == "darwin":
            return _MacProcesses()
        if sys.platform.startswith("linux"):
            return _LinuxProcesses()
    except (OSError, AttributeError):
        pass
    return None


class WorkingTime:
    """See the module. ``now()`` is the clock, ``lost()`` what it has left out so far."""

    def __init__(self, processes=None, wall: Callable[[], float] = _monotonic, pid: int | None = None,
                 processors: float = os.cpu_count() or 1) -> None:
        self._processes = processes
        self._processors = processors
        #: Linux adds a wait when it ends, so one can be longer than the time since the last look.
        self._told_late = isinstance(processes, _LinuxProcesses)
        self._wall = wall
        self._own_pid = pid
        self._watchers: list[Callable[[], None]] = []
        self._ticking = False
        self._begin()

    def _begin(self) -> None:
        self._lock = _thread.allocate_lock()
        self._looking = 0
        self._pid = self._own_pid or os.getpid()
        self._at = self._listed_at = self._wall()
        self._lost = self._latest = self._ran = 0.0
        self._cost = 0.0
        self._tree = [self._pid]
        self._seen: dict[object, Used] = {}
        self._recent_ran = self._recent_waited = 0.0
        self._owed = 0.0
        self._own = 0.0
        if self._processes is not None:
            self._list()
            for pid in self._tree:
                self._seen.update(self._processes.used(pid))

    def now(self) -> float:
        self._look(max(_FRESH, 20 * self._cost))
        # A look can find that time before the previous reading was lost; the clock never goes back.
        self._latest = max(self._latest, self._wall() - self._lost)
        return self._latest

    def lost(self, *, fresh: bool = False) -> float:
        """Seconds left out so far; ``fresh`` for the decision that a limit has passed."""
        self._look(0.0 if fresh else max(_FRESH, 20 * self._cost))
        return self._lost

    @property
    def recorded(self) -> bool:
        """Whether the system records what processes do; without it, ``ran`` stays 0."""
        return self._processes is not None

    def ran(self) -> float:
        """Processor time that the processes have used since the clock began."""
        return self._ran

    def _look(self, age: float) -> None:
        if self._processes is None or self._wall() - self._at < age:
            return
        # A reading does not wait for another thread's look. A decision does, unless the look is
        # its own thread's, which a signal handler interrupted.
        if age == 0 and self._looking != _thread.get_ident():
            if not self._lock.acquire(True, 60.0):
                return
        elif not self._lock.acquire(False):
            return
        try:
            self._looking = _thread.get_ident()
            began = self._wall()
            self._take(began)
            self._cost = 0.8 * self._cost + 0.2 * (self._wall() - began)
        finally:
            self._looking = 0
            self._lock.release()

    def _list(self) -> None:
        """This process and all below it. One that lost its parent stays for as long as it runs."""
        tree, position = list(self._tree), 0
        known = set(tree)
        while position < len(tree):
            for child in self._processes.children(tree[position]):
                if child not in known:
                    known.add(child)
                    tree.append(child)
            position += 1
        self._tree = tree

    def _take(self, now: float) -> None:
        passed = now - self._at
        if passed <= 0:
            return
        self._at = now
        if now - self._listed_at >= _LISTED:
            self._listed_at = now
            self._list()
        found: dict[object, Used] = {}
        running = []
        for pid in self._tree:
            rows = self._processes.used(pid)
            if rows:
                running.append(pid)
                found.update(rows)
        self._tree = running or [self._pid]
        ran = waited = collected = behind = 0.0
        for key, used in found.items():
            before = self._seen.get(key, Used(0.0, 0.0))
            ran += max(0.0, used.ran - before.ran)
            more = used.waited - before.waited
            collected += max(0.0, used.children - before.children)
            if more > 0:
                waited += more
                behind = max(behind, more - passed)
            else:  # the two numbers are not read at one moment: keep the higher one
                found[key] = used._replace(waited=before.waited)
        # What the clock's own thread waited is no part of the tests: a blocked test has nothing else.
        waited = max(0.0, waited - self._own)
        self._own = 0.0
        # Processes that began and ended between two looks left their processor time with their
        # parent, not how long they waited. They waited like those that were seen.
        collected -= sum(used.ran + used.children for key, used in self._seen.items() if key not in found)
        fade = 0.5 ** passed
        self._recent_ran = self._recent_ran * fade + ran
        self._recent_waited = self._recent_waited * fade + waited
        if collected > 0:
            ran += collected
            if self._recent_ran > 0.001:
                waited += collected * min(30.0, self._recent_waited / self._recent_ran)
        self._seen = found
        self._ran += ran
        # One after another they lose the sum of their waiting. At the same time they lose the share
        # that they did not get of what an idle machine would have given them.
        ready = ran + waited
        lost = waited if ready <= passed else max(0.0, passed - passed * ran / min(ready, passed * self._processors))
        if self._told_late:
            self._owed = min(5.0, self._owed + max(0.0, behind))
            carried = min(self._owed, passed - lost)
            self._owed -= carried
            lost += carried
        self._lost += lost

    # The clock's thread -------------------------------------------------

    def start(self) -> None:
        """Look every tenth of a second, on a thread that no test finds among its own."""
        if not self._ticking:
            self._ticking = True
            _thread.start_new_thread(self._tick, ())
            if hasattr(os, "register_at_fork"):
                os.register_at_fork(after_in_child=self._in_child)

    def watch(self, check: Callable[[], None]) -> None:
        """Call ``check`` at every tick."""
        self._watchers.append(check)

    def _in_child(self) -> None:
        # A forked process has no clock thread and is its own root.
        self._watchers.clear()
        self._begin()

    def _tick(self) -> None:
        before, ran_before = self._wall(), _process_time()
        while True:
            _sleep(TICK)
            now, ran = self._wall(), _process_time()
            late = now - before - TICK
            if self._processes is None:
                late -= ran - ran_before
                if late > 0.03:  # below that it is the system's timer
                    self._lost += late
            else:
                self._own += max(0.0, late - 0.01)
            before, ran_before = now, ran
            for check in (self._look_regularly, *self._watchers):
                try:
                    check()
                except Exception:  # the thread stays: it also ends the tests that hang
                    traceback.print_exc()

    def _look_regularly(self) -> None:
        """Where looking is expensive (many threads, on Linux), it is done less often."""
        if self._wall() - self._at >= min(1.0, 20 * self._cost):
            self._look(0.0)


#: The clock of this process's tests.
clock = WorkingTime(_system_processes())
