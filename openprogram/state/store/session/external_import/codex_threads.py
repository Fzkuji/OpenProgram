"""The Codex threads a person had, as Codex itself lists them.

Codex keeps one row per thread in its state database
(``<CODEX_HOME>/state_<n>.sqlite``, table ``threads``): where the rollout
is, the folder, the title, the model and the provider it runs on, and
whether it is archived. Reading it is how the Codex app's own history is
read without opening thousands of rollouts (``codex exec`` runs and
subagents are rows too). The rows are only read here, except a thread's
provider: Codex lists, and resumes, a thread only on the provider it was
saved with (magpie, ``codex_provider.go``), so moving where Codex sends
its requests moves the person's threads with it: the ``model_provider`` of
each ``session_meta`` in the thread's rollouts (``.zst`` ones too) and of its
row in every ``state_*.sqlite``. A thread written to in the last
:data:`RECENT_SECONDS`, or held open by a running Codex (its writer lock),
is left for the next move.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

_log = logging.getLogger(__name__)

#: Where a thread was started from that counts as a conversation: the
#: Codex app and the terminal. ``exec``, ``mcp`` and subagents are not.
INTERACTIVE_SOURCES = ("vscode", "cli")
#: The originator a thread OpenProgram's Codex engine started carries.
OPENPROGRAM_ORIGINATOR = "OpenProgram"
#: A thread written to this recently may be running: it is not moved (magpie ``recent``).
RECENT_SECONDS = 60.0


@dataclass
class Thread:
    id: str
    path: Path
    cwd: Optional[str]
    title: str
    model: str
    provider: str
    updated_at: float
    originator: str


def state_db(home: Path) -> Optional[Path]:
    """The newest ``state_<n>.sqlite`` of a Codex home."""
    best: tuple[int, Optional[Path]] = (-1, None)
    for path in home.glob("state_*.sqlite"):
        match = re.fullmatch(r"state_(\d+)\.sqlite", path.name)
        if match and int(match.group(1)) > best[0]:
            best = (int(match.group(1)), path)
    return best[1]


def _connect(path: Path, write: bool = False) -> sqlite3.Connection:
    uri = f"file:{path}?mode={'rw' if write else 'ro'}"
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    return connection


def threads(home: Path) -> list[Thread]:
    """The person's Codex conversations, newest first: not archived, started
    in the app or the terminal. (``has_user_event`` is not kept up to date
    by Codex; a thread with nothing said in it is found empty when read.)"""
    db = state_db(home)
    if db is None:
        return []
    marks = ",".join("?" for _ in INTERACTIVE_SOURCES)
    try:
        with _connect(db) as connection:
            rows = connection.execute(
                f"SELECT id, rollout_path, cwd, title, name, model, model_provider, updated_at,"
                f" updated_at_ms, originator FROM threads WHERE archived = 0"
                f" AND source IN ({marks}) ORDER BY updated_at DESC", INTERACTIVE_SOURCES).fetchall()
    except sqlite3.Error as exc:
        _log.info("Codex threads not read from %s: %s", db, exc)
        return []
    found = []
    for row in rows:
        from .codex import rollout_file
        path = rollout_file(Path(row["rollout_path"] or "")) if row["rollout_path"] else None
        if not row["id"] or path is None:
            continue
        updated = (row["updated_at_ms"] or 0) / 1000 or float(row["updated_at"] or 0)
        found.append(Thread(
            id=row["id"], path=path, cwd=row["cwd"] or None,
            title=(row["name"] or row["title"] or "").strip(), model=row["model"] or "",
            provider=row["model_provider"] or "openai", updated_at=updated,
            originator=row["originator"] or "",
        ))
    return found


def archived_ids(home: Path) -> set[str]:
    """The threads the person archived in Codex."""
    db = state_db(home)
    if db is None:
        return set()
    try:
        with _connect(db) as connection:
            return {row["id"] for row in connection.execute("SELECT id FROM threads WHERE archived = 1")}
    except sqlite3.Error as exc:
        _log.info("Codex threads not read from %s: %s", db, exc)
        return set()


def originator(path: Path) -> str:
    """The client that started a rollout, from its ``session_meta``."""
    try:
        from .codex import open_rollout
        with open_rollout(path) as fh:
            for line in fh:
                record = json.loads(line)
                if record.get("type") == "session_meta":
                    return str((record.get("payload") or {}).get("originator") or "")
                break
    except (OSError, json.JSONDecodeError):
        pass
    return ""


def saved_provider(home: Path, thread_id: str) -> Optional[str]:
    """The provider Codex resumes ``thread_id`` on."""
    db = state_db(home)
    if db is None:
        return None
    try:
        with _connect(db) as connection:
            row = connection.execute("SELECT model_provider FROM threads WHERE id = ?", (thread_id,)).fetchone()
    except sqlite3.Error:
        return None
    return row["model_provider"] if row else None


def state_dbs(home: Path) -> list[Path]:
    """Every ``state_<n>.sqlite`` of a Codex home (magpie ``codexStateDBs``)."""
    return sorted(p for p in home.glob("state_*.sqlite") if re.fullmatch(r"state_\d+\.sqlite", p.name))


def _meta_provider(line: bytes, to: str) -> tuple[bytes, bool]:
    """A ``session_meta`` line with its ``model_provider`` set to ``to``, every
    other byte as it was; any other line as it is. A meta that names no
    provider (a subagent's segment) stays as it is (magpie ``setMetaProvider``)."""
    if b'"session_meta"' not in line[:1024]:
        return line, False
    try:
        record = json.loads(line)
    except ValueError:
        return line, False
    payload = record.get("payload") if isinstance(record, dict) and record.get("type") == "session_meta" else None
    was = payload.get("model_provider") if isinstance(payload, dict) else None
    if not isinstance(was, str) or was == to:
        return line, False
    for spacer in (b":", b": "):
        old = b'"model_provider"' + spacer + json.dumps(was).encode("utf-8")
        if line.count(old) == 1:
            return line.replace(old, b'"model_provider"' + spacer + json.dumps(to).encode("utf-8")), True
    return line, False


def _thread_files(home: Path, ids: list[str]) -> dict[str, list[Path]]:
    """Each thread's rollouts and their segments, plain and packed, in
    ``sessions/`` or ``archived_sessions/``."""
    files: dict[str, list[Path]] = {}
    for folder in ("sessions", "archived_sessions"):
        for root, _dirs, names in os.walk(home / folder):
            for name in names:
                if not name.startswith("rollout-"):
                    continue
                for thread_id in ids:
                    if thread_id in name:
                        files.setdefault(thread_id, []).append(Path(root) / name)
                        break
    return files


def _move_thread(home: Path, thread_id: str, paths: list[Path], to: str, now: float, *, force: bool) -> bool:
    """One thread's files and rows moved to ``to``; ``False`` when it was
    left: written to just now, or held by a Codex. ``force`` moves its rows
    whatever its files (the engine's own turn on it is next)."""
    from .codex_portable import Held, fit_line, rewrite, take_thread

    def retag(line: bytes, paged: bool) -> tuple[bytes, bool]:
        out, changed = _meta_provider(line, to)
        # a paginated rollout keeps places by byte: a longer id stays out,
        # and the row, where Codex reads such a thread's provider, moves it
        return fit_line(line, out, paged) if changed else (line, False)

    try:
        if any(now - path.stat().st_mtime < RECENT_SECONDS for path in paths):
            raise Held(thread_id)
        with take_thread(home, thread_id, create=True):
            for path in paths:
                rewrite(home, path, retag, locked=False)
    except (Held, OSError) as exc:
        if not force:
            _log.info("Codex thread %s left on its provider for now: %s", thread_id, exc)
            return False
    moved = False
    for db in state_dbs(home):
        try:
            with _connect(db, write=True) as connection:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(threads)")}
                if {"id", "model_provider"} <= columns:
                    cursor = connection.execute("UPDATE threads SET model_provider = ? WHERE id = ?", (to, thread_id))
                    moved = moved or bool(cursor.rowcount)
        except sqlite3.Error as exc:
            _log.warning("Codex thread %s not moved in %s: %s", thread_id, db.name, exc)
    return moved


def move_provider(home: Path, to_provider: str, *, from_provider: Optional[str] = None,
                  thread_ids: Optional[Iterable[str]] = None) -> int:
    """Save threads on ``to_provider``: those named, or every conversation on
    ``from_provider``. Each thread's rollouts and rows move together, a
    thread written to in the last :data:`RECENT_SECONDS` or held by a running
    Codex left as it is (magpie ``MoveCodexThreads``); threads named moving
    by their rows whatever their files. How many moved."""
    db = state_db(home)
    if db is None:
        return 0
    where, args = ["model_provider != ?"], [to_provider]
    if from_provider is not None:
        where.append("model_provider = ?")
        args.append(from_provider)
    named = thread_ids is not None
    if named:
        ids = list(thread_ids)
        if not ids:
            return 0
        where.append(f"id IN ({','.join('?' for _ in ids)})")
        args += ids
    else:
        where.append(f"source IN ({','.join('?' for _ in INTERACTIVE_SOURCES)})")
        args += list(INTERACTIVE_SOURCES)
    try:
        with _connect(db) as connection:
            rows = [row["id"] for row in connection.execute(
                f"SELECT id FROM threads WHERE {' AND '.join(where)}", args)]
    except sqlite3.Error as exc:
        _log.warning("Codex threads not moved to %s: %s", to_provider, exc)
        return 0
    files = _thread_files(home, rows)
    now = time.time()
    return sum(_move_thread(home, thread_id, files.get(thread_id, []), to_provider, now, force=named)
               for thread_id in rows)
