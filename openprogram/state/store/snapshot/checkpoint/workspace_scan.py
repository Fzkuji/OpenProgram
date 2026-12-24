"""What a workspace's files are before and after a shell command.

A command can change any file, so each scan reads the stat of every file it
covers; what it read last time (the entries of each folder, the kept
contents) is taken again wherever the stat says nothing changed. The scan
after one command is not the start of the next: the user and other turns
write in between.

A folder without Git, and in a checkout every folder Git tracks nothing in,
is covered up to a number of files, those nearest the root first. The folders
Git tracks files in are covered whole. The content a file had before the
command is one of two things:

* bytes read before the command, last modified files first, up to a budget;
* the file's Git object, when Git's index recorded the very stat the file had
  then. The index is kept as it was before the command, and only read when
  such a file changed.
"""
from __future__ import annotations

from bisect import bisect_left
from collections import OrderedDict, deque
from collections.abc import Collection, Container
from concurrent.futures import ThreadPoolExecutor
import hashlib
import logging
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import NamedTuple

from openprogram.host._platform.filesystem import filesystem_path, is_link_metadata, made_ns, remove_file, resolved_path, under
from openprogram.state.files.git_long_paths import LONG_PATH_OPTIONS

from .paths import recorded_path

_log = logging.getLogger(__name__)

SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".file-recovery", "dist", "build",
})
MAX_FILE_BYTES = 512 * 1024
#: Files and folders covered where Git tracks nothing.
MAX_FILES = 4096
#: Files covered in the folders Git tracks files in; the stats of so many
#: take about a third of a second.
MAX_TRACKED_FILES = 100_000
MAX_CONTENT_BYTES = 4 * 1024 * 1024
#: Files read before a command only for their digest, together; about 10 ms.
MAX_DIGEST_BYTES = 16 * 1024 * 1024

#: What the Worker keeps of all workspaces together, least recently used
#: dropped first, and for how long after the last command in one.
MAX_KEPT_BYTES = 64 * 1024 * 1024
KEPT_SECONDS = 30 * 60
#: One file's path, stat and place in the dictionaries, measured.
_ENTRY_BYTES = 600

#: A second write within the clock tick of the file system leaves the same
#: stat. What was read is taken again only if it was read this much later.
_TICK_NS = 20_000_000
_COARSE_TICK_NS = 2_000_000_000
#: On macOS a program that sets a file's last change to an earlier time also sets when it was made.
_MADE_FOLLOWS_CHANGE = sys.platform == "darwin"
#: Windows remembers for so long which name a file had when it goes, and when that file was made.
NAME_REMEMBERED_NS = 15 * 10**9
_GIT_SECONDS = 20
#: Contents read at the same time. A virus scanner looks at a file when it is
#: opened: on Windows 2,500 small files took 25 s one after another and 2 s so.
_READERS = 8
#: Fewer files than this are read one after another.
_FEW_FILES = 16
#: Windows' attributes ``OFFLINE`` and ``RECALL_ON_DATA_ACCESS``: the content is
#: not on this computer, and reading it makes OneDrive or the like download it.
_NOT_HERE = 0x1000 | 0x400000


class SeenFile(NamedTuple):
    #: mtime_ns, size, ctime_ns (on Windows the time the file was made), inode
    signature: tuple[int, int, int, int]
    mode_bits: int
    device: int
    content: bytes | None = None
    #: The content is not on this computer (:data:`_NOT_HERE`), so it is not read.
    away: bool = False
    #: The digest of content that is not kept (:meth:`Workspace.name_contents`).
    digest: str | None = None

    @property
    def size(self) -> int:
        return self.signature[1]

    @property
    def mode(self) -> str:
        return f"{self.mode_bits:04o}"


class _Listing(NamedTuple):
    """The entries of a folder, each kind in order."""
    signature: tuple[int, int, int]
    #: Everything but folders: links and devices too.
    files: tuple[str, ...]
    folders: tuple[str, ...]
    #: Folders that are not looked into.
    skipped: tuple[str, ...]
    reusable: bool
    #: The folder's access rights, where they were read.
    mode_bits: int | None = None


