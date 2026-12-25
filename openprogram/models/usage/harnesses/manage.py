"""Third-party harness sessions moved to OpenProgram's trash, put back, or erased.

After yetone/magpie ``internal/sessions/manage.go`` (``Delete``, ``Trash``,
``Restore``, ``Purge``, ``sessionPaths``, ``move``, ``copyAll``),
``agy_manage.go`` (``agySubIDs``), ``agy_held_unix.go`` (``agyHeld``) and
``codex_catalog.go`` (``forgetCodexCatalog``, ``restoreCodexCatalog``) (MIT
License, Copyright (c) yetone).

Deleting never deletes: a session's files are moved into
``<state>/trash/sessions/<agent>/<UTC time>-<id>/files/``, with
``manifest.json`` beside them naming where each came from, and a restore
moves them back. Only what the agent itself would delete moves:

* Claude Code: the session's ``<id>.jsonl`` and the folder of the same name
  (subagents, tool results), from whichever config folder holds it, and the
  ``file-history``, ``session-env`` and ``todos`` it keeps by the session's id.
  ``history.jsonl`` (the prompts typed, for the up arrow) stays.
* Codex: the thread's rollouts (``.zst`` and paginated segments too) and its
  subagents', and the thread's rows in the Codex app's catalog
  (``sqlite/codex.db``), which the app lists apart from the rollouts; they are
  kept in the manifest and put back on restore. ``session_index.jsonl`` and
  the state database stay.
* Antigravity CLI (``agy``): ``brain/<id>/``, ``conversations/<id>.db`` (and its
  ``-wal``, ``-shm``, ``-journal``), ``annotations/<id>.pbtxt``, and the same of
  each subagent conversation filed under it.
* The Antigravity app's conversations, and Claude desktop Cowork sessions, live
  in stores their app keeps open: they are not deleted.

A session any file of which was written in the last :data:`ACTIVE_S`, or that
its agent holds open (Claude Code's ``sessions/<pid>.json`` of a running
process, agy's ``presence/<id>.lock``, a Codex's thread writer lock), is
refused, both when the page lists it and again when the delete runs.

The calls a deleted session made stay in ``harnesses.db``: the index never
drops a call because its file is gone, so usage totals keep them (magpie keeps
them apart, ``keepCallsIn``). The session list leaves out what is in the trash.
OpenProgram's own conversation synced from the session is archived on delete
and taken out of the archive on restore (``external_import.app_removals``).
"""
from __future__ import annotations

import errno
import json
import logging
import os
import re
import shutil
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional, Union

from openprogram.host._platform.filesystem import (
    copy_tree, deep_directory, filesystem_path, remove_file, remove_tree, retry_sharing_violation,
)

_log = logging.getLogger(__name__)

#: The agents whose sessions can be moved to the trash.
DELETABLE = ("claude_code", "codex", "agy")
#: A session written to this recently may be running: it is not moved (magpie ``ActiveWindow``).
ACTIVE_S = 60.0
MANIFEST = "manifest.json"
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_STAMP = "%Y%m%dT%H%M%S"

# Why a session can't be deleted, as the page says it in the control's tip.
RUNNING = "running"   # a file of it written in the last minute
OPEN = "open"         # its agent has it open
APP = "app"           # the Antigravity app's: kept in a database the app keeps open
COWORK = "cowork"     # a Claude desktop Cowork session: the app keeps and lists it
GONE = "gone"         # no file of it is left


class ManageError(Exception):
    """A trash entry that can't be restored or erased; the message says why."""


def trash_dir() -> Path:
    from openprogram.state.store.session.external_import.app_removals import trash_root
    # A name in the trash holds a time stamp, the session's id and the file's own name,
    # which together can go past Windows' MAX_PATH.
    return deep_directory(trash_root())


# -- where a session's files are -------------------------------------------------

