"""The snapshots of one project folder: taking them, comparing two, and reading them.

Layout below the state folder::

    project-snapshots/<name of the folder>/
        repository/      a private Git repository; the project's own is only read
        folder.json      the folder, and whether the first copy is complete
        forget/          the private conversations whose traces are still to be removed, one empty file each
        snapshots.json   {snapshot: when it was taken}
        changes.jsonl    what the commands of a conversation changed, one per line
        running/         what runs, or was left running, and has a snapshot before it and none after
        lock

A snapshot is a commit without a parent. Its tree has the project's files
under ``files`` and, in ``notes.json``, what the snapshot does not hold.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from itertools import batched
from pathlib import Path
from typing import NamedTuple

from openprogram.host._platform import locking
from openprogram.host._platform.filesystem import (
    deep_directory, filesystem_path, is_link_metadata, plain_path, read_json_or_none, remove_tree, replace_file, resolved_path, under,
)
from openprogram.state.store.snapshot.checkpoint import workspace_scan
from openprogram.state.store.snapshot.checkpoint.store import pair_moves

from .listing import MAX_BYTES, MAX_FILES, Listing, Notes, TooLarge, kind_of, list_folder, with_folders
from .repository import COMMAND_SECONDS, GitFailed, GitMissing, Repository

_log = logging.getLogger(__name__)

#: How long the first command in a project waits for the first copy of its files.
FIRST_SECONDS = 5.0
LOCK_SECONDS = 20.0
#: The same after a command, whose changes would else be lost to the record: old snapshots may be being removed.
LOCK_SECONDS_AFTER = 120.0
_FIRST_COPY_SECONDS = 3600.0
#: How long a folder that is too large is left to the scan before it is listed again, and for how
#: long the folders left out of one count as ignored before Git is asked again.
_REFUSED_SECONDS = 600.0
#: Once a folder is left out, the others are covered up to this part of the limits, so that the project does not
#: reach them again soon. A folder that takes less than ``_SMALL`` of them is covered as long as there is room.
_FILLED, _FULL, _SMALL = 0.8, 0.95, 0.01
#: Files larger than this have no line counts, as in the records of the edit tools.
_COUNTED_BYTES = 1024 * 1024
_KNOWN_DIGESTS = 100_000
#: The coarsest clock of a file system, FAT's, counts in two seconds.
_TIMES_SETTLE_NS = 2_000_000_000
#: How many threads ask for the times of the files, and how many files one of them asks for at a time.
_LOOKERS, _LOOKED_AT = 4, 500
#: From so many new files on, their contents are stored in packs.
_PACKED_FROM = 200


class NoSnapshot(Exception):
    """There is no snapshot, and the scan covers the command.

    ``reason`` is ``off``, ``home``, ``no_folder``, ``no_git``, ``too_large``, ``disk_full``, ``first_copy``,
    ``expired`` or ``failed``.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


def _refusal(error: Exception) -> NoSnapshot:
    """What ``error`` of Git or of the disk means for a snapshot."""
    return NoSnapshot("no_git" if isinstance(error, GitMissing) else "failed", str(error))


class Snapshot(NamedTuple):
    #: The store's folder name and the snapshot's id in it.
    store: str
    id: str
    #: The project folder, spelled the way its files are recorded.
    root: str
    tree: str
    notes: Notes
    taken: float
    #: The files as they were listed (:attr:`Listing.files`), in the process that took it.
    listed: dict[str, tuple[int, int, int, int]] | None = None


class Change(NamedTuple):
    """One file that is not as it was. The states are those of the mutation records, with ``snapshot`` saying
    where the content is stored: ``{"store", "id", "object"}``."""

    path: str
    before: dict
    after: dict
    added: int | None
    removed: int | None
    diff_state: str
    moved_from: str | None = None


class Changes(NamedTuple):
    files: list[Change]
    #: Paths that changed and have no saved copy: a large file, a folder that is left out, a link.
    unsaved: list[str]
    #: Folders that were empty and are gone.
    empty_folders: list[str]
    #: Other conversations in which something ran in the folder at the same time.
    beside: tuple[str, ...] = ()
    #: Those of ``files`` that are older than what ran and were not in the folder before it (:meth:`ProjectSnapshots.moved_in`).
    moved_in: frozenset[str] = frozenset()


def stores_folder() -> Path:
    from openprogram.state.paths import get_state_dir

    return Path(get_state_dir()) / "project-snapshots"


def store_name(root: str) -> str:
    return hashlib.sha256(os.path.normcase(root).encode("utf-8", "surrogatepass")).hexdigest()[:24]


