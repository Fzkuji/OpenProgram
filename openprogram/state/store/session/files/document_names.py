"""Which named documents each conversation keeps, remembered between processes.

A start asks every conversation whether it has Jobs, notices or an inbox, and
most have none. Each answer needed that conversation's records checkpoint: its
JSON, its position and the end of its log to compare. This file beside the
registry holds the names alone, for all conversations, each entry with the
inode, size and time of the logs it was read from. An entry counts only while
every one of those is unchanged; the logs stay the only source, and the file
may be deleted at any time.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

from openprogram.host._platform.filesystem import filesystem_path

from .atomic_file import atomic_write_text

_log = logging.getLogger(__name__)

FILE_NAME = ".documents-read.json"
# Raised when the entries, or what counts as a document, change meaning.
_VERSION = 1
# A pass that had to read this many conversations writes the file again.
WRITE_AFTER = 16

#: What a directory's logs were: ``[file, inode, size, modified_ns]`` each.
Stamps = list[list]


def stamps_of(directory: Path, logs: list[str]) -> Stamps:
    """The state of ``logs`` now, named relative to ``directory``."""
    base = str(directory)
    found = []
    for path in logs:
        try:
            info = os.stat(filesystem_path(path))
        except OSError:
            continue
        found.append([path[len(base) + 1:], info.st_ino, info.st_size, info.st_mtime_ns])
    return found


class _Names:
    def __init__(self, root: Path) -> None:
        self.lock = threading.Lock()
        self.path = root / FILE_NAME
        self.stored: dict[str, list] = {}
        #: Entries this process compared or made: what the next file holds,
        #: so a deleted conversation's entry leaves with the next write.
        self.current: dict[str, list] = {}
        self.read_again = 0
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data["version"] == _VERSION:
                self.stored = dict(data["conversations"])
        except (OSError, ValueError, KeyError, TypeError):
            pass  # Every conversation is read, as without the file.


_roots: dict[str, _Names] = {}
_roots_lock = threading.Lock()


def _names_for(root: Path) -> _Names:
    key = str(root)
    with _roots_lock:
        names = _roots.get(key)
        if names is None:
            names = _roots[key] = _Names(root)
        return names


def known(root: Path, directory: Path, logs: list[str]) -> frozenset[str] | None:
    """The names in ``directory`` when its ``logs`` are what they were read from."""
    names = _names_for(root)
    key = str(directory)
    entry = names.stored.get(key)
    if entry is None:
        return None
    try:
        if stamps_of(directory, logs) != entry[0]:
            return None
        found = frozenset(entry[1])
    except (LookupError, TypeError):
        return None
    with names.lock:
        names.current[key] = entry
    return found


def note(root: Path, directory: Path, stamps: Stamps, documents: list[str]) -> None:
    """``directory`` was read whole, and its logs were ``stamps``."""
    names = _names_for(root)
    with names.lock:
        names.current[str(directory)] = [stamps, sorted(documents)]
        names.read_again += 1


def keep(root: Path) -> None:
    """After a pass over every conversation: write the names if enough were read."""
    names = _names_for(root)
    with names.lock:
        if names.read_again < WRITE_AFTER:
            return
        names.read_again = 0
        current = dict(names.current)
    try:
        atomic_write_text(names.path, json.dumps({"version": _VERSION, "conversations": current}))
    except OSError:
        _log.debug("the names of the conversations' documents were not written", exc_info=True)


def forget(root: Path) -> None:
    """Start over from the file (tests)."""
    with _roots_lock:
        _roots.pop(str(root), None)
