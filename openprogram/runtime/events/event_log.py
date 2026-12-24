"""Event log — one JSON line per completed typed dispatch on the singleton.

Routing: ``~/.openprogram/conversations/<sid>/events.jsonl`` when the event
carries a session whose directory already exists (session directories are
created by the session store, never by the logger — a stray session id in
metadata must not mint a phantom session directory); the shared
``~/.openprogram/logs/events.jsonl`` otherwise. An event of a conversation that
was deleted is not written: its text went with the conversation. Files rotate to ``.1``
(replacing the previous ``.1``) past 5 MB. Gate verdicts land on the same
line as a ``gate`` field; an observer-phase gate emit is not written first.

A frame for a window (``ws.frame``) is only counted, by its type: it repeats
what another event or the conversation's store holds, and a running reply
sends many a second. The counts are one line (``ws.frame.counts``) every
:data:`FRAME_COUNT_SECONDS` in which frames came, and at a flush.
"""
from __future__ import annotations

import atexit
import json
import os
import queue
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any
import logging

_log = logging.getLogger(__name__)

_LOG_MAX_BYTES = 5 * 1024 * 1024
_log_write_lock = threading.Lock()


def _event_log_path(ev) -> Path | None:
    """The file of an event, or None for one of a deleted conversation."""
    from openprogram.state.paths import get_state_dir
    base = Path(get_state_dir())
    sid = ev.metadata.get("session") if isinstance(ev.metadata, dict) else None
    if sid:
        # By its path alone: the process-wide store may belong to another profile.
        from openprogram.state.store.record.record import folder_name
        from openprogram.state.store.session.files.placement import conversations_of, is_deleted, session_looks_present
        folder = conversations_of(base / "projects") / folder_name(str(sid))
        if session_looks_present(folder):
            return folder / "events.jsonl"
        if is_deleted(base / "projects", str(sid)):
            return None
    return base / "logs" / "events.jsonl"


_WRITER_QUEUE_MAX = 4096
_writer_queue: "queue.Queue[tuple | None] | None" = None
_writer_thread: threading.Thread | None = None
_writer_lock = threading.Lock()
_atexit_registered = False
_queue_drop_warned = False


#: Gates asked about what another line of the log holds already, and the fields left to that line.
_ASKED_AGAIN = {
    "tool.finished": ("args", "result_text"), "tool.finished_with_error": ("args", "error_text"),
    "turn.before": ("text",),
}


def _serialize_event(ev, gate: dict | None = None) -> tuple[str, str]:
    payload = ev.payload
    if ev.type == "tool.after" and isinstance(payload, dict):
        # The line of the call's tool.before holds its arguments.
        payload = {key: value for key, value in payload.items() if key != "args"}
    elif ev.type in _ASKED_AGAIN and isinstance(payload, dict):
        payload = {key: value for key, value in payload.items() if key not in _ASKED_AGAIN[ev.type]}
    record = {
        "id": ev.id, "ts": ev.ts, "type": ev.type, "origin": ev.origin,
        "payload": payload, "metadata": ev.metadata,
    }
    if gate is not None:
        record["gate"] = gate
    line = json.dumps(record, ensure_ascii=False, default=str)
    sid = ev.metadata.get("session") if isinstance(ev.metadata, dict) else None
    return (str(sid) if sid else ""), line


def _append_group(sid: str, items: list[tuple[Any, str]]) -> None:
    lock = nullcontext()
    if sid:
        from openprogram.state.store.session.files.session_lock import session_interprocess_lock
        lock = session_interprocess_lock(sid, reentrant=True)
    # Keep the session lock across path validation and mkdir. This makes
    # deletion publish its tombstone before the logger can create files.
    with lock:
        by_path: dict[Path, list[str]] = {}
        for ev, line in items:
            path = _event_log_path(ev)
            if path is not None:
                by_path.setdefault(path, []).append(line)
        with _log_write_lock:
            for path, lines in by_path.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    if path.exists() and path.stat().st_size > _LOG_MAX_BYTES:
                        os.replace(path, str(path) + ".1")
                except OSError:
                    pass
                # A file name or a command's output may not be valid Unicode. What UTF-8
                # cannot hold is written as the JSON escape of the same character.
                with open(path, "a", encoding="utf-8", errors="backslashreplace") as f:
                    f.write("".join(f"{line}\n" for line in lines))


def _write_event_sync(ev, gate: dict | None = None) -> None:
    try:
        sid, line = _serialize_event(ev, gate)
        _append_group(sid, [(ev, line)])
    except Exception:
        # Logging must not break the emitting path.
        _log.warning("event %s not written to the event log", getattr(ev, "type", "?"), exc_info=True)


