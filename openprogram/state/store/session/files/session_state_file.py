"""Small named documents of a conversation, in its record (space ``document``).

Jobs, notices, the inbox, todos, open work and always-on state each read and
replace a whole small document. :meth:`SessionStateFile.change` does both in one
transaction, so that two processes changing one document lose neither change.
"""
from __future__ import annotations

import os
import threading
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from openprogram.state.store.record import reading
from openprogram.state.store.record.database import StoreError
from openprogram.state.store.record.record import RECORD, visit

from ..conversation import being_written

if TYPE_CHECKING:
    from ..session_store.service import SessionStore

#: The Job runner asks every conversation for its jobs every few seconds. The names of the
#: documents stay known while the files of a record are the same, so that it opens none for it.
_KNOWN = 16384
_names: "OrderedDict[str, tuple[tuple, frozenset[str]]]" = OrderedDict()
_lock = threading.Lock()


def _state_of(directory: str) -> Optional[tuple]:
    """What tells that a record was written since; None when there is none."""
    found: list[tuple[int, int, int] | None] = []
    for name in (RECORD, RECORD + "-wal"):
        try:
            info = os.stat(os.path.join(directory, name))
        except FileNotFoundError:
            if name == RECORD:
                return None
            found.append(None)
        else:
            # An empty journal holds nothing, whenever it was made.
            found.append((info.st_ino, info.st_size, info.st_mtime_ns) if info.st_size else None)
    return tuple(found)


def names_in(directory: Path) -> frozenset[str]:
    """The names of the documents of the conversation in this folder."""
    key = str(directory)
    state = _state_of(key)      # before the look, so that a write meanwhile is seen the next time
    if state is None:
        return frozenset()
    with _lock:
        known = _names.get(key)
    if known is not None and known[0] == state:
        return known[1]
    try:
        names = frozenset(visit(directory, lambda db: [name for name, in db.execute(
            "SELECT key FROM item WHERE space='document' AND value IS NOT NULL")]))
    except (StoreError, FileNotFoundError):
        return frozenset()
    with _lock:
        _names[key] = (state, names)
        _names.move_to_end(key)
        while len(_names) > _KNOWN:
            _names.popitem(last=False)
    return names


class SessionStateFile:
    """One named document; reads and writes like a text file."""

    def __init__(self, store: "SessionStore", directory: Path, name: str):
        self._store = store
        self.directory = directory
        self.name = name

    def exists(self) -> bool:
        writing = being_written(os.path.join(self.directory, RECORD))
        return writing.document(self.name) is not None if writing is not None else self.name in names_in(self.directory)

    def read_text(self, encoding: str = "utf-8") -> str:
        del encoding
        content = self._store._document(self.directory, self.name)
        if content is None:
            raise FileNotFoundError(f"{self.directory}: {self.name}")
        return content

    def write_text(self, content: str, encoding: str = "utf-8") -> None:
        del encoding
        self._store.write_state_line(self.directory, self.name, content)

    def change(self, fn: Callable[[Optional[str]], Optional[str]]) -> Optional[str]:
        """Set the document to ``fn(its content now)``, ``None`` for none, in one
        transaction. ``fn`` is quick and asks no other conversation. The new content."""
        return self._store.change_state_line(self.directory, self.name, fn)

    def with_suffix(self, suffix: str) -> Path:
        """A real file in the conversation's folder, used as this document's lock."""
        return self.directory / (Path(self.name).stem + suffix)


__all__ = ["SessionStateFile", "names_in"]