@dataclass
class Found:
    """A session's files, and whether it can be moved now."""
    paths: list[Path] = field(default_factory=list)
    reason: Optional[str] = None
    files: int = 0
    size: int = 0
    newest: float = 0.0
    #: The Codex home or agy data folder the session is in.
    home: Optional[Path] = None
    #: Codex: every thread id moved (the thread and its subagents'); agy: every conversation.
    ids: list[str] = field(default_factory=list)

    @property
    def deletable(self) -> bool:
        return self.reason is None


def _there(path: Union[Path, str]) -> bool:
    return os.path.lexists(filesystem_path(path))


def _walk(path: Path) -> tuple[int, int, float]:
    """Files, bytes and the newest write time under ``path`` (itself, for a file)."""
    path = deep_directory(path)
    files = size = 0
    newest = 0.0
    try:
        st = os.lstat(path)
    except OSError:
        return 0, 0, 0.0
    if not os.path.isdir(path) or os.path.islink(path):
        return 1, st.st_size, st.st_mtime
    newest = st.st_mtime
    for root, _dirs, names in os.walk(path):
        for name in names:
            try:
                s = os.lstat(os.path.join(root, name))
            except OSError:
                continue
            files += 1
            size += s.st_size
            newest = max(newest, s.st_mtime)
    return files, size, newest


def _held_lock(path: Path) -> bool:
    """Whether a running agent holds ``path`` (an ``flock``, on Windows a lock on any
    part of it): no file is not held; one that can't be opened or tried counts as held
    (magpie ``agyHeld``)."""
    from openprogram.host._platform import locking
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        try:
            locking.whole_file_flock(fd, locking.LOCK_EX | locking.LOCK_NB)
        except OSError:
            return True
        locking.whole_file_flock(fd, locking.LOCK_UN)
        return False
    finally:
        os.close(fd)


