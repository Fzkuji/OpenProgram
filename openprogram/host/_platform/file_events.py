"""Changes other processes make to files, told to a topic of :mod:`changes`.

:func:`watch` keeps what to tell and returns; it never waits for the operating
system. One thread per process, the hub, does the rest:

* Registrations close together become one change of what the operating system
  is asked for (:mod:`file_event_sources`), and a folder inside one already
  followed changes nothing there. What it tells is sorted here.
* What changed between a registration and the first notice is found by looking
  once: each file's own change time says whether it moved since. So does a look
  where the system dropped notices.
* Notices are not trusted. Once a minute and after every new watcher the hub
  changes a file of its own ``PROBES`` times, each time once told of the last (a
  busy system loses some and tells of others). Unless every notice arrives within ``LATE_SECONDS``,
  the hub looks at what is watched itself, every ``LOOK_SECONDS``, and so it
  does for a folder the system tells nothing of (a network volume, a system out
  of watches). Between two looks it rests so long that all looks of the process
  together take one part in ``LOOK_REST`` of a processor.
* One notice can be lost while the others are on time, so each time its own
  file says that notices arrive the hub also looks for what was changed and not
  told; after a costly look not before ``CHECK_REST`` times that cost.
* On Windows a watch holds its folder open, and the folders above it can then be
  neither renamed nor moved. A folder of the user's own, or one inside a folder
  that OpenProgram moves itself, is registered as ``movable``: there the system
  is not asked for it, and the hub looks at it as at a folder the system tells
  nothing of. It compares the state of each file with that of the last look,
  because a copied file can have times older than the copy, and ``os.stat``
  names no other time there.
* A watcher that has told nothing at all for ``LOST_SECONDS`` is replaced, at
  most every ``RENEW_SECONDS``: the system's part may have been started again.

Where nothing called :func:`start` (the CLI, tests) registrations are only kept.
"""
from __future__ import annotations

import logging
import math
import os
import stat
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable

from . import background_passes
from .filesystem import filesystem_path, folder_identity, under

if TYPE_CHECKING:
    from .file_event_sources import Batch, Source

_log = logging.getLogger(__name__)

#: A change reaches its topic this long after its first notice, with those that follow it.
GATHER_SECONDS = 0.5
#: The system is asked once no registration came for this long, or this long after the first.
SETTLE_SECONDS, SETTLE_LIMIT_SECONDS = 0.3, 2.0
#: Folders nobody watches any more are given back after this long.
SHRINK_SECONDS = 60.0
#: So many notices of our own files in a row, this often; one is late after ``LATE_SECONDS``.
PROBES = 4
PROBE_SECONDS, LATE_PROBE_SECONDS, LATE_SECONDS = 60.0, 10.0, 1.5
#: Grace period for the initial cold-start probe round while a new process scans huge trees.
COLD_START_LATE_SECONDS = 10.0
#: A notice this late is not waited for any more.
LOST_SECONDS = 30.0
RENEW_SECONDS = 600.0
#: So many punctual rounds in a row, and notices are trusted again.
PUNCTUAL = 4
LOOK_SECONDS, LOOK_REST = 2.0, 50.0
CHECK_REST = 1000.0
#: A tree with more files is not gone through: its topic is told that anything may have changed.
LOOK_FILES = 20_000
#: The same for a ``movable`` tree, which is always looked at and rests as long as that costs.
MOVABLE_FILES = 200_000
#: Whether a watch keeps the folders above it from being renamed.
_WATCH_HOLDS_FOLDERS = os.name == "nt"
#: Not looked at in a ``movable`` tree without a ``skip`` of its own: tools write them by the thousand.
_TOOL_FOLDERS = frozenset({".git", ".venv", "__pycache__", "node_modules"})
#: As many changed keys are told one by one; more count as everything.
KEYS_LIMIT = 5_000
#: Some file systems stamp a change with the time of the last clock tick.
_CLOCK_SLACK_SECONDS = 0.0 if sys.platform == "darwin" else 0.02
_FOLDERS_LIMIT = 4096


