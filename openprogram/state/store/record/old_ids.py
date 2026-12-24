"""Under which id a conversation of the old form came in: its own, unless another conversation had that already.

::

    came_in_as(root, id, logs, place)   # the id of the record made from these logs, None while there is none
    next_id(id)                         # the id it gets when another conversation has this one

A record says itself what it was made from (:data:`NOTE`), and the next id
follows from the one before. So whoever converts a conversation a second time,
because the first one was killed, finds the record it has, and makes no other.

What else knew the conversation by its old id is told the new one. That is
noted in ``.converting/ids.json``, and stays there: a conversation that names
this one may be converted long after it.
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import read_json_or_none

from . import reading
from .nodes import Operation
from .record import RECORD, folder_name, is_deleted, visit
from .write import operation_of

#: The operation in a record that says which logs it was made from. ``prepared`` until those that name it are told.
NOTE = "conversion"
#: Beside the list of what was refused: old id → ``id``, the new one; ``told``, whether every record names it so.
IDS = "ids.json"
_IDS = uuid.UUID("0b7f5b0e-53c4-5d0a-9a53-4d1f2f0c8f6e")

#: The logs a conversation came in from for good, by root and id. That does not change any more.
_through: dict[tuple[str, str], list[Any]] = {}


def next_id(id: str) -> str:
    return f"local_{uuid.uuid5(_IDS, id)}"


def note_of(root: Path, id: str) -> Operation | None:
    """What the record with this id was made from; ``None`` when that was no old conversation.

    When the record cannot be read it raises: it may be the one that is looked for.
    """
    found = visit(root / folder_name(id), lambda db: reading.item(db, "op", NOTE))
    return None if found is None else operation_of(NOTE, found)


def has_record(root: Path, id: str) -> bool:
    return os.path.exists(root / folder_name(id) / RECORD)


def was_another(root: str | os.PathLike[str], name: str) -> bool:
    """Whether the deleted conversation with this folder name is known not to have come from the old form.

    What is there in the old form under its id is then another one, which nobody deleted.
    """
    mark = read_json_or_none(Path(root) / ".deleted" / name)
    return isinstance(mark, dict) and mark.get("converted") is False


def came_in_as(root: Path, id: str, logs: list[Any] | None, place: str) -> str | None:
    """The id of the record made from these logs of the old conversation ``id``, also when its owner deleted it since.

    ``logs`` is ``None`` when they cannot be listed now. It is then the record that was made from the folder ``place``.
    """
    own = id
    while True:
        if is_deleted(root, own):
            if own != id or not was_another(root, folder_name(id)):
                return own
        elif not has_record(root, own):
            return None
        elif (note := note_of(root, own)) is not None and (
                note.facts.get("from") == place if logs is None else note.facts.get("logs") == logs):
            return own
        own = next_id(own)


def is_through(root: Path, id: str, logs: list[Any] | None, place: str) -> bool:
    """Whether nothing is left to do for these logs (:func:`came_in_as`): the record is there, and those that name it were told."""
    known = _through.get((str(root), id))
    if known is not None and logs in (None, known):
        return True
    own = came_in_as(root, id, logs, place)
    if own is None:
        return False
    if not is_deleted(root, own):
        if (note := note_of(root, own)) is None or note.state != "done":
            return False
        logs = note.facts.get("logs") if logs is None else logs
    if logs is not None:
        _through[str(root), id] = logs
    return True


def untold(ids: dict[str, dict[str, Any]]) -> dict[str, str]:
    """The new ids that not every record was told yet."""
    return {old: about["id"] for old, about in ids.items() if not about.get("told")}


__all__ = ["IDS", "NOTE", "came_in_as", "has_record", "is_through", "next_id", "note_of", "untold", "was_another"]
