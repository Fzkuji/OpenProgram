"""The projects of a profile, one ``<state>/projects/<id>/project.json`` each.

::

    rows()                      every project, by id
    row(id)                     one of them
    with changing():            nobody else changes a project meanwhile
        found = row(id)
        save({**found, "name": "Notes"})

The file is the truth about its project and holds no conversations: each of
those names its project itself (field ``project`` of its record), so moving one
changes no file here. ``changing`` is one lock for all of them, across
processes, because a folder and an identity belong to one project only. A
reader needs no lock: a file is replaced as a whole.

While the one list of an earlier version is still there (``former_list``), a
project without a file is read from it, and a change makes the files first.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import (
    remove_file, replace_file, retry_sharing_violation, sync_directory, write_json_atomic,
)
from openprogram.state.store.record.old_form import project_lists
from openprogram.state.store.session.files.session_lock import registry_file_lock

from .former_list import FILE, finish, former_rows

_log = logging.getLogger(__name__)

Row = dict[str, Any]

#: A file changed again within this long of being read can keep its size and
#: time on a file system with coarse times, so one that young is read again.
_SETTLE_NS = 1_000_000_000

_lock = threading.RLock()
_held = threading.local()
_read: dict[str, tuple[tuple[int, ...], int, Row]] = {}


class ProjectStoreError(RuntimeError):
    """A project cannot be read, or what was asked cannot be done with it."""


def folder() -> Path:
    from openprogram.state.paths import get_state_dir
    return Path(get_state_dir()) / "projects"


def _path(project_id: str) -> Path | None:
    """The file of this project. An id comes from outside too, and must not lead out of the folder."""
    if not isinstance(project_id, str) or not project_id or project_id[0] == "." or any(
            mark in project_id for mark in ("/", "\\", "\0")):
        return None
    return folder() / project_id / FILE


@contextmanager
def changing() -> Iterator[None]:
    """Hold the projects for one read and write. Inside another one of this thread it is part of that one."""
    root = folder()
    with locked(root):
        old, kept = project_lists(root.parent)
        if old.exists():
            try:
                finish(old, kept)
            except OSError as error:
                raise ProjectStoreError(f"cannot take over the projects in {old}: {error}") from error
        yield


@contextmanager
def locked(root: Path) -> Iterator[None]:
    """The lock of :func:`changing` alone, for the projects in ``root``."""
    with _lock:
        if getattr(_held, "on", False):
            yield
            return
        root.mkdir(parents=True, exist_ok=True)
        with registry_file_lock(root, "projects-registry"):
            _held.on = True
            try:
                yield
            finally:
                _held.on = False


def rows() -> dict[str, Row]:
    """Every project by its id, the home project first and then by age. The rows are shared: change a copy."""
    former = _former()      # first: the list goes when every project has its file
    try:
        with os.scandir(folder()) as entries:
            names = [entry.name for entry in entries if entry.name[0] != "."]
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except OSError as error:
        raise ProjectStoreError(f"cannot read the projects in {folder()}: {error}") from error
    found = [(name, value) for name in dict.fromkeys((*names, *former)) if (value := row(name)) is not None]
    found.sort(key=lambda pair: (not pair[1].get("is_default"), pair[1].get("created_at") or 0, pair[0]))
    return dict(found)


def _former() -> dict[str, Row]:
    try:
        return former_rows(folder())
    except OSError as error:
        raise ProjectStoreError(f"cannot read the former list of projects in {folder()}: {error}") from error


def row(project_id: str) -> Row | None:
    """What the file of this project holds, or ``None``. Shared: change a copy."""
    path = _path(project_id)
    if path is None:
        return None
    key = str(path)
    former = None if key in _read else _former().get(project_id)        # first, as in :func:`rows`
    try:
        info = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        _read.pop(key, None)
        return former
    except OSError as error:
        raise ProjectStoreError(f"cannot read {path}: {error}") from error
    identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    known = _read.get(key)
    if known is not None and known[0] == identity and info.st_mtime_ns + _SETTLE_NS < known[1]:
        return known[2]
    # The identity is from before the read. When a writer replaces the file in
    # between, the next look finds another one and reads again.
    at = time.time_ns()
    try:
        value = _load(path)
    except ValueError:
        value = _set_aside(path)
    if value is not None:
        _read[key] = identity, at, value
    return value


def _load(path: Path) -> Row | None:
    try:
        value = json.loads(retry_sharing_violation(path.read_bytes))    # Windows refuses it while the file is replaced
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as error:
        raise ProjectStoreError(f"cannot read {path}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(path)
    return {**value, "id": path.parent.name}


def _set_aside(path: Path) -> Row | None:
    """Keep a file that is no project under another name. Only this project is affected by it."""
    with changing():
        try:
            return _load(path)      # a writer replaced it meanwhile
        except ValueError:
            pass
        kept = path.with_name(f"{path.name}.unreadable-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}")
        try:
            replace_file(path, kept)
        except FileNotFoundError:
            return None
        except OSError as error:
            raise ProjectStoreError(f"cannot set aside {path}: {error}") from error
        _log.error("%s was not a JSON object; kept it as %s", path, kept)
    return None


def save(value: Row) -> None:
    """Write the file of one project, inside :func:`changing`. What a newer version keeps in it stays."""
    path = _path(value["id"])
    if path is None:
        raise ValueError(f"not a project id: {value['id']!r}")
    written = {**(row(value["id"]) or {}), **value}
    write_json_atomic(path, written, ensure_ascii=False, durable=True)
    sync_directory(path.parent)
    _read.pop(str(path), None)
    _tell(value["id"], written)


def remove(project_id: str) -> None:
    """Take a project out of the list, inside :func:`changing`. Its settings and its memory stay."""
    path = _path(project_id)
    if path is not None and path.exists():
        remove_file(path)
        sync_directory(path.parent)
        _read.pop(str(path), None)
        _tell(project_id, None)


def _tell(project_id: str, value: Row | None) -> None:
    """The catalog has a copy for its lists. It is made again from the files, so a failure costs nothing."""
    from openprogram.state.store.catalog import open_catalog
    from openprogram.state.store.session.files.placement import conversations_of
    root = conversations_of(folder())
    if root.is_dir():
        try:
            open_catalog(root).note_project(project_id, value)
        except Exception:  # noqa: BLE001 - as said above
            _log.warning("project %s is not in the catalog yet", project_id, exc_info=True)


__all__ = ["FILE", "ProjectStoreError", "changing", "folder", "locked", "remove", "row", "rows", "save"]
