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
from .retention import append_change, expire_if_due, read_changes, read_running
from .store import (
    FIRST_SECONDS, LOCK_SECONDS_AFTER, Change, Changes, NoSnapshot, ProjectSnapshots, Snapshot, _write_json, open_store, stores_folder,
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


def mode() -> str:
    """``snapshots``, ``compare`` (the scan runs too, and differences are logged) or ``scan``."""
    from openprogram.state.user.config import read_config_value

    value = (read_config_value("execution") or {}).get("file_snapshots")
    return value if value in (COMPARE, SCAN) else SNAPSHOTS


def take(folder: str | Path, session_id: str, turn_id: str, *, wait: float | None = None, tool: str = "bash") -> Point:
    """Snapshot ``folder`` for something that starts now; raises :class:`NoSnapshot`.

    ``wait`` is how long to wait for the first copy of the folder.
    """
    if mode() == SCAN:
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
    point = point._replace(mark=running / f"{uuid.uuid4().hex}.json")
    _live.add(point.mark.name)
    try:
        _write_mark(point)
        if point.snapshot.id not in store.taken():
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
    from openprogram.host.processes.store import process_identity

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
        except (KeyError, NoSnapshot):
            path.unlink(missing_ok=True)
            continue
        found.append(Point(
            snapshot, session_id, str(row.get("turn") or ""), float(row.get("started") or 0), path,
            str(row.get("tool") or ""), int(row.get("sequence") or 0), command=row.get("command"),
            left=bool(row.get("left"))))
    return found


def _ended(process: object) -> bool:
    from openprogram.host._platform.processes import process_started_as
    from openprogram.host.processes.store import process_identity

    try:
        pid, start = process
        return pid == os.getpid() or process_started_as(int(pid), start, process_identity) is False
    except (TypeError, ValueError):
        return True


def record(before: Point, *, tool: str | None = None, still_running: bool = False) -> Changes:
    """Snapshot the folder again and note what changed since ``before``; raises :class:`NoSnapshot`.

    When there is no snapshot afterwards, the one before is still kept with
    the change. With ``still_running`` a later :func:`left_running` gives what
    goes on, from the snapshot afterwards.
    """
    store = open_store(before.snapshot.root)
    after = None
    changes = Changes([], [], [])
    sequence = current_mutation_sequence()
    try:
        after = store.take(after=True)
        changes = _without(store.changes(before.snapshot, after), before.unsure)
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


__all__ = [
    "COMPARE", "Change", "Changes", "FIRST_SECONDS", "NoSnapshot", "Point", "ProjectSnapshots", "SCAN", "SNAPSHOTS",
    "Snapshot", "changes_of", "contents", "drop", "history", "left_running", "mode", "open_store", "record",
    "share", "take", "take_first",
]