class Finder:
    """Finds sessions' files; what it lists once (Claude Code's transcripts, Codex's
    rollouts) is kept for the next session asked about."""

    def __init__(self) -> None:
        self._claude: Optional[dict[str, list[tuple[Path, Path, bool]]]] = None
        self._claude_open: Optional[dict[str, dict]] = None
        self._codex: Optional[tuple[Optional[Path], dict[str, list[Path]], dict[str, list[str]]]] = None

    def find(self, agent: str, sid: str) -> Found:
        if agent == "antigravity":
            return Found(reason=APP)
        if agent not in DELETABLE or not _SAFE_ID.fullmatch(sid or ""):
            return Found(reason=GONE)
        found = {"claude_code": self._find_claude, "codex": self._find_codex, "agy": self._find_agy}[agent](sid)
        if found.reason is None and not found.paths:
            found.reason = GONE
        for path in found.paths:
            files, size, newest = _walk(path)
            found.files += files
            found.size += size
            found.newest = max(found.newest, newest)
        if found.reason is None and time.time() - found.newest < ACTIVE_S:
            found.reason = RUNNING
        return found

    # Claude Code

    def _claude_index(self) -> dict[str, list[tuple[Path, Path, bool]]]:
        """Every transcript by session id: (its config folder, the file, a Cowork folder's)."""
        if self._claude is None:
            from . import claude_code
            from openprogram.state.store.session.external_import.claude_code import default_homes
            from .common import real_homes
            homes = [(h, False) for h in real_homes([Path(p).expanduser() for p in default_homes()])]
            homes += [(h, True) for h in real_homes(claude_code.cowork_homes())]
            index: dict[str, list[tuple[Path, Path, bool]]] = {}
            for home, cowork in homes:
                for folder in _scandir(home / "projects"):
                    if not folder.is_dir():
                        continue
                    for entry in _scandir(Path(folder.path)):
                        if entry.name.endswith(".jsonl") and entry.is_file():
                            index.setdefault(entry.name[:-6], []).append((home, Path(entry.path), cowork))
            self._claude = index
        return self._claude

    def _find_claude(self, sid: str) -> Found:
        where = self._claude_index().get(sid) or []
        if any(cowork for _, _, cowork in where):
            return Found(reason=COWORK)
        found = Found()
        homes: list[Path] = []
        for home, path, _ in where:
            found.paths.append(path)
            beside = path.with_suffix("")
            if deep_directory(beside).is_dir():
                found.paths.append(beside)
            if home not in homes:
                homes.append(home)
        for home in homes:
            for extra in (home / "file-history" / sid, home / "session-env" / sid):
                if _there(extra):
                    found.paths.append(extra)
            found.paths += sorted((home / "todos").glob(f"{sid}-*.json"))
        if found.paths:
            if self._claude_open is None:
                from openprogram.state.store.session.external_import.claude_live import registry
                self._claude_open = registry(homes or None)
            if sid in self._claude_open:
                found.reason = OPEN
        return found

    # Codex

    def _codex_index(self) -> tuple[Optional[Path], dict[str, list[Path]], dict[str, list[str]]]:
        """The Codex home, its rollouts by thread id (segments and packed twins too), and
        each thread's subagent threads (from the index: a subagent counts under its lead)."""
        if self._codex is None:
            from . import codex
            from openprogram.state.store.session.external_import.codex_portable import ROLLOUT_NAME
            home = next(iter(codex.homes()), None)
            rollouts: dict[str, list[Path]] = {}
            subs: dict[str, list[str]] = {}
            if home is not None:
                for top in ("sessions", "archived_sessions"):
                    for root, _dirs, names in os.walk(home / top):
                        for name in names:
                            m = ROLLOUT_NAME.match(name)
                            if m:
                                rollouts.setdefault(m.group(1).lower(), []).append(Path(root) / name)
                from . import store
                try:
                    with store().connection() as conn:
                        rows = conn.execute("SELECT path, state FROM files WHERE agent = 'codex'").fetchall()
                except sqlite3.Error:
                    rows = []
                for row in rows:
                    try:
                        state = json.loads(row["state"] or "{}")
                    except ValueError:
                        continue
                    m = ROLLOUT_NAME.match(os.path.basename(row["path"]))
                    if m and state.get("subagent") and state.get("thread"):
                        own = m.group(1).lower()
                        lead = str(state["thread"]).lower()
                        if own != lead and own not in subs.setdefault(lead, []):
                            subs[lead].append(own)
            self._codex = (home, rollouts, subs)
        return self._codex

    def _find_codex(self, sid: str) -> Found:
        home, rollouts, subs = self._codex_index()
        found = Found(home=home)
        ids = [sid.lower()]
        for thread in ids:  # a subagent's own subagents too
            ids += [s for s in subs.get(thread, []) if s not in ids]
        for thread in ids:
            if rollouts.get(thread):
                found.ids.append(thread)
                found.paths += sorted(rollouts[thread])
        if found.paths and home is not None and any(_codex_held(home, t) for t in found.ids):
            found.reason = OPEN
        return found

    # agy

    def _find_agy(self, sid: str) -> Found:
        from . import agy
        from openprogram.state.store.session.external_import import antigravity_db
        for home in agy.homes():
            if not ((home / "brain" / sid).exists() or (home / "conversations" / f"{sid}.db").exists()):
                continue
            rows = agy.rows(home)
            # its subagents' conversations, filed under it (magpie agySubIDs)
            ids = [sid] + sorted(c for c in rows if c != sid and _SAFE_ID.fullmatch(c)
                                 and antigravity_db.root(c, rows, rows) == sid)
            found = Found(home=home, ids=ids)
            for c in ids:
                db = home / "conversations" / f"{c}.db"
                for path in (home / "brain" / c, db, Path(f"{db}-wal"), Path(f"{db}-shm"), Path(f"{db}-journal"),
                             home / "annotations" / f"{c}.pbtxt"):
                    if _there(path):
                        found.paths.append(path)
            # agy holds a conversation's presence lock while it has it open, idle too
            if any(_held_lock(home / "presence" / f"{c}.lock") for c in ids):
                found.reason = OPEN
            return found
        return Found()


