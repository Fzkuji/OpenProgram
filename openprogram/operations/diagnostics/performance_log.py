"""The local performance log: where the App was slow, one JSON line each.

The Worker writes bounded records to ``logs/performance.jsonl`` under the
profile's state folder, and nothing of it ever reaches the screen:

``frame``
    A long animation frame (over 50 ms) the Web page reported, with the
    scripts that ran in it and the route it was on.
``lag``
    The Worker's event loop woke more than 50 ms late, with the calls the
    loop thread was in while it was late.
``gc``
    A garbage collection that stopped every thread for 20 ms or more, with
    the generation it collected (2: everything the process holds).
``http``
    An HTTP reply whose headers left more than 100 ms after the request.
``ws``
    A WebSocket action that ran more than 100 ms.
``computer_use``
    A structured, privacy-safe summary of one ``computer_use`` tool call.
``job``
    One run of a Utility host job (``operations/utility_host``): its name,
    how it ended, how long it waited and ran, its CPU time and peak memory.

``background``, ``background_total``
    Every ten minutes, what the Worker did on its own
    (``operations/diagnostics/background_passes.py``): per owner how many
    passes, why they ran and what processor time they took, and for the
    whole process its processor time and how much of it no thread explains.

``turn_attempt``, ``turn_context``, ``turn_model``, ``turn_tool``, ``turn_delivery``
    Content-free timings for an execution and its terminal frames.

``record`` never blocks its caller: it puts the line on a queue that one
thread writes. Each kind is capped per minute, so a page stuck in long
frames costs a few lines a second at most; what the cap drops is counted
on the next line of that kind. The file rotates at :data:`MAX_BYTES` and
keeps :data:`BACKUPS` older files, so the log never holds more than about
16 MB. ``openprogram performance report`` reads it.
"""
from __future__ import annotations

import atexit
import contextlib
import json
import logging
import os
import queue
import threading
import time
from pathlib import Path
from typing import Any, Callable

from openprogram.host._platform.filesystem import replace_file
from openprogram.operations.diagnostics.performance_fields import safe_fields

_log = logging.getLogger(__name__)

LOG_NAME = "performance.jsonl"
MAX_BYTES = 4 * 1024 * 1024
BACKUPS = 3
#: Lines per kind per minute; a kind not listed gets :data:`DEFAULT_PER_MINUTE`.
PER_MINUTE = {
    "frame": 60,
    "lag": 60,
    "gc": 60,
    "http": 120,
    "ws": 120,
    "ws_load": 120,
    "computer_use": 240,
    "turn_attempt": 120,
    "turn_context": 120,
    "turn_model": 300,
    "turn_tool": 600,
    "turn_delivery": 240,
    # One line per owner and thread, all written at the same moment.
    "background": 300,
    "background_total": 10,
}
DEFAULT_PER_MINUTE = 60
#: Lines waiting for the writer; a full queue drops (and counts) the next one.
QUEUE_SIZE = 1000


def log_files(directory: Path) -> list[Path]:
    """Every file of the log in ``directory``, oldest first."""
    base = directory / LOG_NAME
    rotated = [path for path in directory.glob(LOG_NAME + ".*") if path.suffix[1:].isdigit()]
    rotated.sort(key=lambda path: int(path.suffix[1:]), reverse=True)
    return [*rotated, *([base] if base.exists() else [])]


