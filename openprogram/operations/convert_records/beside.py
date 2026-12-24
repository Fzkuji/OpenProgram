"""What stands beside the logs of an old conversation and goes along as it is: its working folder, and what files were before a turn.

People and programs put files there, among them some that nobody can copy: a
socket, a named pipe, a file without permission to read it. Such a one is left
out and named, and the messages are converted without it: the old folder keeps
it. Only an error that says nothing of the file, such as a full disk, ends the
copy.
"""
from __future__ import annotations

import errno
import os
import re
import shutil
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import copy_tree, deep_directory, is_directory_link, plain_path, sync_directory, walk
from openprogram.state.store.record.old_form import AGENT_LOGS, MAIN_LOG

from . import places
from .old_log import FUNCTION_LOGS

#: What of an old folder is in the record, or can be made again. Everything else in it goes along as it is.
_TAKEN = frozenset({MAIN_LOG, AGENT_LOGS, FUNCTION_LOGS, "checkpoint", "context", "media", "large_nodes", "tool_results",
                    "file_backups", "workdir"})
#: What says nothing of the file: the disk, or what the system has left for this process.
_OF_THE_SYSTEM = {errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EMFILE, errno.ENFILE, errno.ENOMEM, errno.EINTR, errno.EAGAIN,
                  errno.EBUSY, errno.EROFS}
#: The same of Windows: another program has the file open.
_IN_USE = {32, 33}
#: How ``shutil.Error`` tells the number of an error: in its text alone.
_NUMBER = re.compile(r"\[(Errno|WinError) (\d+)\]")


class Beside:
    """Copies the files beside one conversation. ``left_out`` are the paths of those that could not be, from its folder."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.left_out: list[str] = []
        self._ended: OSError | None = None      # ``shutil`` goes on after an error, and keeps only its text

    def copy(self, work: Path, target: Path) -> list[str]:
        """Copy everything into ``work``, which the caller moves to ``target`` afterwards."""
        if self._can_be_read(self.folder / "workdir", missing_too=False):
            self._copy_folder(self.folder / "workdir", work / "work", target / "work")
        for path in sorted(self.folder.iterdir()):
            if path.name in _TAKEN or path.suffix == ".lock" or path.name[0] == "." or is_directory_link(path):
                continue
            if not self._can_be_read(path):
                continue
            if path.is_dir():
                self._copy_folder(path, work / path.name, target / path.name)
            else:
                self._copy(path, work / path.name)
        for source in map(deep_directory, places.recovery_of(self.folder)):
            for directory, _folders, names in walk(source, onerror=self._failed):
                into = deep_directory(work / "file-undo") / os.path.relpath(directory, source)
                into.mkdir(parents=True, exist_ok=True)
                for name in names:
                    if not name.endswith(".lock"):
                        self._link(Path(directory, name), into / name)
                sync_directory(into)
        if self._ended is not None:
            raise self._ended
        return sorted(self.left_out)

    def _failed(self, error: OSError, path: Any = None) -> None:
        """Leave out the file of this error, or end the copy when it is not about the file."""
        if self._ended is not None:
            return
        if error.errno in _OF_THE_SYSTEM or getattr(error, "winerror", None) in _IN_USE:
            self._ended = error
        else:
            self._leave_out(path or error.filename)

    def _leave_out(self, path: Any) -> None:
        name = Path(os.path.relpath(plain_path(path), plain_path(self.folder))).as_posix()
        if name not in self.left_out:
            self.left_out.append(name)

    def _can_be_read(self, path: Any, *, missing_too: bool = True) -> bool:
        """Whether a file or a folder can be copied. One that cannot is left out."""
        if self._ended is not None:
            return False
        try:
            mode = os.lstat(path).st_mode
            if stat.S_ISLNK(mode) or is_directory_link(path):
                return missing_too      # it is copied as a link; the working folder itself is none
            if stat.S_ISDIR(mode):
                os.scandir(path).close()
            elif stat.S_ISREG(mode):
                open(path, "rb").close()
            else:
                self._leave_out(path)   # a socket, a pipe or a device: whoever opened it could wait for ever
                return False
        except FileNotFoundError:
            return False                # it went meanwhile
        except OSError as error:
            self._failed(error, path)
            return False
        return True

    def _copy_folder(self, source: Path, target: Path, moved_to: Path) -> None:
        """A copy with its links. A junction of Windows that leads into ``source`` leads into the copy, once it is at ``moved_to``."""
        source, target = deep_directory(source), deep_directory(target)     # a working folder passes Windows' 260 characters
        try:
            if os.name != "nt" or target.exists():
                shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True, ignore=self._to_leave_out, copy_function=self._copy)
            else:
                copy_tree(source, target, moved_to=moved_to, ignore=self._to_leave_out, copy_function=self._copy)
        except shutil.Error as error:
            for path, _target, why in error.args[0]:
                kind, number = found.groups() if (found := _NUMBER.search(str(why))) else ("", "0")
                in_use = kind == "WinError" and int(number) in _IN_USE
                self._failed(OSError(errno.EBUSY if in_use else int(number) if kind == "Errno" else 0, str(why)), path)

    def _to_leave_out(self, directory: str, names: Iterable[str]) -> set[str]:
        return {name for name in names if not self._can_be_read(os.path.join(directory, name))}

    def _copy(self, source: Any, target: Any) -> None:
        """A copy that is with the drive before the old folder moves: the flush of the record that follows covers its cache."""
        if self._ended is not None:
            return
        try:
            shutil.copy2(source, target, follow_symlinks=False)
            _flush(target)
        except OSError as error:
            self._failed(error, source)

    def _link(self, source: Path, target: Path) -> None:
        """A second name for content that is never written again, and a copy of what may be."""
        if source.suffix not in (".json", ".jsonl"):
            try:
                os.link(source, target, follow_symlinks=False)
                return
            except OSError:
                pass    # no links on this file system
        if self._can_be_read(source):
            self._copy(source, target)


def _flush(target: Any) -> None:
    if os.path.islink(target):
        return
    try:
        with open(target, "rb" if os.name == "posix" else "r+b") as copy:
            os.fsync(copy.fileno())
    except PermissionError:
        pass    # Windows flushes only what may be written


__all__ = ["Beside"]