def _codex_held(home: Path, thread: str) -> bool:
    """A running Codex holds the thread's writer lock."""
    from openprogram.state.store.session.external_import.codex_portable import Held, take_thread
    try:
        with take_thread(home, thread):
            return False
    except Held:
        return True
    except OSError:
        return True


def _scandir(path: Path) -> list[os.DirEntry]:
    try:
        with os.scandir(path) as it:
            return list(it)
    except OSError:
        return []


# -- moving ----------------------------------------------------------------------

def _move(src: Path, dst: Path) -> None:
    """Rename a file or folder, or copy it and remove the original when the two are on
    different volumes (magpie ``move``). Never over something already there."""
    if _there(dst):
        raise ManageError(f"{dst} is already there")
    src, dst = deep_directory(src), deep_directory(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        retry_sharing_violation(lambda: os.rename(src, dst))
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    try:
        if os.path.isdir(src) and not os.path.islink(src):
            copy_tree(src, dst)
        else:
            shutil.copy2(src, dst, follow_symlinks=False)
    except BaseException:
        _remove(dst)
        raise
    _remove(src)


def _remove(path: Path) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        remove_tree(path, ignore_errors=True)
    else:
        try:
            remove_file(path)
        except OSError:
            pass


def _write_manifest(folder: Path, note: dict[str, Any]) -> None:
    from openprogram.host._platform.atomic_file import atomic_write_text
    atomic_write_text(folder / MANIFEST, json.dumps(note, ensure_ascii=False, indent=2))


def _session_meta(agent: str, sid: str) -> dict[str, Any]:
    """The title, folder and last activity the index has of a session."""
    from . import store
    try:
        with store().connection() as conn:
            row = conn.execute("SELECT name, first_prompt, cwd FROM sessions WHERE agent = ? AND id = ?",
                               (agent, sid)).fetchone()
            last = conn.execute("SELECT MAX(ts) FROM calls WHERE agent = ? AND session = ?", (agent, sid)).fetchone()
    except sqlite3.Error:
        return {}
    out: dict[str, Any] = {"last": last[0] if last else None}
    if row is not None:
        out.update(title=row["name"] or row["first_prompt"] or "", cwd=row["cwd"] or "")
    return out


def delete(agent: str, ids: Iterable[str], *, store=None) -> dict[str, Any]:
    """Move each session to the trash; ``{"moved": [entries], "refused": [{id, reason}]}``.
    A session that can't be moved now (:class:`Found` ``reason``) is refused and left whole."""
    moved: list[dict[str, Any]] = []
    refused: list[dict[str, str]] = []
    finder = Finder()
    for sid in dict.fromkeys(str(i) for i in ids):
        try:
            entry = _delete_one(finder, agent, sid, store)
        except Exception as exc:  # noqa: BLE001 - one session's failure leaves the rest
            _log.warning("%s session %s not moved to the trash", agent, sid, exc_info=True)
            refused.append({"id": sid, "reason": "failed", "error": str(exc)})
            continue
        if isinstance(entry, str):
            refused.append({"id": sid, "reason": entry})
        else:
            moved.append(entry)
    return {"moved": moved, "refused": refused}


def _delete_one(finder: Finder, agent: str, sid: str, store) -> Union[dict[str, Any], str]:
    found = finder.find(agent, sid)
    if found.reason is not None:
        return found.reason
    if agent == "codex" and found.home is not None:
        # The thread's writer lock is held while its rollouts move, so a Codex can't take the
        # thread up meanwhile (its subagents' were tried by find). One at a time: every lock is
        # taken under the home's one coordination lock.
        from openprogram.state.store.session.external_import.codex_portable import Held, take_thread
        try:
            with take_thread(found.home, sid.lower(), create=True):
                return _move_to_trash(agent, sid, found, store)
        except Held:
            return OPEN
    return _move_to_trash(agent, sid, found, store)


def _move_to_trash(agent: str, sid: str, found: Found, store) -> dict[str, Any]:
    now = time.time()
    name = time.strftime(_STAMP, time.gmtime(now)) + f".{int(now % 1 * 1e6):06d}-{sid}"
    folder = trash_dir() / agent / name
    (folder / "files").mkdir(parents=True, exist_ok=False)
    note: dict[str, Any] = {
        "agent": agent, "id": sid, "title": "", "cwd": "", "last": None, "deleted": now,
        "size": found.size, "files": found.files, "items": [], **_session_meta(agent, sid),
    }
    try:
        for k, path in enumerate(found.paths):
            item = {"from": str(path), "name": f"{k}-{path.name}"}
            _move(path, folder / "files" / item["name"])
            note["items"].append(item)
            # kept as it grows: a crash leaves it naming every file moved so far
            _write_manifest(folder, note)
    except BaseException as exc:
        kept = []
        for item in reversed(note["items"]):
            try:
                _move(folder / "files" / item["name"], Path(item["from"]))
            except Exception:  # noqa: BLE001
                _log.warning("%s not put back from the trash", item["from"], exc_info=True)
                kept.insert(0, item)
        if not kept:
            remove_tree(folder, ignore_errors=True)
            raise
        # The trash has the only copy of these: the entry stays, naming them alone, to be restored.
        sizes = [_walk(folder / "files" / item["name"]) for item in kept]
        note.update(items=kept, files=sum(s[0] for s in sizes), size=sum(s[1] for s in sizes))
        _write_manifest(folder, note)
        if not isinstance(exc, Exception):
            raise
        raise ManageError(f"{exc}; {len(kept)} of its files or folders could not be put back "
                          "and can be restored from the trash") from exc
    if agent == "codex" and found.home is not None:
        try:
            note["codex_catalog"] = forget_codex_catalog(found.home, found.ids)
        except Exception:  # noqa: BLE001 - the app keeps listing it; the files are in the trash
            _log.warning("Codex app catalog rows of %s not taken out", sid, exc_info=True)
    note["conversation"] = _archive_conversation(agent, sid, store)
    _write_manifest(folder, note)
    return _listed(note, folder)


# -- the trash -------------------------------------------------------------------

def _folder(key: str) -> Path:
    """A trash key's folder (``<agent>/<name>``); ManageError for one that isn't."""
    agent, _, name = str(key or "").partition("/")
    if agent not in DELETABLE or not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ManageError("no such deleted session")
    root = trash_dir()
    folder = root / agent / name
    for path in (root / agent, folder):
        if os.path.islink(path) or not path.is_dir():
            raise ManageError("no such deleted session")
    if not (folder / MANIFEST).is_file() or os.path.islink(folder / MANIFEST):
        raise ManageError("no such deleted session")
    return folder


def _read_note(folder: Path) -> dict[str, Any]:
    try:
        note = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ManageError("the trash note is damaged") from exc
    if not isinstance(note, dict) or not isinstance(note.get("items"), list):
        raise ManageError("the trash note is damaged")
    return note


def _listed(note: dict[str, Any], folder: Path) -> dict[str, Any]:
    return {
        "key": f"{folder.parent.name}/{folder.name}", "agent": note.get("agent") or folder.parent.name,
        "id": note.get("id") or "", "title": note.get("title") or "", "cwd": note.get("cwd") or "",
        "last": note.get("last"), "deleted": note.get("deleted"), "size": note.get("size") or 0,
        "files": note.get("files") or len(note.get("items") or []),
    }


def trash() -> list[dict[str, Any]]:
    """What is in the trash, the latest deleted first."""
    out = []
    for note_path in trash_dir().glob(f"*/*/{MANIFEST}"):
        folder = note_path.parent
        if folder.parent.name not in DELETABLE:
            continue
        try:
            out.append(_listed(_read_note(folder), folder))
        except ManageError:
            continue
    out.sort(key=lambda t: t.get("deleted") or 0, reverse=True)
    return out


def trashed() -> set[tuple[str, str]]:
    """(agent, id) of every session in the trash, from the folders' names alone."""
    out = set()
    root = trash_dir()
    for agent in DELETABLE:
        for entry in _scandir(root / agent):
            stamp, sep, sid = entry.name.partition("-")
            if sep and sid and entry.is_dir():
                out.add((agent, sid))
    return out


def restore(key: str, *, store=None) -> dict[str, Any]:
    """Move a trashed session's files back where they were. Nothing moves when any of those
    places is taken again."""
    folder = _folder(key)
    note = _read_note(folder)
    items = []
    for item in note["items"]:
        name, origin = item.get("name") if isinstance(item, dict) else None, item.get("from") if isinstance(item, dict) else None
        if not isinstance(name, str) or not name or name != os.path.basename(name) or not isinstance(origin, str) \
                or not os.path.isabs(origin):
            raise ManageError("the trash note is damaged")
        if _there(origin):
            if not _there(folder / "files" / name):
                continue  # back where it was already: an earlier restore or delete stopped part way
            raise ManageError(f"{origin} is there again; nothing was restored")
        items.append(item)
    done: list[dict[str, str]] = []
    try:
        for item in items:
            _move(folder / "files" / item["name"], Path(item["from"]))
            done.append(item)
    except BaseException:
        for item in reversed(done):
            try:
                _move(Path(item["from"]), folder / "files" / item["name"])
            except Exception:  # noqa: BLE001
                _log.warning("%s not taken back to the trash", item["from"], exc_info=True)
        raise
    if note.get("agent") == "codex" and note.get("codex_catalog"):
        try:
            restore_codex_catalog(note["codex_catalog"])
        except Exception:  # noqa: BLE001 - the files are back; the app lists it once it sees it again
            _log.warning("Codex app catalog rows of %s not put back", note.get("id"), exc_info=True)
    _unarchive_conversation(note.get("conversation"), store)
    listed = _listed(note, folder)
    remove_tree(folder, ignore_errors=True)
    return listed


def purge(key: Optional[str] = None, *, before: Optional[float] = None) -> int:
    """Erase a trashed session for good (every one with no key, or those deleted ``before`` then); how many were erased."""
    if key is not None:
        remove_tree(_folder(key))
        return 1
    count = 0
    for entry in trash():
        if before is not None and (entry.get("deleted") or 0) > before:
            continue
        try:
            remove_tree(_folder(entry["key"]))
            count += 1
        except (ManageError, OSError):
            _log.warning("trash entry %s not erased", entry["key"], exc_info=True)
    return count


# -- OpenProgram's own conversation of it ---------------------------------------------

def _archive_conversation(agent: str, sid: str, store) -> Optional[dict[str, Any]]:
    """Archive the conversation synced from the session, as ``app_removals`` does for one its
    app deleted; what was done, for the restore to undo."""
    from openprogram.state.store.session.external_import import app_removals
    from openprogram.state.store.session.external_import.followed import Followed
    try:
        entry = Followed(store).listed(app_removals.TRASHED_AGENTS[agent], sid)
        session_id = entry.get("session_id")
        if not session_id or entry.get("deleted"):
            return None
        if store is None:
            from openprogram.state.store.session.external_import.service import _default_store
            store = _default_store()
        row = store.get_session(session_id)
        if not row:
            return None
        if row.get("archived"):
            return {"session_id": session_id, "archived": False}
        imported = row.get("imported_from") if isinstance(row.get("imported_from"), dict) else {}
        store.update_session(session_id, archived=True, imported_from={**imported, app_removals.FLAG: True})
        return {"session_id": session_id, "archived": True}
    except Exception:  # noqa: BLE001 - the files are in the trash; the conversation stays as it was
        _log.warning("conversation of %s session %s not archived", agent, sid, exc_info=True)
        return None


def _unarchive_conversation(done: Any, store) -> None:
    if not isinstance(done, dict) or not done.get("archived") or not done.get("session_id"):
        return
    from openprogram.state.store.session.external_import import app_removals
    try:
        if store is None:
            from openprogram.state.store.session.external_import.service import _default_store
            store = _default_store()
        row = store.get_session(done["session_id"])
        imported = row.get("imported_from") if row and isinstance(row.get("imported_from"), dict) else {}
        # Taken out of the archive here since: the person's choice stands.
        if row and row.get("archived") and imported.get(app_removals.FLAG):
            store.update_session(done["session_id"], archived=False,
                                 imported_from={k: v for k, v in imported.items() if k != app_removals.FLAG})
    except Exception:  # noqa: BLE001
        _log.warning("conversation %s not taken out of the archive", done.get("session_id"), exc_info=True)


# -- the Codex app's catalog (magpie codex_catalog.go) -----------------------------------

#: The Codex app's databases, by build flavor.
CODEX_CATALOGS = ("codex.db", "codex-dev.db")


def _catalog_dbs(home: Path) -> list[Path]:
    return [p for p in (home / "sqlite" / n for n in CODEX_CATALOGS) if p.is_file()]


def _sql_value(value: Any) -> dict[str, Any]:
    if isinstance(value, bytes):
        return {"b": value.hex()}
    if isinstance(value, bool):
        return {"i": int(value)}
    if isinstance(value, int):
        return {"i": value}
    if isinstance(value, float):
        return {"r": value}
    if isinstance(value, str):
        return {"s": value}
    return {}


def _py_value(value: dict[str, Any]) -> Any:
    if "b" in value:
        return bytes.fromhex(value["b"])
    for k in ("i", "r", "s"):
        if k in value:
            return value[k]
    return None


def forget_codex_catalog(home: Path, threads: list[str]) -> list[dict[str, Any]]:
    """Take the local host's rows of ``threads`` out of the Codex app's catalog, as the app
    does on its own delete (``thread/deleted``), raising ``catalog_revision``; the rows taken."""
    taken: list[dict[str, Any]] = []
    if not threads:
        return taken
    for path in _catalog_dbs(home):
        conn = sqlite3.connect(str(path), timeout=5, isolation_level=None)
        try:
            names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN "
                "('local_thread_catalog', 'local_thread_catalog_hosts')")}
            if len(names) != 2:
                continue  # another version of the app
            conn.execute("BEGIN IMMEDIATE")
            try:
                marks = ",".join("?" for _ in threads)
                cur = conn.execute(
                    f"SELECT * FROM local_thread_catalog WHERE lower(thread_id) IN ({marks}) AND host_id IN "
                    "(SELECT host_id FROM local_thread_catalog_hosts WHERE host_kind = 'local')",
                    [t.lower() for t in threads])
                cols = [d[0] for d in cur.description]
                rows = cur.fetchall()
                for row in rows:
                    values = dict(zip(cols, row))
                    conn.execute("DELETE FROM local_thread_catalog WHERE host_id = ? AND thread_id = ?",
                                 (values.get("host_id"), values.get("thread_id")))
                    taken.append({"db": str(path), "cols": cols, "vals": [_sql_value(v) for v in row]})
                if rows:
                    try:
                        conn.execute("UPDATE local_thread_catalog_metadata SET catalog_revision = "
                                     "catalog_revision + 1 WHERE id = 1")
                    except sqlite3.Error:
                        pass
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
    return taken


