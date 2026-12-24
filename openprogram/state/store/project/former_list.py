"""The one list of projects of an earlier version becomes a ``project.json`` for each.

``projects.json`` held every project with the ids of its conversations. Each of
those names its project itself now, so the ids are only read while conversations
are converted (``record/old_form.named``). Until :func:`convert_projects` is
through, :mod:`.registry` reads a project that has no file yet from the list, so
nobody waits for it; the first change of a project finishes it before. After a
kill it goes on: the old file moves away when every project has its own. One that
cannot be read stays where it is, and so does one that is no list.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import read_json_or_none, replace_file, sync_directory, write_json_atomic
from openprogram.state.store.record.old_form import project_lists, read_json, there

_log = logging.getLogger(__name__)

Row = dict[str, Any]
FILE = "project.json"
#: What was under way when conversations moved with their project. Now there is nothing to finish.
_MOVING = {"migrating", "error", "pending"}

_known: tuple[str, tuple[int, ...], dict[str, Row] | None] | None = None


def former_rows(folder: Path) -> dict[str, Row]:
    """The projects of the old list in ``folder``, by id; nothing, after one stat, when there is none. Shared: change a copy.

    When the list is there and cannot be read it raises ``OSError``.
    """
    return _former_rows(folder) or {}


def _former_rows(folder: Path) -> dict[str, Row] | None:
    """``None`` when there is no list, or no list in the file."""
    global _known
    path = folder / "projects.json"
    info = there(path)
    if info is None:
        return None
    identity = (info.st_ino, info.st_size, info.st_mtime_ns)
    if _known is None or _known[:2] != (str(path), identity):
        _known = (str(path), identity, _rows(path))
    return _known[2]


def _rows(path: Path) -> dict[str, Row] | None:
    found = read_json(path)
    if not isinstance(found, dict):
        if there(path) is not None:     # else another process has just finished it
            _log.error("%s is no list of projects. It stays where it is, and none is made from it", path)
        return None
    rows = {}
    for id, facts in found.items():
        if not id or not isinstance(facts, dict) or os.path.basename(id) != id or id[0] == ".":
            continue
        rows[id] = {key: value for key, value in facts.items() if key not in ("session_ids", "migration_error")} | {"id": id}
        if rows[id].get("location_state") in _MOVING:
            rows[id]["location_state"] = "available"
    return rows


def convert_projects(state: str | os.PathLike[str]) -> int:
    """Write the file of each project the old list names; how many. One stat when there is no old list."""
    from . import registry

    old, kept = project_lists(Path(state))
    if not old.exists():
        return 0
    with registry.locked(old.parent):
        return finish(old, kept)


def finish(old: Path, kept: Path) -> int:
    """:func:`convert_projects`, inside the lock of the projects. The list moves only when it was read."""
    rows = _former_rows(old.parent)
    if rows is None:
        return 0
    made = 0
    for id, facts in rows.items():
        target = old.parent / id / FILE
        if read_json_or_none(target) is None:       # a power cut can leave one that is empty
            write_json_atomic(target, facts, ensure_ascii=False)
            made += 1
    # The disk is asked once they are all written.
    for id in rows:
        with open(old.parent / id / FILE, "r+b") as handle:
            os.fsync(handle.fileno())
        sync_directory(old.parent / id)
    try:
        kept.parent.mkdir(exist_ok=True)
        replace_file(old, kept)
        sync_directory(old.parent)
    except FileNotFoundError:
        pass    # another process was faster
    return made


__all__ = ["convert_projects", "finish", "former_rows"]
