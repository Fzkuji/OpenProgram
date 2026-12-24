"""What converts a conversation of the form before this one, for the store that finds one where it needs its record.

``operations/convert_records`` alone reads that form, and it stands above the
store. The root package registers it before any other module runs, so every
process that opens a conversation has it. The Worker registers its own way
afterwards: a child process does the work there.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

_convert: Callable[[Path, str], bool] | None = None
_remove: Callable[[Path, str], None] | None = None


def register(*, convert: Callable[[Path, str], bool] | None = None, remove: Callable[[Path, str], None] | None = None) -> None:
    """``convert(root, id)`` waits until the conversation has a record and says whether it has one.

    ``remove(root, id)`` deletes one that has none. ``root`` is the folder of the records. What is left out stays.
    """
    global _convert, _remove
    _convert, _remove = convert or _convert, remove or _remove


def convert(root: Path, id: str) -> bool:
    return _convert is not None and _convert(root, id)


def remove(root: Path, id: str) -> None:
    if _remove is None:
        raise RuntimeError("nothing is registered that removes a conversation of the old form")
    _remove(root, id)


__all__ = ["convert", "register", "remove"]
