"""The child process: runs one job at a time for the Worker that started it.

One JSON object per line. In: ``call{id, job, args, name_files}`` and
``tell{skip}``, the files to leave out, or ``tell{job, args}``, what the Worker
has to say to a job in the middle of its run. Out: ``hello{protocol, version}``,
``file{path}`` once a file has taken a while, or before each file with
``name_files``, ``progress{value}`` from a job that reports, ``part{id, text}``
for each full piece of a long answer, then ``result{id, text}`` with the rest
of it or ``error{id, code}``, both with the job's cost.

The end of the input means that the Worker stopped or died: the process ends
at once, in the middle of a job too. A job must therefore leave its files
readable at any moment, which SQLite and an atomic replace do. Two cases in
which no thread here learns of that end are covered on POSIX: another process
holds the Worker's side of the input open (``_watch`` looks at the parent),
and one call into C keeps the interpreter lock (``HELD_SECONDS``).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import signal
import sys
import threading
import time
from typing import Any

from openprogram.host._platform import process_launcher
from openprogram.host._platform.processes import resident_bytes

from .jobs import JOBS, PROCESSES, PROTOCOL, Job, version

_log = logging.getLogger(__name__)

#: An answer longer than this is sent in pieces.
PART_BYTES = 1024 * 1024
#: How often memory is read during a job.
WATCH_SECONDS = 0.25
#: A file being read for this long is named to the Worker, which blames it for a crash.
NAMED_AFTER_SECONDS = 0.2
EXIT_MEMORY = 77
#: How often an idle process looks whether its parent is still there.
PARENT_SECONDS = 5.0
#: Processor seconds one call into C may keep the interpreter lock. Neither the
#: end of the input nor the memory limit is noticed meanwhile, so a kernel
#: timer, set again by ``_watch``, ends the process.
HELD_SECONDS = 10.0


class Child:
    def __init__(self, process: str, jobs: dict[str, Job], *, hard_limit: int) -> None:
        self._process = process
        self._jobs = jobs
        self._hard_limit = hard_limit
        # Descriptors 0 and 1 carry the protocol. A job, a library or a
        # program they start gets an empty input and the log instead.
        self._in = os.fdopen(os.dup(0), "rb")
        self._out = os.fdopen(os.dup(1), "wb")
        empty = os.open(os.devnull, os.O_RDONLY)
        os.dup2(empty, 0)
        os.close(empty)
        os.dup2(2, 1)
        sys.stdout = sys.stderr
        self._send_lock = threading.Lock()
        self._calls: queue.Queue[dict[str, Any]] = queue.Queue()
        self._skip: frozenset[str] = frozenset()
        self._file_lock = threading.Lock()
        self._file: tuple[str, float] | None = None
        self._file_named = False
        self._name_all = False
        self._peak = 0
        self._running = threading.Event()

    def send(self, **message: Any) -> None:
        # ASCII only: a file name that is not valid Unicode keeps its surrogates.
        line = json.dumps(message, separators=(",", ":")).encode("ascii") + b"\n"
        with self._send_lock:
            self._out.write(line)
            self._out.flush()

    def serve(self) -> None:
        threading.Thread(target=self._read, name="utility-input", daemon=True).start()
        threading.Thread(target=self._watch, name="utility-watch", daemon=True).start()
        self.send(type="hello", protocol=PROTOCOL, version=version(self._process))
        while True:
            self._run(self._calls.get())

    def _read(self) -> None:
        try:
            for line in self._in:
                message = json.loads(line)
                if message.get("type") == "call":
                    self._calls.put(message)
                elif message.get("type") == "tell" and "job" in message:
                    self._tell(message["job"], message.get("args") or {})
                elif message.get("type") == "tell":
                    self._skip = frozenset(message.get("skip") or ())
        except (OSError, ValueError):
            _log.warning("the Worker's messages cannot be read", exc_info=True)
        finally:
            _end(0)

    def _tell(self, job: str, args: dict[str, Any]) -> None:
        try:
            self._jobs[job].tell(args)
        except Exception:  # noqa: BLE001 - the Worker's messages are read on
            _log.warning("job %s was not told", job, exc_info=True)

    def _watch(self) -> None:
        parent = os.getppid()
        while True:
            self._running.wait(PARENT_SECONDS)
            if os.name == "posix" and os.getppid() != parent:
                _end(0)
            _allow_seconds()
            if not self._running.is_set():
                continue
            time.sleep(WATCH_SECONDS)
            size = resident_bytes() or 0
            self._peak = max(self._peak, size)
            self._name_file(at_once=size > self._hard_limit)
            if size > self._hard_limit:
                _log.error("ending: %d MB in memory", size // 1024 ** 2)
                _end(EXIT_MEMORY)

    def _name_file(self, *, at_once: bool) -> None:
        with self._file_lock:
            if self._file is None or self._file_named:
                return
            path, since = self._file
            if at_once or time.monotonic() - since >= NAMED_AFTER_SECONDS:
                self._file_named = True
                self.send(type="file", path=path)

    def _starting(self, path: Any) -> bool:
        """The job is about to read ``path``; whether it should. None: it has read the last one."""
        if path is None:
            self._reading(None)
            return True
        name = os.fspath(path)
        if name in self._skip:
            return False
        self._reading(name)
        return True

    def _reading(self, name: str | None) -> None:
        with self._file_lock:
            at_once = self._name_all and name is not None
            if at_once or self._file_named:
                self.send(type="file", path=name if at_once else None)
            self._file = None if name is None else (name, time.monotonic())
            self._file_named = at_once

    def _run(self, call: dict[str, Any]) -> None:
        began, self._peak = time.process_time(), resident_bytes() or 0
        self._name_all = bool(call.get("name_files"))
        _allow_seconds()  # here too: the job may take the lock before ``_watch`` wakes
        self._running.set()
        text = code = None
        try:
            job = self._jobs[call["job"]]
            args = dict(call.get("args") or {})
            if job.reads_files:
                args["starting"] = self._starting
            if job.reports:
                args["report"] = lambda value: self.send(type="progress", value=value)
            text = json.dumps(job.function()(**args), separators=(",", ":"))
        except Exception as exc:  # noqa: BLE001 - the Worker is told, the process goes on
            _log.warning("job %s failed", call.get("job"), exc_info=True)
            code = type(exc).__name__
        finally:
            self._reading(None)
            self._running.clear()
        resident = resident_bytes() or 0
        cost = {"cpu": round(time.process_time() - began, 4), "peak": max(self._peak, resident),
                "resident": resident}
        if code is not None:
            self.send(type="error", id=call["id"], code=code, **cost)
            return
        while len(text) > PART_BYTES:
            self.send(type="part", id=call["id"], text=text[:PART_BYTES])
            text = text[PART_BYTES:]
        self.send(type="result", id=call["id"], text=text, **cost)


def _allow_seconds() -> None:
    """Set the kernel timer again (:data:`HELD_SECONDS`). It counts processor time, so a
    sleeping computer or a slow disk does not run it out. Windows needs none: the Job
    Object ends the process with the Worker."""
    if os.name == "posix":
        signal.setitimer(signal.ITIMER_PROF, HELD_SECONDS)


def _end(status: int) -> None:
    """End this process, and on POSIX what a job started and left in its group.

    A Windows Job Object ends the rest of the tree when the Worker's handle
    closes; a POSIX group has no owner once the Worker is gone.
    """
    if os.name == "posix" and status == 0 and os.getpgrp() == os.getpid():
        os.killpg(os.getpid(), signal.SIGKILL)
    os._exit(status)


def main(argv: list[str] | None = None, *, jobs: dict[str, Job] = JOBS,
         hard_limit: int | None = None) -> None:
    parser = argparse.ArgumentParser(prog="openprogram.operations.utility_host")
    parser.add_argument("process", choices=PROCESSES)
    process = parser.parse_args(argv).process
    from openprogram.host.process_logging import configure_process_logging, date_every_line
    date_every_line()  # before ``Child`` gives standard output the same stream
    child = Child(process, {name: job for name, job in jobs.items() if job.process == process},
                  hard_limit=hard_limit or PROCESSES[process].hard)
    configure_process_logging("INFO")
    process_launcher.install()
    child.serve()


if __name__ == "__main__":
    main()
