"""How much space a disk has, what a folder takes on it, and which errors mean that it is full."""
from __future__ import annotations

import errno
import os
import shutil
import sqlite3
import stat
from collections.abc import Callable, Iterator
from typing import NamedTuple

from openprogram.host._platform.filesystem import is_link_metadata

#: With less than this left no turn begins: its reply might not fit any more.
NO_ROOM_BELOW = 50 * 1024 ** 2
#: With less than this left a running turn ends before its next model call, while its end can still be written.
STOP_BELOW = 20 * 1024 ** 2

#: No room, and a quota that is used up.
_FULL = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}
#: ERROR_HANDLE_DISK_FULL, ERROR_DISK_FULL, ERROR_DISK_QUOTA_EXCEEDED.
_FULL_ON_WINDOWS = {39, 112, 1295}


class Space(NamedTuple):
    """Bytes of one disk. ``free`` is what this user can still write."""

    free: int
    total: int


class DiskFull(OSError):
    """Something is not done because what it writes would not fit. The message is for people."""

    #: Asking a model again frees no space.
    retryable = False

    def __init__(self, message: str, *, zh: str = "") -> None:
        super().__init__(errno.ENOSPC, message)
        self.zh = zh

    def __str__(self) -> str:
        return str(self.strerror)


def is_disk_full(error: BaseException | None) -> bool:
    """Whether an error, or one it was raised from, says that a disk has no room or a quota is used up.

    A refusal that was made for this reason says it with the code ``disk_full``.
    """
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if getattr(error, "errno", None) in _FULL or getattr(error, "winerror", None) in _FULL_ON_WINDOWS:
            return True
        if getattr(error, "code", None) == "disk_full":
            return True
        if isinstance(error, sqlite3.Error) and (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF == sqlite3.SQLITE_FULL:
            return True
        error = error.__cause__ or error.__context__
    return False


def space_of(path: str | os.PathLike[str]) -> Space | None:
    """The space of the disk that holds ``path``, or its nearest folder that exists; None when it cannot be asked."""
    folder = os.path.abspath(os.fspath(path))
    while not os.path.isdir(folder):
        above = os.path.dirname(folder)
        if above == folder:
            return None
        folder = above
    try:
        usage = shutil.disk_usage(folder)
    except OSError:
        return None
    return Space(free=usage.free, total=usage.total)


def has_room(path: str | os.PathLike[str], below: int = NO_ROOM_BELOW) -> bool:
    """Whether a turn that writes to ``path`` may begin; also when the disk cannot be asked."""
    space = space_of(path)
    return space is None or space.free >= below


def disk_bytes(info: os.stat_result) -> int:
    """What a file takes on the disk: its blocks where the system says them, else its length."""
    blocks = getattr(info, "st_blocks", None)
    return blocks * 512 if blocks is not None else info.st_size


def files_below(folder: str, unreadable: Callable[[str], object] | None = None) -> Iterator[tuple[str, os.stat_result]]:
    """Every file below ``folder`` with its metadata, entering no link and no junction.

    A file with several names is given once. A folder that cannot be read is
    passed to ``unreadable`` and left out.
    """
    waiting = [folder]
    named: set[tuple[int, int]] = set()
    while waiting:
        current = waiting.pop()
        try:
            with os.scandir(current) as found:
                entries = list(found)
        except FileNotFoundError:
            continue        # deleted since its folder was read
        except OSError:
            if unreadable is not None:
                unreadable(current)
            continue
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if is_link_metadata(info):
                continue
            if stat.S_ISDIR(info.st_mode):
                waiting.append(entry.path)
                continue
            # Windows leaves the number of names out of a listing: 0 there, and each name counts.
            if info.st_nlink > 1:
                if (info.st_dev, info.st_ino) in named:
                    continue
                named.add((info.st_dev, info.st_ino))
            yield entry.path, info


def bytes_below(path: str | os.PathLike[str]) -> int:
    """What a file or a folder with everything in it takes on the disk; 0 when it is not there."""
    try:
        info = os.lstat(path)
    except OSError:
        return 0
    if is_link_metadata(info) or not stat.S_ISDIR(info.st_mode):
        return disk_bytes(info)
    return sum(disk_bytes(each) for _path, each in files_below(os.fspath(path)))


__all__ = ["DiskFull", "NO_ROOM_BELOW", "STOP_BELOW", "Space", "bytes_below", "disk_bytes", "files_below", "has_room", "is_disk_full", "space_of"]
