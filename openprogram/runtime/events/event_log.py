"""Event log — one JSON line per completed typed dispatch on the singleton.

Routing: ``~/.openprogram/projects/<project>/chats/<sid>/events.jsonl`` when the event
carries a session whose directory already exists (session directories are
created by the session store, never by the logger — a stray session id in
metadata must not mint a phantom session directory); the shared
``~/.openprogram/logs/events.jsonl`` otherwise. Files rotate to ``.1``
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
from collections import OrderedDict
from contextlib import nullcontext
from pathlib import Path
from typing import Any
import logging

_log = logging.getLogger(__name__)

_LOG_MAX_BYTES = 5 * 1024 * 1024
_log_write_lock = threading.Lock()
_PATH_CACHE_MAX = 1024
_NEGATIVE_TTL_S = 2.0
_path_cache: "OrderedDict[tuple[str, str], tuple[Path | None, int, float]]" = OrderedDict()
_path_cache_lock = threading.Lock()


def _locations_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _cache_put(key: tuple[str, str], sess_dir: Path | None, loc_mtime: int) -> None:
    with _path_cache_lock:
        _path_cache[key] = (sess_dir, loc_mtime, time.monotonic())
        _path_cache.move_to_end(key)
        while len(_path_cache) > _PATH_CACHE_MAX:
            _path_cache.popitem(last=False)


def _event_log_path(ev) -> Path:
    from openprogram.state.paths import get_state_dir
    base = Path(get_state_dir())
    sid = ev.metadata.get("session") if isinstance(ev.metadata, dict) else None
    if sid:
        sid = str(sid)
        sessions_root = base / "projects"
        cache_key = (str(sessions_root), sid)
        try:
            from openprogram.state.store.session.files.placement import is_deleted
            if is_deleted(sessions_root, sid):
                with _path_cache_lock:
                    _path_cache.pop(cache_key, None)
                return base / "logs" / "events.jsonl"
        except Exception:
            # Fall through to the live session directory lookup.
            _log.debug("tombstone check failed for session %s", sid, exc_info=True)
        try:
            from openprogram.state.store.session.session_store import default_store
            store = default_store()
            # A test or an embedding process can change the active home/profile
            # after the process-wide store was constructed.  Do not consult a
            # store rooted in another profile for the current event.
            if Path(store.root_path) == sessions_root:
                # The store knows every place a conversation can be in. One that has no folder yet, as before
                # its first message, is not searched for: that read every project, and the send waited for it.
                sess_dir = store._session_dir(sid)
                return (sess_dir if sess_dir.is_dir() else base / "logs") / "events.jsonl"
        except Exception:
            # Fall through to the durable location record.
            _log.debug("session store lookup failed for session %s", sid, exc_info=True)
        # Resolve the durable location record even when the process singleton
        # was created under another profile, without constructing another
        # SessionStore; cache positive/negative lookups to avoid repeated dir walks.
        try:
            from openprogram.state.store.session.files.placement import LOCATIONS_FILE, iter_session_dirs, rooted_location
            locations_path = sessions_root / LOCATIONS_FILE
            loc_mtime = _locations_mtime_ns(locations_path)
            with _path_cache_lock:
                cached = _path_cache.get(cache_key)
                if cached is not None:
                    cached_dir, cached_mtime, cached_at = cached
                    if cached_mtime == loc_mtime:
                        if cached_dir is not None:
                            if cached_dir.is_dir():
                                _path_cache.move_to_end(cache_key)
                                return cached_dir / "events.jsonl"
                        elif (time.monotonic() - cached_at) < _NEGATIVE_TTL_S:
                            _path_cache.move_to_end(cache_key)
                            return base / "logs" / "events.jsonl"
                    _path_cache.pop(cache_key, None)
            try:
                locations = json.loads(locations_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                locations = {}
            recorded = locations.get(sid) if isinstance(locations, dict) else None
            recorded = rooted_location(sessions_root, recorded) if isinstance(recorded, str) and recorded else None
            if recorded is not None and recorded.is_dir():
                _cache_put(cache_key, recorded, loc_mtime)
                return recorded / "events.jsonl"
            for found, sess_dir in iter_session_dirs(sessions_root):
                if found == sid:
                    _cache_put(cache_key, sess_dir, loc_mtime)
                    return sess_dir / "events.jsonl"
            _cache_put(cache_key, None, loc_mtime)
        except Exception:
            # Fall back to the shared log.
            _log.debug("session directory scan failed for session %s", sid, exc_info=True)
    return base / "logs" / "events.jsonl"


_WRITER_QUEUE_MAX = 4096
_writer_queue: "queue.Queue[tuple | None] | None" = None
_writer_thread: threading.Thread | None = None
_writer_lock = threading.Lock()
_atexit_registered = False
_queue_drop_warned = False


def _serialize_event(ev, gate: dict | None = None) -> tuple[str, str]:
    record = {
        "id": ev.id, "ts": ev.ts, "type": ev.type, "origin": ev.origin,
        "payload": ev.payload, "metadata": ev.metadata,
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
