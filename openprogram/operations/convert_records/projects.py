"""The one list of projects becomes a ``project.json`` for each.

``projects.json`` held every project with the ids of its conversations. Each of
those names its project itself now, so the ids are only read while conversations
are converted (:func:`named`). The Worker calls :func:`convert_projects` before
anybody asks for a project. After a kill it goes on: the old file moves away
when every project has its own.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import read_json_or_none, replace_file, sync_directory, write_json_atomic
from openprogram.state.store.project import registry
from openprogram.state.store.record.removal import FORMER

from .places import PROJECTS

_LIST = "projects.json"
#: What was under way when conversations moved with their project. Now there is nothing to finish.
_MOVING = {"migrating", "error", "pending"}


def convert_projects(state: str | os.PathLike[str]) -> int:
    """Write the file of each project the old list names; how many. One stat when there is no old list."""
    folder = Path(state) / PROJECTS
    old = folder / _LIST
    if not old.exists():
        return 0
    made = 0
    with registry.changing():
        for id, found in _read(old).items():
            target = folder / id / registry.FILE
            if os.path.basename(id) != id or id[0] == "." or target.exists():
                continue
            facts = {key: value for key, value in found.items() if key not in ("session_ids", "migration_error")}
            if facts.get("location_state") in _MOVING:
                facts["location_state"] = "available"
            write_json_atomic(target, {**facts, "id": id}, ensure_ascii=False, durable=True)
            sync_directory(target.parent)
            made += 1
        kept = Path(state) / FORMER / _LIST
        kept.parent.mkdir(exist_ok=True)
        replace_file(old, kept)
        sync_directory(folder)
    return made


def named(state: str | os.PathLike[str]) -> dict[str, str]:
    """The project the old list gives each conversation. It is what counted, not the field of the conversation."""
    of: dict[str, str] = {}
    for path in (Path(state) / PROJECTS / _LIST, Path(state) / FORMER / _LIST):
        for id, found in _read(path).items():
            for session_id in found.get("session_ids") or ():
                of.setdefault(session_id, id)
    return of


def _read(path: Path) -> dict[str, dict[str, Any]]:
    found = read_json_or_none(path)
    return {id: facts for id, facts in found.items() if id and isinstance(facts, dict)} if isinstance(found, dict) else {}


__all__ = ["convert_projects", "named"]