def restore_codex_catalog(rows: list[dict[str, Any]]) -> None:
    """Put a restored thread's catalog rows back, with the columns the table has now; a row
    the app has again is left as it is."""
    by_db: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        db = row.get("db") if isinstance(row, dict) else None
        if (not isinstance(db, str) or not os.path.isabs(db) or os.path.basename(db) not in CODEX_CATALOGS
                or len(row.get("cols") or []) != len(row.get("vals") or []) or not row.get("cols")):
            continue
        by_db.setdefault(db, []).append(row)
    for db, items in by_db.items():
        if not os.path.isfile(db):
            continue
        conn = sqlite3.connect(db, timeout=5, isolation_level=None)
        try:
            have = {r[1] for r in conn.execute("PRAGMA table_info(local_thread_catalog)")}
            if not {"host_id", "thread_id"} <= have:
                continue
            conn.execute("BEGIN IMMEDIATE")
            added = 0
            try:
                for row in items:
                    pairs = [(c, _py_value(v)) for c, v in zip(row["cols"], row["vals"]) if c in have]
                    cols = ", ".join('"' + c.replace('"', '""') + '"' for c, _ in pairs)
                    cur = conn.execute(f"INSERT OR IGNORE INTO local_thread_catalog ({cols}) VALUES "
                                       f"({', '.join('?' for _ in pairs)})", [v for _, v in pairs])
                    added += cur.rowcount
                if added:
                    try:
                        conn.execute("UPDATE local_thread_catalog_metadata SET catalog_revision = "
                                     "catalog_revision + 1 WHERE id = 1")
                    except sqlite3.Error:
                        pass
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()


