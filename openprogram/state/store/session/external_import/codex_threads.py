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
is left for the next move (:func:`busy_on` says one was), except as the
Codex app's app-server is about to be ended: the chats it has open move by
their rows then (:func:`retag_loaded`), as the one that starts in its place
resumes each on its row's provider. After yetone/magpie
``internal/sessions/codex_provider.go`` (MIT License, Copyright (c) yetone).
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
from contextlib import closing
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
    result = listing(home)
    return result[0] if result is not None else []


def listing(home: Path) -> Optional[tuple[list[Thread], set[str]]]:
    """Visible and archived threads from the same catalogue read, or None if unavailable."""
    db = state_db(home)
    if db is None:
        return None
    marks = ",".join("?" for _ in INTERACTIVE_SOURCES)
    try:
        with closing(_connect(db)) as connection:
            # Avoid loading or sorting the text of archived threads on every pass.
            connection.execute("BEGIN")
            rows = connection.execute(
                f"SELECT id, rollout_path, cwd, title, name, model, model_provider, updated_at,"
                f" updated_at_ms, originator FROM threads WHERE archived = 0"
                f" AND source IN ({marks}) ORDER BY updated_at DESC", INTERACTIVE_SOURCES).fetchall()
            archived = _archived(connection)
    except sqlite3.Error as exc:
        _log.info("Codex threads not read from %s: %s", db, exc)
        return None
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
    return found, archived


def _archived(connection: sqlite3.Connection) -> set[str]:
    return {row["id"] for row in connection.execute("SELECT id FROM threads WHERE archived = 1")}


def archived_ids(home: Path) -> set[str]:
    """The threads the person archived in Codex."""
    db = state_db(home)
    if db is None:
        return set()
    try:
        with closing(_connect(db)) as connection:
            return _archived(connection)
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


def provider_in(home: Path) -> str:
    """The provider the Codex of ``home`` uses now, whose threads it lists:
    config.toml's ``model_provider``, its profile's when it picks one, else
    ``openai`` (magpie ``CodexProviderIn``)."""
    import tomllib
    try:
        doc = tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        doc = {}
    profile = doc.get("profile")
    table = (doc.get("profiles") or {}).get(profile) if isinstance(profile, str) and profile else None
    if isinstance(table, dict) and isinstance(table.get("model_provider"), str) and table["model_provider"]:
        return table["model_provider"]
    provider = doc.get("model_provider")
    return provider if isinstance(provider, str) and provider else "openai"


_SAFE_ID = re.compile(r"^[0-9A-Za-z-]+$")


