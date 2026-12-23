"""The rows of the runs of a conversation, as values of its record.

A row of the run table ``executions`` is the item ``run.executions`` with the
key of the row; its value is the columns that differ from their default, and a
removed row is an empty item. The rows are therefore written in the same
transaction as the messages they belong to, and another process finds the ones
that changed by their stamp.

``runtime/execution/store`` says which tables there are and what they mean.
Here stands only what the catalog has to know of them: which rows say that
something is not over (:data:`UNFINISHED`).
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Optional

from . import reading
from .database import Purged
from .packing import dumps
from .write import Write

PREFIX = "run."
EXECUTIONS = PREFIX + "executions"
EVENTS = PREFIX + "execution_events"
#: The states of an execution that is over; ``TERMINAL_EXECUTION_STATUSES`` of the execution model.
ENDED = frozenset({"completed", "failed", "cancelled", "interrupted"})
#: A restart that was asked for, and its answer, which names the request.
RESTART_REQUESTED = "execution.restart.requested"
RESTART_SETTLED = "execution.restart.settled"

#: Which rows of a space say that a start has to look at the conversation.
UNFINISHED: dict[str, Callable[[Mapping[str, Any]], bool]] = {
    EXECUTIONS: lambda row: row.get("status") not in ENDED or row.get("ending_owed") is not None,
    PREFIX + "job_admissions": lambda row: row.get("state") != "released",
    PREFIX + "job_finalizations": lambda row: row.get("state") == "pending",
    PREFIX + "usage_reservations": lambda row: row.get("state") in ("reserved", "started"),
    EVENTS: lambda row: row.get("kind") == RESTART_REQUESTED,
}


def row_key(values: Iterable[Any]) -> str:
    """The key of a row: its one column, or the JSON list of them."""
    values = list(values)
    return str(values[0]) if len(values) == 1 else dumps(values)


def is_unfinished(space: str, value: Any) -> bool:
    return value is not None and space in UNFINISHED and UNFINISHED[space](value)


def answered(space: str, value: Any) -> Optional[str]:
    """The key of the restart request this row answers."""
    if space != EVENTS or value is None or value.get("kind") != RESTART_SETTLED:
        return None
    asked = (reading.json_cell(value.get("payload_json")) or {}).get("request_sequence")
    return None if asked is None else str(asked)


def rows_after(db: sqlite3.Connection, tables: Iterable[str], after: int) -> list[tuple[str, str, Any]]:
    """The rows of ``tables`` that changed after a stamp: ``(table, key, value)``, ``None`` for one that is gone.

    With 0 every row there is.
    """
    spaces = [PREFIX + table for table in tables]
    marks = ",".join("?" * len(spaces))
    where = "INDEXED BY item_changed WHERE changed>? AND" if after else "WHERE ?=0 AND value IS NOT NULL AND"
    return [(space[len(PREFIX):], key, reading.json_cell(value)) for space, key, value in db.execute(
        f"SELECT space, key, value FROM item {where} space IN ({marks})", (after, *spaces))]


class RunWrite:
    """The write of a conversation in which rows of its runs change."""

    def __init__(self, write: Write) -> None:
        self._write = write
        #: Whether what the catalog keeps of the runs is another now.
        self.for_catalog = False

    def newest(self) -> int:
        """The stamp up to which who has read the rows here has seen every change. A write that changed nothing leaves
        none, and another process may write in the same millisecond."""
        return self._write.newest()

    def rows_after(self, tables: Iterable[str], after: int) -> list[tuple[str, str, Any]]:
        return rows_after(self._write._db, tables, after)  # noqa: SLF001

    def put(self, table: str, key: str, value: Optional[Mapping[str, Any]], *, asked_by: Optional[str] = None) -> None:
        """Write a row, or remove it with ``None``.

        ``asked_by`` is the message whose text the row holds: it goes when
        that message is purged, and is not written when it was purged before.
        """
        space = PREFIX + table
        if space in UNFINISHED:
            before = self._write.get(space, key)
            self.for_catalog |= (before is None) != (value is None) or is_unfinished(space, before) != is_unfinished(
                space, value) or answered(space, value) is not None
        node = None if asked_by is None else self._write.find(asked_by)
        try:
            self._write.put(space, key, value, node=node)
        except Purged:
            self._write.put(space, key, None)

    def belongs(self, tables: Iterable[str], key: str, message: str) -> None:
        """The row was written before the message it was made from: tie them now."""
        node = self._write.find(message)
        if node is not None:
            for table in tables:
                self._write.sql("UPDATE item SET node=? WHERE space=? AND key=? AND node IS NULL",
                                (node, PREFIX + table, key))


__all__ = ["ENDED", "EVENTS", "EXECUTIONS", "PREFIX", "RESTART_REQUESTED", "RESTART_SETTLED", "RunWrite", "UNFINISHED",
           "answered", "is_unfinished", "row_key", "rows_after"]