# -- what the page shows of one session ----------------------------------------------

def details(agent: str, sid: str) -> dict[str, Any]:
    """A session's files and how many messages it has (prompts and replies)."""
    found = Finder().find(agent, sid)
    return {"agent": agent, "id": sid, "paths": [str(p) for p in found.paths], "files": found.files,
            "size": found.size, "messages": _messages(agent, sid, found)}


def _messages(agent: str, sid: str, found: Found) -> Optional[int]:
    try:
        if agent == "claude_code":
            main = next((p for p in found.paths if p.suffix == ".jsonl" and p.stem == sid), None)
            return _claude_messages(main) if main else None
        if agent == "codex":
            from openprogram.state.store.session.external_import.codex_portable import ROLLOUT_NAME
            own = [p for p in found.paths if (m := ROLLOUT_NAME.match(p.name)) and m.group(1).lower() == sid.lower()]
            plain = [p for p in own if p.name.endswith(".jsonl")] or own
            return sum(_codex_messages(p) for p in plain) if plain else None
        if agent == "agy" and found.home is not None:
            from openprogram.state.store.session.external_import import antigravity as _ag
            transcript = found.home / "brain" / sid / _ag.TRANSCRIPT
            return _agy_messages(transcript) if transcript.is_file() else None
    except OSError:
        return None
    return None