def file_state(path: str | os.PathLike) -> tuple[int, int] | None:
    """The file's time and size; None when there is none. An empty SQLite write-ahead log is
    none: one is made and taken away each time a database nobody holds is only read."""
    try:
        found = os.stat(filesystem_path(path))
    except OSError:
        return None
    if not found.st_size and str(path).endswith("-wal"):
        return None
    return found.st_mtime_ns, found.st_size


def _changed_at(found: os.stat_result) -> float:
    # Windows has the time a file was made there, which a copy sets and its content's time does not.
    return max(found.st_mtime, found.st_ctime) if os.name == "nt" else found.st_ctime


def _state(found: os.stat_result) -> int:
    """One number for what tells one state of a file from another; a movable tree keeps one per file."""
    return hash((found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns))


def _in_tool_folder(root: str) -> Callable[[str], bool]:
    return lambda path: not _TOOL_FOLDERS.isdisjoint(path[len(root):].split(os.sep))


@dataclass(eq=False)
class Watched:
    """One registration."""

    path: str
    topic: str
    recursive: bool = False
    names: frozenset[str] | None = None
    #: What is told of a change: the key of its path, or this one whatever changed.
    key: Callable[[Path], str | None] | str | None = None
    #: The files whose state tells a change from a mere read, and that state when last told.
    contents: tuple[Path, ...] = ()
    skip: Callable[[str], bool] | None = None
    gather: float = GATHER_SECONDS
    #: The system is never asked for it; each look compares its files with the last one.
    compared: bool = False
    #: What changed after this moment (``time.time()``) may not have been told.
    since: float = field(default_factory=time.time)
    #: When to look (``time.monotonic()``).
    look_at: float = float("inf")
    #: When to look for lost notices while they arrive on time.
    check_at: float = 0.0
    #: When each key ("" for all) was told last (``time.time()``), since the last full look.
    told: dict[str, float] = field(default_factory=dict)
    #: What the last look took, in seconds of processor time.
    cost: float = 0.0
    #: How many callers hold this registration.
    holders: int = 1
    #: Whether the system tells nothing of it.
    refused: bool = False
    #: The hub has asked the system for it; the first notice of the new watcher is awaited to look.
    placed: bool = False
    unproven: bool = False

    def __post_init__(self) -> None:
        self.state: object = None
        #: The files a look found (:func:`_state`) and the folders (0), of one that is ``compared``.
        self.seen: dict[str, int] | None = None
        self.moved()
        self.folder = folder_identity(self.path)
        self.present = self._present()

    def close(self) -> None:
        """Watch it no more, once every caller that registered the same has closed it."""
        with _lock:
            self.holders -= 1
            if self.holders <= 0:
                _forget(lambda entry: entry is self)

    def keys_of(self, path: str | None) -> set[str]:
        """The keys told for ``path``, None for all that is watched here; "" is everything."""
        if isinstance(self.key, str):
            return {self.key}
        paths = [path] if path is not None else [os.path.join(self.path, name) for name in self.names or ()]
        if self.key is None or not paths or path is None and self.recursive:
            return {""}
        return {self.key(Path(each)) or "" for each in paths}

    def knows(self, path: str) -> bool:
        """Whether the change of ``path`` that a look found was told already: whoever was told
        of its key later than that has read it. Compared files are told of once anyway, and a
        time they were given by a copy says nothing."""
        if self.compared:
            return False
        told = max(self.told.get(key, 0.0) for key in {"", *self.keys_of(path)})
        try:
            return bool(told) and _changed_at(os.stat(filesystem_path(path))) <= told
        except OSError:  # gone: no time says when
            return False

    def same(self, other: "Watched") -> bool:
        return ((self.path, self.topic, self.recursive, self.names)
                == (other.path, other.topic, other.recursive, other.names))

    def moved(self) -> bool:
        """Whether what is watched says something new; without ``contents`` every notice does."""
        if not self.contents:
            return True
        before, self.state = self.state, [file_state(path) for path in self.contents]
        return self.state != before

    def replaced(self) -> bool:
        """Whether the folder itself was made, removed or exchanged since the last question."""
        before, self.folder = self.folder, folder_identity(self.path)
        if self.folder == before:
            return False
        if self.names is None or self.recursive:
            return True
        had, self.present = self.present, self._present()
        return bool(had or self.present)

    def _present(self) -> frozenset[str]:
        if self.names is None or self.recursive:
            return frozenset()
        return frozenset(name for name in self.names
                         if os.path.lexists(filesystem_path(os.path.join(self.path, name))))

    def wants(self, path: str) -> bool:
        """Whether a change of ``path``, which lies at a depth that is watched, is told."""
        if self.names is not None and os.path.basename(path) not in self.names:
            return False
        return self.skip is None or not self.skip(path)

    def look(self, since: float, below: str | None = None) -> list[str] | None:
        """What changed after ``since`` (under ``below`` alone when given), None when it cannot be told."""
        since -= _CLOCK_SLACK_SECONDS
        if self.compared:
            return self._compare(since)
        return self._look(since, below, None)

    def _compare(self, since: float) -> list[str] | None:
        """What differs from the last look; the first one goes by the files' times."""
        if self.folder is None:
            return []  # moved away or removed: that says nothing about the files in it
        before, seen = self.seen, {}
        changed = self._look(since, None, seen)
        self.seen = None if changed is None else seen
        if before is None or changed is None:
            return changed
        return sorted(path for path in before.keys() | seen.keys() if before.get(path) != seen.get(path))

    def _look(self, since: float, below: str | None, seen: dict[str, int] | None) -> list[str] | None:
        """What changed after ``since``; ``seen`` takes the state of everything found."""
        if self.names is not None and not self.recursive:
            changed = []
            present = set()
            for name in self.names:
                path = os.path.join(self.path, name)
                try:
                    found = os.stat(filesystem_path(path))
                except OSError:
                    if name in self.present:
                        changed.append(path)
                    continue
                present.add(name)
                if seen is not None:
                    seen[path] = _state(found)
                if _changed_at(found) >= since:
                    changed.append(path)
            self.present = frozenset(present)
            return changed
        start = below if below is not None and under(below, self.path) else self.path
        return self._look_through(start, since, seen)

    def _look_through(self, start: str, since: float, seen: dict[str, int] | None) -> list[str] | None:
        changed: list[str] = []
        waiting, left = [start], LOOK_FILES if seen is None else MOVABLE_FILES
        while waiting:
            folder, named = waiting.pop(), False
            spelled = filesystem_path(folder)
            try:
                moved = os.stat(spelled).st_mtime >= since
                with os.scandir(spelled) as entries:
                    for entry in entries:
                        left -= 1
                        if left < 0:
                            return None
                        path = entry.path if spelled == folder else os.path.join(folder, entry.name)
                        if self.skip is not None and self.skip(path):
                            continue
                        found = entry.stat(follow_symlinks=False)
                        if stat.S_ISDIR(found.st_mode):
                            if seen is not None and self.names is None:
                                seen[path] = 0
                            if self.recursive and not entry.is_junction():
                                waiting.append(path)
                        elif self.names is None or entry.name in self.names:
                            named = True
                            if seen is not None:
                                seen[path] = _state(found)
                            if _changed_at(found) >= since:
                                changed.append(path)
            except OSError:  # removed meanwhile; the folder above has changed then
                continue
            # A folder changes when something in it is made or removed; a removed file has no time left.
            if moved and not (self.names is not None and named):
                changed.append(folder)
        return changed


