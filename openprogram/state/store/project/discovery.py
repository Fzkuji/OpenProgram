"""Bounded cross-platform project lookup on startup and explicit access."""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from . import identity, project_store as projects
from .location import reconcile_registered_projects

_log = logging.getLogger(__name__)
_SKIP = {"node_modules", "vendor", "venv", "build", "dist", "target", "__pycache__"}
#: Windows' own folders on every drive, in lower case: users may not read the
#: first, and a project in the second is deleted.
_OF_THE_DRIVE = {"system volume information", "$recycle.bin"}
#: The attributes ``hidden`` and ``system``, which Windows gives its own folders together.
_HIDDEN_SYSTEM = 0x2 | 0x4

#: Directory entries, files included, read under one registered parent. One
#: large folder leaves only its own parent unsearched, not every other.
MAX_ENTRIES = 40_000
#: Seconds for all parents together; those not reached count as unsearched.
WALK_SECONDS = 10.0
#: How long a project that was not found is not looked for again while the
#: parents stay as they were; after a walk that failed, and how often parents
#: other than the project's own are looked at.
MISS_SECONDS, FAILED_SECONDS, RECHECK_SECONDS = 3600.0, 60.0, 10.0


def walk_markers(parents: list[str], max_entries: int = MAX_ENTRIES,
                 seconds: float = WALK_SECONDS) -> dict[str, Any]:
    """The marked folders under ``parents``, at most three levels down.

    ``found`` holds each marker's folders, ``roots`` the time of the last
    change of every folder searched and whether it was read completely, and
    ``parents`` the folder searched for each one asked about: a parent that is
    gone stands for its nearest ancestor that exists. A symbolic link and the
    home folder or one above it are not searched, and symbolic links, hidden
    and dependency folders and Windows' own are never entered.
    """
    until = time.monotonic() + seconds
    home = Path.home().resolve()
    searched: dict[str, str] = {}
    for item in dict.fromkeys(parents):
        root = Path(item).expanduser()
        if root.is_symlink():
            continue
        root = root.resolve()
        while not root.is_dir() and root.parent != root:
            root = root.parent
        if root != home and root not in home.parents and root.is_dir():
            searched[item] = str(root)
    folders: dict[Path, _Folder | None] = {}
    found: dict[str, set[str]] = {}
    roots = {root: [_changed(root), _walk_root(Path(root), max_entries, until, folders, found)]
             for root in dict.fromkeys(searched.values())}
    return {"found": {marker: sorted(places) for marker, places in found.items()},
            "roots": roots, "parents": searched}


@dataclass
class _Folder:
    entries: int = 0
    marker: str = ""
    inside: list[Path] = field(default_factory=list)


def _walk_root(root: Path, max_entries: int, until: float, folders: dict[Path, _Folder | None],
               found: dict[str, set[str]]) -> bool:
    """Add the markers under ``root`` to ``found``; whether everything was read.

    ``folders`` keeps what was read for a root inside another one."""
    level, entries, complete = [root], 0, True
    for depth in range(4):
        below: list[Path] = []
        for folder in level:
            if entries > max_entries or time.monotonic() >= until:
                return False
            if folder in folders:
                seen = folders[folder]
            elif depth == 3:
                seen = _Folder(marker=identity.read_marker(folder))  # not listed, so not kept
            else:
                seen = folders[folder] = _read_folder(folder, max_entries)
            if seen is None:
                complete = False
                continue
            entries += seen.entries
            if seen.marker:
                found.setdefault(seen.marker, set()).add(str(folder))
            below += seen.inside
        level = below
    return complete and entries <= max_entries


def _read_folder(folder: Path, max_entries: int) -> _Folder | None:
    """None for a folder that cannot be read or holds too much to be read."""
    seen, marked = _Folder(), False
    try:
        with os.scandir(folder) as children:
            for child in children:
                seen.entries += 1
                if seen.entries > max_entries:
                    return None
                if child.name == ".openprogram":
                    marked = True
                if child.name.startswith(".") or child.name in _SKIP:
                    continue
                if child.is_dir(follow_symlinks=False) and not _is_windows_own(child):
                    seen.inside.append(Path(child.path))
    except OSError:
        return None
    # Only a folder that has the metadata directory can carry a marker.
    if marked:
        seen.marker = identity.read_marker(folder)
    return seen


def _is_windows_own(folder: os.DirEntry) -> bool:
    if folder.name.lower() in _OF_THE_DRIVE:
        return True
    # The listing of the parent holds the attributes, so nothing is opened.
    return os.name == "nt" and folder.stat(
        follow_symlinks=False).st_file_attributes & _HIDDEN_SYSTEM == _HIDDEN_SYSTEM


def _changed(folder: str) -> int:
    try:
        return os.stat(folder).st_mtime_ns
    except OSError:
        return 0


_walk_elsewhere: Callable[[list[str], int, float], dict[str, Any]] | None = None


