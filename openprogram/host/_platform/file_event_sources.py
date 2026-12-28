"""How each platform tells of changed files: what :mod:`file_events` asks for its notices.

* macOS: one FSEvents stream over the smallest set of folders. A stream tells
  of everything below its folders, of a folder that does not exist yet too, and
  says when it dropped notices.
* Linux and Windows: ``watchfiles`` (inotify, ReadDirectoryChangesW). One
  watcher holds every folder whose entries are asked for, and each tree has its
  own, so a folder added later does not make the operating system go through a
  tree again. A tree takes one inotify watch per folder in it; where the
  system's limit is reached the tree is refused, and the hub looks at it.
* Neither: every folder is refused.

FSEvents is used directly because ``watchfiles`` hands its folders to the
``notify`` crate one by one, which stops its stream and starts another for each:
``n`` folders made ``n`` streams at every change of the set. It also drops the
notice that asks for a new look (``kFSEventStreamEventFlagMustScanSubDirs``).

Everything here runs on the hub's thread, except :meth:`Source.wake`.
"""
from __future__ import annotations

import ctypes
import logging
import os
import secrets
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator, Optional

from .filesystem import PRIVATE_DIRECTORY_MODE, folder_identity, under
from .processes import process_alive

_log = logging.getLogger(__name__)

#: How long the operating system gathers notices of the same files.
LATENCY_SECONDS = 0.2
_PROBES = "openprogram-file-events-"
_Identity = Optional[tuple[int, int]]


@dataclass
class Batch:
    """What a wait brought."""

    #: Files and folders that changed.
    paths: list[str] = field(default_factory=list)
    #: Folders of which notices were dropped: anything in them may have changed.
    dropped: list[str] = field(default_factory=list)
    #: The probes the newest watcher told of.
    probes: list[int] = field(default_factory=list)
    #: The folders have to be placed again (one was removed, or made).
    unsettled: bool = False


@dataclass(frozen=True)
class Placed:
    """What became of the folders asked for."""

    #: A new watcher runs: what changed before it did may not be told.
    replaced: bool = False
    #: Folders nothing will be told of.
    refused: frozenset[str] = frozenset()


def smallest(folders: Iterable[str]) -> frozenset[str]:
    """``folders`` without those inside another of them."""
    kept: list[str] = []
    for folder in sorted(folders, key=lambda each: (each.count(os.sep), each)):
        if not any(under(folder, root) for root in kept):
            kept.append(folder)
    return frozenset(kept)


class Source:
    """Nothing is told here: every folder is refused."""

    def __init__(self) -> None:
        self._woken = threading.Event()
        # Not to be guessed: where the temporary folder is everyone's, another user could put
        # a link to one of our files in its place.
        self.probes = os.path.join(os.path.realpath(tempfile.gettempdir()), f"{_PROBES}{os.getpid()}-{secrets.token_hex(6)}")
        #: How many watchers the operating system was asked for.
        self.made = 0

    def begin(self) -> None:
        """Called once on the hub's thread before anything else."""

    def place(self, flat: set[str], trees: set[str], exact: bool) -> Placed:
        """Have changes told of the entries of ``flat`` and of everything in ``trees``.
        Unless ``exact``, a watcher that also tells of folders no longer asked for stays."""
        return Placed(refused=frozenset(flat | trees))

    def wait(self, timeout: float | None) -> Batch:
        """What changed; empty once ``timeout`` passed or :meth:`wake` was called."""
        self._woken.wait(timeout)
        self._woken.clear()
        return Batch()

    def wake(self) -> None:
        self._woken.set()

    def drop_old(self) -> None:
        """End the watchers a new one replaced, whether they told everything or not."""

    def renew(self) -> None:
        """Ask the system again for what is followed; nothing was told for long."""

    def close(self) -> None:
        pass

    def probe(self, number: int) -> None:
        """Change a file of our own; the notice of it says that notices arrive, and how late."""
        os.makedirs(self.probes, mode=PRIVATE_DIRECTORY_MODE, exist_ok=True)
        with open(os.path.join(self.probes, str(number)), "wb"):
            pass
        try:
            os.unlink(os.path.join(self.probes, str(number - 1)))
        except FileNotFoundError:
            pass

    def forget_probes(self) -> None:
        """Remove our own files, and those of processes that were killed; another source of
        this process may still be ending."""
        for found in Path(self.probes).parent.glob(f"{_PROBES}*"):
            owner = found.name.removeprefix(_PROBES).partition("-")[0]
            if str(found) == self.probes or owner.isdigit() and not process_alive(int(owner)):
                shutil.rmtree(found, ignore_errors=True)

    def _probe_number(self, path: str) -> int | None:
        folder, name = os.path.split(path)
        return int(name) if folder == self.probes and name.isdigit() else None


