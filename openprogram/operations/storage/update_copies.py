"""The data as it was before an update that rewrites it, and before ``openprogram versions restore-data``.

An update writes ``backups/pre-switch-<update>``, a restore ``backups/before-restore-<time>``. The newest of them stays.
The others go once the version that came with it has run for two days: nobody goes back past it then.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from openprogram.host._platform.disk_space import bytes_below
from openprogram.host._platform.filesystem import read_json_or_none, replace_file

_log = logging.getLogger(__name__)

#: How long the new version has to run.
PROVEN_SECONDS = 2 * 86400
_UPDATE = "pre-switch-"
_KINDS = {_UPDATE: "update", "before-restore-": "restore"}
#: A copy whose deletion began: with a part of its files it must not be restored.
_DELETED = ".deleted-"


def _state() -> Path:
    from openprogram.state.paths import get_state_dir

    return Path(get_state_dir())


def _folder(state: Path) -> Path:
    return state / "backups"


def listed() -> list[dict[str, Any]]:
    """``name``, ``kind`` (``update`` or ``restore``) and ``created_at`` of each copy, newest first."""
    rows = []
    for prefix, kind in _KINDS.items():
        for path in _folder(_state()).glob(f"{prefix}*"):
            if path.is_dir() and not path.is_symlink():
                rows.append({"name": path.name, "kind": kind, "created_at": _made_at(path)})
    return sorted(rows, key=lambda row: row["created_at"], reverse=True)


def _made_at(path: Path) -> float:
    """A look into a database of the copy makes files beside it and so changes the date of the folder, never that of the database."""
    try:
        return datetime.strptime(path.name, "before-restore-%Y%m%dT%H%M%S%z").timestamp()
    except ValueError:
        return max((database.stat().st_mtime for database in path.glob("*.db")), default=path.stat().st_mtime)


def delete(name: str) -> tuple[int, bool]:
    """Delete one copy: the bytes freed, and whether all of it is gone. ``KeyError`` when there is none of that name."""
    from openprogram.operations.self_update.versions.removal import remove_tree

    if name not in {row["name"] for row in listed()}:
        raise KeyError(name)
    path = _folder(_state()) / name
    size, away = bytes_below(path), path.with_name(_DELETED + name)
    replace_file(path, away)
    remove_tree(away)
    left = bytes_below(away) if os.path.lexists(away) else 0
    return max(0, size - left), not os.path.lexists(away)


def _ran_well(copy: dict[str, Any], state: Path, now: float) -> bool:
    if now - copy["created_at"] < PROVEN_SECONDS:
        return False
    if copy["kind"] != "update":
        return True
    # The record of an update is deleted some time after it succeeded.
    record = read_json_or_none(state / "self-updates" / copy["name"].removeprefix(_UPDATE) / "state.json")
    return not isinstance(record, dict) or record.get("phase") == "succeeded"


def remove_older(now: float | None = None) -> int:
    """Delete all but the newest copy once its version has run well; how many. For the Worker's daily pass."""
    from openprogram.operations.self_update.versions.removal import remove_tree

    state = _state()
    for unfinished in _folder(state).glob(f"{_DELETED}*"):
        remove_tree(unfinished)
    copies, removed = listed(), 0
    if len(copies) < 2 or not _ran_well(copies[0], state, time.time() if now is None else now):
        return 0
    for copy in copies[1:]:
        try:
            delete(copy["name"])
            removed += 1
        except OSError:
            _log.info("%s stays for now: it is in use", copy["name"])
    return removed


__all__ = ["PROVEN_SECONDS", "delete", "listed", "remove_older"]