def use_walk(walk: Callable[[list[str], int, float], dict[str, Any]] | None) -> None:
    """Have ``walk`` answer for :func:`walk_markers`: the Worker hands down its
    Utility host here, because the walk reads thousands of folders."""
    global _walk_elsewhere
    _walk_elsewhere = walk


@dataclass
class _Walk:
    """One answer of :func:`walk_markers`, and who was looked for in it."""

    asked_parents: frozenset[str]
    found: dict[str, list[str]] = field(default_factory=dict)
    roots: dict[str, list] = field(default_factory=dict)
    parents: dict[str, str] = field(default_factory=dict)
    failed: bool = False
    at: float = field(default_factory=time.monotonic)
    checked_at: float = field(default_factory=time.monotonic)
    asked: set[str] = field(default_factory=set)

    def folder_for(self, marker: str, parent: str) -> Path | None:
        """The one folder with this marker, when the search that matters for the
        project was complete: under its own parent, or everywhere when that one is
        not searched."""
        matches = self.found.get(marker) or ()
        own = self.parents.get(parent)
        relevant = [self.roots[own]] if own else self.roots.values()
        if len(matches) != 1 or not all(complete for _, complete in relevant):
            return None
        return Path(matches[0])

    def still_answers(self, marker: str, parent: str, parents: frozenset[str]) -> bool:
        """Whether a project this was asked for already need not be looked for again."""
        now = time.monotonic()
        if marker not in self.asked or parents != self.asked_parents \
                or now - self.at >= (FAILED_SECONDS if self.failed else MISS_SECONDS):
            return False
        own = self.parents.get(parent)
        look_at = [own] if own else []
        if now - self.checked_at >= RECHECK_SECONDS:
            look_at = list(self.roots)
        if any(_changed(root) != self.roots[root][0] for root in look_at):
            return False
        if len(look_at) == len(self.roots):
            self.checked_at = now
        folder = self.folder_for(marker, parent)  # found before, and not taken up then
        return folder is None or identity.read_marker(folder) == marker


_last_walk: _Walk | None = None
_last_walk_lock = threading.Lock()


class MarkerScan:
    """One bounded walk for project markers, shared by every lookup.

    The walk does not depend on which project is looked for, so a pass over
    many missing projects walks once and each of them is one dictionary
    lookup. It runs at the first lookup, never when nothing is missing, and
    not again for :data:`MISS_SECONDS` for a project it was asked for before.
    ``max_directories`` is the entries read under each root.
    """

    def __init__(self, roots: Iterable[str | Path] | None = None, max_directories: int | None = None):
        self._roots = roots
        self._max = MAX_ENTRIES if max_directories is None else max_directories
        self._parents: frozenset[str] | None = None
        self._result: _Walk | None = None

    def folder_for(self, directory_identity: str, parent: Path) -> Path | None:
        """The one folder carrying this marker, or no match. ``parent`` is where the
        project's folder was."""
        if self._max < 1:
            return None
        global _last_walk
        if self._parents is None:
            self._parents = frozenset(self._registered() if self._roots is None else map(str, self._roots))
        remembered = self._roots is None and self._max == MAX_ENTRIES
        if self._result is None:
            with _last_walk_lock:
                known = _last_walk if remembered else None
                if known is not None and known.still_answers(directory_identity, str(parent), self._parents):
                    return known.folder_for(directory_identity, str(parent))
            self._result = self._walk()
            if remembered:
                with _last_walk_lock:
                    if _last_walk is not None and _last_walk.asked_parents == self._parents:
                        self._result.asked |= _last_walk.asked  # this walk was for them too
                    _last_walk = self._result
        with _last_walk_lock:
            self._result.asked.add(directory_identity)
        return self._result.folder_for(directory_identity, str(parent))

    @staticmethod
    def _registered() -> set[str]:
        return {str(Path(p.path).expanduser().parent) for p in projects.list_projects()
                if not p.is_default and p.path and projects.folder_is_here(p)}

    def _walk(self) -> _Walk:
        walk = _walk_elsewhere or walk_markers
        try:
            answer = walk(sorted(self._parents), self._max, WALK_SECONDS)
        except Exception:  # noqa: BLE001 - the projects stay missing until a later walk
            _log.warning("project folders were not searched", exc_info=True)
            return _Walk(self._parents, failed=True)
        return _Walk(self._parents, answer["found"], answer["roots"], answer["parents"])


def find_project_folder(project, *, scan: MarkerScan) -> Path | None:
    """Return one marker match in a completed bounded search, or no match."""
    if not identity.is_portable(project):
        return None
    return scan.folder_for(project.directory_identity, Path(project.path).expanduser().parent)


async def run_discovery(stop: asyncio.Event, notify) -> None:
    """Startup reconciliation; later access checks run at their public entry."""
    try:
        moved = await asyncio.to_thread(reconcile_registered_projects)
        if moved:
            notify()
    except Exception:
        _log.exception("Project location reconciliation failed")
    await stop.wait()