# -- macOS -------------------------------------------------------------------

_MUST_SCAN_SUBDIRS = 0x1
_NO_DEFER, _FILE_EVENTS = 0x2, 0x10
_SINCE_NOW = 0xFFFFFFFFFFFFFFFF
_UTF8 = 0x08000100
_MNT_LOCAL = 0x1000


class _Frameworks:
    """The few functions of CoreFoundation and FSEvents used here."""

    def __init__(self) -> None:
        pointer = ctypes.c_void_p
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        events = ctypes.CDLL("/System/Library/Frameworks/CoreServices.framework/CoreServices")
        self.Callback = ctypes.CFUNCTYPE(
            None, pointer, pointer, ctypes.c_size_t, ctypes.POINTER(ctypes.c_char_p),
            ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint64))
        self.Perform = ctypes.CFUNCTYPE(None, pointer)

        def function(library: ctypes.CDLL, name: str, result, *arguments):
            found = getattr(library, name)
            found.restype, found.argtypes = result, arguments
            return found

        self.string = function(cf, "CFStringCreateWithBytes", pointer, pointer, ctypes.c_char_p,
                               ctypes.c_long, ctypes.c_uint32, ctypes.c_ubyte)
        self.array = function(cf, "CFArrayCreate", pointer, pointer, ctypes.POINTER(pointer), ctypes.c_long, pointer)
        self.release = function(cf, "CFRelease", None, pointer)
        self.current_loop = function(cf, "CFRunLoopGetCurrent", pointer)
        self.run_loop = function(cf, "CFRunLoopRunInMode", ctypes.c_int32, pointer, ctypes.c_double, ctypes.c_ubyte)
        self.wake_loop = function(cf, "CFRunLoopWakeUp", None, pointer)
        self.make_source = function(cf, "CFRunLoopSourceCreate", pointer, pointer, ctypes.c_long, pointer)
        self.add_source = function(cf, "CFRunLoopAddSource", None, pointer, pointer, pointer)
        self.signal_source = function(cf, "CFRunLoopSourceSignal", None, pointer)
        self.invalidate_source = function(cf, "CFRunLoopSourceInvalidate", None, pointer)
        self.array_calls = ctypes.addressof(ctypes.c_char.in_dll(cf, "kCFTypeArrayCallBacks"))
        self.mode = pointer.in_dll(cf, "kCFRunLoopDefaultMode")
        self.create = function(events, "FSEventStreamCreate", pointer, pointer, self.Callback, pointer, pointer,
                               ctypes.c_uint64, ctypes.c_double, ctypes.c_uint32)
        self.schedule = function(events, "FSEventStreamScheduleWithRunLoop", None, pointer, pointer, pointer)
        self.start = function(events, "FSEventStreamStart", ctypes.c_ubyte, pointer)
        self.stop = function(events, "FSEventStreamStop", None, pointer)
        self.invalidate = function(events, "FSEventStreamInvalidate", None, pointer)
        self.release_stream = function(events, "FSEventStreamRelease", None, pointer)


class _SourceContext(ctypes.Structure):
    _fields_ = [("version", ctypes.c_long), *((name, ctypes.c_void_p) for name in (
        "info", "retain", "release", "describe", "equal", "hash", "schedule", "cancel", "perform"))]