def _claude_messages(path: Path) -> int:
    from .claude_code import _prompt_text
    count, replies = 0, set()
    with open(path, "rb") as fh:
        for line in fh:
            if b'"user"' not in line and b'"assistant"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("isSidechain") or d.get("isMeta"):
                continue
            message = d.get("message") if isinstance(d.get("message"), dict) else {}
            if d.get("type") == "user" and d.get("toolUseResult") is None and _prompt_text(message):
                count += 1
            elif d.get("type") == "assistant" and isinstance(message.get("content"), list) and any(
                    isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip()
                    for b in message["content"]):
                replies.add(message.get("id") or d.get("uuid"))
    return count + len(replies)


def _codex_messages(path: Path) -> int:
    from openprogram.state.store.session.external_import.codex import open_rollout
    count = 0
    with open_rollout(path) as fh:
        for line in fh:
            if '"message"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            p = d.get("payload") if isinstance(d, dict) else None
            if d.get("type") != "response_item" or not isinstance(p, dict) or p.get("type") != "message":
                continue
            text = "".join(str(part.get("text") or "") for part in p.get("content") or [] if isinstance(part, dict))
            if p.get("role") == "assistant" and text.strip():
                count += 1
            elif p.get("role") == "user" and text.strip() and not text.lstrip().startswith(("<", "# AGENTS.md")):
                count += 1
    return count


def _agy_messages(path: Path) -> int:
    from openprogram.state.store.session.external_import import antigravity as _ag
    order, steps = _ag._read_steps(path)
    count = 0
    for index in order:
        step = steps[index]
        if step.get("type") == "USER_INPUT" and step.get("source") == "USER_EXPLICIT" \
                and _ag.request_text(step.get("content")):
            count += 1
        elif step.get("source") == "MODEL" and step.get("type") == "PLANNER_RESPONSE" and step.get("content"):
            count += 1
    return count
