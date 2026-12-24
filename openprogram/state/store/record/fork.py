"""A copy of a record, and a new conversation that begins with the history of another one."""
from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import filesystem_path, remove_file, replace_file, sync_directory

from . import reading
from .database import Purged, flush_file
from .files import Files
from .record import Record, open_record
from .removal import discard_new, forget_stubs
from .schema import COLUMNS, HELD, NODE_COLUMNS, SIDES
from .write import now

_PIECE = 4_000_000     # characters and bytes in one read


class _Gone(Exception):
    """A purge took files of a copy that is being made: it is begun again."""


def copy(record: Record, target: str | os.PathLike[str], *, files: bool = False) -> None:
    """Write the whole record to the one file ``target``, as it is at one moment, for a backup.

    Nobody waits for it, and an older copy at ``target`` stays until this one is whole. What it names in ``files/``
    never changes; with ``files=True`` it is linked into the folder beside ``target``, all of the same moment, so that a
    purge meanwhile takes nothing from the copy. :func:`put_in_place` restores a copy.
    """
    beside, missing = Files(os.path.dirname(os.path.abspath(target))), set[str]()
    made = filesystem_path(f"{os.fspath(target)}.new")

    def back_up(db: sqlite3.Connection) -> None:
        if files:
            gone = set()
            for stored, in db.execute("SELECT stored FROM file UNION SELECT key FROM item WHERE space=?", (HELD,)).fetchall():
                beside.share(stored, record.files)
                if stored not in missing and not beside.path(stored).exists():
                    gone.add(stored)
            if gone:
                missing.update(gone)    # what is missing once more was lost before
                raise _Gone
        remove_file(made)
        with open(made, "xb"):
            pass
        os.chmod(made, 0o600)
        copied = sqlite3.connect(made, isolation_level=None)
        try:
            # The read has begun a transaction, so all pages are of one state.
            db.backup(copied)
        finally:
            copied.close()
    try:
        while True:
            try:
                record.read(back_up, long=True)
                break
            except _Gone:
                continue
        with open(made, "rb+") as handle:
            flush_file(handle.fileno())
        replace_file(made, target)
    except BaseException:
        remove_file(made)
        raise
    sync_directory(os.path.dirname(os.path.abspath(target)))


def fork(record: Record, id: str, new_id: str, *, branch: str = "main") -> Record:
    """A new conversation whose branch ends at message ``id`` of this one.

    It gets its own copy of the messages up to there, with what they called,
    their files and the summaries on that way, under the same ids and numbers.
    A withdrawn message leaves an empty row. Each of the two names the other:
    a purge asks about both. ``Purged`` when one of the messages is purged
    while they are copied; nothing is left then.
    """
    root = Path(record.folder).parent
    head = record.node(id, bodies=False)
    if head is None:
        raise LookupError(f"no message {id!r}")
    new = open_record(new_id, create=True, root=root)
    if new.read(reading.is_begun):
        raise FileExistsError(new_id)
    # First, so that a fork is always known; one whose creation never finished holds nothing.
    with record.write() as w:
        w.put("fork", new_id, {"node": id, "created": w.stamp})
    try:
        _fill(record, new, head.n, branch, {"conversation": record.session_id, "node": id})
    except BaseException:
        discard_new(new)
        raise
    return new


