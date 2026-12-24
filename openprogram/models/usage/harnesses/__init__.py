"""Third-party harnesses: Claude Code, Codex and Antigravity sessions on this computer, read only.

Antigravity's are its ``agy`` command's and its app's. Reads the session files those agents write, counts each call once,
prices it at API list prices and keeps an index in
``<state>/harnesses.db``, apart from OpenProgram's own usage ledger.
Nothing is written to the agents' files or configuration; a session's files
move only when the person moves it to OpenProgram's trash (``manage``).

  scan()       read what changed since the last scan, or some seconds of it
  refresh()    scan unless the last one just ended (≤ one at a time)
  report(...)  totals, models, clients, days, sessions, quota, trash
  manage       sessions moved to OpenProgram's trash, restored, erased

The Worker asks for ``report`` and for the first scan after a start in its
Utility host (``operations/utility_host``): both read many files.

See docs/reference/design/integrations/third-party-harnesses.html.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from types import ModuleType
from typing import Any, Callable, Optional

from . import agy, antigravity, claude_code, codex
from openprogram.state.store.appended_lines import changed, read_new
from .store import RETAIN_S, Batch, Store

_log = logging.getLogger(__name__)

READERS: tuple[ModuleType, ...] = (claude_code, codex, agy, antigravity)
FRESH_S = 5.0

_scan_lock = threading.Lock()
_last_scan = 0.0
_store: Optional[Store] = None


def store() -> Store:
    global _store
    if _store is None:
        from openprogram.state.paths import get_state_dir
        _store = Store(get_state_dir() / "harnesses.db")
    return _store


@dataclass
class _Pass:
    """How far one scan may go, and whether it has put a file into the index."""
    until: Optional[float]
    starting: Optional[Callable[[str], bool]]
    applied: bool = False

    def over(self) -> bool:
        # Never before the first file: looking at many unchanged ones can take the
        # whole time, and a scan that added nothing would begin the same way again.
        return self.applied and self.until is not None and time.monotonic() >= self.until


def scan(seconds: Optional[float] = None, starting: Optional[Callable[[str], bool]] = None) -> bool:
    """Read every file that changed since the last scan; whether that is done.

    With ``seconds``, stop between two files after so long: each file read is in the
    index, so the next call goes on behind it. ``starting(path)`` is asked before a
    file is read and False leaves it out; ``starting(None)`` says that it has been."""
    global _last_scan
    with _scan_lock:
        began = time.time()
        this = _Pass(None if seconds is None else time.monotonic() + seconds, starting)
        st = store()
        with st.connection() as conn:
            for reader in READERS:
                try:
                    if not _scan_reader(st, conn, reader, began, this):
                        return False
                except Exception:
                    _log.warning("reading %s sessions failed", reader.LABEL, exc_info=True)
            st.prune(conn, began)
            _last_scan = time.time()
            st.set_meta(conn, "scanned_at", f"{_last_scan:.3f}")
        took = _last_scan - began
        if took > 1:
            _log.info("third-party harness scan took %.1f s", took)
        return True


def scan_step(seconds: float, starting: Optional[Callable[[str], bool]] = None) -> dict[str, Any]:
    """One step of the scan the Worker schedules after its first page, so that the
    Third-Party Harnesses page finds the index ready."""
    return {"more": enabled() and not scan(seconds, starting)}


def _scan_reader(st: Store, conn, reader: ModuleType, now: float, this: _Pass) -> bool:
    """Each changed file's new lines into the index. A reader with its own ``read`` (one
    whose file is rewritten, or counts what other files say: Antigravity's) says with its
    ``changed`` whether to read one, and hands its lines whole. False when its time was over
    before the last file."""
    marks = st.marks(conn, reader.AGENT)
    own_read = getattr(reader, "read", None)
    oldest = now - RETAIN_S
    for home in reader.homes():
        moved = []
        for path, main in reader.files(home):
            try:
                found = os.stat(path)
            except OSError:
                continue
            prev, state = marks.get(path) or (None, {})
            if prev is None:
                if found.st_mtime < oldest:
                    continue
            elif not (reader.changed(path, prev) if own_read else changed(found, prev)):
                continue
            moved.append((getattr(found, "st_birthtime", None) or found.st_mtime, path, main, prev, state))
        # Oldest file first: a call copied into a resumed or forked session
        # keeps the session it was first made in.
        for _born, path, main, prev, state in sorted(moved, key=lambda file: file[:2]):
            if this.over():
                return False
            if this.starting is not None and not this.starting(path):
                continue
            read = (own_read or read_new)(path, prev)
            if read is None:
                continue
            if read.restarted:
                state = {}
            batch = Batch(agent=reader.AGENT)
            reader.parse(path, read.lines, state, batch, main)
            st.apply(conn, batch, path, read.mark, state)
            this.applied = True
            if this.starting is not None:
                this.starting(None)
        names = getattr(reader, "titles", None)
        if names is not None:
            _apply_titles(st, conn, reader, home)
    return True


def _apply_titles(st: Store, conn, reader: ModuleType, home) -> None:
    """The reader's session names, read again when the file that keeps them (and its
    write-ahead log, for a database) changed: Codex's ``session_index.jsonl`` by default."""
    where = getattr(reader, "titles_file", None)
    index = where(home) if where is not None else home / "session_index.jsonl"
    parts = []
    for path in (index, index.with_name(index.name + "-wal")):
        try:
            found = path.stat()
        except OSError:
            if path == index:
                return
            continue
        if path == index or found.st_size:  # an empty log is made whenever a program opens the database
            parts.append(f"{found.st_size}:{found.st_mtime_ns}")
    stamp = ";".join(parts)
    key = f"titles:{index}"
    if st.meta(conn, key) == stamp:
        return
    st.set_names(conn, reader.AGENT, reader.titles(home))
    st.set_meta(conn, key, stamp)


def refresh(max_age: float = FRESH_S, seconds: Optional[float] = None,
            starting: Optional[Callable[[str], bool]] = None) -> bool:
    """Scan, for ``seconds`` at most, when the last whole scan is older than ``max_age``.
    Returns at once, without scanning, while another scan runs."""
    if time.time() - _last_scan < max_age:
        return False
    if not _scan_lock.acquire(blocking=False):
        return False
    _scan_lock.release()
    scan(seconds, starting)
    return True


def enabled() -> bool:
    from openprogram.state.settings import setting_value
    return bool(setting_value("usage.third_party_harnesses"))


def reader(agent: str) -> Optional[ModuleType]:
    return next((r for r in READERS if r.AGENT == agent), None)


from .report import report  # noqa: E402

__all__ = ["scan", "scan_step", "refresh", "report", "enabled", "store", "READERS", "reader"]
