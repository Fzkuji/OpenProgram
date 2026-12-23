"""The file operations of a conversation, as its record keeps them (space ``op``).

A rewind that restores files, and Undo or Redo of the files of one turn, work
outside the transaction of the record. Each is written there before it touches
a file and again when it is over, under the key of the request, so that

* the same request is answered with its first result, in any process;
* what a killed process left half way is found by the next one that opens the
  conversation for writing, which puts the files back.

Those that still have something to do are listed under one more key: a look
whether there is any costs one read, however many operations there were.

docs/reference/design/runtime/session/conversation-record.html
"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from openprogram.state.store.session.conversation import Conversation

#: What a file operation is stored under, before the key of its request.
PREFIX = "files:"
#: One value: the key of each operation that has something left to do, and what.
OPEN_SPACE, OPEN_KEY = "op.open", "now"
#: Nothing is decided yet, and files may be half way.
HALF_WAY = "half way"
#: It is over. The files it moved aside may still lie beside the ones it touched.
LEFTOVERS = "leftovers"
UNDECIDED = frozenset({"prepared", "applying"})


def _left_to_do(operation: dict[str, Any]) -> str | None:
    if operation.get("status") in UNDECIDED:
        return HALF_WAY
    if operation.get("actions") and not operation.get("guards_discarded") \
            and operation.get("status") in ("committed", "rolled_back"):
        return LEFTOVERS
    return None


class FileOperations:
    """The file operations of the conversation in one folder, or of one that is open."""

    def __init__(self, of: "Path | Conversation") -> None:
        self._of = of

    def _conversation(self) -> "Conversation":
        from openprogram.state.store.record.record import RECORD, id_of, open_record, record_at
        from openprogram.state.store.session.conversation import Conversation, being_written

        if isinstance(self._of, Conversation):
            return self._of
        path = Path(self._of) / RECORD
        if (writing := being_written(str(path.absolute()))) is not None:
            return writing
        record = record_at(path.parent) if path.exists() else open_record(id_of(path.parent.name), create=True,
                                                                          root=path.parent.parent)
        return Conversation(record, record.session_id)

    def _is_there(self) -> bool:
        return not isinstance(self._of, Path) or (self._of / "record.sqlite").exists()

    def _item(self, space: str, key: str) -> Any:
        if not self._is_there():
            return None
        from openprogram.state.store.record import reading
        return self._conversation().ask(lambda db: reading.item(db, space, key))

    def read(self, key: str) -> dict[str, Any] | None:
        """The operation of this request, as :meth:`save` took it."""
        found = self._item("op", PREFIX + key)
        return None if found is None else {**(found.get("facts") or {}), "status": found["state"]}

    def save(self, key: str, operation: dict[str, Any]) -> None:
        """Write what has become of an operation. Inside a write of the conversation it is part of that one."""
        facts = {name: value for name, value in operation.items() if name != "status"}
        conversation = self._conversation()
        with conversation.writing() as w:
            if w.operation(PREFIX + key, "files", state=operation["status"], **facts).new is False:
                w.settle(PREFIX + key, operation["status"], **facts)
            waiting = dict(w.get(OPEN_SPACE, OPEN_KEY) or {})
            before, left = waiting.pop(key, None), _left_to_do(operation)
            if left is not None:
                waiting[key] = left
            if left != before:
                w.put(OPEN_SPACE, OPEN_KEY, waiting or None)

    def left(self, what: str | None = None) -> list[str]:
        """The keys of the operations with something left to do."""
        found = self._item(OPEN_SPACE, OPEN_KEY) or {}
        return sorted(key for key, left in found.items() if what in (None, left))

    def undecided(self) -> Iterator[dict[str, Any]]:
        """The operations that a restore still needs its blobs and turns for."""
        for key in self.left(HALF_WAY):
            if (operation := self.read(key)) is not None:
                yield operation

    def committed(self) -> list[dict[str, Any]]:
        """Every operation that restored files, in the order of their keys."""
        if not self._is_there():
            return []
        return [value["facts"] for key, value in sorted(self._conversation().items("op").items())
                if key.startswith(PREFIX) and value.get("state") == "committed" and value["facts"].get("actions")]


__all__ = ["FileOperations", "HALF_WAY", "LEFTOVERS", "UNDECIDED"]