def _write_json(path: Path, value) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=True, sort_keys=True), encoding="ascii")
        replace_file(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read_taken(folder: Path) -> dict[str, float]:
    """When each snapshot in the store ``folder`` was taken.

    The list starts no process. One that a loss of power cut off is made anew
    from the names of the snapshots in the repository, which are written through.
    """
    path = folder / "snapshots.json"
    value = read_json_or_none(path)
    if isinstance(value, dict):
        return value
    if not (folder / "repository" / "HEAD").is_file():
        return {}
    try:
        lines = Repository(folder / "repository").run(
            "for-each-ref", "--format=%(objectname) %(refname:lstrip=2)", "refs/snapshots").stdout.decode("ascii").splitlines()
        found = {id: int(moment) / 10**9 for id, moment in map(str.split, lines)}
        if found and not isinstance(read_json_or_none(path), dict):
            _write_json(path, found)
    except (GitFailed, OSError, ValueError):
        _log.warning("the list of snapshots in %s cannot be read", folder, exc_info=True)
        return {}
    return found


class ProjectSnapshots:
    """The store of one project folder. One object per folder and process (:func:`open_store`)."""

    def __init__(self, root: str, base: Path | None = None) -> None:
        self.root = root
        self.name = store_name(root)
        self.folder = (stores_folder() if base is None else base) / self.name
        #: For commands that read the project's files, and for those that need only what is stored:
        #: those run also when the folder is gone.
        self.repository = Repository(self.folder / "repository", root)
        self.stored = Repository(self.folder / "repository")
        self._thread_lock = threading.RLock()
        self._first_copy: threading.Thread | None = None
        #: The first copy, when its files were listed, and the paths that changed until it was complete.
        self._copied: tuple[Snapshot, float, frozenset[str]] | None = None
        self._first_listed = threading.Event()
        #: Whether something waited for the first copy: what comes next, while it goes on, does not.
        self.waited = False
        self._refused: tuple[float, str] | None = None
        #: The large folders that are left out because Git ignores them, and when Git was asked last.
        self._left_out: frozenset[str] | None = None
        self._left_out_asked = float("-inf")
        #: The index file as it was when its paths and its tree were read.
        self._index_state: tuple | None = None
        self._names: frozenset[str] = frozenset()
        #: The files as they were listed for the last snapshot.
        self._seen: dict[str, tuple[int, int, int, int]] | None = None
        #: On Windows, by path: when a file that went was made, and when that was noticed.
        self._gone: dict[str, tuple[int, int]] = {}
        #: Whether each of them was last written long enough before for any later write to show in its times.
        self._settled = False
        self.used = time.monotonic()
        #: How many bytes of new and changed files were stored since the size of all stores was last looked at.
        self.grown = 0
        #: Whether old snapshots are being removed, which holds the store for long.
        self.cleaning = False
        self._tree: str | None = None
        self._last: Snapshot | None = None
        self._digests: OrderedDict[str, tuple[str, int]] = OrderedDict()
        self._project_index: tuple | None = None
        self._tracked: frozenset[str] = frozenset()

    # --- the store --------------------------------------------------------------

    @contextmanager
    def locked(self, seconds: float = LOCK_SECONDS):
        """Hold the store against every other thread and process."""
        deadline = time.monotonic() + seconds
        if not self._thread_lock.acquire(timeout=max(0.0, seconds)):
            raise NoSnapshot("failed", "the store is in use")
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            with (self.folder / "lock").open("a+b") as handle:
                while True:
                    try:
                        locking.flock(handle.fileno(), locking.LOCK_EX | locking.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() > deadline:
                            raise NoSnapshot("failed", "the store is in use") from None
                        time.sleep(0.02)
                try:
                    yield
                finally:
                    locking.flock(handle.fileno(), locking.LOCK_UN)
        finally:
            self._thread_lock.release()

    def complete(self) -> bool:
        """Whether the first copy of the folder is complete."""
        return bool((read_json_or_none(self.folder / "folder.json") or {}).get("complete"))

    def load(self, id: str) -> Snapshot:
        """A snapshot that was taken earlier; raises :class:`NoSnapshot` when it is no longer kept."""
        moment = self.taken().get(id)
        if moment is None:
            raise NoSnapshot("expired")
        try:
            tree = self.stored.run("rev-parse", "--verify", "--quiet", f"{id}:files", ok=(0, 1)).stdout.decode().strip()
            notes = json.loads(self.stored.run("cat-file", "blob", f"{id}:notes.json").stdout)
        except (GitFailed, ValueError) as error:
            raise _refusal(error) from error
        return Snapshot(self.name, id, self.root, tree or _EMPTY_TREE, Notes.from_json(notes), moment)

    def taken(self) -> dict[str, float]:
        """When each snapshot that is kept was taken."""
        return read_taken(self.folder)

    # --- taking a snapshot ------------------------------------------------------

    def take(self, wait: float = FIRST_SECONDS, *, after: bool = False) -> Snapshot:
        """The folder as it is now; raises :class:`NoSnapshot`.

        The first call starts the first copy, which goes on in the background
        when it takes longer than ``wait`` seconds. ``after`` says that there
        is a snapshot this one is to be compared with.
        """
        self._check_refused()
        if self.cleaning and not after:
            raise NoSnapshot("failed", "old snapshots are being removed")
        if not self.complete():
            self._start_first_copy().join(wait)
            self._check_refused()
            if not self.complete():
                raise NoSnapshot("first_copy")
        with self.locked(LOCK_SECONDS_AFTER if after else LOCK_SECONDS):
            if not after:
                self._check_left_out()  # Not between two snapshots, which would then cover different folders.
            for attempt in range(3):
                try:
                    return self._take()
                except GitFailed as error:
                    if attempt == 2 or isinstance(error, GitMissing):
                        raise _refusal(error) from error
                    _log.warning("snapshot of %s failed, trying again: %s", self.root, error)
                    self._index_state = None
                    self.repository.remove_stale_index_lock()
                    if attempt == 1:
                        # An index Git cannot use is built anew. The contents it named are still stored.
                        (self.repository.folder / "index").unlink(missing_ok=True)
                except OSError as error:  # A full disk, say.
                    self._index_state = None
                    raise NoSnapshot("failed", str(error)) from error
        raise AssertionError("unreachable")

    def begin_first_copy(self, seconds: float) -> None:
        """Start the first copy, and wait until it has listed the files: what changes later is told by that."""
        self._check_refused()
        self._start_first_copy()
        self._first_listed.wait(max(0.0, seconds))

    def first_copy(self, before: float) -> tuple[Snapshot, frozenset[str]]:
        """The first copy, once it is complete, and the paths it may hold as they were after ``before``.

        ``before`` is a ``time.monotonic``. Every other file is as it was then,
        although the copy went on after it. Raises :class:`NoSnapshot`.
        """
        with _stores_lock:
            running = self._first_copy
        if running is not None:
            running.join()
        self._check_refused()
        if self._copied is None or self._copied[1] > before:
            raise NoSnapshot("first_copy")
        return self._copied[0], self._copied[2]

    def _start_first_copy(self) -> threading.Thread:
        with _stores_lock:
            if self._first_copy is None or not self._first_copy.is_alive():
                self._first_listed.clear()
                self._first_copy = threading.Thread(target=self._copy_first, name="first-snapshot", daemon=True)
                self._first_copy.start()
            return self._first_copy

    def _copy_first(self) -> None:
        try:
            with self.locked(_FIRST_COPY_SECONDS):
                if self.complete():
                    return
                if self._was_complete():
                    _log.warning("%s was damaged and is written again", self.folder / "folder.json")
                    self._write_folder()
                    return
                listed = self._listed().files  # Refuses the folder before anything is written.
                listed_at = time.monotonic()
                self._first_listed.set()
                # Says whose copy this is, should the process end before it is complete.
                self._write_folder(complete=False)
                try:
                    snapshot = self._copied_from(listed, listed_at)
                except BaseException:
                    self.discard()
                    raise
                self._copied = snapshot
                self._write_folder()
        except NoSnapshot as refusal:
            self._refuse(refusal)
        except (GitFailed, OSError) as error:
            _log.warning("no snapshots of %s: %s", self.root, error)
            self._refuse(_refusal(error))
        finally:
            self._first_listed.set()  # Nobody waits for a copy that is not made.

    def _copied_from(self, listed: dict, listed_at: float) -> tuple[Snapshot, float, frozenset[str]]:
        for seeded in (True, False):
            self._index_state = self._last = None
            (self.folder / "snapshots.json").unlink(missing_ok=True)
            remove_tree(self.repository.folder, ignore_errors=True)
            self.repository.create()
            try:
                if seeded and not self._start_from_checkout():
                    continue
                snapshot = self._take(_FIRST_COPY_SECONDS)
                self.stored.run(
                    "repack", "-a", "-d", "-q", "--window=0", seconds=_FIRST_COPY_SECONDS, background=True)
                break
            except GitFailed:
                if not seeded:
                    raise
                _log.info("the first snapshot of %s reads every file", self.root, exc_info=True)
        now = self._listed().files
        return snapshot, listed_at, frozenset(
            os.path.join(self.root, *path.split("/")) for path in listed.keys() | now.keys()
            if listed.get(path) != now.get(path))

    def discard(self) -> None:
        """Remove the repository and what says that there is one. The caller holds the store."""
        (self.folder / "folder.json").unlink(missing_ok=True)
        (self.folder / "snapshots.json").unlink(missing_ok=True)
        remove_tree(self.repository.folder, ignore_errors=True)
        self._last = self._index_state = self._copied = self._left_out = None
        self.waited = False

    def _write_folder(self, complete: bool = True) -> None:
        _write_json(self.folder / "folder.json", {"root": self.root, "complete": complete, "created": time.time(),
                                                  "left_out": sorted(self.left_out())})

    def was_cut_off(self) -> bool:
        """Whether what is here is a part of a first copy, which the next one starts anew."""
        return not self.complete() and not self._was_complete()

    def forget_index(self) -> None:
        """Remove the index, which holds the contents of the files as they were last seen. The caller holds the store."""
        (self.repository.folder / "index").unlink(missing_ok=True)
        self._last = self._index_state = None

    def _was_complete(self) -> bool:
        """Whether the store has a history although ``folder.json`` does not say that its first copy is complete."""
        try:
            changes = (self.folder / "changes.jsonl").stat().st_size
        except OSError:
            changes = 0
        return bool((changes or any((self.folder / "running").glob("*.json"))) and self.taken())

    def _refuse(self, refusal: NoSnapshot) -> None:
        self._refused = time.monotonic() + _REFUSED_SECONDS, refusal.reason

    @property
    def refused(self) -> str | None:
        """Why there are no snapshots for now (``NoSnapshot.reason``), once one was asked for."""
        return self._refused[1] if self._refused is not None and time.monotonic() < self._refused[0] else None

    def _check_refused(self) -> None:
        if self.refused is not None:
            raise NoSnapshot(self.refused)

    def _listed(self) -> Listing:
        """The files of the project; raises :class:`NoSnapshot` where the limits do not allow a snapshot."""
        from openprogram.state.paths import get_state_dir

        self._read_project_index()
        state = resolved_path(get_state_dir())
        own = os.path.relpath(state, self.root).replace(os.sep, "/") if under(
            os.path.normcase(state), os.path.normcase(self.root)) else None

        def listed(ignored: frozenset[str]) -> Listing:
            below = tuple(f"{folder}/" for folder in ignored)
            return list_folder(
                self.root, tracked=lambda: self._tracked, own=own, ignored=ignored,
                apart=[path for path in self._tracked if not workspace_scan.SKIP_DIRS.isdisjoint(path.split("/")[:-1])
                       or below and path.startswith(below)])
        try:
            try:
                listing = listed(self.left_out())
            except TooLarge:
                listing = self._listed_without_ignored(listed)
        except TooLarge:
            refusal = NoSnapshot("too_large")
            self._refuse(refusal)
            raise refusal from None
        except OSError as error:
            raise NoSnapshot("no_folder", str(error)) from error
        if not listing.files and not os.path.isdir(filesystem_path(self.root)) and not os.path.isdir(
                filesystem_path(os.path.dirname(self.root))):
            raise NoSnapshot("no_folder")  # A drive that is not connected, say; nothing was deleted.
        if shutil.disk_usage(self.folder).free < 2 * listing.bytes:
            raise NoSnapshot("disk_full")
        return listing

    def left_out(self) -> frozenset[str]:
        """The large folders the snapshots leave out because the project's Git ignores them, relative with ``/``."""
        if self._left_out is None:
            known = (read_json_or_none(self.folder / "folder.json") or {}).get("left_out")
            self._left_out = frozenset(known if isinstance(known, list) else ())
        return self._left_out

    def _leave_out(self, folders: frozenset[str]) -> None:
        if folders != self.left_out():
            self._left_out = folders
            if self.complete():  # Else the first copy, which goes on, writes it.
                self._write_folder()

    def _listed_without_ignored(self, listed: Callable[[frozenset[str]], Listing]) -> Listing:
        """The project without the largest folders its Git ignores; raises :class:`TooLarge` when it is too large also so.

        They stay left out from then on, so that the next snapshot covers the same folders.
        """
        folders = self.left_out() | self._ignored_folders()
        rest = listed(folders)
        sizes = []
        for folder in folders:
            try:
                inside = list_folder(os.path.join(self.root, *folder.split("/")), tracked=frozenset)
            except (TooLarge, OSError):
                continue
            sizes.append((max(len(inside.files) / MAX_FILES, inside.bytes / MAX_BYTES), folder, len(inside.files), inside.bytes))
        files, size = len(rest.files), rest.bytes
        back = set()
        for share, folder, more, bytes_more in sorted(sizes):
            files, size = files + more, size + bytes_more
            if max(files / MAX_FILES, size / MAX_BYTES) > (_FULL if share < _SMALL else _FILLED):
                break
            back.add(folder)
        if back:
            folders -= back
            rest = listed(folders)
        self._leave_out(folders)
        self._left_out_asked = time.monotonic()
        _log.info("the snapshots of %s leave out what Git ignores in %s", self.root, ", ".join(sorted(folders)))
        return rest

    def _ignored_folders(self) -> frozenset[str]:
        """The topmost folders the project's Git ignores, except those no snapshot covers."""
        said = workspace_scan._git(
            self.root, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory")
        named = {name[:-1] for name in os.fsdecode(said or b"").split("\0") if name.endswith("/")} - {"", "."}
        # Git also names a folder in which each file is ignored for itself.
        ignored = self._still_ignored({name for name in named if workspace_scan.SKIP_DIRS.isdisjoint(name.split("/"))}) or set()
        return frozenset(name for name in ignored if ignored.isdisjoint(with_folders(name)[:-1]))

    def _still_ignored(self, folders: Iterable[str]) -> set[str] | None:
        """Those of ``folders`` that Git ignores; ``None`` when it does not say."""
        said = workspace_scan._git(self.root, "check-ignore", "-z", "--stdin", input=_listed_z(folders))
        return None if said is None else set(filter(None, os.fsdecode(said).split("\0")))

    def _check_left_out(self) -> None:
        """Cover a folder again that Git no longer ignores, or that is gone. Asked every ten minutes, where there are any."""
        if not self.left_out() or time.monotonic() < self._left_out_asked + _REFUSED_SECONDS:
            return
        self._left_out_asked = time.monotonic()
        ignored = self._still_ignored(self.left_out())
        if ignored is not None:
            self._leave_out(self.left_out() & ignored)

    def _read_project_index(self) -> None:
        """Take up which files the project's own Git tracks, when that changed."""
        path = workspace_scan._index_path(self.root)
        try:
            info = os.stat(path) if path else None
        except OSError:
            info = None
        state = (path, info.st_mtime_ns, info.st_size) if info else None
        if state == self._project_index:
            return
        listed = workspace_scan._git(self.root, "ls-files", "-z") if info else b""
        self._tracked = frozenset(filter(None, os.fsdecode(listed or b"").split("\0")))
        self._project_index = state if listed is not None else None

    def _index_file(self) -> tuple | None:
        try:
            info = os.stat(self.repository.folder / "index")
        except OSError:
            return None
        return info.st_mtime_ns, info.st_size, info.st_ino

    def forget(self) -> None:
        """Free what is kept between two snapshots; the next one reads it from the store."""
        if self._thread_lock.acquire(blocking=False):
            try:
                self._index_state, self._names, self._seen = None, frozenset(), None
                if self._copied is not None:
                    self._copied = self._copied[0]._replace(listed=None), *self._copied[1:]
                self._digests.clear()
            finally:
                self._thread_lock.release()

    def _changed_unseen(self, files: dict[str, tuple[int, int, int, int]]) -> list[str]:
        """The files Git would take for unchanged although they are not.

        Most builds of Git compare the times of a file in whole seconds. One
        that takes the place of another of the same size and second is then
        missed, and the older content would be read as the present one.
        """
        seen = self._seen
        if seen is None:
            listed = self.repository.run("ls-files", "-s", "-v", "-z", "--debug").stdout
            seen = {os.fsdecode(entry["path"]): (int(entry["size"]), int(entry["seconds"]) * 10**9 + int(entry["ns"]), None)
                    for entry in _INDEX_ENTRY.finditer(listed)}
        found = []
        for path, now in files.items():
            then = seen.get(path)
            if then is not None and then != now and then[0] == now[0] and then[1] // 10**9 == now[1] // 10**9 and (
                    then[1] != now[1] or then[2] not in (None, now[2])):
                found.append(path)
        return found

    def _is_as_listed(self, files: dict[str, tuple[int, int, int, int]]) -> bool:
        """Whether each file has the size and time its folder lists.

        On Windows a folder does not list a write into a file that is still
        open, nor one through another name of the file, until the file is asked.
        """
        if os.name != "nt":
            return True  # The listing asked each file.
        base = str(deep_directory(self.root))

        def same(some: tuple) -> bool:
            for path, (size, moment, _made, _inode) in some:
                info = os.lstat(f"{base}\\{path.replace('/', os.sep)}")
                if (info.st_size, info.st_mtime_ns) != (size, moment):
                    return False
            return True
        try:
            with ThreadPoolExecutor(_LOOKERS, thread_name_prefix="snapshot-look") as lookers:
                return all(lookers.map(same, batched(files.items(), _LOOKED_AT)))
        except OSError:
            return False

    def _take(self, seconds: float = 0) -> Snapshot:
        """The caller holds the store."""
        git = self.repository
        # The first copy is packed when it is complete, and that pack is written through.
        limit = {"seconds": seconds, "durable": False} if seconds else {}
        began = time.time_ns()
        listing = self._listed()
        files, notes = listing.files, listing.notes
        last = self._last
        if (last is not None and self._settled and files == self._seen and (last.tree, last.notes) == (self._tree, notes)
                and self._index_file() == self._index_state and last.id in self.taken() and self._is_as_listed(files)):
            return last._replace(listed=files)
        if not files and not os.path.isdir(filesystem_path(self.root)):
            # The whole folder is gone, and Git refuses to work without it.
            self._last = self._write(_EMPTY_TREE, notes)
            return self._last
        if self._index_file() is None:
            self._names, self._tree = frozenset(), None
        elif self._index_file() != self._index_state:
            self._names, self._tree = git.names(), None
        unread: set[str] = set()
        gone = self._names - files.keys()
        # Where another entry opens under the path of a file that is gone, a link or
        # another spelling of its name, Git would take that entry for the file.
        hidden = [path for path in gone if os.path.lexists(filesystem_path(os.path.join(self.root, *path.split("/"))))]
        hidden += self._changed_unseen(files) if self._names else []
        if hidden:
            git.run("update-index", "-z", "--force-remove", "--stdin", input=_listed_z(hidden), **limit)
        entries_changed = bool(hidden)
        if self._names:
            # It names each entry it changes or removes.
            updated = git.run("add", "--update", "--ignore-errors", "--verbose", ok=(0, 1), **limit)
            entries_changed = entries_changed or bool(updated.stdout or updated.returncode)
            if updated.returncode:
                unread.update(filter(None, os.fsdecode(git.run("diff-files", "--name-only", "-z").stdout).split("\0")))
        new = frozenset(files.keys() - (self._names.difference(hidden) if hidden else self._names))
        if new:
            unread |= self._add(new, limit)
        index = self._index_file()
        if self._tree is None or (index != self._index_state and (entries_changed or new)):
            self._tree = git.run("write-tree", **limit).stdout.decode().strip()
            # Nothing else was added, so an index with as many entries has these.
            known = self._names | new
            self._names = known if git.entries() == len(known) else git.names()
            index = self._index_file()
        self._index_state = index   # Git also writes the times of the files into it.
        if self._seen is not None:
            self.grown += sum(now[0] for path, now in files.items() if self._seen.get(path) != now)
        if os.name == "nt":
            self._gone = {path: held for path, held in self._gone.items() if began - held[1] < workspace_scan.NAME_REMEMBERED_NS} | {
                path: (then[2], began) for path, then in (self._seen or {}).items() if path not in files}
        self._seen = files
        self._settled = began - max((max(times[1:3]) for times in files.values()), default=0) > _TIMES_SETTLE_NS
        if unread:
            notes = notes._replace(unread=tuple(sorted(unread.union(notes.unread))))
        if last is None or (last.tree, last.notes) != (self._tree, notes) or last.id not in self.taken():
            last = self._write(self._tree, notes)
            self._last = last
        return last._replace(listed=files)

    def _add(self, new: frozenset[str], limit: dict) -> set[str]:
        """Store files the index does not have; returns those that cannot be read."""
        unread: set[str] = set()
        if len(new) > _PACKED_FROM:
            self.stored.store_contents(
                (Path(filesystem_path(os.path.join(self.root, *path.split("/")))) for path in sorted(new)),
                seconds=limit.get("seconds", COMMAND_SECONDS))
        while True:
            pending = new - unread
            try:
                if pending:
                    self.repository.run("update-index", "-z", "--add", "--replace", "--remove", "--stdin",
                                        input=_listed_z(sorted(pending)), **limit)
                return unread
            except GitFailed:
                held = {path for path in pending if not self._readable(path)}
                if not held:
                    raise
                unread |= held

    def _readable(self, path: str) -> bool:
        try:
            with open(filesystem_path(os.path.join(self.root, *path.split("/"))), "rb") as stream:
                stream.read(1)
        except FileNotFoundError:
            return True  # Gone since it was listed, which Git accepts.
        except OSError:
            return False
        return True

    def _write(self, tree: str, notes: Notes) -> Snapshot:
        """Make the snapshot of a tree of files and its notes."""
        moment = time.time()
        name = f"refs/snapshots/{time.time_ns()}"
        text = json.dumps(notes.as_json(), ensure_ascii=True, sort_keys=True).encode("ascii")
        stream = (
            b"blob\nmark :1\ndata %d\n%s\ncommit %s\ncommitter OpenProgram <> %d +0000\ndata 0\n"
            % (len(text), text, name.encode(), int(moment))
            + (b"M 040000 %s files\n" % tree.encode() if tree != _EMPTY_TREE else b"")
            + b"M 100644 :1 notes.json\n\ndone\n"
        )
        self.stored.run("fast-import", "--quiet", "--done", input=stream)
        try:
            commit = (self.repository.folder / name).read_text(encoding="ascii").strip()
        except OSError as error:
            raise GitFailed(f"the snapshot was not written: {error}") from error
        _write_json(self.folder / "snapshots.json", {**self.taken(), commit: moment})
        return Snapshot(self.name, commit, self.root, tree, notes, moment)

    # --- the first copy ---------------------------------------------------------

    def _start_from_checkout(self) -> bool:
        """Start from the index of the project's own Git, whose file times save reading every file.

        Its entries are kept only where the stored content is the file byte for byte.
        """
        said = workspace_scan._git(
            self.root, "rev-parse", "--path-format=absolute", "--git-path", "index", "--git-path", "objects",
            "--show-object-format", "--show-cdup", "--show-toplevel")
        lines = os.fsdecode(said or b"").splitlines()
        if len(lines) != 5 or lines[2] != "sha1" or lines[3] or not os.path.isfile(lines[0]):
            return False
        index, objects = lines[:2]
        git = self.repository
        # With its time: an entry as new as the index is one Git reads the file for.
        shutil.copy2(index, git.folder / "index")
        for entry in os.scandir(os.path.dirname(index)):  # The larger part of a split index.
            if entry.name.startswith("sharedindex."):
                shutil.copyfile(entry.path, git.folder / entry.name)
        # Git only reads through this. Before anything is written it goes: a write
        # would touch the objects that are already there, and ``git gc`` may remove them.
        borrowed = git.folder / "objects" / "info" / "alternates"
        borrowed.parent.mkdir(parents=True, exist_ok=True)
        borrowed.write_bytes(os.fsencode(objects) + b"\n")
        git.run("update-index", "--no-split-index", "--no-untracked-cache", "--no-fsmonitor", seconds=_FIRST_COPY_SECONDS)
        for entry in list(git.folder.glob("sharedindex.*")):
            entry.unlink()
        found = self._as_stored(git.run("ls-files", "-s", "-v", "-z", "--debug", seconds=_FIRST_COPY_SECONDS).stdout)
        if found is None:
            return False
        objects, others = found
        # Most folders are as in the last commit: a pack takes less time than a file for each.
        listed = workspace_scan._git(self.root, "ls-tree", "-r", "-d", "-z", "HEAD") or b""
        objects |= {line.split()[2] for line in listed.split(b"\0") if line.split()[1:2] == [b"tree"]}
        if objects:
            git.run("pack-objects", "-q", "--window=0", plain_path(git.folder / "objects" / "pack" / "pack"),
                    input=b"".join(b"%s\n" % name for name in objects), seconds=_FIRST_COPY_SECONDS)
        borrowed.unlink()
        if others:
            git.run("update-index", "-z", "--force-remove", "--stdin", input=b"\0".join(others) + b"\0",
                    seconds=_FIRST_COPY_SECONDS)
        return True

    def _as_stored(self, listed: bytes) -> tuple[set[bytes], list[bytes]] | None:
        """The stored contents that are the files as they are, and the paths of the other entries of a checkout's index."""
        entries, others = {}, []
        end = 0
        for entry in _INDEX_ENTRY.finditer(listed):
            if entry.start() != end:
                return None
            end = entry.end()
            # ``H`` is an ordinary entry; the others are files Git is told to ignore changes of, and conflicts.
            if entry["tag"] != b"H" or entry["stage"] != b"0" or not entry["mode"].startswith(b"100"):
                others.append(entry["path"])
            else:
                entries[entry["path"]] = entry["object"], int(entry["size"])
        if end != len(listed):
            return None
        sizes = dict(line.split()[:2] for line in self.repository.run(
            "cat-file", "--batch-check=%(objectname) %(objectsize)", seconds=_FIRST_COPY_SECONDS,
            input=b"".join(b"%s\n" % name for name, _size in entries.values())).stdout.splitlines())
        # A line-ending rule changes the size of a file; a filter need not.
        others = {*others, *(path for path, (name, size) in entries.items() if sizes.get(name) != b"%d" % size)}
        said = workspace_scan._git(self.root, "check-attr", "-z", "--stdin", "filter", "ident", "working-tree-encoding",
                                   input=b"".join(path + b"\0" for path in entries))
        if said is None:
            return None
        fields = said.split(b"\0")
        others |= {name for name, value in zip(fields[0::3], fields[2::3]) if value not in (b"unspecified", b"unset")}
        return {name for path, (name, _size) in entries.items() if path not in others}, list(others)

    # --- comparing and reading --------------------------------------------------

    def changes(self, before: Snapshot, after: Snapshot) -> Changes:
        """What is different between two snapshots; raises :class:`NoSnapshot` when one cannot be read."""
        for pause in (0.2, 1.0, None):
            try:
                return self._changes(before, after)
            except GitFailed as error:
                # On Windows another program, such as a virus scanner, can hold a file of the store for a moment.
                if pause is None or isinstance(error, GitMissing):
                    raise _refusal(error) from error
                _log.warning("two snapshots of %s are not compared, trying again: %s", self.root, error)
                time.sleep(pause)
        raise AssertionError("unreachable")

    def _changes(self, before: Snapshot, after: Snapshot) -> Changes:
        if before.id == after.id:
            return Changes([], [], [])
        rows, counts = self._differences(before.tree, after.tree)
        path_of = lambda name: os.path.join(self.root, *name.split("/"))
        # A folder that is left out from now on holds thousands of files; those that are as they were are not read.
        for name in [name for name, (_old, new) in rows.items() if new is None and after.notes.why_left_out(name) == "ignored"]:
            if _is_as_listed(path_of(name), (before.listed or {}).get(name)):
                del rows[name]
        removed = [name for name, (_old, new) in rows.items() if new is None]
        created = [name for name, (old, _new) in rows.items() if old is None]
        same = self._same_files(removed, created) if removed and created else {}
        old_modes, new_modes = before.notes.mode_by_path(), after.notes.mode_by_path()
        only_modes = self._only_modes(before, after, old_modes, new_modes, rows)
        digests = self.digests({name for row in rows.values() for name in row if name} | set(only_modes.values()))

        def state(snapshot: Snapshot, modes: dict[str, str], name: str, stored: str | None) -> dict:
            if stored is None:
                return {"kind": "absent"}
            digest, size = digests[stored]
            return {"kind": "regular", "digest": digest, "mode": modes.get(name, snapshot.notes.mode), "size": size,
                    "snapshot": {"store": self.name, "id": snapshot.id, "object": stored}}

        files: list[Change] = []
        unsaved: list[str] = []
        earlier_names = set(same.values())
        for name, (old, new) in rows.items():
            if name in earlier_names:
                continue
            earlier = same.get(name, name)
            if name in same:
                old = rows[earlier][0]
                if old == new:
                    continue  # The same file under another spelling of its name.
            if any(object is not None and object not in digests for object in (old, new)):
                unsaved.append(path_of(name))  # The stored content cannot be read.
                continue
            if earlier in before.notes.unread or (old is None and not before.notes.knows(earlier)):
                if not self._is_still(path_of(name), before.notes.left_out.get(earlier)):
                    unsaved.append(path_of(name))
                continue
            then, now = state(before, old_modes, earlier, old), state(after, new_modes, name, new)
            if new is None and after.notes.why_left_out(name) == "away":
                continue  # Its content was moved off this computer, and reading it would bring it back.
            if name in after.notes.unread or (new is None and not after.notes.knows(name)):
                now = self._present(path_of(name))
                if now.get("digest") == then.get("digest") is not None:
                    continue  # Only no longer covered: the project's Git stopped tracking it, say.
            added, taken = counts.get(name, (None, None))
            large = max(then.get("size", 0), now.get("size", 0)) > _COUNTED_BYTES
            files.append(Change(path_of(name), then, now, added, taken,
                                "available" if added is not None else "large" if large else "binary"))
        for name, stored in only_modes.items():
            if stored in digests:
                files.append(Change(path_of(name), state(before, old_modes, name, stored),
                                    state(after, new_modes, name, stored), 0, 0, "available"))
            else:
                unsaved.append(path_of(name))
        files = _with_moves(files, self._renames(before.tree, after.tree) if removed and created else {}, path_of)
        reported = {change.path for change in files}
        for name, reason in before.notes.left_out.items():
            if (not _same_reason(after.notes.left_out.get(name), reason) and path_of(name) not in reported
                    and not self._is_still(path_of(name), reason)):
                unsaved.append(path_of(name))
        unsaved += [path_of(name) for name, reason in after.notes.left_out.items()
                    if kind_of(reason) in ("large", "link") and name not in before.notes.left_out and name not in rows
                    # A link in the place of a folder is named by the files that went with it.
                    and not (kind_of(reason) == "link" and any(path.startswith(f"{name}/") for path in removed))]
        unsaved += [path_of(name) for name in after.notes.unread if name not in before.notes.unread]
        empty = [path_of(name) for name in before.notes.empty if not os.path.lexists(filesystem_path(path_of(name)))]
        return Changes(files, sorted(set(unsaved) - reported), empty)

    def _only_modes(
        self, before: Snapshot, after: Snapshot, old_modes: dict[str, str], new_modes: dict[str, str], rows: dict,
    ) -> dict[str, str]:
        """``{path: object}`` of the files with the same content and other permission bits."""
        old, new = before.notes, after.notes
        changed = lambda name: name not in rows and old_modes.get(name, old.mode) != new_modes.get(name, new.mode)
        if old.mode == new.mode and not any(map(changed, old_modes.keys() | new_modes.keys())):
            return {}
        held = self._held(after.tree)
        unread = {*old.unread, *new.unread}
        return {name: stored for name, stored in held.items() if changed(name) and name not in unread}

    def _held(self, tree: str) -> dict[str, str]:
        """The stored object of each file in a tree."""
        said = self.stored.run("ls-tree", "-r", "-z", tree).stdout
        return {os.fsdecode(name): row.split()[2].decode("ascii")
                for row, _, name in (line.partition(b"\t") for line in said.split(b"\0") if line)}

    def moved_in(self, before: Snapshot, after: Snapshot, changes: Changes, started_ns: int) -> frozenset[str]:
        """The changed files that were made before ``started_ns`` and were not in the folder then.

        ``checkpoint.helpers._moved_in`` says the same after a scan: a rewind
        cannot know where such a file came from, and it may be the only copy.
        On Windows a folder does not list which file has a name, so one that
        took the place of another is known only by the time it was made.
        """
        listed, gone, inodes, found = before.listed or {}, self._gone, None, {}
        for change in changes.files:
            if change.after["kind"] != "regular" or not change.after.get("size") or change.moved_from:
                continue
            item = workspace_scan.seen_now(change.path)
            if item is None:
                continue
            made, inode = item.signature[2:]
            name = os.path.relpath(change.path, self.root).replace(os.sep, "/")
            earlier = listed.get(name)
            took_a_place = change.before["kind"] != "absent"
            if took_a_place and (earlier is None or not earlier[3] and earlier[2] == made):
                continue
            if inodes is None:
                inodes = {times[3] for times in listed.values()} - {0}
            if inode in inodes:
                continue  # It was here, and was written to.
            if workspace_scan.older_than(change.path, item, started_ns, took_a_place=took_a_place,
                                         names_made={gone[name][0]} if name in gone else ()):
                found[change.path] = change.after
        if not found:
            return frozenset()
        # A copy that kept the times of its original in this folder is not the only one.
        try:
            now = self._held(after.tree)
            originals = {stored for name, stored in self._held(before.tree).items() if now.get(name) == stored}
        except GitFailed:
            _log.warning("the files moved into %s are not told from copies", self.root, exc_info=True)
            originals = set()
        return frozenset(path for path, state in found.items()
                         if (state.get("snapshot") or {}).get("object") not in originals)

    def _differences(self, before: str, after: str) -> tuple[dict, dict]:
        """``({path: (object before, object after)}, {path: (lines added, lines removed)})``."""
        said = self.stored.run(
            "-c", f"core.bigFileThreshold={_COUNTED_BYTES}", "diff-tree", "-r", "-z", "--raw", "--numstat", "--no-renames",
            "--no-ext-diff", "--no-textconv", before, after).stdout
        rows: dict[str, tuple[str | None, str | None]] = {}
        counts: dict[str, tuple[int | None, int | None]] = {}
        parts = iter(said.split(b"\0"))
        for part in parts:
            if part.startswith(b":"):
                _old_mode, _new_mode, old, new, _status = part.decode("ascii").split()
                rows[os.fsdecode(next(parts))] = tuple(None if set(name) == {"0"} else name for name in (old, new))
            elif part:
                added, removed, name = part.split(b"\t", 2)
                counts[os.fsdecode(name)] = (None, None) if added == b"-" else (int(added), int(removed))
        return rows, counts

    def _renames(self, before: str, after: str) -> dict[str, str]:
        """The earlier path of each new file that is an earlier one with other content, as Git finds them."""
        said = self.stored.run("diff-tree", "-r", "-z", "--raw", "-M", "--diff-filter=R", before, after).stdout
        parts = [os.fsdecode(part) for part in said.split(b"\0")]
        return {parts[at + 2]: parts[at + 1] for at in range(0, len(parts) - 2, 3)}

    def _same_files(self, removed: list[str], created: list[str]) -> dict[str, str]:
        """The path each new file was stored under before, when that path still opens it.

        So it is with a name changed only in case, and with a folder that was
        renamed and left a link: nothing is gone and nothing is new.
        """
        def identity(name: str) -> tuple | None:
            try:
                info = os.stat(filesystem_path(os.path.join(self.root, *name.split("/"))))
            except OSError:
                return None
            return info.st_dev, info.st_ino

        there = {found: name for name in removed if (found := identity(name))}
        return {name: there[found] for name in created if (found := identity(name)) in there} if there else {}

    @staticmethod
    def _is_still(path: str, reason: object) -> bool:
        """Whether the large file a snapshot left out is there as it was."""
        try:
            info = os.lstat(filesystem_path(path))
        except OSError:
            return False
        return reason == ["large", info.st_size, info.st_mtime_ns]

    @staticmethod
    def _present(path: str) -> dict:
        """What is at a path the later snapshot left out: its content is not stored."""
        native = filesystem_path(path)
        try:
            info = os.lstat(native)
            if is_link_metadata(info):
                return {"kind": "symlink"}
            if not os.path.isfile(native):
                return {"kind": "directory" if os.path.isdir(native) else "special"}
            with open(native, "rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
        except FileNotFoundError:
            return {"kind": "absent"}
        except OSError:
            return {"kind": "unavailable"}
        return {"kind": "regular", "digest": f"sha256:{digest}", "mode": f"{info.st_mode & 0o7777:04o}", "size": info.st_size}

    def digests(self, objects: Iterable[str]) -> dict[str, tuple[str, int]]:
        """``(sha256, size)`` of each stored content that can be read."""
        wanted = set(objects)
        found = {name: self._digests[name] for name in wanted if name in self._digests}
        for name, size, pieces in self.stored.contents(sorted(wanted - found.keys())):
            digest = hashlib.sha256()
            for piece in pieces:
                digest.update(piece)
            found[name] = self._digests[name] = f"sha256:{digest.hexdigest()}", size
        while len(self._digests) > _KNOWN_DIGESTS:
            self._digests.popitem(last=False)
        return found


#: The object id Git gives a folder with nothing in it.
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_INDEX_ENTRY = re.compile(
    rb"(?P<tag>\S) (?P<mode>\d{6}) (?P<object>[0-9a-f]{40}) (?P<stage>\d)\t(?P<path>[^\0]*)\0"
    rb"  [^\n]*\n  mtime: (?P<seconds>\d+):(?P<ns>\d+)\n(?:  [^\n]*\n){2}  size: (?P<size>\d+)\t[^\n]*\n")


def _same_reason(first: str | list | None, second: str | list | None) -> bool:
    """Whether what two snapshots left out at a path is the same. Not every note of a link names its target."""
    return first == second or "link" in (first, second) and kind_of(first) == kind_of(second)


def _is_as_listed(path: str, listed: tuple[int, int, int, int] | None) -> bool:
    """Whether a file still has the size and the times of :attr:`Listing.files`."""
    try:
        info = os.lstat(filesystem_path(path))
    except OSError:
        return False
    return listed is not None and listed[:3] == (info.st_size, info.st_mtime_ns, info.st_ctime_ns) and listed[3] in (
        0, info.st_ino)


def _listed_z(paths: Iterable[str]) -> bytes:
    return b"".join(os.fsencode(path) + b"\0" for path in paths)


def _with_moves(files: list[Change], renamed: dict[str, str], path_of) -> list[Change]:
    """``files`` with the earlier path of each one that was moved, by its content or as Git found it."""
    key = lambda state: state.get("digest") if state.get("size") else None
    gone = {change.path: change for change in files if change.after["kind"] == "absent"}
    moved = {path_of(name): path_of(earlier) for name, earlier in renamed.items() if path_of(earlier) in gone}
    moved |= pair_moves(
        {change.path: key(change.after) for change in files
         if change.after["kind"] == "regular" and key(change.after) != key(change.before)},
        {path: key(change.before) for path, change in gone.items()})
    return [change._replace(moved_from=moved.get(change.path)) for change in files]


_stores: dict[str, ProjectSnapshots] = {}
_stores_lock = threading.Lock()


def known_stores() -> list[ProjectSnapshots]:
    """The stores of this process, also of folders that got no snapshots."""
    with _stores_lock:
        return list(_stores.values())


def recorded_root(folder: str | Path) -> str:
    """The spelling of a project folder that its files are recorded and compared under."""
    return workspace_scan._scan_root(folder, resolved_path(folder))


def open_store(folder: str | Path) -> ProjectSnapshots:
    """The store of a project folder; raises :class:`NoSnapshot` where there may be none."""
    root = recorded_root(folder)
    home = os.path.normcase(resolved_path(os.path.expanduser("~")))
    if under(home, os.path.normcase(resolved_path(folder))):
        raise NoSnapshot("home")
    place = str(stores_folder() / store_name(root))
    with _stores_lock:
        found = _stores.get(place)
        if found is None:
            found = _stores[place] = ProjectSnapshots(root)
        found.used = time.monotonic()
        for other in _stores.values():
            if found.used - other.used > workspace_scan.KEPT_SECONDS:
                other.forget()
        return found


__all__ = ["Change", "Changes", "NoSnapshot", "ProjectSnapshots", "Snapshot", "known_stores", "open_store", "stores_folder"]
