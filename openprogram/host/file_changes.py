"""Telling whoever shows a file or a folder that it changed.

What a window shows of the disk is a reading, and its answer names a key: a listing that of its
folder (:func:`follow_folder`), a file that of the file (:func:`follow`). A change is published as
:data:`TOPIC` with that key, and the window reads again. From the answer on the Worker watches the
folder (:func:`openprogram.host._platform.changes.watch`), so the key is told whoever writes. A file
is followed by its name as well: the entry of its folder can have the old size while its writer
holds it open.

What this process writes for a window is told by :func:`written` at once, and so is what it writes on
another machine, whose files nothing here watches (:func:`key_of` with ``machine``).

On Windows a watch holds its folder open, and Windows then refuses to rename or
move every folder above it, in the Files panel and in File Explorer. So the
folders are ``movable``: there the Worker looks at what is followed itself.

The newest :data:`LIMIT` files and as many folders stay watched; an older one is let
go, and its window follows it again when it reads it again.
"""
from __future__ import annotations

import hashlib
import posixpath
import threading
from collections import OrderedDict
from pathlib import Path, PurePath, PurePosixPath

from openprogram.host._platform import changes
from openprogram.host._platform.filesystem import resolved_path

TOPIC = "files"
#: How many files, and how many folders, are followed at once.
LIMIT = 128
#: A folder that is written all the time is listed again this often: a listing can take a Git process.
FOLDER_GATHER_SECONDS = 2.0

_lock = threading.Lock()
#: key -> the file, its folder resolved through links, newest last.
_files: "OrderedDict[str, Path]" = OrderedDict()
#: folder -> its watch, which names every file followed in it.
_folders: dict[Path, changes.Watched] = {}
#: key -> the watch of a folder that is shown, newest last.
_shown: "OrderedDict[str, changes.Watched]" = OrderedDict()

changes.publish(TOPIC)


def _located(path: str | PurePath, machine: str = "") -> PurePath:
    """``path`` in its real folder; the name itself is kept, so a file
    replaced by a rename (an atomic save) is the same file."""
    if machine:
        return PurePosixPath(posixpath.normpath(path))
    here = Path(path)
    return Path(resolved_path(here.parent)) / here.name


def _key(located: PurePath, machine: str = "") -> str:
    return hashlib.sha256(f"{machine}{located}".encode("utf-8", "surrogatepass")).hexdigest()[:24]


def key_of(path: str | PurePath, machine: str = "") -> str:
    """The key a change to the file or folder ``path`` is published under; ``machine`` is the id of the
    one that keeps it."""
    return _key(_located(path, machine), machine)


def written(*paths: str | PurePath, machine: str = "", new_folders: bool = False) -> None:
    """Tell that ``paths`` were written, moved or removed: each and the folder that lists it. With
    ``new_folders`` some of the folders above were made for it, so all of them are told."""
    keys = set()
    for path in paths:
        located = _located(path, machine)
        above = located.parents if new_folders else (located.parent,)
        keys.update(_key(each, machine) for each in (located, *above))
    if keys:
        changes.signal(TOPIC, *keys)


def follow_folder(folder: str | PurePath) -> str:
    """Publish changes to the entries of ``folder`` from now on; returns its key."""
    real = resolved_path(folder)
    key = key_of(real)
    with _lock:
        if key in _shown:
            _shown.move_to_end(key)
            return key
        _shown[key] = changes.watch(real, TOPIC, key=lambda _changed: key, gather=FOLDER_GATHER_SECONDS, movable=True)
        while len(_shown) > LIMIT:
            _shown.popitem(last=False)[1].close()
    return key


def follow(target: str | PurePath) -> str:
    """Publish changes to the file ``target`` from now on; returns its key."""
    located = Path(_located(target))
    key = _key(located)
    with _lock:
        if key in _files:
            _files.move_to_end(key)
            return key
        _files[key] = located
        folders = {located.parent}
        while len(_files) > LIMIT:
            _old_key, old = _files.popitem(last=False)
            folders.add(old.parent)
        for folder in folders:
            names = {path.name for path in _files.values() if path.parent == folder}
            before = _folders.pop(folder, None)
            if names:
                # Before the old watch ends, so that no change falls between them.
                # Events name real paths, so the changed path is already located.
                _folders[folder] = changes.watch(
                    folder, TOPIC, names=names, key=_key, movable=True)
            if before is not None:
                if names and before.compared:
                    # What changed since the old one was looked at last is found by the new one.
                    _folders[folder].since = before.since
                before.close()
    return key


def _forget_all() -> None:
    """Stop following everything (tests)."""
    with _lock:
        for watched in (*_folders.values(), *_shown.values()):
            watched.close()
        for followed in (_files, _folders, _shown):
            followed.clear()


__all__ = ["LIMIT", "TOPIC", "follow", "follow_folder", "key_of", "written"]
