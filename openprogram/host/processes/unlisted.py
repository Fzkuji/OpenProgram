"""Background commands that run while no record names them.

A supervisor stops its command when its record is deleted, but one started by
an earlier version does not: its command goes on, and no list or Stop button
reaches it. ``openprogram doctor`` names them; the user decides about each.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re

_SUPERVISOR = re.compile(r" -m openprogram\.host\.processes\.supervisor (?P<store>.+) (?P<id>[0-9a-f]{32})$")

#: How ps names a process that ended and was not reaped: "(sh)", "[sh] <defunct>".
_ENDED = re.compile(r"^\(.*\)$|<defunct>$|^$")


@dataclass(frozen=True)
class UnlistedCommand:
    supervisor_pid: int
    #: The leader of the command's process group; the supervisor when it has none.
    leader_pid: int
    command: str


def _group(pid: int) -> int | None:
    try:
        return os.getpgid(pid)
    except OSError:
        return None  # it ended since the listing


def unlisted_commands(store, table=None) -> list[UnlistedCommand]:
    """The commands whose supervisor serves ``store`` without a record in it."""
    from openprogram.host._platform.processes import process_table

    rows = process_table() if table is None else table
    children: dict[int, list[tuple[int, str]]] = {}
    for pid, parent, command in rows:
        children.setdefault(parent, []).append((pid, command))
    found = []
    for pid, _parent, command in rows:
        match = _SUPERVISOR.search(command.rstrip())
        if match is None or Path(match["store"]).resolve() != store.path or store.get(match["id"]) is not None:
            continue
        leader, shown = (children.get(pid) or [(pid, "")])[0]
        # The command's shell leads its group and stays there, ended but not
        # reaped, while its children run; with a terminal, and in a supervisor
        # of an earlier version, the leader is group_guard.py. In both cases
        # what runs is the rest of the group.
        if "group_guard.py" in shown or _ENDED.search(shown):
            shown = next((text for other, _, text in rows if other != leader and _group(other) == leader), "")
        found.append(UnlistedCommand(pid, leader, shown))
    return found


__all__ = ["UnlistedCommand", "unlisted_commands"]
