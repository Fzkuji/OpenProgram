"""Which conversations of other agents the former program had brought in, until those that follow them have a record.

::

    <state>/imports/external_sessions.json              which conversation follows which one of another agent
    <state>/imports/external_sessions.journal.jsonl     what changed after it was written

Afterwards each record names what it follows itself (``external_import.followed``).
"""
from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import filesystem_path

from . import old_form
from .old_ids import was_another
from .record import RECORD, folder_name, is_deleted

IMPORTS = "imports"


_FILES = ("external_sessions.json", "external_sessions.backup.json", "external_sessions.journal.jsonl")
#: What was read last, and what tells those files from others: while one waits, every new source is looked for in them.
_read: tuple[tuple[Any, ...], dict[str, dict[str, Any]]] | None = None


def sources(state: Path) -> dict[str, dict[str, Any]]:
    """The conversations of other agents by ``<agent>:<id>``, as the last program knew them. Shared: change a copy.

    A list that is there and cannot be read raises ``OSError``: its conversations would be brought in again.
    """
    global _read
    folder = state / IMPORTS
    found = [old_form.there(folder / name) for name in _FILES]
    files = (str(folder), *((info.st_ino, info.st_size, info.st_mtime_ns) if info is not None else None for info in found))
    if (known := _read) is None or known[0] != files:
        known = _read = files, _sources(folder)
    return known[1]


def _sources(folder: Path) -> dict[str, dict[str, Any]]:
    ledger = old_form.read_json(folder / _FILES[0]) or old_form.read_json(folder / _FILES[1])
    found = ledger.get("sources") if isinstance(ledger, dict) else None
    found = {key: entry for key, entry in found.items() if isinstance(entry, dict)} if isinstance(found, dict) else {}
    for change in _lines(folder / _FILES[2]):
        key, entry = change.get("key"), change.get("entry")
        if isinstance(key, str) and isinstance(entry, dict):
            found[key] = entry
        elif isinstance(key, str):
            found.pop(key, None)
    return found


def _lines(path: Path) -> Iterator[dict[str, Any]]:
    if old_form.there(path) is None:
        return
    with open(filesystem_path(path), encoding="utf-8", errors="replace") as file:
        for line in file:
            try:
                value = json.loads(line)
            except ValueError:
                continue    # cut off by a kill
            if isinstance(value, dict):
                yield value


def follower_of(root: Path, key: str) -> str | None:
    """The conversation without a record that this source belongs to: it goes on there, and is not brought in again.

    What the list of the former program said, and what the conversion found in one it could not finish. A deleted one is
    named too, until its mark is in the new form, and so is one nobody can look at now.
    """
    told = old_form.noted(root)
    for id, why in {**told["failed"], **told["refused"]}.items():
        if key in (why.get("sources") or ()) and _waits(root, id):
            return id
    if old_form.there(root.parent / IMPORTS) is None:
        return None
    entry = sources(root.parent).get(key) or {}
    id = entry.get("session_id")
    if not isinstance(id, str) or not id:
        return None
    deleted = old_form.was_deleted(root.parent, id) or entry.get("deleted") and old_form.there(root / folder_name(id) / RECORD) is None
    if deleted and (not is_deleted(root, id) or was_another(root, folder_name(id))) and (
            not told["begun"] or old_form.look(root.parent).unseen):
        return id
    return id if _waits(root, id) else None


def _waits(root: Path, id: str) -> bool:
    try:
        return old_form.is_old(root, id) or old_form.is_taken(root, id)
    except OSError:
        return True


__all__ = ["IMPORTS", "follower_of", "sources"]
