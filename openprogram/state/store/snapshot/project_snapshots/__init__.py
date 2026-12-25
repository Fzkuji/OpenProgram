"""Snapshots of a project folder around what an agent runs in it.

For a command, a code tool or a turn::

    before = project_snapshots.take(folder, session_id, turn_id)   # raises NoSnapshot
    ...
    changes = project_snapshots.record(before, tool="bash")

``record`` takes the snapshot afterwards, notes the change in the store and
returns what is different. ``checkpoint.helpers.prepare_bash_checkpoint`` and
``record_bash_mutations`` do both, put the changes into the records a rewind
reads, and use the scan where there is no snapshot.
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from collections.abc import Collection
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from openprogram.host._platform.filesystem import read_json_or_none
from openprogram.state.store.snapshot.checkpoint.prompt_checkpoints import current_mutation_sequence

from . import contents
from . import retention
from .repository import GitFailed
from .retention import append_change, expire_if_due, read_changes, read_running
from .store import (
    FIRST_SECONDS, LOCK_SECONDS_AFTER, Change, Changes, NoSnapshot, ProjectSnapshots, Snapshot, _write_json, known_stores,
    open_store, stores_folder,
)

_log = logging.getLogger(__name__)

#: The values of the setting ``execution.file_snapshots``.
SNAPSHOTS, COMPARE, SCAN = "snapshots", "compare", "scan"
_LISTED_PATHS = 200


class Point(NamedTuple):
    """A snapshot taken for a conversation, and what runs since."""

    snapshot: Snapshot
    session_id: str
    turn_id: str
    started: float
    mark: Path
    tool: str = "bash"
    #: The workspace's mutation sequence just before the snapshot.
    sequence: int = 0
    #: Paths the snapshot may hold as they were after the start.
    unsure: frozenset[str] = frozenset()
    #: The command session that was left running, if that is what it is.
    command: str | None = None
    #: Whether it was left running, and not ended with its process.
    left: bool = False

    @property
    def root(self) -> str:
        return self.snapshot.root


#: The marks of what this process runs now.
_live: set[str] = set()
#: The snapshots each conversation took in this process, by store: not each is named by a change.
_own: dict[str, dict[str, set[str]]] = {}
#: The private conversations that ended here, with the folder of the stores: what still ran for one records nothing.
_forgotten: set[tuple[str, str]] = set()


def mode() -> str:
    """``snapshots``, ``compare`` (the scan runs too, and differences are logged) or ``scan``."""
    from openprogram.state.user.config import read_config_value

    value = (read_config_value("execution") or {}).get("file_snapshots")
    return value if value in (COMPARE, SCAN) else SNAPSHOTS


def take(folder: str | Path, session_id: str, turn_id: str, *, wait: float | None = None, tool: str = "bash") -> Point:
    """Snapshot ``folder`` for something that starts now; raises :class:`NoSnapshot`.

    ``wait`` is how long to wait for the first copy of the folder.
    """
    if mode() == SCAN or _is_forgotten(session_id):
        raise NoSnapshot("off")
    started, sequence = time.time(), current_mutation_sequence()
    store = open_store(folder)
    snapshot = store.take() if wait is None else store.take(wait)
    return _marked(store, Point(snapshot, session_id, turn_id, started, Path(), tool, sequence))


def take_first(folder: str | Path, session_id: str, turn_id: str, *, before: float, sequence: int, tool: str) -> Point:
    """Wait for the first copy and take it for something that started at ``before`` (:func:`time.monotonic`)."""
    started = time.time() - (time.monotonic() - before)
    store = open_store(folder)
    snapshot, unsure = store.first_copy(before)
    return _marked(store, Point(snapshot, session_id, turn_id, started, Path(), tool, sequence, unsure))


def share(point: Point, tool: str) -> Point:
    """The same snapshot for something else that starts now."""
    return _marked(open_store(point.snapshot.root), point._replace(tool=tool))


def _marked(store: ProjectSnapshots, point: Point) -> Point:
    """``point`` with a mark in the store: the snapshot stays, and what changes is recorded if this process ends."""
    running = store.folder / "running"
    running.mkdir(exist_ok=True)
    _own.setdefault(point.session_id, {}).setdefault(store.name, set()).add(point.snapshot.id)
    point = point._replace(mark=running / f"{uuid.uuid4().hex}.json")
    _live.add(point.mark.name)
    try:
        _write_mark(point)
        if point.snapshot.id not in store.taken() or _is_forgotten(point.session_id):
            raise NoSnapshot("expired")  # Between the snapshot and its mark.
    except BaseException:
        drop(point)
        raise
    return point


def _write_mark(point: Point) -> None:
    _write_json(point.mark, {
        "session": point.session_id, "turn": point.turn_id, "tool": point.tool, "sequence": point.sequence,
        "started": point.started, "before": point.snapshot.id, "left": point.left, "command": point.command,
        "process": [os.getpid(), _own_start()],
    })


@lru_cache(maxsize=1)
def _own_start() -> str | None:
    from openprogram.host._platform.processes import process_identity

    return process_identity(os.getpid())


def drop(point: Point) -> None:
    """Forget a snapshot after which nothing is to be recorded."""
    point.mark.unlink(missing_ok=True)
    _live.discard(point.mark.name)


def left_running(session_id: str) -> list[Point]:
    """What was left running in a conversation, or was running when its process ended.

    Every turn asks this, so what is due expires too, also once snapshots are switched off.
    """
    if stores_folder().is_dir():
        expire_if_due()
    found = []
    for path in stores_folder().glob("*/running/*.json"):
        row = read_json_or_none(path)
        if not isinstance(row, dict) or row.get("session") != session_id or path.name in _live or not (
                row.get("left") or _ended(row.get("process"))):
            continue
        try:
            store = open_store((read_json_or_none(path.parents[1] / "folder.json") or {})["root"])
            if store.folder != path.parents[1]:
                raise NoSnapshot("no_folder")
            snapshot = store.load(str(row.get("before")))
        except (KeyError, NoSnapshot) as reason:
            if isinstance(reason, NoSnapshot) and reason.reason in ("no_git", "failed"):
                # Git may answer the next time. Until then the mark says that something is not recorded.
                _log.warning("what was left running in %s is not looked at yet: %s", path.parents[1], reason)
            else:
                path.unlink(missing_ok=True)
            continue
        found.append(Point(
            snapshot, session_id, str(row.get("turn") or ""), float(row.get("started") or 0), path,
            str(row.get("tool") or ""), int(row.get("sequence") or 0), command=row.get("command"),
            left=bool(row.get("left"))))
    return found


def _ended(process: object, *, own_ended: bool = True) -> bool:
    """Whether a process that took a snapshot ended. This one counts as ended for what is not in :data:`_live`."""
    from openprogram.host._platform.processes import process_identity, process_started_as

    try:
        pid, start = process
        if pid == os.getpid() and own_ended:
            return True
        return process_started_as(int(pid), start, process_identity) is False
    except (TypeError, ValueError):
        return True


def record(before: Point, *, tool: str | None = None, still_running: bool = False) -> Changes:
    """Snapshot the folder again and note what changed since ``before``; raises :class:`NoSnapshot`.

    When there is no snapshot afterwards, the one before is still kept with
    the change. With ``still_running`` a later :func:`left_running` gives what
    goes on, from the snapshot afterwards.
    """
    if _is_forgotten(before.session_id):
        drop(before)
        return Changes([], [], [])
    store = open_store(before.snapshot.root)
    after = None
    changes = Changes([], [], [])
    sequence = current_mutation_sequence()
    try:
        after = store.take(after=True)
        _own.setdefault(before.session_id, {}).setdefault(store.name, set()).add(after.id)
        changes = _without(store.changes(before.snapshot, after), before.unsure)
        changes = changes._replace(moved_in=store.moved_in(before.snapshot, after, changes, int(before.started * 10**9)))
    finally:
        ended = time.time()
        try:
            with store.locked(LOCK_SECONDS_AFTER):
                changes = changes._replace(beside=_beside(store, before))
                if still_running:
                    going_on = before._replace(left=True)
                    _write_mark(going_on if after is None else going_on._replace(
                        snapshot=after, started=ended, sequence=sequence))
                else:
                    before.mark.unlink(missing_ok=True)
                if after is None or changes.files or changes.unsaved or changes.empty_folders:
                    row = {
                        "id": uuid.uuid4().hex, "session": before.session_id, "turn": before.turn_id,
                        "tool": tool or before.tool, "started": before.started, "ended": ended,
                        "before": before.snapshot.id, "after": after.id if after else None, "files": len(changes.files),
                        "unsaved": changes.unsaved[:_LISTED_PATHS], "beside": changes.beside,
                        "still_running": still_running, **({"unsure": sorted(before.unsure)} if before.unsure else {}),
                    }
                    append_change(store.folder, row)
        except (NoSnapshot, OSError):
            _log.warning("the change in %s is not listed", store.root, exc_info=True)
        _live.discard(before.mark.name)
    expire_if_due(store)
    return changes


def _without(changes: Changes, paths: Collection[str]) -> Changes:
    if not paths:
        return changes
    return changes._replace(files=[change for change in changes.files if change.path not in paths],
                            unsaved=[path for path in changes.unsaved if path not in paths])


def _beside(store: ProjectSnapshots, before: Point) -> tuple[str, ...]:
    """The other conversations in which something ran in this folder at the same time."""
    found = {str(row.get("session")) for row in read_changes(store.folder)[-_LISTED_PATHS:]
             if float(row.get("ended") or 0) >= before.started}
    found |= {str(row.get("session")) for row in read_running(store.folder)}
    return tuple(sorted(found - {before.session_id, "None"}))


def history(folder: str | Path) -> list[dict]:
    """The recorded changes in a folder, oldest first: ``id``, ``session``, ``turn``, ``tool``, ``started``,
    ``ended``, the snapshots ``before`` and ``after``, how many ``files``, ``unsaved`` and ``beside``."""
    return read_changes(open_store(folder).folder)


def changes_of(folder: str | Path, row: dict) -> Changes:
    """The files of one row of :func:`history`; raises :class:`NoSnapshot` once it expired."""
    store = open_store(folder)
    if not row.get("after"):
        raise NoSnapshot("failed", "there is no snapshot after this change")
    return _without(store.changes(store.load(row["before"]), store.load(row["after"])), row.get("unsure") or ())


def _is_forgotten(session_id: str) -> bool:
    return (str(stores_folder()), session_id) in _forgotten


def forget(session_id: str) -> None:
    """Remove what names a private conversation that ended, and the contents only its snapshots hold.

    Git copies what stays, so this can take a minute in a large project. What
    fails, or is cut off, is made up for when the stores are gone over next.
    """
    base = stores_folder()
    _forgotten.add((str(base), session_id))
    own = _own.pop(session_id, {})
    due = [store for store in retention.stores(base) if store.complete() and (
        store.name in own or retention.is_named(store, session_id))]
    for store in due:
        retention.to_forget(store, session_id)
    for store in due:
        try:
            retention.forget(store, session_id, own.get(store.name, ()))
        except (GitFailed, NoSnapshot, OSError):
            _log.warning("the snapshots of %s still name a private conversation", store.root, exc_info=True)
            (base / retention.STAMP).unlink(missing_ok=True)


def usage() -> list[dict]:
    """The projects with snapshots, largest first, and those refused since the Worker started.

    Each has ``id``, ``folder``, the ``bytes`` used, the number of ``turns``
    with recorded changes, when the ``last`` snapshot was taken, the large
    ignored folders that are ``left_out`` and why there are no snapshots for
    now (``refused``, a ``NoSnapshot.reason``).
    """
    rows = {}
    for store in retention.stores(stores_folder()):
        rows[store.name] = {
            "id": store.name, "folder": store.root, "bytes": store.stored.size(),
            "turns": len({(row.get("session"), row.get("turn")) for row in read_changes(store.folder)}),
            "last": max(store.taken().values(), default=None), "refused": store.refused,
            "left_out": sorted(store.left_out()),
        }
    for store in known_stores():
        if store.refused and store.name not in rows:
            rows[store.name] = {"id": store.name, "folder": store.root, "bytes": 0, "turns": 0, "last": None,
                                "refused": store.refused, "left_out": []}
    return sorted(rows.values(), key=lambda row: (-row["bytes"], row["folder"]))


def delete(id: str) -> bool:
    """Delete the snapshots of a row of :func:`usage`; ``False`` while a command or an agent that needs them runs.

    Raises ``KeyError`` when there are none, and :class:`NoSnapshot` while the store is in use.
    """
    from openprogram.state.facts import host

    def is_live(row: dict) -> bool:
        if row.get("left"):
            return host.command_runs(row["command"]) if row.get("command") else False
        return not _ended(row.get("process"), own_ended=False)

    for store in retention.stores(stores_folder()):
        if store.name == id:
            return retention.delete(store, is_live)
    raise KeyError(id)


__all__ = [
    "COMPARE", "Change", "Changes", "FIRST_SECONDS", "NoSnapshot", "Point", "ProjectSnapshots", "SCAN", "SNAPSHOTS",
    "Snapshot", "changes_of", "contents", "delete", "drop", "forget", "history", "left_running", "mode", "open_store",
    "record", "share", "take", "take_first", "usage",
]
