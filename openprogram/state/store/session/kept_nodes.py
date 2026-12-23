"""The messages of a conversation that were read last, for whoever asks for them next.

A turn asks for the same messages many times: to build the request, to count it,
to draw the page. Each question opens the conversation anew, and the rows it
finds are the ones the question before it found. So the node made from a row,
with the texts that were read of it, is handed out again as long as the row is
the same and no node it shows has changed.

What changed is asked of the record: every write gives what it touches a new
stamp. They belong to the open record (``Record.kept``) and go when it rests,
which is when nobody used the conversation for 30 s, or when their texts are
more than :data:`MOST_CHARACTERS`. Nobody changes a node that was read.
"""
from __future__ import annotations

import sqlite3
import threading
from collections import defaultdict
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from openprogram.state.store.record.record import Record

    from .conversation import Conversation
    from .nodes import Call
    from .record_form import RecordSource

#: Of one conversation, in memory.
MOST_CHARACTERS = 16_000_000
MOST_NODES = 20_000


class KeptNodes:
    def __init__(self, record: "Record", session_id: str) -> None:
        self._record, self._session_id = record, session_id
        self._lock = threading.Lock()
        self.stamp = -1
        #: Grows with each change. A text whose reading began before one may be the old one, and is not kept.
        self.round = 0
        self._begin()

    def _begin(self) -> None:
        self._nodes: dict[int, tuple[tuple[Any, ...], "Call"]] = {}
        self._shown_by: dict[int, set[int]] = defaultdict(set)
        self._characters = 0
        self.reader = _reader(self, self._record, self._session_id)

    def changed_since(self, stamp: int, db: sqlite3.Connection) -> "list[tuple[int, Optional[int]]] | None":
        """For :meth:`follow`: the nodes changed since with those that called them; None when no node is kept."""
        return db.execute("SELECT n, caller FROM node INDEXED BY node_changed WHERE changed>?", (stamp,)).fetchall() \
            if self._nodes else None

    def follow(self, stamp: int, since: int, changed: "list[tuple[int, Optional[int]]] | None") -> None:
        """Let go of what was changed up to ``stamp``, the conversation's now."""
        with self._lock:
            if stamp < since:       # another record at this place
                self._begin()
                self.stamp = stamp
                self.round += 1
                return
            for n in {n for pair in changed or () for n in pair if n is not None}:
                self._nodes.pop(n, None)
                for shown_by in self._shown_by.pop(n, ()):
                    self._nodes.pop(shown_by, None)
            if stamp > self.stamp:
                self.stamp = stamp
            if changed is None or changed:
                self.round += 1

    def get(self, row: tuple[Any, ...]) -> "Call | None":
        found = self._nodes.get(row[0])
        return found[1] if found is not None and found[0] == row else None

    def keep(self, row: tuple[Any, ...], node: "Call") -> None:
        """Keep a node nothing was read of yet."""
        with self._lock:
            if len(self._nodes) >= MOST_NODES:
                self._begin()
            self._nodes[row[0]] = row, node

    def let_go(self) -> None:
        """A write was taken back: what was read meanwhile may be from it."""
        with self._lock:
            self._begin()
            self.round += 1

    def was_read(self, source: "RecordSource", bodies: dict[int, Any], parts: list[Any], began: int) -> None:
        with self._lock:
            if began != self.round or any(part.open for part in parts):     # what is added to an open part has no stamp
                self._nodes.pop(source.n, None)
                return
            for part in parts:
                if part.node is not None:
                    self._shown_by[part.node.n].add(source.n)
                    self._characters += _size(part.node.seen_output)
                self._characters += _size(part.text)
            self._characters += sum(map(_size, bodies.values()))
            if self._characters > MOST_CHARACTERS:
                self._begin()
                self.round += 1


def _size(value: Any) -> int:
    return len(value) if isinstance(value, str) else 0 if value is None else 200


def _reader(kept: KeptNodes, record: "Record", session_id: str) -> "Conversation":
    """What the kept nodes read their texts through. It holds no node itself."""
    from .conversation import Conversation

    reader = Conversation(record, session_id, read_only=True)
    reader.was_read = kept.was_read     # type: ignore[method-assign]
    reader.round_now = lambda: kept.round       # type: ignore[method-assign]
    return reader


__all__ = ["MOST_CHARACTERS", "MOST_NODES", "KeptNodes"]
