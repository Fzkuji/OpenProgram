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
from .record import RECORD, folder_name, is_deleted

IMPORTS = "imports"


def sources(state: Path) -> dict[str, dict[str, Any]]:
    """The conversations of other agents by ``<agent>:<id>``, as the last program knew them.

    A list that is there and cannot be read raises ``OSError``: its conversations would be brought in again.
    """
    folder = state / IMPORTS
    ledger = old_form.read_json(folder / "external_sessions.json") or old_form.read_json(folder / "external_sessions.backup.json")
    found = ledger.get("sources") if isinstance(ledger, dict) else None
    found = {key: entry for key, entry in found.items() if isinstance(entry, dict)} if isinstance(found, dict) else {}
    for change in _lines(folder / "external_sessions.journal.jsonl"):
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
    named too, until its mark is in the new form.
    """
    told = old_form.noted(root)
    for id, why in {**told["failed"], **told["refused"]}.items():
        if key in (why.get("sources") or ()) and old_form.is_old(root, id):
            return id
    if old_form.there(root.parent / IMPORTS) is None:
        return None
    entry = sources(root.parent).get(key) or {}
    id = entry.get("session_id")
    if not isinstance(id, str) or not id:
        return None
    is_gone = entry.get("deleted") and not is_deleted(root, id) and old_form.there(root / folder_name(id) / RECORD) is None
    return id if is_gone or old_form.is_old(root, id) else None


__all__ = ["IMPORTS", "follower_of", "sources"]
