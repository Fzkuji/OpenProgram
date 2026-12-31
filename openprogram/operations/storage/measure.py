"""The Utility host's job ``storage.measure``: what each category takes, and each conversation.

One walk over the state directory that reads metadata and opens no file. It
goes on in the child for as long as it takes and says every half second how far
it is. Nothing is written: whoever asked keeps the answer.
"""
from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from openprogram.host._platform.disk_space import disk_bytes, files_below
from openprogram.host._platform.filesystem import deep_directory, is_link_metadata

from .categories import APP_DATA, ATTACHMENTS, CATEGORIES, CONVERSATIONS, _by_path, category_of

REPORT_SECONDS = 0.5
_FOLDER = "conversations"
_RECORDINGS = "computer-use"
_BACKUPS = "backups"


class _Measure:
    def __init__(self, root: str, report: Callable[[Any], object]) -> None:
        self.root = root
        self._report = report
        self._next = 0.0
        self._paths = _by_path()
        #: The folders a category is in further down, so their parents are walked entry by entry.
        self._above = {path[:at] for path in self._paths for at in range(len(path)) if path[at] == "/"}
        self.bytes = {category.id: 0 for category in CATEGORIES}
        self.files = 0
        self.unreadable = 0
        self.conversations: dict[str, list[int]] = {}
        self.recordings = 0
        #: The folders in ``backups``: copies made before an update.
        self.update_copies: dict[str, int] = {}

    def add(self, category: str, size: int) -> None:
        self.bytes[category] += size
        self.files += 1
        now = time.monotonic()
        if now >= self._next:
            self._next = now + REPORT_SECONDS
            self._report({"category": category, "bytes": sum(self.bytes.values()), "files": self.files})

    def _cannot_read(self, _folder: str) -> None:
        self.unreadable += 1

    def _whole(self, path: str, category: str) -> int:
        total = 0
        for _file, info in files_below(path, self._cannot_read):
            size = disk_bytes(info)
            total += size
            self.add(category, size)
        return total

    def _entries(self, path: str) -> list[os.DirEntry[str]]:
        try:
            with os.scandir(path) as found:
                return list(found)
        except FileNotFoundError:
            return []
        except OSError:
            self._cannot_read(path)
            return []

    def folder(self, path: str, relative: str) -> None:
        for entry in self._entries(path):
            name = f"{relative}/{entry.name}" if relative else entry.name
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if is_link_metadata(info):
                continue
            category = category_of(name, self._paths)
            if not entry.is_dir(follow_symlinks=False):
                self.add(category, disk_bytes(info))
            elif name == _FOLDER:
                self._conversations(entry.path)
            elif name in self._above or name == _BACKUPS:
                self.folder(entry.path, name)
            else:
                size = self._whole(entry.path, category)
                if name == _RECORDINGS:
                    self.recordings = size
                elif relative == _BACKUPS:
                    self.update_copies[entry.name] = size

    def _conversations(self, path: str) -> None:
        for entry in self._entries(path):
            if not entry.is_dir(follow_symlinks=False):
                continue        # ``.upkeep.json``
            files = os.path.join(entry.path, "files") + os.sep
            sizes = [0, 0]
            for file, info in files_below(entry.path, self._cannot_read):
                attached = file.startswith(files)
                size = disk_bytes(info)
                sizes[attached] += size
                self.add(ATTACHMENTS if attached else CONVERSATIONS, size)
            if not entry.name.startswith("."):      # being converted or deleted
                self.conversations[entry.name] = sizes


def measure(state: str, app_data: str | None, report: Callable[[Any], object]) -> dict[str, Any]:
    """The bytes of each category below ``state``, with the App's own folder ``app_data``.

    ``conversations`` has, for the name of each conversation's folder, the bytes
    of its record and those of its files; ``recordings`` is the part of the
    browser data that the agents recorded, and ``update_copies`` has the bytes
    of each folder among the backups.
    """
    began = time.monotonic()
    root = os.fspath(deep_directory(Path(state)))
    found = _Measure(root, report)
    found.folder(root, "")
    if app_data:
        found._whole(os.fspath(deep_directory(Path(app_data))), APP_DATA)
    return {
        "categories": found.bytes, "conversations": found.conversations, "files": found.files,
        "recordings": found.recordings, "update_copies": found.update_copies, "unreadable": found.unreadable, "seconds": round(time.monotonic() - began, 2),
    }


__all__ = ["measure"]