class Hub:
    """Between what is watched and the operating system. :meth:`step` is one pass of its thread."""

    def __init__(self, source: Source, announce: Callable[..., None],
                 clock: Callable[[], float] = time.monotonic,
                 *,
                 label: str = "",
                 initial_late_seconds: float | None = None) -> None:
        self.source = source
        self._announce = announce
        self._clock = clock
        self._label = label
        self._initial_late_seconds = LATE_SECONDS if initial_late_seconds is None else initial_late_seconds
        self._cold_start = self._initial_late_seconds > LATE_SECONDS
        #: The entries, replaced as a whole under the module's lock.
        self.entries: tuple[Watched, ...] = ()
        self._sorted: tuple[Watched, ...] | None = None
        self._flat: dict[str, list[Watched]] = {}
        self._trees: dict[str, list[Watched]] = {}
        #: Every folder above a watched one, and that one itself.
        self._above: dict[str, list[Watched]] = {}
        self._of_folder: dict[str, tuple[Watched, ...]] = {}
        self._first_change: float | None = None
        self._last_change = 0.0
        self._shrink_at = float("inf")
        #: When to tell of which keys, by topic and gathering time.
        self._pending: dict[tuple[str, float], tuple[float, set[str]]] = {}
        #: Whether notices arrive late or not at all, and how many rounds were on time in a row.
        self.late = False
        self._punctual = 0
        #: The last probe, and how many of its round are left.
        self._probe = self._left = 0
        self._asked: tuple[int, float] | None = None
        self._probe_at = float("inf")
        #: When anything was told last, and when a silent watcher may be replaced again.
        self._heard_at = self._renew_at = float("-inf")
        self.ended = threading.Event()
        self._stopping = False

    # Called from any thread

    def set(self, entries: Iterable[Watched], *, more: bool) -> None:
        """Take ``entries`` as what is watched now."""
        now = self._clock()
        self.entries = tuple(entries)
        if more:
            self._last_change = now
            if self._first_change is None:
                self._first_change = now
                self.source.wake()
        else:
            self._shrink_at = min(self._shrink_at, now + SHRINK_SECONDS)

    def stop(self) -> None:
        self._stopping = True
        self.source.wake()

    # On the hub's thread

    def run(self) -> None:
        try:
            self.source.begin()
            self.source.forget_probes()
            while not self._stopping:
                self.step(self._next())
        finally:
            self.source.close()
            self.source.forget_probes()
            self.ended.set()

    def _next(self) -> float | None:
        """How long until something is due."""
        due = min((at for at, _keys in self._pending.values()), default=float("inf"))
        due = min(due, self._shrink_at, self._probe_at, *(entry.look_at for entry in self.entries), float("inf"))
        if self._first_change is not None:
            due = min(due, self._last_change + SETTLE_SECONDS, self._first_change + SETTLE_LIMIT_SECONDS)
        if self._asked is not None:
            limit = LOST_SECONDS if self.late else self._current_late_seconds()
            due = min(due, self._asked[1] + limit)
        return None if due == float("inf") else max(0.0, due - self._clock())

    def step(self, timeout: float | None = 0.0) -> None:
        background_passes.rest()
        batch = self.source.wait(timeout)
        background_passes.woke("signal" if batch.paths else "interval")
        if self._stopping:
            return
        self._sort()
        now = self._clock()
        if batch.paths or batch.dropped or batch.probes:
            self._heard_at = now
        self._take(batch, now)
        self._settle(batch.unsettled, now)
        self._judge(batch.probes, now)
        self._look(now)
        self._deliver(now)

    def _sort(self) -> None:
        entries = self.entries
        if entries is self._sorted:
            return
        self._sorted = entries
        self._flat, self._trees, self._above, self._of_folder = {}, {}, {}, {}
        for entry in entries:
            path = os.path.normcase(entry.path)
            (self._trees if entry.recursive else self._flat).setdefault(path, []).append(entry)
            while True:
                self._above.setdefault(path, []).append(entry)
                parent = os.path.dirname(path)
                if parent == path:
                    break
                path = parent

    def _in_folder(self, folder: str) -> tuple[Watched, ...]:
        """The entries that a change in ``folder`` is at the depth of."""
        found = self._of_folder.get(folder)
        if found is None:
            if len(self._of_folder) >= _FOLDERS_LIMIT:
                self._of_folder.clear()
            entries, above = list(self._flat.get(folder, ())), folder
            while True:
                entries += self._trees.get(above, ())
                parent = os.path.dirname(above)
                if parent == above:
                    break
                above = parent
            found = self._of_folder[folder] = tuple(entries)
        return found

    def _take(self, batch: Batch, now: float) -> None:
        for path in batch.paths:
            folded = os.path.normcase(path)
            for entry in self._in_folder(os.path.dirname(folded)):
                if entry.wants(path):
                    self._hit(entry, path, now)
            # A watched folder that is still the same one changed only its own metadata (a chmod
            # on every write lock, for one): a loop that locks it would wake itself.
            for entry in self._above.get(folded, ()):
                if entry.replaced():
                    self._hit(entry, None, now)
        for folder in batch.dropped:
            for entry in self._sorted or ():
                if under(folder, entry.path) or under(entry.path, folder):
                    self._look_at(entry, folder, now)

    def _hit(self, entry: Watched, path: str | None, now: float, *, found: bool = False) -> None:
        """Tell of ``path``, or of anything there; at once when it was ``found`` by a look,
        which comes with all that changed since the last one."""
        told = entry.keys_of(path)
        if len(entry.told) >= KEYS_LIMIT:
            entry.told.clear()  # what a look finds is then told again
        entry.told.update(dict.fromkeys(told, time.time()))
        if not entry.moved():
            return
        due = now if found else now + entry.gather
        kind = entry.topic, entry.gather
        at, keys = self._pending.setdefault(kind, (due, set()))
        keys.update(told)
        if len(keys) > KEYS_LIMIT:
            keys.add("")
        if due < at:
            self._pending[kind] = (due, keys)

    def _settle(self, unsettled: bool, now: float) -> None:
        first = self._first_change
        settled = first is not None and (now >= self._last_change + SETTLE_SECONDS
                                         or now >= first + SETTLE_LIMIT_SECONDS)
        shrink = now >= self._shrink_at
        if not (settled or shrink or unsettled):
            return
        if settled:
            self._first_change = None
            self._sort()  # one more may have come since this pass began
        if shrink or unsettled:
            self._shrink_at = float("inf")
        entries = self._sorted or ()
        flat = {entry.path for entry in entries if not (entry.recursive or entry.compared)}
        trees = {entry.path for entry in entries if entry.recursive and not entry.compared}
        placed = self.source.place(flat, trees, shrink)
        if flat | trees and placed.refused >= flat | trees:
            self._shrink_at = now + SHRINK_SECONDS  # it may be a passing failure: asked again
        if not (flat | trees) - placed.refused:
            self._asked, self._probe_at, self.late = None, float("inf"), False
        if unsettled:
            for entry in entries:
                if entry.replaced():
                    self._hit(entry, None, now)
        for entry in entries:
            fresh, entry.placed = not entry.placed, True
            refused = entry.compared or entry.path in placed.refused
            if refused or self.late:
                entry.look_at = min(entry.look_at, now)
            elif entry.refused or (fresh and not placed.replaced):
                self._look_at(entry, None, now)
            elif fresh or unsettled:
                entry.unproven = True
            entry.refused = refused
        if placed.replaced:
            self._ask(now, PROBES)

    def _ask(self, now: float, left: int) -> None:
        """Change our own file and wait for the notice of it, ``left`` times."""
        self._probe += 1
        self._left = left
        self._probe_at = float("inf")
        self._asked = (self._probe, now)
        try:
            self.source.probe(self._probe)
        except OSError:  # a full disk, say: nothing shows then that notices arrive
            _log.debug("own file for the delay of file events not written", exc_info=True)

    def _current_late_seconds(self) -> float:
        return self._initial_late_seconds if self._cold_start else LATE_SECONDS

    def _judge(self, probes: list[int], now: float) -> None:
        asked = self._asked
        if asked is not None:
            number, at = asked
            late_limit = self._current_late_seconds()
            if number in probes:
                self._asked = None
                self._look_at_new(now)
                if now - at >= late_limit:
                    self._punctual = 0
                elif self._left > 1:
                    self._ask(now, self._left - 1)
                    return
                else:
                    self._cold_start = False
                    self._punctual += 1
                    if self.late and self._punctual >= PUNCTUAL:
                        self._trust(now)
                if not self.late:
                    self._check(now)
            elif now - at >= late_limit:
                self._cold_start = False
                self._punctual = 0
                self.source.drop_old()
                if not self.late:
                    self._distrust(now)
                if now - at >= LOST_SECONDS:
                    self._asked = None
                    if self._heard_at < at and now >= self._renew_at:
                        self._renew_at = now + RENEW_SECONDS
                        self.source.renew()
            if self._asked is None:
                self._probe_at = now + (LATE_PROBE_SECONDS if self.late else PROBE_SECONDS)
        if now >= self._probe_at:
            # A folder moved into place from outside all that is followed gave no notice.
            for entry in self._sorted or ():
                if entry.replaced():
                    self._hit(entry, None, now)
            self._ask(now, PROBES)

    def _look_at_new(self, now: float) -> None:
        for entry in self._sorted or ():
            if entry.unproven:
                self._look_at(entry, None, now)

    def _check(self, now: float) -> None:
        """Look for changes that were not told although notices arrive."""
        for entry in self._sorted or ():
            if entry.check_at <= now and not entry.refused:
                self._look_at(entry, None, now, check=True)

    def _origin(self) -> str:
        role = f"{self._label}, pid={os.getpid()}" if self._label else f"pid={os.getpid()}"
        return f" ({role})"

    def _distrust(self, now: float) -> None:
        self.late = True
        _log.info("file events arrive more than %.1f s late%s; watched files are looked at",
                  LATE_SECONDS, self._origin())
        for entry in self._sorted or ():
            entry.look_at = now

    def _trust(self, now: float) -> None:
        self.late = False
        _log.info("file events arrive on time again%s", self._origin())
        for entry in self._sorted or ():
            self._look_at(entry, None, now)

    def _look(self, now: float) -> None:
        for entry in self._sorted or ():
            if entry.look_at <= now:
                self._look_at(entry, None, now)

    def _look_at(self, entry: Watched, below: str | None, now: float, *, check: bool = False) -> None:
        began, moment = time.thread_time(), time.time()
        entry.unproven = entry.unproven and below is not None
        if entry.replaced():
            self._hit(entry, None, now, found=True)
        changed = entry.look(entry.since, below)
        if check:
            # A folder's time says nothing where something that is not told may be made in it.
            told_all = entry.names is None and entry.skip is None
            changed = [path for path in changed or () if told_all or not os.path.isdir(path)]
        elif changed is None:
            self._hit(entry, None, now, found=True)
        for path in [path for path in changed or () if not entry.knows(path)]:
            self._hit(entry, path, now, found=True)
        cost = time.thread_time() - began
        if below is None:
            entry.since, entry.cost = moment, cost
            entry.told = {key: at for key, at in entry.told.items() if at >= moment}
            entry.check_at = now + max(PROBE_SECONDS, CHECK_REST * cost)
        if self.late or entry.refused:
            # Shared by the roots of the costs, all looks take 1/LOOK_REST of a processor, however many they are.
            shares = sum(math.sqrt(each.cost) for each in self._sorted or () if self.late or each.refused)
            rest = max(LOOK_SECONDS, LOOK_REST * math.sqrt(cost) * shares)
            entry.look_at = now + (rest if changed is not None else max(rest, PROBE_SECONDS))
        elif below is None:
            entry.look_at = float("inf")

    def _deliver(self, now: float) -> None:
        for kind in [kind for kind, (at, _keys) in self._pending.items() if at <= now]:
            keys = self._pending.pop(kind)[1]
            self._announce(kind[0], *(() if "" in keys else sorted(keys)))


