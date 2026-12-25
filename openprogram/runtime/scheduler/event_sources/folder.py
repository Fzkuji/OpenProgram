"""New files in a folder.

A file counts once it stopped growing: one still being copied or downloaded
waits for the next look. What is known are the paths with size and time, so
a file that is changed later or gets another name does not count again, and
one that is deleted and comes back does. Temporary files of downloads and
editors are left out.
"""
from __future__ import annotations

import fnmatch
import os
import stat
import time
from typing import Any

from openprogram.host._platform.filesystem import filesystem_path

from . import Item, Reading, SourceError, one_line, writable

#: Files one task can watch; a folder with more is refused rather than read every minute.
MOST_FILES = 20_000
_SETTLE_S = 1.0
#: An empty file this young is a place a program keeps for what it is about to write.
_EMPTY_S = 600.0
#: What a browser adds to the name of the file it is still loading, beside a file with the final name.
_BESIDE = (".part", ".crdownload", ".download")
_TEMPORARY = (".part", ".partial", ".crdownload", ".download", ".tmp", ".temp", ".swp")


def _left_out(name: str) -> bool:
    return name.startswith((".", "~$")) or name.lower().endswith(_TEMPORARY) or name in ("Thumbs.db", "desktop.ini")


def _files(event: dict[str, Any]) -> tuple[dict[str, tuple[int, int]], list[str]]:
    """({path below the folder, with ``/``: (size, time of the last change)}, the subfolders that could not be read)."""
    root = event["path"]
    if not os.path.isdir(filesystem_path(root)):
        raise SourceError(f"The folder {root} is not there or cannot be opened.", f"文件夹 {root} 不存在或无法打开。")
    found: dict[str, tuple[int, int]] = {}
    unread: list[str] = []
    folders, looked = [""], 0
    while folders:
        below = folders.pop()
        looked += 1
        try:
            with os.scandir(filesystem_path(_path(event, below))) as entries:
                for entry in entries:
                    if _left_out(entry.name):
                        continue
                    name = f"{below}/{entry.name}" if below else entry.name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if event.get("subfolders") and not entry.is_junction():
                                folders.append(name)
                            continue
                        about = entry.stat()
                    except OSError:
                        continue  # gone meanwhile, or not readable
                    if stat.S_ISREG(about.st_mode):
                        found[name] = (about.st_size, about.st_mtime_ns)
                    if len(found) > MOST_FILES or looked + len(folders) > MOST_FILES:
                        raise SourceError(
                            f"{root} has more than {MOST_FILES} files; choose a smaller folder, or leave subfolders out.",
                            f"{root} 中的文件超过 {MOST_FILES} 个；请选择更小的文件夹，或不包含子文件夹。")
        except OSError as exc:
            if not below:
                raise SourceError(f"The folder {root} could not be read: {exc.strerror}.",
                                  f"无法读取文件夹 {root}：{exc.strerror}。") from exc
            unread.append(below)
    return found, unread


def _path(event: dict[str, Any], name: str) -> str:
    return os.path.join(event["path"], *name.split("/")) if name else event["path"]


def _growing(event: dict[str, Any], name: str, before: tuple[int, int], now: float) -> bool:
    """Whether a file is still being written: it changed since, a browser is writing beside it, or it is empty and young."""
    path = filesystem_path(_path(event, name))
    try:
        after = os.stat(path)
    except OSError:
        return True
    return ((after.st_size, after.st_mtime_ns) != before
            or not after.st_size and abs(now - after.st_mtime) < _EMPTY_S
            or any(os.path.exists(path + ending) for ending in _BESIDE))


def _fits(event: dict[str, Any], name: str) -> bool:
    patterns = [part.strip() for part in str(event.get("pattern") or "").replace("，", ",").split(",") if part.strip()]
    base = name.rpartition("/")[2].casefold()
    return not patterns or any(
        fnmatch.fnmatchcase(base, (part if any(char in part for char in "*?[") else f"*{part}").casefold())
        for part in patterns)


def _item(event: dict[str, Any], name: str, about: tuple[int, int]) -> Item:
    try:
        changed = time.strftime("%Y-%m-%d %H:%M", time.localtime(about[1] / 1e9))
    except (OSError, OverflowError, ValueError):  # a date before 1970, which Windows does not convert
        changed = "unknown"
    # Without a time: a copy keeps the date of its original, which says nothing of when it came here.
    return Item(key=f"{about[1]}@{writable(name)}", title=one_line(name), again=True,
                text=f"New file: {_path(event, name)}\nSize: {about[0]} bytes\nLast changed: {changed}")


def path_of(event: dict[str, Any], key: str) -> tuple[str, float]:
    """(the path of the file an event's key names, when it was last changed)."""
    changed, _, name = key.partition("@")
    return _path(event, name), int(changed) / 1e9


def _reasons(event: dict[str, Any], name: str) -> tuple[str, str, str]:
    return one_line(name), f"the name does not fit {event['pattern']}", f"文件名不符合 {event['pattern']}"


def check(event: dict[str, Any], seen: Any, now: float) -> Reading:
    files, unread = _files(event)
    # By the disk the folder is on: an empty mount point says nothing about the files of the drive that is unplugged.
    disk = str(os.stat(filesystem_path(event["path"])).st_dev)
    disks = seen["disks"] if isinstance(seen, dict) and isinstance(seen.get("disks"), dict) else {}
    known = {name: tuple(about) for name, about in disks[disk].items()} if disk in disks else None
    if known is None:
        others = {name: held for name, held in list(disks.items())[-1:]}
        return Reading(
            seen={"disks": {**others, disk: {writable(name): list(about) for name, about in files.items()}}},
            begun_again=bool(disks),
            note=("The folder is on another drive now.", "该文件夹现在位于另一个磁盘。") if disks
            else (f"{len(files)} files are already there.", f"已有 {len(files)} 个文件。"))
    fresh = [name for name in files if writable(name) not in known]
    growing: set[str] = set()
    if fresh:
        time.sleep(_SETTLE_S)
        growing = {name for name in fresh if _growing(event, name, files[name], now)}
    kept = {writable(name): list(about) for name, about in files.items() if name not in growing}
    # What could not be read this time is not gone.
    kept.update((name, list(about)) for name, about in known.items()
                if name not in kept and any(name.startswith(f"{below}/") for below in unread))
    reading = Reading(seen={"disks": {**{name: held for name, held in disks.items() if name != disk}, disk: kept}})
    renamed = {about: name for name, about in known.items() if name not in kept}
    for name in sorted(set(fresh) - growing, key=lambda name: files[name][1]):
        before = renamed.pop(files[name], None)
        if before is not None and (_fits(event, before) or not _fits(event, name)):
            continue  # the same file under a new name; a task that renames what it reads does not start itself
        if _fits(event, name):
            reading.items.append(_item(event, name, files[name]))
        else:
            reading.passed_over.append(_reasons(event, name))
    return reading


def newest(event: dict[str, Any], now: float) -> Reading:
    files, _unread = _files(event)
    reading = Reading(note=("" if files else "The folder has no files yet.", "" if files else "文件夹中还没有文件。"))
    for name in sorted(files, key=lambda name: files[name][1], reverse=True):
        if _fits(event, name):
            reading.items.append(_item(event, name, files[name]))
        elif len(reading.passed_over) < 5:
            reading.passed_over.append(_reasons(event, name))
        if len(reading.items) == 5:
            break
    return reading


__all__ = ["MOST_FILES", "check", "newest", "path_of"]
