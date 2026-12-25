"""The Worker's side of the Utility host: the queue, the child and what routes call.

One thread takes one run at a time: first what somebody waits for
(:meth:`UtilityHost.call`), then scheduled jobs, which run in steps of about
:data:`STEP_SECONDS` and rest between two steps as long as the last one took.
Equal runs, the same job with the same arguments, are one run with one answer.

The child is started for the first run and ended once it is idle, or after a run
that left it large (``jobs.PROCESSES``). When it ends by itself or
exceeds a job's time limit it is started again after the next of
:data:`RESTART_DELAYS`; the file it was reading is left out once that has
happened twice, until the file changes. A run that ended it before it named a
file is repeated with every file named. A child that cannot be started, or
that runs other code than this Worker, is given up until the Worker restarts:
what somebody waits for then runs here, scheduled jobs do not run.

:data:`bulk` runs the finite jobs. :class:`_Follow` is a process that reads
what other apps write, for ``external_import.live.run``. :class:`_Converting` has those
that turn conversations of the old form into records. :func:`own_process` starts one for
a single long job, so that no other job waits behind it.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import Future, InvalidStateError
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from openprogram.host._platform.dev_releases import own_interpreter
from openprogram.host._platform.process_ownership import (
    ProcessTreeOwner, low_priority_creation_flags, lower_priority,
)
from openprogram.host._platform.processes import resident_bytes
from openprogram.operations.diagnostics import performance_log
from openprogram.operations.worker import subsystems

from .jobs import JOBS, PROCESSES, PROTOCOL, Job, version

_log = logging.getLogger(__name__)

SWITCH = "OPENPROGRAM_UTILITY_HOST"
STEP_SECONDS = 2.0
RESTART_DELAYS = (1.0, 5.0, 30.0, 300.0)
#: A crash this long after the one before starts again at the first delay.
CALM_SECONDS = 600.0
START_SECONDS = 30.0
START_TRIES = 5
#: A run somebody waits for is done here when the next start is further away.
PATIENCE_SECONDS = 2.0
#: A run without a file to blame that ended the child twice is refused this long.
REFUSED_SECONDS = 300.0
#: A run that ended the child this often is given up, whatever files it names.
RUN_ATTEMPTS = 4
NICE = 10
#: How a POSIX process ends that was killed from outside: by hand, or for want of memory.
KILLED = -9
#: Of a process that is asked all the time, only runs above this get a row of the performance log.
TOLD_CPU_SECONDS = 0.25

#: As the Worker started: a file changed since is what the version is there to find.
_VERSIONS = {process: version(process) for process in PROCESSES}


class JobFailed(RuntimeError):
    """A job has no answer. ``code`` is the exception's name in the job, or
    ``stopping``, ``crashed``, ``refused`` or ``unavailable``."""

    def __init__(self, job: str, code: str) -> None:
        super().__init__(f"{job}: {code}")
        self.job, self.code = job, code


@dataclass(eq=False)
class _Run:
    name: str
    args: dict[str, Any]
    key: str
    scheduled: bool
    queued_at: float
    future: Future = field(default_factory=Future)
    not_before: float = 0.0
    #: How often the child ended during this run, and the file it last named.
    crashes: int = 0
    file: str | None = None
    #: What a job that reports said last.
    progress: Any = None


@dataclass
class _Blame:
    count: int = 0
    #: The file's size and time when it was blamed; None for a run without a file.
    stamp: tuple[int, int] | None = None
    until: float = 0.0


class _Child:
    """One started process, its messages and its input."""

    def __init__(self, command: list[str], on_end: Callable[[], None]) -> None:
        self._owner = ProcessTreeOwner()
        options: dict[str, Any] = {}
        if os.name == "nt":
            options["creationflags"] = low_priority_creation_flags()
        # stderr is the Worker's, so the child's log lines join the Worker log.
        self.process = self._owner.popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, **options)
        lower_priority(self.process, NICE)
        self.began = time.monotonic()
        self.messages: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.ended = False
        self.skips: frozenset[str] = frozenset()
        self._on_end = on_end
        self._input_lock = threading.Lock()
        threading.Thread(target=self._read, name="utility-host-answers", daemon=True).start()

    def _read(self) -> None:
        try:
            for line in self.process.stdout:
                self.messages.put(json.loads(line))
        except (OSError, ValueError):
            _log.warning("the Utility host's messages cannot be read", exc_info=True)
        finally:
            self.ended = True
            self.messages.put(None)
            self._on_end()

    def send(self, **message: Any) -> None:
        """Raises OSError when the process has ended."""
        line = json.dumps(message, separators=(",", ":")).encode("ascii") + b"\n"
        with self._input_lock:
            if self.process.stdin.closed:
                raise BrokenPipeError("the input is closed")
            self.process.stdin.write(line)
            self.process.stdin.flush()

    def close_input(self) -> None:
        """Ask the process to end: it does at the end of its input."""
        if not self._input_lock.acquire(timeout=0.2):
            return  # a write waits on it; ``end`` follows
        try:
            self.process.stdin.close()
        except OSError:
            pass
        finally:
            self._input_lock.release()

    def end(self) -> int | None:
        """End the tree and reap the process; its exit status."""
        # Before the process is reaped: its group's number cannot be another's yet.
        self._owner.terminate()
        self.close_input()
        try:
            return self.process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            _log.warning("the Utility host (PID %s) has not ended", self.process.pid)
            return None


def child_command(process: str) -> list[str]:
    """The child runs the code of the Worker, also after a deploy; ``-B`` because installed files are sealed,
    ``-X utf8`` as the Worker runs on Windows, which ``-I`` keeps the environment from saying."""
    isolated = ["-I"] if sys.flags.isolated else []
    return [own_interpreter(), *isolated, "-B", "-X", "utf8", "-m", "openprogram.operations.utility_host", process]


class UtilityHost:
    def __init__(self, process: str = "bulk", *, jobs: dict[str, Job] = JOBS,
                 command: list[str] | None = None) -> None:
        self._process = process
        self._limits = PROCESSES[process]
        self._jobs = jobs
        self._command = command
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None
        self._waited: deque[_Run] = deque()
        self._scheduled: list[_Run] = []
        self._current: _Run | None = None
        self._generation = 0
        self._scheduled_allowed = False
        self._stopping = False
        self._child: _Child | None = None
        self._idle_since = 0.0
        self._given_up = ""
        self._start_failures = 0
        self._failures = 0
        self._failed_at = float("-inf")
        self._restart_at = 0.0
        self._blame: dict[str, _Blame] = {}
        self._call_ids = 0
        #: Until when a ``child_only`` job names every file, after a crash that named none.
        self._name_until = 0.0

    # What the Worker asks for

    @property
    def in_child(self) -> bool:
        """Whether runs go to the child; ``OPENPROGRAM_UTILITY_HOST=off`` keeps them here."""
        return os.environ.get(SWITCH, "").strip().lower() != "off"

    def call(self, name: str, args: dict[str, Any] | None = None, *, wait: float | None = None) -> Any:
        """The answer of a job somebody waits for. Blocks; never on the event loop.

        The answer is shared with every equal call and must not be changed.
        """
        future = self.ask(name, args)
        try:
            return future.result(wait)
        except TimeoutError:
            raise JobFailed(name, "timeout") from None

    def ask(self, name: str, args: dict[str, Any] | None = None) -> Future:
        """:meth:`call` for a caller that has something to do meanwhile."""
        return self._submit(name, dict(args or {}), scheduled=False)

    def tell(self, name: str, args: dict[str, Any]) -> bool:
        """Say something to a job in the child, in the middle of its run too; False when there is
        no child. May block for a moment; never on the event loop."""
        child = self._child
        if child is None or child.ended:
            return False
        try:
            child.send(type="tell", job=name, args=args)
        except OSError:  # it ended
            return False
        return True

    def progress(self, name: str) -> Any:
        """What job ``name`` reported last in the run that goes on now; None before its first report."""
        run = self._current
        return run.progress if run is not None and run.name == name else None

    @property
    def given_up(self) -> bool:
        """Whether the child is not started again until the Worker restarts."""
        return bool(self._given_up)

    def schedule(self, name: str, args: dict[str, Any] | None = None) -> Future:
        """Run a job in steps once the first page is served. Its function takes
        ``seconds`` and answers ``{"more": True}`` until nothing is left."""
        return self._submit(name, {**(args or {}), "seconds": STEP_SECONDS}, scheduled=True)

    @property
    def stopping(self) -> bool:
        return self._stopping

    def allow_scheduled(self) -> None:
        """The first page is served."""
        with self._cond:
            self._scheduled_allowed = True
            self._cond.notify_all()

    def raise_generation(self) -> None:
        """What jobs read has changed: a later call does not join a run that began before."""
        with self._cond:
            self._generation += 1

    def begin_stop(self) -> None:
        """Answer everybody who waits and let the child end itself."""
        with self._cond:
            self._stopping = True
            runs = [*self._waited, *self._scheduled, *([self._current] if self._current else [])]
            self._waited.clear()
            self._scheduled.clear()
            child = self._child
            self._cond.notify_all()
        for run in runs:
            self._fail(run, "stopping")
        if child is not None:
            child.close_input()

    def stop(self) -> None:
        """The child is gone when this returns, at most about a second later."""
        self.begin_stop()
        self._end_child()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=1.0)  # it may be the one ending the child

    def _submit(self, name: str, args: dict[str, Any], *, scheduled: bool) -> Future:
        if self._jobs[name].process != self._process:
            raise ValueError(f"{name} does not run in the {self._process} process")
        with self._cond:
            if self._stopping:
                raise JobFailed(name, "stopping")
            key = _blame_key(name, args)
            blame = self._blame.get(key)
            if blame is not None and time.monotonic() < blame.until:
                raise JobFailed(name, "refused")
            if not scheduled:
                key = f"{self._generation} {key}"
            for run in (self._current, *(self._scheduled if scheduled else self._waited)):
                if (run is not None and run.key == key and run.scheduled == scheduled
                        and not run.future.done()):
                    return run.future
            run = _Run(name, args, key, scheduled, time.monotonic())
            (self._scheduled if scheduled else self._waited).append(run)
            if self._thread is None:
                self._thread = threading.Thread(target=self._serve, name=f"utility-host-{self._process}", daemon=True)
                self._thread.start()
            self._cond.notify_all()
            return run.future

    # The one thread that runs jobs

    def _serve(self) -> None:
        while True:
            with self._cond:
                run, in_child, retire = None, False, None
                while not self._stopping:
                    now = time.monotonic()
                    child = self._child
                    if child is not None and child.ended:
                        retire = "ended"
                        break
                    run, in_child, wake_at = self._next(now)
                    if run is not None:
                        break
                    if child is not None and self._limits.idle is not None:
                        idle_at = self._idle_since + self._limits.idle
                        if now >= idle_at:
                            retire = "idle"
                            break
                        wake_at = min(wake_at, idle_at)
                    self._cond.wait(None if wake_at == float("inf") else max(0.0, wake_at - now))
                if self._stopping:
                    child, self._child = self._child, None
                self._current = run
            if self._stopping:
                if child is not None:
                    child.end()
                return
            if retire is not None:
                self._retire(retire)
                continue
            try:
                if in_child:
                    self._run_in_child(run)
                elif run.crashes:
                    self._fail(run, "crashed")  # what ended a process is never tried in the Worker
                elif self._jobs[run.name].child_only and (self.in_child or not self._jobs[run.name].here_when_off):
                    self._fail(run, "unavailable")
                else:
                    self._run_here(run)
            except Exception:  # noqa: BLE001 - one run's failure leaves the queue working
                _log.exception("Utility host run %s failed", run.name)
                self._fail(run, "failed")
            with self._cond:
                self._current = None
                self._idle_since = time.monotonic()

    def _next(self, now: float) -> tuple[_Run | None, bool, float]:
        """The next run and whether the child does it, or when to look again.

        Called with the lock. The run is taken from its queue."""
        wake_at = float("inf")
        in_child = self.in_child and not self._given_up
        ready = self._child is not None or now >= self._restart_at
        for run in self._waited:
            if in_child and not ready and (run.crashes or self._jobs[run.name].child_only or self._blamed(run)
                                           or self._restart_at - now <= PATIENCE_SECONDS):
                wake_at = min(wake_at, self._restart_at)
                continue
            self._waited.remove(run)
            return run, in_child and ready, now
        if not self._scheduled_allowed or self._given_up:
            return None, False, wake_at
        for run in self._scheduled:
            at = max(run.not_before, 0.0 if ready or not in_child else self._restart_at)
            if at > now:
                wake_at = min(wake_at, at)
                continue
            self._scheduled.remove(run)
            return run, in_child, now
        return None, False, wake_at

    def _run_here(self, run: _Run) -> None:
        job, args = self._jobs[run.name], dict(run.args)
        if job.reads_files:
            skipped = self._skipped_files(after=1)  # what ended a process is not tried in the Worker
            args["starting"] = lambda path: path is None or os.fspath(path) not in skipped
        if job.reports:
            args["report"] = lambda value: self._reported_here(run, value)
        began, cpu = time.monotonic(), time.thread_time()
        value = code = None
        try:
            value = job.function(in_worker=True)(**args)
        except Exception as exc:  # noqa: BLE001 - reported to who waits, as from the child
            _log.warning("job %s failed", run.name, exc_info=True)
            code = type(exc).__name__
        cost = {"cpu": time.thread_time() - cpu, "peak": resident_bytes() or 0}
        self._finish(run, value, code, began, cost, "worker")

    def _reported_here(self, run: _Run, value: Any) -> None:
        if self._stopping:
            raise JobFailed(run.name, "stopping")
        run.progress = value

    def _run_in_child(self, run: _Run) -> None:
        child = self._child or self._start()
        if child is None:
            self._again(run)
            return
        began, limit = time.monotonic(), self._jobs[run.name].limit
        heard = began
        run.file, run.progress, parts = None, None, []
        self._call_ids += 1
        try:
            skipped = self._skipped_files()
            if skipped != child.skips:
                child.send(type="tell", skip=sorted(skipped))
                child.skips = skipped
            child.send(type="call", id=self._call_ids, job=run.name, args=run.args,
                       name_files=self._blamed(run) or time.monotonic() < self._name_until)
        except OSError:
            self._crashed(run, "ended", began)
            return
        while True:
            try:
                message = child.messages.get(timeout=max(0.0, heard + limit - time.monotonic()))
            except queue.Empty:
                self._crashed(run, "time limit", began)
                return
            if message is None:
                self._crashed(run, "ended", began)
                return
            kind = message.get("type")
            if kind == "file":
                run.file = message.get("path")
            elif kind == "progress":
                run.progress, heard = message["value"], time.monotonic()
            elif kind == "part":
                parts.append(message["text"])
            elif kind == "result":
                value = json.loads("".join([*parts, message["text"]]))
                self._finish(run, value, None, began, message, "child")
                break
            elif kind == "error":
                self._finish(run, None, message["code"], began, message, "child")
                break
        if (message.get("resident", 0) > self._limits.resident
                and time.monotonic() - child.began >= self._limits.least):
            self._retire("large")

    def _finish(self, run: _Run, value: Any, code: str | None, began: float, cost: dict[str, Any],
                place: str) -> None:
        took = time.monotonic() - began
        self._record(run, began, took, place, code or "ok", cost)
        if place == "child":
            self._blame.pop(_blame_key(run.name, run.args), None)  # it survived the run
        if code is not None:
            self._fail(run, code)
        elif run.scheduled and isinstance(value, dict) and value.get("more"):
            with self._cond:
                if not self._stopping:
                    run.not_before = time.monotonic() + took
                    run.queued_at = run.not_before
                    self._scheduled.append(run)
        else:
            with contextlib.suppress(InvalidStateError):  # answered by ``begin_stop``
                run.future.set_result(value)

    def _record(self, run: _Run, began: float, took: float, place: str, outcome: str, cost: dict[str, Any]) -> None:
        if self._limits.idle is None and outcome == "ok" and cost.get("cpu", 0.0) < TOLD_CPU_SECONDS:
            return  # it answers every second: its rows would leave the other jobs none of the minute's
        performance_log.record(
            "job", name=run.name, place=place, scheduled=run.scheduled, outcome=outcome,
            wait_ms=round(max(0.0, began - run.queued_at) * 1000), ms=round(took * 1000),
            cpu_ms=round(cost.get("cpu", 0.0) * 1000), peak_mb=round(cost.get("peak", 0) / 1024 ** 2))

    @staticmethod
    def _fail(run: _Run, code: str) -> None:
        with contextlib.suppress(InvalidStateError):  # answered already
            run.future.set_exception(JobFailed(run.name, code))

    def _again(self, run: _Run) -> None:
        """Put ``run`` back where it was taken from."""
        with self._cond:
            if self._stopping:
                return  # answered by ``begin_stop``
            self._scheduled.append(run) if run.scheduled else self._waited.appendleft(run)

    # The child

    def _start(self) -> _Child | None:
        try:
            child = _Child(self._command or child_command(self._process), self._wake)
        except OSError as exc:
            _log.warning("the Utility host did not start: %s", exc)
            self._start_failed("it cannot be started")
            return None
        with self._cond:
            stopping = self._stopping
            if not stopping:
                self._child = child
        if stopping:
            child.end()
            return None
        try:
            hello = child.messages.get(timeout=START_SECONDS)
        except queue.Empty:
            hello = None
        if hello is not None and (hello.get("protocol"), hello.get("version")) == (PROTOCOL, _VERSIONS[self._process]):
            self._start_failures = 0
            self._report_running()
            return child
        self._end_child()
        if hello is None:
            self._start_failed("it ends or stays silent when started")
        else:
            self._give_up("another version answered")
        return None

    def _start_failed(self, why: str) -> None:
        if self._stopping:
            return
        self._start_failures += 1
        if self._start_failures >= START_TRIES:
            self._give_up(why)
        else:
            self._delay_restart()

    def _give_up(self, why: str) -> None:
        with self._cond:
            self._given_up = why
        subsystems.record("utility_host", subsystems.FAILED, f"{self._process}: {why}")
        _log.warning("the Utility host (%s) is not used until the Worker restarts: %s", self._process, why)

    def _delay_restart(self) -> float:
        now = time.monotonic()
        if now - self._failed_at > CALM_SECONDS:
            self._failures = 0
        delay = RESTART_DELAYS[min(self._failures, len(RESTART_DELAYS) - 1)]
        self._failures += 1
        self._failed_at, self._restart_at = now, now + delay
        return delay

    def _report_running(self) -> None:
        """For ``/api/diagnostics``; the Worker log names the files."""
        skipped = len(self._skipped_files())
        subsystems.record("utility_host", subsystems.RUNNING,
                          f"{skipped} file(s) left out after ending it twice" if skipped else "")

    def _wake(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def _end_child(self) -> int | None:
        with self._cond:
            child, self._child = self._child, None
        return child.end() if child is not None else None

    def _retire(self, why: str) -> None:
        """End a child that no run is using: idle, large, or already gone."""
        status = self._end_child()
        if why == "ended":
            _log.warning("the Utility host ended while idle (exit status %s)", status)
            self._delay_restart()

    def _crashed(self, run: _Run, why: str, began: float) -> None:
        status = self._end_child()
        if self._stopping:
            return
        run.crashes += 1
        self._record(run, began, time.monotonic() - began, "child", why, {})
        delay = self._delay_restart()
        _log.warning("the Utility host ended during %s (%s, exit status %s); it starts again in %g s",
                     run.name, why, status, delay)
        refused = self._add_blame(run)
        if run.file is None and self._jobs[run.name].child_only and status != KILLED:
            # Its next run has other arguments, so what is remembered is not the run. A process
            # killed from outside says nothing of the file it was reading.
            self._name_until = time.monotonic() + CALM_SECONDS
        if refused or run.crashes >= RUN_ATTEMPTS:
            self._fail(run, "crashed")
        else:
            self._again(run)

    def _add_blame(self, run: _Run) -> bool:
        """Count the crash against the file being read, or against the run when it named
        none. Whether the run is refused from now on."""
        if run.file is None and self._jobs[run.name].child_only:
            return False  # it asks the same for as long as it is needed; the restart delays hold it back
        if run.file is None:
            blame = self._blame.setdefault(_blame_key(run.name, run.args), _Blame())
            blame.count += 1
            if blame.count < 2:
                return False
            blame.until = time.monotonic() + REFUSED_SECONDS
            _log.warning("%s ended the Utility host twice and is refused for %g s", run.name, REFUSED_SECONDS)
            return True
        blame = self._blame.setdefault(run.file, _Blame())
        stamp = _stamp(run.file)
        blame.count = blame.count + 1 if blame.stamp == stamp else 1
        blame.stamp = stamp
        if blame.count == 2:
            _log.warning("%s ended the Utility host twice during %s and is left out until it changes",
                         run.file, run.name)
            self._report_running()
        return False

    def _blamed(self, run: _Run) -> bool:
        """Whether an equal run ended the child without naming a file, and none survived since."""
        return _blame_key(run.name, run.args) in self._blame

    def _skipped_files(self, after: int = 2) -> frozenset[str]:
        """The files that ended the child ``after`` times; one that changed since is read again."""
        files = [(path, blame) for path, blame in self._blame.items() if blame.stamp is not None]
        for path, blame in files:
            if _stamp(path) != blame.stamp:
                del self._blame[path]
        return frozenset(path for path, blame in files if path in self._blame and blame.count >= after)


def _blame_key(name: str, args: dict[str, Any]) -> str:
    return json.dumps([name, args], sort_keys=True)


def _stamp(path: str) -> tuple[int, int]:
    try:
        found = os.stat(path)
    except OSError:
        return (-1, -1)
    return (found.st_size, found.st_mtime_ns)


# The Worker's one ``bulk`` process, and its jobs as functions

bulk = UtilityHost("bulk")

#: How much of what changed the page's own request reads before it shows the
#: index as it is; the scheduled scan and the next request read on.
REPORT_SCAN_SECONDS = 5.0


def harness_report(since: float | None, until: float | None, days: int) -> dict[str, Any]:
    return bulk.call("harness.report", {"since": since, "until": until, "days": days,
                                        "seconds": REPORT_SCAN_SECONDS})


def import_summaries(agent: str) -> list[dict[str, Any]]:
    return bulk.call("import.summaries", {"agent": agent})


def import_transcript(agent: str, path: str, entry: dict[str, Any]) -> dict[str, Any]:
    return bulk.call("import.transcript", {"agent": agent, "path": path, "entry": entry})


def _walk_markers(parents: list[str], max_entries: int, seconds: float) -> dict[str, Any]:
    return bulk.call("project.markers", {"parents": parents, "max_entries": max_entries, "seconds": seconds},
                     wait=2 * seconds)


class _Follow:
    """The ``follow`` process, as ``external_import.live.run`` uses it (``live.Source``).

    Its host is made for the first question and stopped by :meth:`end`, when the person turns
    the sync off; a later question makes another."""

    def __init__(self) -> None:
        self._host: UtilityHost | None = None
        self._given_up = False
        self._stopping = False

    @property
    def usable(self) -> bool:
        self._given_up = self._given_up or (self._host is not None and self._host.given_up)
        return bulk.in_child and not self._given_up

    @staticmethod
    def _said(opened: list[str], asked: int) -> dict[str, Any]:
        from openprogram.state.store.session.external_import import engine_turns

        return {"turns": engine_turns.counts(), "opened": opened, "asked": asked}

    def next(self, written: dict[str, Any] | None, opened: list[str], asked: int) -> asyncio.Future:
        if self._stopping:
            raise JobFailed("follow.next", "stopping")
        if self._host is None:
            self._host = UtilityHost("follow")
        return asyncio.wrap_future(self._host.ask("follow.next", {"written": written, **self._said(opened, asked)}))

    def tell(self, opened: list[str], asked: int) -> bool:
        host = self._host
        return host is not None and host.tell("follow.next", self._said(opened, asked))

    def end(self) -> None:
        host, self._host = self._host, None
        if host is not None:
            host.stop()

    def begin_stop(self) -> None:
        self._stopping = True
        if self._host is not None:
            self._host.begin_stop()


class _Converting:
    """The ``convert`` processes, for conversations of the old form.

    Lane 0 converts what somebody opens and nothing else, so that nobody waits behind the background. It has a second
    and a third process for one that is opened while another, perhaps a very long one, is being converted. The other lanes
    share what is left. The processes are made when they are asked, and end with :meth:`end` once nothing waits."""

    #: How many conversations somebody opened are converted at once.
    OPENED = 3

    def __init__(self) -> None:
        self._hosts: dict[int, UtilityHost] = {}
        self._opened: dict[int, dict[str, Future]] = {}     # by the lane of its process: what each was asked, until it is done
        self._lock = threading.Lock()
        self._stopping = False

    def ask(self, lane: int, args: dict[str, Any]) -> Future:
        """One run of ``conversations.convert``. Lane 0 is for what somebody waits for."""
        with self._lock:
            if self._stopping:
                raise JobFailed("conversations.convert", "stopping")
            if lane == 0:
                return self._open(args)
            return self._host(lane).ask("conversations.convert", args)

    def _host(self, lane: int) -> UtilityHost:
        if lane not in self._hosts:
            self._hosts[lane] = UtilityHost("convert")
        return self._hosts[lane]

    def _open(self, args: dict[str, Any]) -> Future:
        """Have the process convert it that has the least to do; the lanes below 0 are those beside the first."""
        ids = json.dumps(args, sort_keys=True)
        busy: dict[int, int] = {}
        for lane in range(0, -self.OPENED, -1):
            asked = self._opened[lane] = {key: future for key, future in self._opened.get(lane, {}).items() if not future.done()}
            if ids in asked:
                return asked[ids]
            busy[lane] = len(asked)
        lane = min(busy, key=lambda lane: (busy[lane], -lane))
        future = self._host(lane).ask("conversations.convert", args)
        if any(args.get("first") or ()):        # else it only starts the process, and whoever comes next needs just that
            self._opened[lane][ids] = future
        return future

    def end(self) -> None:
        with self._lock:
            hosts, self._hosts, self._opened = list(self._hosts.values()), {}, {}
        for host in hosts:
            host.begin_stop()
        for host in hosts:
            host.stop()

    def begin_stop(self) -> None:
        self._stopping = True
        for host in list(self._hosts.values()):
            host.begin_stop()


follow = _Follow()
converting = _Converting()

#: The hosts of :func:`own_process` that have work now.
_own: set[UtilityHost] = set()


@contextlib.contextmanager
def own_process(process: str) -> Iterator[UtilityHost]:
    """A host for one long job. Its process ends with the block, and when the Worker stops."""
    host = UtilityHost(process)
    _own.add(host)
    try:
        if bulk.stopping:  # looked at after the line above, so ``begin_stop`` finds this host or it is seen here
            raise JobFailed(process, "stopping")
        yield host
    finally:
        host.stop()
        _own.discard(host)


def install() -> None:
    """The Worker's searches for moved projects go through this process's host."""
    from openprogram.state.store.project import discovery

    discovery.use_walk(_walk_markers)


def begin_stop() -> None:
    """The Worker is stopping: answer everybody who waits and let the processes end themselves."""
    bulk.begin_stop()
    follow.begin_stop()
    converting.begin_stop()
    for host in tuple(_own):
        host.begin_stop()


def stop() -> None:
    """The processes are gone when this returns, about a second later for each at most."""
    begin_stop()
    bulk.stop()
    follow.end()
    converting.end()
    for host in tuple(_own):
        host.stop()


def first_page_served() -> None:
    """Start what nobody waits for."""
    from openprogram.models.usage.harnesses import enabled

    if enabled():
        bulk.schedule("harness.scan")
    bulk.allow_scheduled()


__all__ = ["JobFailed", "UtilityHost", "begin_stop", "bulk", "converting", "first_page_served", "follow", "harness_report",
           "import_summaries", "import_transcript", "install", "own_process", "stop"]