class FSEvents(Source):
    """One stream; for a moment two, while the one it replaces still has notices to deliver."""

    def __init__(self) -> None:
        super().__init__()
        self._api = _Frameworks()
        self._told = self._api.Callback(self._tell)
        self._nothing = self._api.Perform(lambda _info: None)
        context = _SourceContext(perform=ctypes.cast(self._nothing, ctypes.c_void_p).value)
        self._lock = threading.Lock()
        self._loop: int | None = None
        # A signal given before the loop runs is kept by its source.
        self._waker = self._api.make_source(None, 0, ctypes.addressof(context))
        #: Streams with their folders, the newest last.
        self._streams: list[tuple[int, frozenset[str]]] = []
        self._batch = Batch()
        #: The last probe written, now and before the newest stream started.
        self._last_probe = self._replaced_at = 0
        self._drained = False

    def begin(self) -> None:
        with self._lock:
            self._loop = self._api.current_loop()
            self._api.add_source(self._loop, self._waker, self._api.mode)

    def probe(self, number: int) -> None:
        self._last_probe = number
        super().probe(number)

    def place(self, flat: set[str], trees: set[str], exact: bool) -> Placed:
        refused = {folder for folder in flat if _wide(folder)}
        refused |= {folder for folder in (flat | trees) - refused if not (_nameable(folder) and _told_of(folder))}
        wanted = (flat | trees) - refused
        if not wanted:
            if exact and self._streams:
                for stream, _roots in self._streams:
                    self._end(stream)
                self._streams.clear()
            return Placed(refused=frozenset(refused))
        roots = smallest(wanted | {self.probes})
        if self._streams:
            now = self._streams[-1][1]
            if roots == now or (not exact and all(any(under(root, held) for held in now) for root in roots)):
                return Placed(refused=frozenset(refused))
        if not self._start(roots):
            return Placed(refused=frozenset(flat | trees))
        return Placed(replaced=True, refused=frozenset(refused))

    def _start(self, roots: frozenset[str]) -> bool:
        api = self._api
        names = [api.string(None, raw, len(raw), _UTF8, 0) for raw in map(os.fsencode, sorted(roots))]
        paths = api.array(None, (ctypes.c_void_p * len(names))(*names), len(names), api.array_calls)
        stream = api.create(None, self._told, None, paths, _SINCE_NOW, LATENCY_SECONDS, _FILE_EVENTS | _NO_DEFER)
        for held in (*names, paths):
            api.release(held)
        if not stream:
            return False
        api.schedule(stream, self._loop, api.mode)
        self.made += 1
        if not api.start(stream):
            self._end(stream, started=False)
            return False
        self._streams.append((stream, roots))
        self._replaced_at = self._last_probe
        return True

    def _end(self, stream: int, *, started: bool = True) -> None:
        if started:
            self._api.stop(stream)
        self._api.invalidate(stream)
        self._api.release_stream(stream)

    def renew(self) -> None:
        if self._streams:
            self._start(self._streams[-1][1])

    def drop_old(self) -> None:
        while len(self._streams) > 1:
            self._end(self._streams.pop(0)[0])

    def _tell(self, stream: int, _info, count: int, paths, flags, _ids) -> None:
        batch = self._batch
        for index in range(count):
            path, flag = os.fsdecode(paths[index]), flags[index]
            if flag & _MUST_SCAN_SUBDIRS:
                batch.dropped.append(path.rstrip(os.sep) or os.sep)
                continue
            number = self._probe_number(path)
            if number is None:
                if path != self.probes:
                    batch.paths.append(path)
            elif self._streams and stream == self._streams[-1][0]:
                batch.probes.append(number)
            elif number > self._replaced_at:
                # Notices come in order: the old stream told all that came before the new one.
                self._drained = True

    def wait(self, timeout: float | None) -> Batch:
        self._api.run_loop(self._api.mode, 1e9 if timeout is None else max(0.0, timeout), 1)
        if self._drained:
            self._drained = False
            self.drop_old()
        batch, self._batch = self._batch, Batch()
        return batch

    def wake(self) -> None:
        with self._lock:
            if self._waker is not None:
                self._api.signal_source(self._waker)
                if self._loop is not None:
                    self._api.wake_loop(self._loop)

    def close(self) -> None:
        for stream, _roots in self._streams:
            self._end(stream)
        self._streams.clear()
        with self._lock:
            waker, self._waker, self._loop = self._waker, None, None
        self._api.invalidate_source(waker)
        self._api.release(waker)