class PerfLog:
    """A size-bounded JSON-lines file fed through a queue."""

    def __init__(self, path: Path, *, max_bytes: int = MAX_BYTES, backups: int = BACKUPS,
                 per_minute: dict[str, int] | None = None,
                 clock: Callable[[], float] = time.time, start: bool = True) -> None:
        self.path = Path(path)
        self._max_bytes = max_bytes
        self._backups = backups
        self._per_minute = dict(PER_MINUTE if per_minute is None else per_minute)
        self._clock = clock
        self._queue: queue.Queue[str | None] = queue.Queue(QUEUE_SIZE)
        # Per kind: the minute being counted, lines in it, lines dropped since the last one written.
        self._windows: dict[str, list[int]] = {}
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._closed = threading.Event()
        # What the writer does besides: how often, the work, and when next.
        self._regular: tuple[float, Callable[[], Any], float] | None = None
        self._thread: threading.Thread | None = None
        if start:
            self._thread = threading.Thread(target=self._run, name="openprogram-performance-log", daemon=True)
            self._thread.start()

    def record(self, kind: str, **fields: Any) -> bool:
        """Queue one line; False when the cap or a full queue dropped it."""
        safe = safe_fields(kind, fields)
        if safe is None:
            return False
        fields = safe
        now = self._clock()
        minute = int(now // 60)
        limit = self._per_minute.get(kind, DEFAULT_PER_MINUTE)
        with self._lock:
            window = self._windows.setdefault(kind, [minute, 0, 0])
            if window[0] != minute:
                window[0], window[1] = minute, 0
            if window[1] >= limit:
                window[2] += 1
                return False
            window[1] += 1
            dropped, window[2] = window[2], 0
        entry: dict[str, Any] = {"t": round(now, 3), "kind": kind, **fields}
        if dropped:
            entry["dropped_before"] = dropped
        try:
            self._queue.put_nowait(json.dumps(entry, ensure_ascii=False, separators=(",", ":"),
                                              default=str))
        except queue.Full:
            with self._lock:
                self._windows[kind][2] += 1 + dropped
            return False
        return True

    def flush(self) -> None:
        """Write every queued line now (the writer thread does this itself)."""
        lines = []
        while True:
            try:
                line = self._queue.get_nowait()
            except queue.Empty:
                break
            if line is not None:
                lines.append(line)
        if lines:
            self._write(lines)

    def regularly(self, seconds: float, work: Callable[[], Any]) -> None:
        """Have the writer's thread run ``work``, which records lines, every ``seconds`` from now."""
        self._regular = seconds, work, time.monotonic() + seconds
        with contextlib.suppress(queue.Full):
            self._queue.put_nowait(None)  # It waits without an end until it knows.

    def _next(self) -> str | None:
        """The next line, None when there is other work first."""
        if self._regular is None:
            return self._queue.get()
        try:
            return self._queue.get(timeout=max(0.0, self._regular[2] - time.monotonic()))
        except queue.Empty:
            return None

    def _work_regularly(self) -> None:
        if self._regular is None or time.monotonic() < self._regular[2]:
            return
        seconds, work, _due = self._regular
        self._regular = seconds, work, time.monotonic() + seconds
        try:
            work()
        except Exception:  # noqa: BLE001 - the writer goes on without these lines
            _log.debug("regular lines of the performance log failed", exc_info=True)

    def close(self) -> None:
        """Stop the writer after it writes what is queued."""
        self._closed.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread is not None:
            self._thread.join(timeout=2)
        self.flush()

    def _run(self) -> None:
        while not self._closed.is_set():
            line = self._next()
            self._work_regularly()
            lines = [line] if line is not None else []
            while True:
                try:
                    more = self._queue.get_nowait()
                except queue.Empty:
                    break
                if more is not None:
                    lines.append(more)
            if lines:
                try:
                    self._write(lines)
                except OSError:
                    pass  # A full disk or a removed folder loses these lines, nothing else.
            # Lines arriving together are written together.
            self._closed.wait(0.5)

    def _write(self, lines: list[str]) -> None:
        data = ("\n".join(lines) + "\n").encode("utf-8")
        with self._write_lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                size = self.path.stat().st_size
            except FileNotFoundError:
                size = 0
            if size and size + len(data) > self._max_bytes:
                self._rotate()
            with open(self.path, "ab") as stream:
                stream.write(data)

    def _rotate(self) -> None:
        for index in range(self._backups - 1, 0, -1):
            older = self.path.with_name(f"{self.path.name}.{index}")
            if older.exists():
                replace_file(older, self.path.with_name(f"{self.path.name}.{index + 1}"))
        if self._backups > 0:
            replace_file(self.path, self.path.with_name(f"{self.path.name}.1"))
        else:
            self.path.unlink(missing_ok=True)


_shared: PerfLog | None = None
_shared_lock = threading.Lock()
_atexit_registered = False


def shared() -> PerfLog:
    """This process's log, under the profile's ``logs`` folder."""
    global _shared, _atexit_registered
    if _shared is None:
        with _shared_lock:
            if _shared is None:
                from openprogram.state.paths import get_logs_dir

                start_writer = not os.environ.get("PYTEST_CURRENT_TEST")
                _shared = PerfLog(get_logs_dir() / LOG_NAME, start=start_writer)
                if start_writer and not _atexit_registered:
                    atexit.register(flush)
                    _atexit_registered = True
    return _shared


def flush() -> bool:
    """Write every queued line in this process's log now; never raises."""
    try:
        log = _shared
        if log is not None:
            log.flush()
        return True
    except Exception:  # noqa: BLE001 - the log must never break shutdown or callers
        return False


def record(kind: str, **fields: Any) -> bool:
    """Queue one line in this process's log; never raises, never blocks."""
    try:
        return shared().record(kind, **fields)
    except Exception:  # noqa: BLE001 - the log must never break what it measures
        return False
