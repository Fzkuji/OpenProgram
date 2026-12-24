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

#: The process that holds a Windows console; a child of the first program in it.
_CONSOLE_HOST = re.compile(r"\\conhost\.exe\b", re.IGNORECASE)

#: In the command line of Git Bash and of PowerShell in place of the command, which
#: ``host/_platform/terminal.py`` hands them in this environment variable.
_COMMAND_ELSEWHERE = "OPENPROGRAM_INTERNAL_SHELL_COMMAND"

#: How ps names a process that ended and was not reaped: "(sh)", "[sh] <defunct>".
_ENDED = re.compile(r"^\(.*\)$|<defunct>$|^$")


@dataclass(frozen=True)
class UnlistedCommand:
    supervisor_pid: int
    #: The leader of the command's process group; the supervisor when it has none.
    leader_pid: int
    #: What it runs; empty when no process shows it.
    command: str


def _program_of(pid: int, shown: str, children: dict[int, list[tuple[int, str]]]) -> str:
    """The first program a Windows shell runs, for a shell whose command line does not hold the command.

    Git Bash's own programs, such as ``sleep``, are not listed as its children, so there may be none.
    """
    if _COMMAND_ELSEWHERE not in shown:
        return shown
    # Taken out, because a process can have the number its ended parent had.
    for child, text in children.pop(pid, ()):
        if not _CONSOLE_HOST.search(text) and (found := _program_of(child, text, children)):
            return found
    return ""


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
            # Windows quotes a path with a space in it.
            if (Path(match["store"].strip('"')).resolve() != store.path
                    or store.get(match["id"]) is not None):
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
        below = [item for item in children.get(pid, ()) if not _CONSOLE_HOST.search(item[1])]
        if match.re is _SUPERVISOR and any(
                match["id"] in text and _SUPERVISOR.search(text.rstrip()) for _, text in below):
            continue  # a virtual environment's python.exe; the supervisor is its child
        leader, shown = (below or [(pid, "")])[0]
        # The command's shell leads its group and stays there, ended but not
        # reaped, while its children run; with a terminal, and in a supervisor
        # of an earlier version, the leader is group_guard.py. In both cases
        # what runs is the rest of the group.
        if os.name == "posix" and ("group_guard.py" in shown or _ENDED.search(shown)):
            shown = next((text for other, _, text in rows if other != leader and _group(other) == leader), "")
        if not shown and match.re is _HOST:
            # Nothing runs: a host whose supervisors all just ended looks the
            # same, and so does a command that did.
            continue
        found.append(UnlistedCommand(pid, leader, _program_of(leader, shown, children)))
    return found


__all__ = ["UnlistedCommand", "unlisted_commands"]