def _state_dir() -> str:
    """This profile's state folder, resolved without importing upper layers."""
    explicit = (os.environ.get("OPENPROGRAM_DATA_DIR") or "").strip()
    if explicit:
        return os.path.realpath(os.path.expanduser(explicit))
    profile = (os.environ.get("OPENPROGRAM_PROFILE") or "").strip()
    name = f".openprogram-{profile}" if profile else ".openprogram"
    return os.path.realpath(os.path.join(os.path.expanduser("~"), name))


def _wide(folder: str) -> bool:
    """Whether a stream over ``folder``, whose entries alone are asked for, would bring the
    notices of the whole home folder, of every temporary file, or of the state folder's
    continuously written logs and conversation databases."""
    home = os.path.realpath(os.path.expanduser("~"))
    state = _state_dir()
    return (
        under(home, folder)
        or under(state, folder)
        or folder in (
            "/private/tmp",
            os.path.realpath(tempfile.gettempdir()),
            os.path.join(state, "logs"),
        )
    )


def _nameable(folder: str) -> bool:
    """Whether the system takes the name: CoreFoundation makes no string of other bytes than
    UTF-8, and an array with a missing one ends the process."""
    try:
        return bool(folder.encode("utf-8"))
    except UnicodeEncodeError:
        return False


def _told_of(folder: str) -> bool:
    """FSEvents tells nothing of what another computer changes on a network volume."""
    while not os.path.exists(folder) and folder != os.path.dirname(folder):
        folder = os.path.dirname(folder)
    libc = ctypes.CDLL(None)
    statfs = getattr(libc, "statfs$INODE64", None) or libc.statfs
    found = ctypes.create_string_buffer(4096)
    if statfs(os.fsencode(folder), found) != 0:
        return True
    return bool(int.from_bytes(found.raw[64:68], sys.byteorder) & _MNT_LOCAL)


# -- Linux and Windows -------------------------------------------------------

def nearest(folder: str) -> str:
    """``folder``, or its nearest parent that exists."""
    while not os.path.isdir(folder) and folder != os.path.dirname(folder):
        folder = os.path.dirname(folder)
    return folder


