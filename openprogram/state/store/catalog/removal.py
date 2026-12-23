"""Removing content from a conversation together with everything the catalog and the search index made of it."""
from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

from openprogram.host._platform.filesystem import read_json_or_none
from openprogram.state.store.record import removal
from openprogram.state.store.record.record import Record

from .catalog import Catalog
from .derived import id_in_mark
from .search import Search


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
    Catalog.at(folder.parent).forget(id, mark.get("sources") or ())
    Search.at(folder.parent).forget(id)
    return clean(folder.parent) and done


def clean(root: str | os.PathLike[str]) -> bool:
    """``True`` when neither file holds anything that was removed. For the bulk process: repeat it until then."""
    cleaned = [store.clean() for store in (Catalog.at(root), Search.at(root))]
    return all(cleaned)


__all__ = ["clean", "delete", "follow", "purge"]