def _fill(record: Record, new: Record, head: int, branch: str, origin: dict[str, Any]) -> None:
    kept, emptied = record.read(lambda db: _nodes_of(db, head))
    copied = {*kept, *emptied}
    with new.write() as w:
        if reading.is_begun(w._db):
            raise FileExistsError(new.session_id)
        w.put("field", "created", now())
        w.put("field", "forked_from", origin)
        purged = set()
        for rows in _rows(record, [*kept, *emptied]):
            nodes = [_node_row(row, row[0] in emptied, copied, w.stamp) for row in rows.pop("node")]
            purged |= {node["n"] for node in nodes if node["status"] == "purged"}
            w.rows("node", (tuple(node.values()) for node in nodes))
            for table, found in rows.items():
                w.rows(table, (row for row in found if _node_in(table, row) not in emptied))
        # What was still arriving goes on in the conversation it came from.
        for node, idx in w.sql("SELECT node, idx FROM part WHERE form='open'").fetchall():
            w.close_part(node, idx, attrs={"cut": True})
        w.keep_printed()
        w.sql("DELETE FROM stream")
        forget_stubs(w, emptied)
        w.rows("item", record.read(lambda db: _items_of(db, set(kept), w.stamp)))
        for stored, in w.sql("SELECT DISTINCT stored FROM file").fetchall():
            new.files.share(stored, record.files)
        w.put("branch", branch, {"head": head})
        # A purge while this copied asked nobody about the new conversation.
        gone = record.read(lambda db: db.execute(
            "SELECT n, id FROM node WHERE status='purged' ORDER BY changed DESC").fetchall())
        for n, id in gone:
            if n in copied and n not in purged:
                raise Purged(id)


def _nodes_of(db: sqlite3.Connection, head: int) -> tuple[list[int], set[int]]:
    """The numbers to copy, and those of withdrawn messages in between, which leave an empty row."""
    chain = [n for n, _hidden in db.execute(reading.CHAIN, (head, None))]
    on = set(chain)
    wanted = reading.belonging(db, [*chain, *(n for n, attrs in db.execute(
        "SELECT n, attrs FROM node WHERE kind='summary' AND status='done' AND hidden IS NULL")
        if (reading.json_cell(attrs) or {}).get("last") in on)], shown_too=True)
    emptied = reading.withdrawn(db).intersection(wanted)
    return [n for n in wanted if n not in emptied], emptied


def _node_row(row: tuple[Any, ...], empty: bool, copied: set[int], stamp: int) -> dict[str, Any]:
    node = dict(zip(NODE_COLUMNS, row))
    node["changed"] = stamp
    if node["ended"] is None:
        node.update(status="interrupted", ended=stamp)
    if node["caller"] not in copied:
        node["caller"] = None
    if empty:
        node.update(name=None, brief=None, attrs=None, status="purged", hidden=stamp)
    return node


def _items_of(db: sqlite3.Connection, kept: set[int], stamp: int) -> list[tuple[Any, ...]]:
    """What the copied messages need or carry: features, prompts, and the values an extension put on a message."""
    return [(space, key, value, stamp, node) for space, key, value, node in db.execute(
        "SELECT space, key, value, node FROM item WHERE value IS NOT NULL")
        if space in ("format", "prompt") or (space.startswith("x.") and node in kept)]


_WHERE = {"node": "n=?1", "part": "node=?1", "stream": "node=?1", "file": "node=?1",
          "body": "id BETWEEN ?1 * 16 AND ?1 * 16 + 15"}


def _node_in(table: str, row: tuple[Any, ...]) -> int:
    return row[0] // SIDES if table == "body" else row[COLUMNS[table].index("node")]


def _rows(record: Record, numbers: list[int]) -> Iterator[dict[str, list[tuple[Any, ...]]]]:
    """The rows of these nodes by table, in several reads. All that belongs to one node comes from the same read:
    a part that ends between two of them would else be copied without its text."""
    statements = {table: f"SELECT {','.join(COLUMNS[table])} FROM {table} WHERE {where}" for table, where in _WHERE.items()}
    at = 0
    while at < len(numbers):
        def get(db: sqlite3.Connection, at: int = at) -> tuple[dict[str, list[tuple[Any, ...]]], int]:
            found: dict[str, list[tuple[Any, ...]]] = {table: [] for table in statements}
            size = 0
            while at < len(numbers) and size < _PIECE:
                for table, statement in statements.items():
                    rows = db.execute(statement, (numbers[at],)).fetchall()
                    found[table] += rows
                    size += 100 + sum(len(cell) for row in rows for cell in row if isinstance(cell, (str, bytes)))
                at += 1
            return found, at
        found, at = record.read(get)
        yield found


__all__ = ["copy", "fork"]