#: A folder that could not be read: what it holds is not known.
_UNREADABLE = _Listing((0, 0, 0), (), (), (), False)


class Index(NamedTuple):
    """Git's index as it was when the command started."""
    signature: tuple[int, int, int]
    path: str
    data: bytes


def _coarse(moment_ns: int) -> bool:
    """Whether a timestamp may come from a file system that counts in
    hundredths of a second or more, as FAT does."""
    return moment_ns % 10_000_000 == 0


def _settled(moment_ns: int, now_ns: int) -> bool:
    return now_ns - moment_ns > (_COARSE_TICK_NS if _coarse(moment_ns) else _TICK_NS)


def _keeps_program_state(folder: str) -> bool:
    """Whether a folder in the user's home folder belongs to programs, not to the user's work."""
    name = os.path.basename(folder)
    return name.startswith(".") or name in {"Library", "AppData"}


def _native(path: str) -> str:
    """``path`` as the system opens it: past ``MAX_PATH``, Windows needs another spelling."""
    return path if os.name != "nt" or len(path) < 248 else filesystem_path(path)


def read_regular_nofollow(
    path: str | Path, *, inode: int, device: int,
) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(_native(os.fspath(path)), flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_dev != device
            or info.st_ino != inode
            or info.st_size > MAX_FILE_BYTES
        ):
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                return None
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def _signature(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_mtime_ns, info.st_size, info.st_ctime_ns, info.st_ino


def _away(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & _NOT_HERE)


def _seen(info: os.stat_result) -> SeenFile:
    return SeenFile(_signature(info), stat.S_IMODE(info.st_mode), info.st_dev, away=_away(info))


def seen_now(path: str) -> SeenFile | None:
    """The ordinary file at ``path``, whether or not a scan reaches it."""
    try:
        info = os.lstat(_native(path))
    except OSError:
        return None
    return _seen(info) if stat.S_ISREG(info.st_mode) else None


def older_than(
    path: str, item: SeenFile, moment_ns: int, *, took_a_place: bool = False, names_made: Collection[int] = (),
) -> bool:
    """Whether the file now at ``path`` was there before ``moment_ns``, so that it was somewhere else then.

    It was when it had been made by then. A last change before ``moment_ns`` counts
    too, but a copy that keeps the times of its original has one: with ``took_a_place``
    it counts only where the time the file was made is not known.

    Two systems give another time than the one a file was made at. macOS sets it to
    the last change when a program sets that to an earlier time. Windows gives a file
    that takes a name the time of the one that had the name shortly before;
    ``names_made`` are those of the files known to have had this one.
    """
    try:
        info = os.lstat(_native(path))
    except OSError:
        return False
    if (info.st_dev, info.st_ino) != (item.device, item.signature[3]):
        return False
    made = made_ns(path, info)
    if made in names_made:
        made = None
    # Python has the time only to a part of a microsecond on macOS.
    was_set = _MADE_FOLLOWS_CHANGE and made is not None and abs(made - info.st_mtime_ns) < 1000
    if made is not None and _settled(made, moment_ns) and not (took_a_place and was_set):
        return True
    return (made is None or not took_a_place) and _settled(info.st_mtime_ns, moment_ns)


def digest_of(content: bytes) -> str:
    return f"sha256:{hashlib.sha256(content).hexdigest()}"


def read_seen(path: str, item: SeenFile) -> bytes | None:
    return None if item.away else read_regular_nofollow(path, inode=item.signature[3], device=item.device)


def digest_seen(path: str, item: SeenFile) -> str | None:
    """The digest of a file's content, read in parts. The file may have a second name: nothing is written through this one."""
    if item.away:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        with open(os.open(_native(path), flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino, info.st_size) != (
                    item.device, item.signature[3], item.size):
                return None
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            after = os.fstat(stream.fileno())
            return f"sha256:{digest}" if (after.st_mtime_ns, after.st_size) == (info.st_mtime_ns, info.st_size) else None
    except OSError:
        return None


# --- Git -------------------------------------------------------------------

#: Variables that would point Git at another repository than the folder's.
_GIT_PLACE = frozenset({"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR"})


def _git(root: str, *args: str, input: bytes | None = None, index: str | None = None) -> bytes | None:
    """A git command that only reads: no lock, hook, monitor or download."""
    from openprogram.host._platform.process_ownership import run_with_deadline

    env = {name: value for name, value in os.environ.items() if name not in _GIT_PLACE}
    env |= {"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C",
            "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "none", "GIT_NO_REPLACE_OBJECTS": "1"}
    if index is not None:
        env |= {"GIT_INDEX_FILE": index, "GIT_LITERAL_PATHSPECS": "1"}
    try:
        ran = run_with_deadline(
            ["git", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}", *LONG_PATH_OPTIONS,
             "-C", root, *args],
            input=input, **({} if input is not None else {"stdin": subprocess.DEVNULL}),
            stderr=subprocess.DEVNULL, env=env, timeout=_GIT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    # check-ignore answers 1 when it names nothing.
    return ran.stdout if ran.returncode == 0 or (args[0] == "check-ignore" and ran.returncode == 1) else None


def _index_path(root: str) -> str | None:
    """The index file of the checkout ``root`` is in."""
    folder = root
    while True:
        marker = os.path.join(folder, ".git")
        try:
            info = os.stat(marker)
        except OSError:
            info = None
        if info is not None:
            if stat.S_ISDIR(info.st_mode):
                return os.path.join(marker, "index")
            try:
                text = Path(marker).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return None
            place = text.removeprefix("gitdir:").strip()
            return os.path.join(folder, place, "index") if text.startswith("gitdir:") and place else None
        parent = os.path.dirname(folder)
        if parent == folder:
            return None
        folder = parent


_INDEX_ENTRY = re.compile(
    rb"(?P<mode>\d{6}) (?P<object>[0-9a-f]{40,64}) (?P<stage>\d)\t(?P<path>[^\0]*)\0"
    rb"  ctime: (?P<ctime>\d+):(?P<ctime_ns>\d+)\n  mtime: (?P<mtime>\d+):(?P<mtime_ns>\d+)\n"
    rb"  dev: \d+\tino: (?P<inode>\d+)\n  uid: \d+\tgid: \d+\n  size: (?P<size>\d+)\t[^\n]*\n")
_FOLD = 0xFFFFFFFF


def _recorded_as(entry: re.Match, item: SeenFile, index_mtime_ns: int) -> bool:
    """Whether the index entry was made from the file as the scan saw it.

    An entry not older than the index itself proves nothing: the file could
    have been written again in the same tick (Git's "racy" entries).
    """
    mtime_ns, size, ctime_ns, inode = item.signature
    held = {name: int(entry[name]) for name in ("ctime", "ctime_ns", "mtime", "mtime_ns", "inode", "size")}
    return (
        entry["mode"].startswith(b"100") and entry["stage"] == b"0" and mtime_ns < index_mtime_ns
        and held["size"] == size & _FOLD
        and (held["mtime"], held["mtime_ns"]) == (mtime_ns // 10**9 & _FOLD, mtime_ns % 10**9)
        # Windows: Python's ctime is another time than Git's, and Git records no inode.
        and (os.name == "nt" or (held["ctime"], held["ctime_ns"]) == (ctime_ns // 10**9 & _FOLD, ctime_ns % 10**9))
        and held["inode"] in ((0, inode & _FOLD) if os.name == "nt" else (inode & _FOLD,))
    )


def _as_checked_out(stored: bytes, size: int) -> bytes | None:
    """The file of ``size`` bytes that Git stores as ``stored``.

    Without a filter Git only ever drops the CR of a CRLF: with the size of
    the object the file is the object, and with one byte more for each line
    every line of it ends in CRLF.
    """
    if len(stored) == size:
        return stored
    if b"\r\n" not in stored and len(stored) + stored.count(b"\n") == size:
        return stored.replace(b"\n", b"\r\n")
    return None


def contents_from_git(root: str, index: Index | None, files: dict[str, SeenFile]) -> dict[str, bytes]:
    """The contents ``files`` had, by path, as far as Git's objects prove them."""
    names = {os.path.relpath(path, root).replace(os.sep, "/"): path for path in files}
    if index is None or not names:
        return {}
    handle, copy = tempfile.mkstemp(prefix="openprogram-index-")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(index.data)
        listed = _git(root, "ls-files", "-s", "-z", "--debug", "--", *names, index=copy)
    finally:
        remove_file(copy)
    objects: dict[str, bytes] = {}
    for entry in _INDEX_ENTRY.finditer(listed or b""):
        path = names.get(os.fsdecode(entry["path"]))
        if path is not None and _recorded_as(entry, files[path], index.signature[0]):
            objects[path] = entry["object"]
    if not objects:
        return {}
    asked = b"".join(os.fsencode(name) + b"\0" for name, path in names.items() if path in objects)
    said = _git(root, "check-attr", "-z", "--stdin", "filter", "ident", "working-tree-encoding", input=asked)
    if said is None:
        return {}
    fields = said.split(b"\0")
    for name, value in zip(fields[0::3], fields[2::3]):
        if value not in (b"unspecified", b"unset"):
            objects.pop(names.get(os.fsdecode(name), ""), None)
    if not objects:
        return {}
    stored = _git(root, "cat-file", "--batch", input=b"".join(name + b"\n" for name in objects.values())) or b""
    found: dict[str, bytes] = {}
    at = 0
    for path in objects:
        end = stored.find(b"\n", at)
        header = stored[at:end].split()
        if end < 0:
            break
        if len(header) != 3 or header[1] != b"blob":  # "<object> missing"
            at = end + 1
            continue
        body = stored[end + 1:end + 1 + int(header[2])]
        at = end + 2 + len(body)
        content = _as_checked_out(body, files[path].size)
        if content is not None:
            found[path] = content
    return found


# --- Scan ------------------------------------------------------------------

class Scan(NamedTuple):
    files: dict[str, SeenFile]
    #: Some files were left out.
    truncated: bool
    index: Index | None = None
    #: The folders of which every file was looked at.
    listings: dict[str, _Listing] = {}
    #: On Windows, when the files were made that lately went from these paths.
    gone_made: dict[str, int] = {}

    def changed_since(self, before: Scan) -> list[str]:
        """The files that are not as ``before``, in order; an entry taken
        over from there is the same object."""
        was = before.files.get
        changed = [path for path, item in self.files.items() if was(path) is not item]
        if len(self.files) - len(changed) != len(before.files):
            changed += [path for path in before.files if path not in self.files]
        return sorted(changed)

    def covered(self, path: str) -> bool:
        """Whether ``path`` would be in this scan if it had been there: its
        folder was listed whole, or did not exist in one that was. It is not
        for a folder left out, which Git may start to track files in, nor for
        one that could not be read."""
        folder = os.path.dirname(path)
        while (listing := self.listings.get(folder)) is None:
            path, folder = folder, os.path.dirname(folder)
            if folder == path:
                return False
        return path not in listing.folders and path not in listing.skipped

    def names_made(self, path: str) -> set[int]:
        """On Windows, when the files were made that have or lately had this name."""
        here = {self.files[path].signature[2]} if os.name == "nt" and path in self.files else set()
        return here | ({self.gone_made[path]} if path in self.gone_made else set())

    def held_other(self, path: str) -> bool:
        """Whether ``path`` was there as something else than an ordinary file."""
        listing = self.listings.get(os.path.dirname(path))
        if listing is None or path in self.files:
            return False
        at = bisect_left(listing.files, path)
        return at < len(listing.files) and listing.files[at] == path


class Workspace:
    """What was read of one folder, for the next scan of it."""

    def __init__(self, root: str, real: str | None = None) -> None:
        self.root = root
        #: ``root`` with links resolved; another spelling only on Windows (:func:`_scan_root`).
        self._real = real or root
        self.lock = threading.Lock()
        self.used = time.monotonic()
        self._home = ""
        self._files: dict[str, SeenFile] = {}
        self._listings: dict[str, _Listing] = {}
        #: On Windows, by path: when a file that went was made, and when that was noticed.
        self._gone: dict[str, tuple[int, int]] = {}
        #: Files whose content was read in the clock tick they were written.
        self._unsettled: set[str] = set()
        self._content_bytes = 0
        #: The budget the kept contents were chosen for; None once a file changed.
        self._kept_for: int | None = None
        self._index: Index | None = None
        self._tracked_files: frozenset[str] = frozenset()
        self._tracked_folders: frozenset[str] = frozenset()
        #: Tracked files no listing reaches: those in a folder of SKIP_DIRS.
        self._tracked_apart: tuple[str, ...] = ()
        #: Folders Git tracks nothing in, and whether it ignores them.
        self._ignored: dict[str, bool] = {}

    @property
    def cost(self) -> int:
        return self._content_bytes + _ENTRY_BYTES * len(self._files) + (len(self._index.data) if self._index else 0)

    def scan(self, max_files: int = MAX_FILES) -> Scan:
        """Every ordinary file's stat, folders nearest the root first, and whether some were left out.

        A conversation without a project works in the user's home folder. There,
        folders of program state are not opened: other programs write to them all
        the time, they hold credentials, and macOS asks the user before one
        application opens another's data.
        """
        with self.lock:
            self.used = time.monotonic()
            self._home = os.path.realpath(os.path.expanduser("~"))
            if self.root != self._real and under(self._home, self._real):
                self._home = str(Path(self.root, self._home[len(self._real):].lstrip(os.sep)))
            self._read_index()
            now = time.time_ns()
            seen: dict[str, SeenFile] = {}
            listings: dict[str, _Listing] = {}
            truncated = False
            apart: list[str] = []

            tracked = bool(self._tracked_folders)
            whole = deque([self.root])
            limit = MAX_TRACKED_FILES if tracked else max_files
            opened = 0
            while whole and not truncated:
                opened += 1
                if opened > limit:
                    truncated = True
                    break
                folder = whole.popleft()
                listing = self._listing(folder, now)
                truncated = not self._look(listing.files, seen, limit)
                if not truncated and listing is not _UNREADABLE:
                    listings[folder] = listing
                for path in listing.folders:
                    (whole if not tracked or path in self._tracked_folders else apart).append(path)
            if not truncated:
                truncated = not self._look(self._tracked_apart, seen, limit)

            if apart:
                # What Git ignores comes last: build output must not use up
                # the number of files before the user's new folders.
                self._ask_ignored(apart)
                rest = (deque(path for path in apart if not self._ignored.get(path)),
                        deque(path for path in apart if self._ignored.get(path)))
                most, opened = len(seen) + max_files, 0
                for folders in rest:
                    while folders:
                        opened += 1
                        folder = folders.popleft()
                        if opened > max_files:
                            truncated = True
                            break
                        listing = self._listing(folder, now)
                        folders.extend(listing.folders)
                        if not self._look(listing.files, seen, most):
                            truncated = True
                            break
                        if listing is not _UNREADABLE:
                            listings[folder] = listing
                    if opened > max_files or len(seen) >= most:
                        break

            for path in self._unsettled:
                item = seen.get(path)
                if item is not None and item is self._files.get(path):
                    seen[path] = item._replace(content=None, digest=None)
                    self._kept_for = None
            self._unsettled = set()
            if len(seen) != len(self._files):
                self._kept_for = None
            if os.name == "nt":
                self._gone = {path: held for path, held in self._gone.items() if now - held[1] < NAME_REMEMBERED_NS} | {
                    path: (item.signature[2], now) for path, item in self._files.items() if path not in seen}
            self._files, self._listings = seen, listings
            return Scan(seen, truncated, self._index, listings, {path: made for path, (made, _) in self._gone.items()})

    def _look(self, paths, seen: dict[str, SeenFile], limit: int) -> bool:
        """The stat of each file; false once ``limit`` files are seen and another is left."""
        known, lstat, regular, windows = self._files.get, os.lstat, stat.S_ISREG, os.name == "nt"
        for path in paths:
            try:
                info = lstat(_native(path) if windows else path)
            except OSError:
                continue
            signature = _signature(info)
            item = known(path)
            # Downloading a file, or freeing its space again, leaves the signature as it is.
            if item is None or item.signature != signature or (
                windows and item.content is None and item.away != _away(info)
            ):
                if not regular(info.st_mode):
                    continue
                if len(seen) >= limit:
                    return False
                if info.st_size <= MAX_FILE_BYTES or (item is not None and item.content is not None):
                    self._kept_for = None  # a growing log does not choose the contents again
                item = _seen(info)
            if len(seen) >= limit:
                return False
            seen[path] = item
        return True

    def _listing(self, folder: str, now: int) -> _Listing:
        """The folder's entries, read again only when its stat changed.

        Adding, removing or renaming an entry sets a folder's time. Where the
        time is coarse the folder is read each time: FAT does not keep it.
        """
        try:
            info = os.stat(_native(folder))
        except OSError:
            return _UNREADABLE
        signature = (info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
        known = self._listings.get(folder)
        if known is not None and known.reusable and known.signature == signature:
            return known
        files: list[str] = []
        folders: list[str] = []
        skipped: list[str] = []
        try:
            with os.scandir(_native(folder)) as entries:
                for entry in sorted(entries, key=lambda entry: entry.name):
                    try:
                        # A junction is a folder to Windows; like a link, it is not entered.
                        is_folder = entry.is_dir(follow_symlinks=False) and not entry.is_junction()
                    except OSError:
                        continue
                    path = os.path.join(folder, entry.name)
                    if not is_folder:
                        files.append(path)
                    elif entry.name in SKIP_DIRS or (folder == self._home and _keeps_program_state(path)):
                        skipped.append(path)
                    else:
                        folders.append(path)
        except OSError:
            return _UNREADABLE
        reusable = not _coarse(info.st_mtime_ns) and _settled(max(signature[:2]), now)
        return _Listing(signature, tuple(files), tuple(folders), tuple(skipped), reusable, stat.S_IMODE(info.st_mode))

    def _read_index(self) -> None:
        """Take up Git's index if it changed, and which folders it names."""
        path = _index_path(self.root)
        try:
            info = os.stat(path) if path else None
        except OSError:
            info = None
        if info is None:
            self._index, self._ignored = None, {}
            self._name_tracked(b"")
            return
        signature = (info.st_mtime_ns, info.st_size, info.st_ino)
        before = self._index
        if before is not None and before.signature == signature and before.path == path:
            return
        try:
            data = Path(path).read_bytes()
        except OSError:
            self._index = None
            return
        self._index = Index(signature, path, data)
        # Refreshed stats leave the size as it is; other files change it.
        if before is not None and before.path == path and before.signature[1] == signature[1]:
            return
        self._name_tracked(_git(self.root, "ls-files", "-z") or b"")

    def _name_tracked(self, listed: bytes) -> None:
        """Sort the tracked files by whether a listing reaches their folder."""
        folders: set[str] = set()
        files: list[str] = []
        apart: list[str] = []
        reached: dict[str, bool | None] = {"": True}  # None: a folder of program state
        for name in filter(None, os.fsdecode(listed).split("\0")):
            folder = name.rpartition("/")[0]
            if folder not in reached:
                parts = folder.split("/")
                if self.root == self._home and _keeps_program_state(parts[0]):
                    reached[folder] = None
                else:
                    reached[folder] = SKIP_DIRS.isdisjoint(parts)
                while reached[folder] and parts and "/".join(parts) not in folders:
                    folders.add("/".join(parts))
                    parts.pop()
            files.append(os.path.join(self.root, *name.split("/")))
            if reached[folder] is False:
                apart.append(files[-1])
        self._tracked_folders = frozenset(os.path.join(self.root, *folder.split("/")) for folder in folders)
        if listed:
            self._tracked_folders |= {self.root}
        self._tracked_files, self._tracked_apart = frozenset(files), tuple(apart)

    def _ask_ignored(self, folders: list[str]) -> None:
        """Which of ``folders`` Git ignores. It decides only their order, so
        an answer is kept although the rules may change."""
        unknown = [path for path in folders if path not in self._ignored]
        if unknown:
            said = _git(self.root, "check-ignore", "-z", "--stdin",
                        input=b"".join(os.fsencode(path) + b"\0" for path in unknown)) or b""
            named = set(os.fsdecode(said).split("\0"))
            self._ignored.update((path, path in named) for path in unknown)

    # --- Contents ----------------------------------------------------------

    def keep_contents(
        self, scan: Scan, max_total_bytes: int = MAX_CONTENT_BYTES, until: float | None = None,
    ) -> None:
        """Hold files' contents until the budget is spent, last modified first.

        A command most often changes files that were changed recently. In a
        checkout the files Git does not track have the same budget again:
        their contents are nowhere else. A file whose stat is as before keeps
        the content read then. ``until`` is the ``time.monotonic`` after which
        no further file is read.
        """
        late = False
        with self.lock:
            if scan.files is self._files and self._kept_for == max_total_bytes:
                return
            left = max_total_bytes
            left_untracked = max_total_bytes if self._tracked_files else 0
            kept = 0
            seen = scan.files
            files = sorted(seen.items(), key=lambda row: row[1].signature[0], reverse=True)
            ahead = self._read_ahead(files, left, left_untracked, until)
            for path, item in files:
                content = None
                untracked = item.size > left and path not in self._tracked_files
                if item.size <= min(left_untracked if untracked else left, MAX_FILE_BYTES):
                    content = item.content
                    if content is None and path in ahead:
                        content = ahead[path]
                    elif content is None:
                        late = late or (until is not None and time.monotonic() > until)
                        content = None if late else self._read(path, item)
                if content is not item.content:
                    seen[path] = item._replace(content=content)
                if untracked:
                    left_untracked -= len(content or b"")
                else:
                    left -= len(content or b"")
                kept += len(content or b"")
            if scan.files is self._files:
                self._kept_for, self._content_bytes = None if late else max_total_bytes, kept

    def _read_ahead(
        self, files: list[tuple[str, SeenFile]], left: int, left_untracked: int, until: float | None,
    ) -> dict[str, bytes | None]:
        """The contents :meth:`keep_contents` goes on to hold, read by several threads. Not there: too late."""
        wanted = []
        for path, item in files:
            untracked = item.size > left and path not in self._tracked_files
            if item.size > min(left_untracked if untracked else left, MAX_FILE_BYTES):
                continue
            if untracked:
                left_untracked -= item.size
            else:
                left -= item.size
            if item.content is None:
                wanted.append((path, item))
        if len(wanted) < _FEW_FILES:
            return {}
        ahead: dict[str, bytes | None] = {}

        def read(row: tuple[str, SeenFile]) -> None:
            if until is None or time.monotonic() <= until:
                ahead[row[0]] = self._read(*row)

        with ThreadPoolExecutor(_READERS, thread_name_prefix="workspace-read") as readers:
            list(readers.map(read, wanted))
        return ahead

    def name_contents(self, scan: Scan, sizes: Container[int], max_total_bytes: int) -> None:
        """Note the digest of files whose content is not kept and that have one of these ``sizes``, up to the budget.

        The conversation wrote contents of these sizes. If one of them is the
        file's, and a command then changes the file, the digest tells that
        what the conversation wrote is the last copy. Files that are probably
        in Git's index as they are come last: after the command their content
        can be had from there. Then the last modified come first.
        """
        with self.lock:
            stored = self._index.signature[0] if self._index else 0
            left = max_total_bytes
            for path, item in sorted(
                ((path, item) for path, item in scan.files.items() if item.content is None and item.size in sizes),
                key=lambda row: (row[1].signature[0] < stored and row[0] in self._tracked_files, -row[1].signature[0]),
            ):
                if item.size > left:
                    continue
                left -= item.size
                if item.digest is None and (digest := digest_seen(path, item)):
                    scan.files[path] = item._replace(digest=digest)
                    self._note_unsettled(path, item)

    def _read(self, path: str, item: SeenFile) -> bytes | None:
        """The content the file had when the scan saw it; ``None`` when it was written since."""
        content = read_seen(path, item)
        now = seen_now(path) if content is not None else None
        if now is None or now.signature != item.signature:
            return None
        self._note_unsettled(path, item)
        return content

    def _note_unsettled(self, path: str, item: SeenFile) -> None:
        if not _settled(max(item.signature[0], item.signature[2]), time.time_ns()):
            self._unsettled.add(path)

    def learn(self, path: str, item: SeenFile, content: bytes) -> None:
        """Keep what was read of a changed file for the next command.

        Not if it was written again since the scan: another command may have
        started from that scan, and this would be its file's earlier content.
        """
        with self.lock:
            now = seen_now(path)
            if self._files.get(path) is item and now is not None and now.signature == item.signature:
                self._files[path] = item._replace(content=content)
                self._content_bytes += len(content) - len(item.content or b"")
                self._kept_for = None
                self._note_unsettled(path, item)


_workspaces: OrderedDict[str, Workspace] = OrderedDict()
_workspaces_lock = threading.Lock()


def _scan_root(folder: str | Path, real: str) -> str:
    """The folder a scan names files under; ``real`` is ``folder`` with links resolved.

    Links are resolved, because a rewind refuses a path that goes through one.
    Windows also resolves a mapped or substituted drive to what it stands for;
    a tool names the same file by the drive letter, so the letter is kept.
    """
    if os.name != "nt":
        return real
    given = Path(recorded_path(str(folder)))
    if given.drive.casefold() == Path(real).drive.casefold():
        return real
    try:
        linked = any(is_link_metadata(os.lstat(filesystem_path(part))) for part in (given, *given.parents))
    except OSError:
        return real
    return real if linked else str(given)


def workspace(folder: str | Path) -> Workspace:
    real = resolved_path(folder)
    root = _scan_root(folder, real)
    with _workspaces_lock:
        found = _workspaces.pop(root, None) or Workspace(root, real)
        _workspaces[root] = found
        return found


def bound_kept() -> None:
    """Drop workspaces over :data:`MAX_KEPT_BYTES`, and those long unused."""
    now = time.monotonic()
    with _workspaces_lock:
        total = 0
        for root, held in reversed(list(_workspaces.items())):
            if total + held.cost > MAX_KEPT_BYTES or now - held.used > KEPT_SECONDS:
                del _workspaces[root]
            else:
                total += held.cost


__all__ = [
    "Index", "MAX_CONTENT_BYTES", "MAX_DIGEST_BYTES", "MAX_FILES", "MAX_FILE_BYTES", "MAX_TRACKED_FILES", "SKIP_DIRS", "Scan",
    "SeenFile", "Workspace", "bound_kept", "contents_from_git", "digest_of", "digest_seen", "older_than", "read_seen", "seen_now", "workspace",
]
