"""Removing content from a conversation together with everything the catalog and the search index made of it."""
from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Iterable
from pathlib import Path

from openprogram.host._platform.filesystem import read_json_or_none
from openprogram.state.store.record import removal
from openprogram.state.store.record.database import StoreError
from openprogram.state.store.record.record import Record

from .catalog import Catalog
from .derived import id_in_mark
from .search import Search

_log = logging.getLogger(__name__)
#: The conversation is removed by then; whoever deletes it does not wait for its lines in the index.
_PATIENCE = 1.0


def purge(record: Record, ids: Iterable[str]) -> bool:
    """:func:`record.purge`, and the same in the catalog and the search index.

    ``True`` once no file holds the text. After ``False`` the bulk process
    repeats ``record.clean(record)`` and :func:`clean`.
    """
    done = removal.purge(record, ids)
    return follow(record) and done


def follow(record: Record) -> bool:
    """Take what was purged or corrected in a record out of the catalog and the search index too."""
    root = os.path.dirname(record.folder)
    Catalog.at(root).update(record)
    Search.at(root).update(record)
    return clean(root)


def delete(record: Record) -> bool:
    """:func:`record.delete`, and nothing of the conversation in the catalog and the search index."""
    folder = Path(record.folder)
    done = removal.delete(record)
    mark = read_json_or_none(folder.parent / ".deleted" / folder.name) or {}
    id = id_in_mark(folder)
    try:
        forget(folder.parent, id, mark.get("sources") or ())
    except (StoreError, sqlite3.Error):     # it is deleted all the same; the next comparison takes its row out
        _log.warning("%s is still in the catalog", id, exc_info=True)
        done = False
    try:
        Search.at(folder.parent).forget(id, wait=_PATIENCE)
    except (StoreError, sqlite3.Error):     # its lines go with the next update of the index, `Search.due` names it
        _log.warning("%s is still in the search index", id, exc_info=True)
        return False
    return clean(folder.parent) and done


def forget(root: str | os.PathLike[str], id: str, sources: Iterable[str] = ()) -> None:
    """Take a conversation that is deleted out of the catalog."""
    Catalog.at(root).forget(id, sources)


def clean(root: str | os.PathLike[str]) -> bool:
    """``True`` when neither file holds anything that was removed. For the bulk process: repeat it until then."""
    cleaned = [store.clean() for store in (Catalog.at(root), Search.at(root))]
    return all(cleaned)


__all__ = ["clean", "delete", "follow", "forget", "purge"]