class Watchfiles(Source):
    """``watchfiles`` watchers, asked in turn for what they gathered."""

    #: So many changes at once may have overrun the system's buffer, which ``watchfiles`` does not say.
    BURST = 100 if os.name == "nt" else 4000

    def __init__(self) -> None:
        super().__init__()
        import watchfiles  # noqa: F401 - without it there is no such source

        log = logging.getLogger("watchfiles.main")
        if log.level < logging.WARNING:  # it logs every batch, into a file it may watch
            log.setLevel(logging.WARNING)
        # Folders with their identity: a watch belongs to the folder, not to its name, so one
        # put in its place has none.
        self._flat: tuple[dict[str, _Identity], Iterator | None] = ({}, None)
        self._trees: dict[str, tuple[_Identity, Iterator]] = {}
        #: Where something is awaited that does not exist: the folder watched for it.
        self._awaited: dict[str, str] = {}
        self._kept = Batch()

    def place(self, flat: set[str], trees: set[str], exact: bool) -> Placed:
        os.makedirs(self.probes, mode=PRIVATE_DIRECTORY_MODE, exist_ok=True)
        wanted_trees = {tree: folder_identity(tree) for tree in smallest(filter(os.path.isdir, trees))}
        asked = flat | (trees - wanted_trees.keys()) | {self.probes}
        self._awaited = {folder: nearest(folder) for folder in asked if not os.path.isdir(folder)}
        wanted_flat = {
            folder: folder_identity(folder)
            for folder in (*self._awaited.values(), *(asked - self._awaited.keys()))
            if not any(under(folder, tree) for tree in wanted_trees)}
        replaced, refused = False, set()
        for tree in [tree for tree, (held, _made) in self._trees.items() if wanted_trees.get(tree) != held]:
            self._harvest(self._trees.pop(tree)[1]).close()
        for tree in sorted(wanted_trees - self._trees.keys()):
            made = self._watcher([tree], recursive=True)
            if made is None:
                refused.add(tree)
            else:
                self._trees[tree], replaced = (wanted_trees[tree], made), True
        if wanted_flat != self._flat[0]:
            old, made = self._flat[1], self._watcher(sorted(wanted_flat), recursive=False)
            if made is None:
                refused |= wanted_flat.keys()
            if old is not None:
                self._harvest(old).close()
            self._flat, replaced = (wanted_flat if made else {}, made), True
        return Placed(replaced, frozenset(
            folder for folder in flat | trees if any(under(folder, each) for each in refused)))

    def _watcher(self, folders: list[str], *, recursive: bool) -> Iterator | None:
        import watchfiles

        self.made += 1
        # Asked with a timeout of a millisecond, it answers with what it has.
        made = watchfiles.watch(*folders, watch_filter=None, debounce=50, step=1, rust_timeout=1,
                                yield_on_timeout=True, recursive=recursive, raise_interrupt=False,
                                ignore_permission_denied=True)
        try:
            self._sort(next(made))
        except (OSError, RuntimeError, StopIteration) as failed:
            _log.warning("the system gives no file events for %d folder(s); they are looked at: %s",
                         len(folders), failed)
            return None
        return made

    def _harvest(self, watcher: Iterator) -> Iterator:
        try:
            self._sort(next(watcher))
        except (OSError, RuntimeError, StopIteration):
            self._kept.unsettled = True
        return watcher

    def _sort(self, changed: Iterable[tuple[int, str]]) -> None:
        batch, count = self._kept, 0
        for kind, path in changed:
            count += 1
            number = self._probe_number(path)
            if number is not None:
                batch.probes.append(number)
                continue
            if path == self.probes:
                continue
            batch.paths.append(path)
            if kind == 1 and os.path.isdir(path):
                # What was put in it before it had a watch of its own is not told.
                batch.dropped.append(path)
        if count >= self.BURST:
            batch.dropped += [*self._trees, *self._flat[0]]

    def wait(self, timeout: float | None) -> Batch:
        until = None if timeout is None else time.monotonic() + timeout
        while True:
            watchers = [*((tree, made) for tree, (_held, made) in self._trees.items()), ("", self._flat[1])]
            for tree, watcher in watchers:
                if watcher is None:
                    continue
                try:
                    self._sort(next(watcher))
                except (OSError, RuntimeError, StopIteration):  # its folder is gone
                    self._kept.unsettled = True
                    if tree:
                        self._trees.pop(tree)[1].close()
                    else:
                        self._flat = ({}, None)
            batch = self._kept
            if batch.paths and (any(nearest(folder) != held for folder, held in self._awaited.items())
                                or any(folder_identity(folder) != held for folder, held in self._followed())):
                batch.unsettled = True
            left = None if until is None else until - time.monotonic()
            if batch != Batch() or (left is not None and left <= 0):
                break
            if self._woken.wait(LATENCY_SECONDS if left is None else min(LATENCY_SECONDS, left)):
                self._woken.clear()
                break
        self._kept = Batch()
        return batch

    def close(self) -> None:
        for watcher in (*(made for _held, made in self._trees.values()), self._flat[1]):
            if watcher is not None:
                watcher.close()
        self._trees.clear()
        self._flat = ({}, None)

    def _followed(self) -> Iterator[tuple[str, _Identity]]:
        yield from ((tree, held) for tree, (held, _made) in self._trees.items())
        yield from self._flat[0].items()


def for_this_platform() -> Source:
    try:
        return FSEvents() if sys.platform == "darwin" else Watchfiles()
    except (OSError, AttributeError, ImportError):
        _log.warning("this system gives no file events; watched files are looked at", exc_info=True)
        return Source()


__all__ = ["Batch", "FSEvents", "LATENCY_SECONDS", "Placed", "Source", "Watchfiles", "for_this_platform",
           "nearest", "smallest"]
