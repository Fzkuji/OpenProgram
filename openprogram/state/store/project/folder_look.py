"""The look through a folder of this computer for files that an agent takes instructions from.

An instruction file can stand in any folder below the one an agent works in.
OpenProgram's own loop asks about such a file when a turn reaches it, so for it the nearest ones do. An
outside agent reads it without a question, so everything it could meet is
looked for before it starts, within limits: the folders nearest to the top
first, then those that hold copies or installed packages
(``steering_places.COPIED`` and ``INSTALLED``) and hidden ones. What was not
looked at is told in :class:`Look`, for the agent to leave out or the person
to know.
"""
from __future__ import annotations

import os
import re
import time
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path, PurePath

from openprogram.state.store.project.steering_places import COPIED, INSTALLED, INSTRUCTIONS, Below

#: How many folders are looked at, and for how long: the ordinary ones, and then the others.
MAX_FOLDERS = 1500
SECONDS = 2.0
MAX_OTHER_FOLDERS = 1500
OTHER_SECONDS = 1.0
#: Of these, how many of one such folder, so that a large ``node_modules`` leaves time for the next one.
MAX_OF_ONE = 500
#: How many folders are named as not looked through; with more of them, it is the whole folder.
MAX_CUT = 40


@dataclass
class Look:
    #: The instruction files, the nearest first.
    instructions: list[Path] = field(default_factory=list)
    #: Those in installed packages.
    installed: list[Path] = field(default_factory=list)
    #: The folders of installed packages.
    packages: list[Path] = field(default_factory=list)
    #: Folders whose own ``.claude`` or ``.cursor`` the agent reads.
    configured: list[Path] = field(default_factory=list)
    #: Folders that were not looked through to the end, each with the number of levels below it that were; -1 for
    #: one that was not looked at.
    cut: dict[Path, int] = field(default_factory=dict)


def _in(here: Path, own: bool, below: Below) -> tuple[list[Path], bool, list[Path], list[Path]]:
    """``(instruction files, whether the agent has settings here, ordinary folders, others)`` of one folder."""
    held: set[str] = set()
    names = {name.lower(): name for name in (*INSTRUCTIONS, *below.names)}
    settings = {place.split("/")[0] for place, *_rest in below.places}
    configured, ordinary, others = False, [], []
    with os.scandir(here) as entries:
        for entry in entries:
            wanted = names.get(entry.name.lower())
            if wanted is not None:
                # Two systems open a file by a name written otherwise.
                if entry.name == wanted or (here / wanted).is_file():
                    held.add(wanted)
            elif entry.name == ".git" or not entry.is_dir(follow_symlinks=False):
                continue
            elif entry.name in settings:
                configured = True
                others.append(here / entry.name)
            elif entry.name in COPIED or entry.name in INSTALLED or entry.name.startswith("."):
                others.append(here / entry.name)
            else:
                ordinary.append(here / entry.name)
    # Without an AGENTS.md beside it OpenProgram reads a CLAUDE.md as one.
    read = {next(name for name in INSTRUCTIONS if name in held)} if own and held.intersection(INSTRUCTIONS) else set()
    found = [here / name for name in dict.fromkeys((*INSTRUCTIONS, *below.names)) if name in read or name in below.names and name in held]
    return found, configured, sorted(ordinary), sorted(others)


def _through(top: Path, below: Below, most: int, until: float, *, own: bool = False) -> tuple[Look, list[Path], int]:
    """Look at ``top`` and its ordinary folders, level by level; the others that were met, and how many were looked at."""
    result, others = Look(), []
    queue, looked = [(top, 0)], 0
    for here, level in queue:
        if looked >= most or looked and time.monotonic() > until:
            result.cut[top] = level - 1
            break
        looked += 1
        try:
            found, configured, ordinary, more = _in(here, own, below)
        except OSError:
            continue
        result.instructions += found
        if configured:
            result.configured.append(here)
        queue += [(place, level + 1) for place in ordinary]
        others += more
    return result, others, looked


def look(folder: Path, below: Below) -> Look:
    """Look through ``folder``. Without anything in ``below`` only for what OpenProgram reads, and only in the
    ordinary folders."""
    result, others, _looked = _through(folder, below, MAX_FOLDERS, time.monotonic() + SECONDS, own=True)
    if not (below.names or below.places):
        return result
    result.packages = [place for place in others if place.name in INSTALLED]
    copies = [place for place in others if place.name not in INSTALLED]
    until, left = time.monotonic() + OTHER_SECONDS, MAX_OTHER_FOLDERS
    # A copy can be a part of the sources; packages are looked at after all of them.
    for kind in (copies, result.packages):
        for top in kind:
            if not left or time.monotonic() > until:
                if len(result.cut) >= MAX_CUT:
                    result.cut = {folder: -1}
                    break
                if kind is copies or top.name in INSTALLED:
                    result.cut[top] = -1
                continue
            part, more, looked = _through(top, below, min(left, MAX_OF_ONE), until)
            left -= looked
            (result.installed if kind is result.packages else result.instructions).extend(part.instructions)
            result.configured += part.configured
            result.cut.update(part.cut)
            for place in more:
                (result.packages if place.name in INSTALLED and kind is copies else kind).append(place)
    return result


def _pattern(place: PurePath, rest: str) -> str:
    whole = re.sub(r"[][(){}!*?+@|\\$]", "?", place.as_posix().rstrip("/"))
    return re.sub(r"^\w:", "?:", whole) + rest    # the drive is written in either case


def everything(folder: PurePath) -> str:
    """A pattern for every instruction file of ``folder``."""
    return _pattern(folder, "/**/*.md")


def left_out(found: Look, folder: PurePath, used: Collection[PurePath] = ()) -> tuple[str, ...]:
    """Patterns for the instruction files that Claude Code is not to read (its setting ``claudeMdExcludes``):
    those of installed packages but the ones in ``used``, and those where nobody looked."""
    def package(place: PurePath) -> str:
        return next((part for part in place.relative_to(folder).parts if part in INSTALLED), "")

    agreed = {package(path) for path in used}
    patterns = [_pattern(folder, f"/**/{name}/**/*.md")
                for name in sorted({package(place) for place in found.packages} - agreed - {""})]
    patterns += [_pattern(path, "") for path in found.installed if package(path) in agreed and path not in used][:MAX_CUT]
    patterns += [_pattern(place, "/" + "*/" * (levels + 1) + "**/*.md") for place, levels in found.cut.items()
                 if not package(place) or package(place) in agreed]
    return tuple(patterns)


__all__ = ["Look", "MAX_FOLDERS", "everything", "left_out", "look"]
