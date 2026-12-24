"""The stored contents that the records of a conversation name.

A recorded state says where its content is: ``{"kind": "regular", "digest",
"mode", "size", "snapshot": {"store", "id", "object"}}``.
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import uuid
from collections.abc import Iterable, Iterator
from pathlib import Path

from openprogram.host._platform.filesystem import replace_file

from .repository import GitFailed, Repository
from .store import read_taken, stores_folder

_log = logging.getLogger(__name__)

_kept: dict[str, tuple[tuple, frozenset[str]]] = {}
_kept_lock = threading.Lock()


def is_stored(state: dict | None) -> bool:
    """Whether a state names a content in a snapshot."""
    return isinstance((state or {}).get("snapshot"), dict)


def _store(name: object) -> Path | None:
    text = str(name or "")
    return stores_folder() / text if len(text) == 24 and set(text) <= set("0123456789abcdef") else None


def is_kept(state: dict) -> bool:
    """Whether the snapshot of a state has not expired. Starts no process."""
    folder = _store(state["snapshot"].get("store"))
    if folder is None:
        return False
    path = folder / "snapshots.json"
    try:
        info = os.stat(path)
    except OSError:
        return state["snapshot"].get("id") in read_taken(folder)
    seen = info.st_mtime_ns, info.st_size, info.st_ino
    with _kept_lock:
        found = _kept.get(str(path))
        if found is None or found[0] != seen:
            found = _kept[str(path)] = seen, frozenset(read_taken(folder))
    return state["snapshot"].get("id") in found[1]


def _by_store(states: Iterable[dict]) -> Iterator[tuple[Repository, dict[str, dict]]]:
    stores: dict[str, dict[str, dict]] = {}
    for state in states:
        if is_stored(state) and is_kept(state):
            stores.setdefault(state["snapshot"]["store"], {})[str(state["snapshot"].get("object"))] = state
    for name, objects in stores.items():
        yield Repository(_store(name) / "repository"), objects


def available(states: Iterable[dict]) -> set[str]:
    """The digests of those states whose content can be read."""
    found: set[str] = set()
    for repository, objects in _by_store(states):
        try:
            missing = repository.missing(objects)
        except GitFailed:
            _log.warning("snapshots cannot be read", exc_info=True)
            continue
        found |= {str(state["digest"]) for name, state in objects.items() if name not in missing}
    return found


def read(states: Iterable[dict], *, max_bytes: int, each: int | None = None) -> dict[str, bytes]:
    """The contents of the states by digest, up to ``max_bytes`` together and ``each`` bytes for one."""
    found: dict[str, bytes] = {}
    for repository, objects in _by_store(states):
        wanted = []
        for name, state in sorted(objects.items(), key=lambda item: int(item[1].get("size") or 0)):
            size = int(state.get("size") or 0)
            if size > max_bytes or (each is not None and size > each):
                break
            max_bytes -= size
            wanted.append(name)
        try:
            for name, _size, pieces in repository.contents(wanted):
                content = b"".join(pieces)
                if f"sha256:{hashlib.sha256(content).hexdigest()}" == objects[name]["digest"]:
                    found[objects[name]["digest"]] = content
        except GitFailed:
            _log.warning("snapshots cannot be read", exc_info=True)
    return found


def copy(states: Iterable[dict], folder: Path) -> set[str]:
    """Write each content into ``folder`` as a file named by its sha256; returns the digests that are there."""
    folder.mkdir(parents=True, exist_ok=True)
    asked = [state for state in states if is_stored(state)]
    name_of = lambda state: str(state["digest"]).removeprefix("sha256:")
    found = {state["digest"] for state in asked if (folder / name_of(state)).is_file()}
    for repository, objects in _by_store(state for state in asked if state["digest"] not in found):
        try:
            for name, _size, pieces in repository.contents(objects):
                state = objects[name]
                temporary = folder / f".tmp-{uuid.uuid4().hex}"
                digest = hashlib.sha256()
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                try:
                    with os.fdopen(os.open(temporary, flags, 0o600), "wb") as output:
                        for piece in pieces:
                            digest.update(piece)
                            output.write(piece)
                        output.flush()
                        os.fsync(output.fileno())
                    if f"sha256:{digest.hexdigest()}" == state["digest"]:
                        replace_file(temporary, folder / name_of(state))
                        found.add(state["digest"])
                finally:
                    temporary.unlink(missing_ok=True)
        except (GitFailed, OSError):
            _log.warning("snapshots cannot be read", exc_info=True)
    return found


__all__ = ["available", "copy", "is_kept", "is_stored", "read"]