def locked_ids(home: Path) -> set[str]:
    """The threads of ``home`` a Codex holds open now, by lower-case id: those
    whose lock in ``thread-writer-locks`` is held, each tried under the home's
    coordination lock and let go at once; no lock file is made or taken away
    (magpie ``codexLockedIDs``)."""
    from openprogram.host._platform import locking
    locks = home / "thread-writer-locks"
    try:
        ids = [name[:-5] for name in os.listdir(locks) if name.endswith(".lock") and _SAFE_ID.match(name[:-5])]
    except OSError:
        return set()
    if not ids:
        return set()
    try:
        coordination = os.open(locks / ".coordination.lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return set()
    held = set()
    try:
        locking.whole_file_flock(coordination, locking.LOCK_EX)
        for thread_id in ids:
            try:
                fd = os.open(locks / f"{thread_id}.lock", os.O_RDWR)
            except OSError:
                continue
            try:
                locking.whole_file_flock(fd, locking.LOCK_EX | locking.LOCK_NB)
                locking.whole_file_flock(fd, locking.LOCK_UN)
            except OSError:
                held.add(thread_id.lower())
            finally:
                os.close(fd)
    finally:
        os.close(coordination)
    return held


def desktop_thread_ids(home: Path, provider: str) -> set[str]:
    """Use the desktop originator, or the legacy UI source when it was not recorded."""
    db = state_db(home)
    if db is None:
        return set()
    try:
        with _connect(db) as connection:
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(threads)")}
            origin = "COALESCE(originator, '')" if "originator" in columns else "''"
            rows = connection.execute(
                f"SELECT id, source, {origin} FROM threads WHERE model_provider = ?", (provider,)
            )
            return {thread_id for thread_id, source, client in rows
                    if client.casefold().replace("_", " ") in {"codex desktop", "chatgpt desktop"}
                    or (not client and source == "vscode")}
    except sqlite3.Error as exc:
        _log.info("Could not read Codex desktop threads from %s: %s", db, exc)
        return set()


def threads_by(home: Path, provider: str) -> tuple[dict[str, tuple[str, str]], bool]:
    """The threads ``home``'s state databases keep on ``provider``, each id
    with the client that started it (``originator``: "T3 Code" for T3
    Code's) and its model; ``False`` when a database couldn't be read or
    keeps no originator, so who started a thread is unknown (magpie
    ``CodexThreadsBy``)."""
    found: dict[str, tuple[str, str]] = {}
    ok = True
    for db in state_dbs(home):
        try:
            with _connect(db) as connection:
                rows = connection.execute(
                    "SELECT id, COALESCE(originator, ''), COALESCE(model, '') FROM threads WHERE model_provider = ?",
                    (provider,)).fetchall()
        except sqlite3.Error:
            ok = False
            continue
        for row in rows:
            if row[0] and _SAFE_ID.match(row[0]):
                found[row[0]] = (row[1], row[2])
    return found, ok


def busy_on(home: Path, provider: str, skip=None, now: Optional[float] = None) -> bool:
    """Whether a thread ``home`` keeps on ``provider`` was written to in the
    last :data:`RECENT_SECONDS` or is held open by a Codex: a move of the
    provider's threads left it, and has more to do once it is quiet and let
    go. The Codex app holds the lock of every thread it has loaded for as
    long as it keeps it. ``skip`` leaves out threads by id (T3 Code's);
    a database that can't be read says nothing (magpie ``CodexThreadsBusyOnBut``)."""
    now = time.time() if now is None else now
    locked = locked_ids(home)
    for db in state_dbs(home):
        try:
            with _connect(db) as connection:
                rows = connection.execute("SELECT id, rollout_path FROM threads WHERE model_provider = ?",
                                          (provider,)).fetchall()
        except sqlite3.Error:
            continue
        for thread_id, rollout in rows:
            if skip is not None and skip(thread_id):
                continue
            if thread_id and thread_id.lower() in locked:
                return True
            if rollout:
                try:
                    if now - os.stat(rollout).st_mtime < RECENT_SECONDS:
                        return True
                except OSError:
                    continue
    return False


def _relabel_head(path: Path, from_provider: str, to_provider: str) -> bool:
    """A plain rollout's ``session_meta`` provider written over in place, at
    one length, its time kept: safe under a Codex appending to it (magpie
    ``relabelHead``). Whether it names ``to_provider`` now."""
    if len(from_provider) != len(to_provider):
        return False
    stat = path.stat()
    with open(path, "r+b") as fh:
        line = fh.readline(1 << 20)
        if not line.endswith(b"\n"):
            return False
        try:
            record = json.loads(line)
        except ValueError:
            return False
        payload = record.get("payload") if isinstance(record, dict) and record.get("type") == "session_meta" else None
        was = payload.get("model_provider") if isinstance(payload, dict) else None
        if was == to_provider:
            return True
        if was != from_provider:
            return False
        out, changed = _meta_provider(line, to_provider)
        if not changed or len(out) != len(line):
            return False
        fh.seek(0)
        fh.write(out)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    return True


def retag_loaded(home: Path, from_provider: str, to_provider: str, keep=None) -> list[str]:
    """Move the threads a Codex has open (their writer lock held, as the
    Codex app holds every chat it has loaded) from ``from_provider`` to
    ``to_provider``, which every other move leaves for later. Called as the
    Codex app's app-server is about to be ended for a change of provider:
    the one that starts in its place resumes each chat on its row's
    provider, and refuses one of another ("This chat uses openai, but your
    current provider is …"). A paginated thread moves by its row alone; a
    plain one goes in place when the two ids are one length, its row with
    it; a packed one or one of another length is left to the next move.
    ``keep`` leaves threads by id where they are (T3 Code's). The ids moved
    (magpie ``RetagLoadedCodexThreadsBut``)."""
    if from_provider == to_provider:
        return []
    locked = locked_ids(home)
    if not locked:
        return []
    moved: list[str] = []
    for db in state_dbs(home):
        try:
            with _connect(db, write=True) as connection:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(threads)")}
                if not {"id", "model_provider", "rollout_path"} <= columns:
                    continue
                mode = "COALESCE(history_mode, '')" if "history_mode" in columns else "''"
                rows = connection.execute(f"SELECT id, rollout_path, {mode} FROM threads WHERE model_provider = ?",
                                          (from_provider,)).fetchall()
                ids = []
                for thread_id, rollout, history in rows:
                    if not thread_id or not _SAFE_ID.match(thread_id) or thread_id.lower() not in locked:
                        continue
                    if keep is not None and keep(thread_id):
                        continue
                    if history == "paginated":
                        ids.append(thread_id)
                        continue
                    path = Path(rollout or "")
                    if not path.is_absolute() or path.name.endswith(".zst") or thread_id not in path.name \
                            or not path.is_file() or path.is_symlink():
                        continue
                    try:
                        if _relabel_head(path, from_provider, to_provider):
                            ids.append(thread_id)
                    except OSError as exc:
                        _log.info("Codex thread %s not moved as it is open: %s", thread_id, exc)
                for thread_id in ids:
                    cursor = connection.execute(
                        "UPDATE threads SET model_provider = ? WHERE id = ? AND model_provider = ?",
                        (to_provider, thread_id, from_provider))
                    if cursor.rowcount:
                        moved.append(thread_id)
        except sqlite3.Error as exc:
            _log.info("Codex's open threads not moved in %s: %s", db.name, exc)
    return moved


def move_provider(home: Path, to_provider: str, *, from_provider: Optional[str] = None,
                  thread_ids: Optional[Iterable[str]] = None, force: Optional[bool] = None) -> int:
    """Save threads on ``to_provider``: those named, or every conversation on
    ``from_provider``. Each thread's rollouts and rows move together, a
    thread written to in the last :data:`RECENT_SECONDS` or held by a running
    Codex left as it is (magpie ``MoveCodexThreads``); threads named moving
    by their rows whatever their files, unless ``force`` is False (magpie
    ``MoveCodexThreadIDs``). How many moved."""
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
    force = named if force is None else force
    return sum(_move_thread(home, thread_id, files.get(thread_id, []), to_provider, now, force=force)
               for thread_id in rows)
