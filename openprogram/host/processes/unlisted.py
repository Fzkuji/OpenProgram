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
import time

from .store import ACTIVE

#: A supervisor started on its own names its record.
_SUPERVISOR = re.compile(r" -m openprogram\.host\.processes\.supervisor (?P<store>.+) (?P<id>[0-9a-f]{32})$")

#: A forked one has the command line of the host, and so has the host.
_HOST = re.compile(r" -m openprogram\.host\.processes\.command_host (?P<store>.+) \d+$")

#: A supervisor names itself in its record, and ends after its command, well
#: within this time.
_RECENT_SECONDS = 30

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


def _recorded_supervisors(store) -> set[int] | None:
    """The supervisors the records name, read after the process table, so with
    those that ended just now. ``None`` while a command starts: its supervisor
    has not said its pid yet."""
    recent = time.time() - _RECENT_SECONDS
    records = [record for record in store.list()
               if record["status"] in ACTIVE or (record["ended_at"] or 0) > recent]
    if any(record["supervisor_pid"] is None and record["status"] in ACTIVE and record["started_at"] > recent
           for record in records):
        return None
    return {record["supervisor_pid"] for record in records}


def unlisted_commands(store, table=None) -> list[UnlistedCommand]:
    """The commands whose supervisor serves ``store`` without a record in it."""
    from openprogram.host._platform.processes import process_table

    rows = process_table() if table is None else table
    children: dict[int, list[tuple[int, str]]] = {}
    for pid, parent, command in rows:
        children.setdefault(parent, []).append((pid, command))
    found = []
    recorded: set[int] | None = None
    for pid, _parent, command in rows:
        if (match := _SUPERVISOR.search(command.rstrip())) is not None:
            if Path(match["store"]).resolve() != store.path or store.get(match["id"]) is not None:
                continue
        elif (match := _HOST.search(command.rstrip())) is not None:
            # The host's children are supervisors; a supervisor's is its command.
            below = [text for _, text in children.get(pid, ())]
            if (Path(match["store"]).resolve() != store.path or not below
                    or any(_HOST.search(text.rstrip()) for text in below)):
                continue
            if recorded is None:
                recorded = _recorded_supervisors(store)
            if recorded is None or pid in recorded:
                continue
        else:
            continue
        leader, shown = (children.get(pid) or [(pid, "")])[0]
        # The command's shell leads its group and stays there, ended but not
        # reaped, while its children run; with a terminal, and in a supervisor
        # of an earlier version, the leader is group_guard.py. In both cases
        # what runs is the rest of the group.
        if "group_guard.py" in shown or _ENDED.search(shown):
            shown = next((text for other, _, text in rows if other != leader and _group(other) == leader), "")
        if not shown and match.re is _HOST:
            # Nothing runs: a host whose supervisors all just ended looks the
            # same, and so does a command that did.
            continue
        found.append(UnlistedCommand(pid, leader, shown))
    return found


__all__ = ["UnlistedCommand", "unlisted_commands"]
