"""What names a conversation by its id, when the conversation came in under a new one.

A conversation names itself and others where its runs, its jobs and the cards of
its helpers are, and in what it was copied from. Only these names change: what
people, models and tools said stays as it was said.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from typing import Any

from openprogram.state.store.record import Record, reading
from openprogram.state.store.record.old_ids import NOTE
from openprogram.state.store.record.packing import dumps, loads, unpack

from .old_log import OldConversation

#: Under such a key stands the id of a conversation.
_NAMES_ONE = re.compile(r"(?:^|_)session(?:_id)?$|^conversation$")
#: What was said stands under these.
_SAID = frozenset({"input", "output", "result", "text", "content", "prompt", "system_prompt", "tools", "messages", "model_call"})
#: The named values of a record that name conversations.
_SPACES = "(space IN ('field','document') OR space LIKE 'run.%')"


def renamed(value: Any, ids: Mapping[str, str], key: str = "") -> Any:
    """``value`` with the new ids; the same object when it names none of these conversations."""
    if isinstance(value, dict):
        found = {name: each if name in _SAID else renamed(each, ids, name) for name, each in value.items()}
        return found if any(found[name] is not each for name, each in value.items()) else value
    if isinstance(value, list):
        inside = [renamed(each, ids, key) for each in value]
        return inside if any(new is not old for new, old in zip(inside, value)) else value
    if not isinstance(value, str):
        return value
    if _NAMES_ONE.search(key):
        return ids.get(value, value)
    if value[:1] in ("{", "[") and any(id in value for id in ids):      # JSON inside of JSON
        try:
            held = json.loads(value)
        except ValueError:
            return value
        return dumps(new) if (new := renamed(held, ids, key)) is not held else value
    return value


def rename_old(old: OldConversation, ids: Mapping[str, str]) -> None:
    """Give the new ids to what the folded logs of a conversation name."""
    for node in old.nodes:
        if isinstance(node.get("metadata"), dict):
            node["metadata"] = renamed(node["metadata"], ids)
    old.meta = renamed(old.meta, ids)
    old.documents, old.runs, old.functions = (renamed(held, ids) for held in (old.documents, old.runs, old.functions))
    for journal in old.journals.values():
        journal.turn, journal.snapshot = renamed(journal.turn, ids), renamed(journal.snapshot, ids)


def rename_in(record: Record, ids: Mapping[str, str]) -> bool:
    """Give the new ids to what a converted record brought along; whether there was something.

    What it got since is about the conversations of today, and stays.
    """
    note = record.operation(NOTE)
    if note is None or not (ids := {old: new for old, new in ids.items() if old != record.session_id}):
        return False
    ours = (note.stamp, *note.facts.get("renamed", ()))

    def look(db: sqlite3.Connection) -> tuple[list[int], list[tuple[str, str]]]:
        def names_one(cell: Any, key: str = "") -> bool:
            text = unpack(cell)
            return any(id in text for id in ids) and renamed(held := loads(text), ids, key) is not held
        return ([n for n, cell in db.execute("SELECT n, attrs FROM node WHERE attrs IS NOT NULL AND created<=?", (note.stamp,))
                 if names_one(cell)],
                [(space, key) for space, key, cell, changed in db.execute(
                    f"SELECT space, key, value, changed FROM item WHERE value IS NOT NULL AND {_SPACES}")
                 if (changed <= note.stamp or changed in ours) and names_one(cell, key)])
    nodes, items = record.read(look, long=True)
    if not nodes and not items:
        return False
    with record.write() as w:
        for n in nodes:
            row = w.sql("SELECT attrs FROM node WHERE n=?", (n,)).fetchone()
            attrs = reading.json_cell(row[0]) or {}
            w.set(n, attrs={key: new for key, held in attrs.items() if key not in _SAID and (new := renamed(held, ids, key)) is not held})
        for space, key in items:
            row = w.sql("SELECT value, node FROM item WHERE space=? AND key=?", (space, key)).fetchone()
            w.put(space, key, renamed(reading.json_cell(row[0]), ids, key), node=row[1])
        w.settle(NOTE, note.state, renamed=[*note.facts.get("renamed", ()), w.stamp])
    return True


__all__ = ["rename_in", "rename_old", "renamed"]