def _write_event_batch(events: list[tuple[Any, dict | None]]) -> None:
    by_sid: dict[str, list[tuple[Any, str]]] = {}
    for ev, gate in events:
        try:
            sid, line = _serialize_event(ev, gate)
        except Exception:
            _log.warning("event %s not serialized for event log", getattr(ev, "type", "?"), exc_info=True)
            continue
        by_sid.setdefault(sid, []).append((ev, line))
    for sid, group in by_sid.items():
        try:
            _append_group(sid, group)
        except Exception:
            _log.warning("event batch for session %s not written", sid or "-", exc_info=True)


#: How long frames are counted into one line.
FRAME_COUNT_SECONDS = 300.0
_frames: dict[str, int] = {}
_frames_since = 0.0
_frames_lock = threading.Lock()


def _count_frame(ev) -> None:
    global _frames_since
    frame = ev.payload.get("frame") if isinstance(ev.payload, dict) else None
    topic = str(frame.get("type") or "") if isinstance(frame, dict) else ""
    with _frames_lock:
        if not _frames:
            _frames_since = time.time()
        _frames[topic] = _frames.get(topic, 0) + 1
        due = time.time() - _frames_since >= FRAME_COUNT_SECONDS
    if due:
        _log_frame_counts()


def _log_frame_counts() -> None:
    from openprogram.runtime.events.bus import make_event

    with _frames_lock:
        if not _frames:
            return
        counts, since = dict(_frames), _frames_since
        _frames.clear()
    log_event(make_event("ws.frame.counts", "system", {"since": since, "counts": counts}))


def _writer_loop(q: "queue.Queue[tuple | None]") -> None:
    while True:
        item = q.get()
        if item is None:
            return
        batch: list[tuple[Any, dict | None]] = []
        flushes: list[threading.Event] = []
        stop = False
        pending: list[tuple | None] = [item]
        while len(pending) < 64:
            try:
                pending.append(q.get_nowait())
            except queue.Empty:
                break
        for entry in pending:
            if entry is None:
                stop = True
            elif entry[0] == "event":
                batch.append((entry[1], entry[2]))
            elif entry[0] == "flush":
                flushes.append(entry[1])
        if batch:
            _write_event_batch(batch)
        for ev in flushes:
            ev.set()
        if stop:
            return


def start_async_writer() -> None:
    """Enable background batched writes for process-wide worker event logging."""
    global _writer_queue, _writer_thread, _atexit_registered, _queue_drop_warned
    with _writer_lock:
        if _writer_thread is not None and _writer_thread.is_alive():
            return
        q: "queue.Queue[tuple | None]" = queue.Queue(maxsize=_WRITER_QUEUE_MAX)
        t = threading.Thread(target=_writer_loop, args=(q,), name="openprogram-event-log", daemon=True)
        _writer_queue = q
        _writer_thread = t
        _queue_drop_warned = False
        t.start()
        if not _atexit_registered:
            atexit.register(flush_event_log)
            _atexit_registered = True


def flush_event_log(timeout: float = 5.0) -> bool:
    """Wait up to ``timeout`` seconds for queued async events to hit disk."""
    _log_frame_counts()
    with _writer_lock:
        q = _writer_queue
        t = _writer_thread
    if q is None or t is None or not t.is_alive():
        return True
    done = threading.Event()
    try:
        q.put(("flush", done), timeout=max(0.1, timeout))
    except queue.Full:
        return False
    return done.wait(timeout=max(0.1, timeout))


def stop_async_writer(timeout: float = 5.0) -> None:
    """Flush pending events and stop the background writer thread."""
    global _writer_queue, _writer_thread
    flush_event_log(timeout=timeout)
    with _writer_lock:
        q = _writer_queue
        t = _writer_thread
        _writer_queue = None
        _writer_thread = None
    if q is not None and t is not None and t.is_alive():
        try:
            q.put(None, timeout=1.0)
        except queue.Full:
            pass
        t.join(timeout=timeout)


def log_event(ev, gate: dict | None = None) -> None:
    """Append one JSON line; rotate past 5 MB. Never raises — logging must
    not break the emitting path."""
    global _queue_drop_warned
    if ev.type == "ws.frame":
        _count_frame(ev)
        return
    q = _writer_queue
    t = _writer_thread
    if q is not None and t is not None and t.is_alive():
        try:
            q.put_nowait(("event", ev, gate))
            return
        except queue.Full:
            if not _queue_drop_warned:
                _queue_drop_warned = True
                _log.warning("event_log queue full (%d); dropping overflow events", _WRITER_QUEUE_MAX)
            return
    _write_event_sync(ev, gate)