_lock = threading.Lock()
_watched: list[Watched] = []
_hub: Hub | None = None
_thread: threading.Thread | None = None
_announce: Callable[..., None] = lambda _topic, *_keys: None
_failed: Callable[[], None] = lambda: None


def announce_files(announce: Callable[..., None], failed: Callable[[], None]) -> None:
    """Have ``announce(topic, *keys)`` say that watched files changed, and ``failed()``
    that nothing will be told any more. ``changes`` installs both when it loads."""
    global _announce, _failed
    _announce, _failed = announce, failed


def start(source: Source | None = None, *, label: str = "",
          initial_late_seconds: float | None = COLD_START_LATE_SECONDS) -> Hub:
    """Begin telling of everything :func:`watch` registered, before and after."""
    global _hub, _thread
    with _lock:
        if _hub is not None and not _hub.ended.is_set():
            return _hub
        for entry in _watched:
            entry.placed = entry.unproven = False
            entry.look_at = float("inf")
        if source is None:
            # Loaded here: a process that only signals does without it.
            from .file_event_sources import for_this_platform
            source = for_this_platform()
        hub = Hub(source, lambda topic, *keys: _announce(topic, *keys),
                  label=label, initial_late_seconds=initial_late_seconds)
        _hub = hub
        if _watched:
            hub.set(_watched, more=True)
        _thread = threading.Thread(target=_run, args=(hub,), name="file-changes", daemon=True)
        _thread.start()
        return hub


