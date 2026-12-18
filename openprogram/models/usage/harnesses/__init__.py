"""Third-party harnesses: Claude Code, Codex and Antigravity sessions on this computer, read only.

Antigravity's are its ``agy`` command's and its app's. Reads the session files those agents write, counts each call once,
prices it at API list prices and keeps an index in
``<state>/harnesses.db``, apart from OpenProgram's own usage ledger.
Nothing is written to the agents' files or configuration; a session's files
move only when the person moves it to OpenProgram's trash (``manage``).

  refresh()          scan what changed since the last scan (≤ one at a time)
  start_warm_scan()  first scan in a background process at Worker start
  report(...)        totals, models, clients, days, sessions, quota, trash
  manage             sessions moved to OpenProgram's trash, restored, erased

See docs/reference/design/integrations/third-party-harnesses.html.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from types import ModuleType
from typing import Optional

from . import agy, antigravity, claude_code, codex
from openprogram.state.store.appended_lines import read_new, unchanged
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


def scan() -> None:
    """Read every file that changed since the last scan."""
    global _last_scan
    with _scan_lock:
        began = time.time()
        st = store()
        with st.connection() as conn:
            for reader in READERS:
                try:
                    _scan_reader(st, conn, reader, began)
                except Exception:
                    _log.warning("reading %s sessions failed", reader.LABEL, exc_info=True)
            st.prune(conn, began)
            _last_scan = time.time()
            st.set_meta(conn, "scanned_at", f"{_last_scan:.3f}")
        took = _last_scan - began
        if took > 1:
            _log.info("third-party harness scan took %.1f s", took)


def _scan_reader(st: Store, conn, reader: ModuleType, now: float) -> None:
    """Each changed file's new lines into the index. A reader with its own ``read`` (one
    whose file is rewritten, or counts what other files say: Antigravity's) decides what
    changed and hands its lines whole."""
    marks = st.marks(conn, reader.AGENT)
    own_read = getattr(reader, "read", None)
    oldest = now - RETAIN_S
    for home in reader.homes():
        # Oldest file first: a call copied into a resumed or forked session
        # keeps the session it was first made in.
        for path, main in sorted(reader.files(home), key=lambda f: (_born(f[0]), f[0])):
            known = marks.get(path)
            prev, state = known if known else (None, {})
            if prev is None:
                try:
                    if os.stat(path).st_mtime < oldest:
                        continue
                except OSError:
                    continue
            elif own_read is None and unchanged(path, prev):
                continue
            read = (own_read or read_new)(path, prev)
            if read is None:
                continue
            if read.restarted:
                state = {}
            batch = Batch(agent=reader.AGENT)
            reader.parse(path, read.lines, state, batch, main)
            st.apply(conn, batch, path, read.mark, state)
        names = getattr(reader, "titles", None)
        if names is not None:
            _apply_titles(st, conn, reader, home)


def _born(path: str) -> float:
    try:
        st = os.stat(path)
    except OSError:
        return 0.0
    return getattr(st, "st_birthtime", None) or st.st_mtime


def _apply_titles(st: Store, conn, reader: ModuleType, home) -> None:
    """The reader's session names, read again when the file that keeps them (and its
    write-ahead log, for a database) changed: Codex's ``session_index.jsonl`` by default."""
    where = getattr(reader, "titles_file", None)
    index = where(home) if where is not None else home / "session_index.jsonl"
    parts = []
    for path in (index, index.with_name(index.name + "-wal")):
        try:
            parts.append(f"{path.stat().st_size}:{path.stat().st_mtime_ns}")
        except OSError:
            if path == index:
                return
    stamp = ";".join(parts)
    key = f"titles:{index}"
    if st.meta(conn, key) == stamp:
        return
    st.set_names(conn, reader.AGENT, reader.titles(home))
    st.set_meta(conn, key, stamp)


def refresh(max_age: float = FRESH_S) -> bool:
    """Scan when the last scan is older than ``max_age``. Returns at once,
    without scanning, while another scan runs (the first one at start)."""
    if time.time() - _last_scan < max_age:
        return False
    if not _scan_lock.acquire(blocking=False):
        return False
    _scan_lock.release()
    scan()
    return True


def start_warm_scan() -> None:
    """The first scan, in the background, so the Third-Party Harnesses page finds the index ready."""
    if not enabled():
        return
    threading.Thread(target=_warm, name="openprogram-harness-scan", daemon=True).start()


def _warm() -> None:
    """Scan in a process of its own: reading months of session files is seconds of parsing,
    which in the Worker would take the interpreter from whoever is using it."""
    global _last_scan
    isolated = ["-I"] if sys.flags.isolated else []
    with _scan_lock:  # the page shows the last index meanwhile (``refresh``)
        try:
            process = subprocess.Popen(
                [sys.executable, *isolated, "-B", "-m", "openprogram.models.usage.harnesses"],
                stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            _log.warning("third-party harness scan did not start", exc_info=True)
            return
        if os.name == "posix":
            try:
                os.setpriority(os.PRIO_PROCESS, process.pid, 10)
            except OSError:
                pass  # it ended already
        if process.wait() == 0:
            _last_scan = time.time()
        else:
            _log.warning("third-party harness scan failed (exit %s)", process.returncode)


def enabled() -> bool:
    from openprogram.state.settings import setting_value
    return bool(setting_value("usage.third_party_harnesses"))


def reader(agent: str) -> Optional[ModuleType]:
    return next((r for r in READERS if r.AGENT == agent), None)


from .report import report  # noqa: E402

__all__ = ["scan", "refresh", "start_warm_scan", "report", "enabled", "store", "READERS", "reader"]