def _run(hub: Hub) -> None:
    try:
        hub.run()
    except Exception:  # noqa: BLE001 - loops look on their own ``poll`` from now on
        _log.warning("file events ended; loops look on their own", exc_info=True)
        _failed()


def stop() -> None:
    """End the thread (the Worker is stopping); what is watched is kept."""
    global _hub, _thread
    with _lock:
        hub, thread = _hub, _thread
        _hub = _thread = None
    if hub is not None:
        hub.stop()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=2.0)


def running() -> bool:
    """Whether changes to watched files reach their topics in this process."""
    hub = _hub
    return hub is not None and not hub.ended.is_set()


def _forked() -> None:
    # The thread stays behind, and CoreFoundation may not be used in a forked child.
    global _lock, _hub, _thread
    _lock, _hub, _thread = threading.Lock(), None, None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forked)


def watch(path: str | os.PathLike, topic: str, *, recursive: bool = False,
          names: Iterable[str] | None = None,
          key: Callable[[Path], str | None] | str | None = None,
          contents: Iterable[str | os.PathLike] = (),
          skip: Callable[[str], bool] | None = None,
          gather: float = GATHER_SECONDS, movable: bool = False) -> Watched:
    """Signal ``topic`` when something under ``path`` changes.

    ``path`` is a directory, which need not exist yet: its entries are watched,
    and its whole tree when ``recursive``. ``names`` limits it to entries with
    those names (a file is watched by its directory and its name, so a file
    replaced by a rename is still seen), ``skip`` leaves out paths and, with a
    folder, all below it. ``key`` turns a changed path into the key signalled
    with the topic, or is that key for every change; a signal without keys means
    that anything may have changed.
    With ``contents``, a notice signals only when the state of those files moved
    (:func:`watch_database`). ``gather`` is how long changes are collected.
    ``movable`` is for a folder of the user's own, or one inside a folder that is
    moved while it is watched: on Windows the hub looks at it itself, so that the
    folders above it can be renamed.
    The answer's ``close`` ends this registration; the same one made twice ends with the second.
    """
    # Notices name real paths (/private/var on macOS, not /var).
    real, compared = _real(Path(path)), movable and _WATCH_HOLDS_FOLDERS
    if compared and recursive and skip is None:
        skip = _in_tool_folder(real)
    entry = Watched(real, topic, recursive,
                    frozenset(names) if names is not None else None, key,
                    contents=tuple(Path(each) for each in contents), skip=skip, gather=gather, compared=compared)
    with _lock:
        for known in _watched:
            if known.same(entry):
                known.holders += 1
                return known
        _watched.append(entry)
        if _hub is not None:
            _hub.set(_watched, more=True)
    return entry


def watch_database(path: str | os.PathLike, topic: str) -> None:
    """Signal ``topic`` when the SQLite database at ``path`` is written, by any process.

    Reading one that nobody else has open makes its write-ahead log and takes it away
    again, which is an event in its folder: a loop that reads on every event
    would wake itself for ever."""
    path = Path(path)
    log = path.with_name(path.name + "-wal")
    watch(path.parent, topic, names={path.name, log.name}, contents=(path, log))


def unwatch(path: str | os.PathLike, topic: str) -> None:
    """End every registration of ``path`` for ``topic``."""
    real = _real(Path(path))
    with _lock:
        _forget(lambda entry: entry.path == real and entry.topic == topic)


def _forget(ended: Callable[[Watched], bool]) -> None:
    # The caller holds the lock.
    kept = [entry for entry in _watched if not ended(entry)]
    if len(kept) == len(_watched):
        return
    _watched[:] = kept
    if _hub is not None:
        _hub.set(_watched, more=False)


def _real(path: Path) -> str:
    """``path`` with its existing part resolved through links."""
    return os.path.realpath(path)


__all__ = ["Hub", "Watched", "announce_files", "file_state", "running", "start", "stop", "unwatch",
           "watch", "watch_database"]
