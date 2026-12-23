"""Run state: held in memory, kept in the records of the conversations.

The tables are plain dictionaries of this process. A change of them is one
transaction: the rows go into the record of the conversation they belong to,
together with whatever the same thread writes of its messages meanwhile
(``run_records.py``). Every process of a profile may change them. Before a
conversation's rows are read or changed, those another process changed since
are taken in; inside a transaction the record is locked from then on, so a
decision made from the rows still holds when it is written.

Execution events are the live feed to the interface and stay in memory, except
the restart intents and their answers: a restart is exactly when memory goes.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import weakref
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Set
from contextlib import AbstractContextManager, contextmanager
from itertools import islice
from pathlib import Path
from typing import Any

from openprogram.state.store.record.packing import loads
from openprogram.state.store.record.run_rows import (
    ENDED,
    RESTART_REQUESTED,
    RESTART_SETTLED,
    RunWrite,
    row_key,
)
from openprogram.state.store.session.conversation import this_thread_writes

from .._schema import TABLES
from .run_records import RunRecords, decode, encode, records_for

_log = logging.getLogger(__name__)

#: Workflow revisions and budget scopes belong to no conversation.
GLOBAL_TABLES = frozenset({"revisions", "revision_artifacts", "revision_drafts", "revision_validations",
                           "revision_approvals", "revision_manifests", "budget_scopes"})
#: Tables that live only as long as the process, except for the kinds below.
MEMORY_TABLES = frozenset({"execution_events"})
#: Events a new process must still see; they keep their sequence.
LOGGED_EVENT_KINDS = frozenset({RESTART_REQUESTED, RESTART_SETTLED})
#: Tables whose rows a record holds.
LOGGED_TABLES = frozenset(TABLES) - GLOBAL_TABLES - MEMORY_TABLES
#: What a record is asked for.
_KEPT = tuple(sorted(LOGGED_TABLES | MEMORY_TABLES))
#: Tables whose rows hold what the user, the model or a tool said: a purge of the message a run was asked by takes them.
WITH_TEXT = frozenset({"execution_agent_turn_inputs", "execution_state_blobs", "effects", "commands", "execution_waits",
                       "execution_resource_intents"})
#: Columns that name one thing: a transaction that asks by one of them decides from what it finds.
_NAMES = frozenset({"session_id", "run_id", "execution_id", "job_id", "command_id", "attempt_id", "wait_id", "effect_id",
                    "checkpoint_id", "intent_id", "admission_id", "reservation_id", "user_message_id",
                    "assistant_message_id"})
MAX_MEMORY_EXECUTION_EVENTS = 20_000
#: How many of each table's last changes are kept by key (``changed_since``).
RECENT_CHANGES = 4096
_GLOBAL = "\0global"


def _plain(value: Any) -> Any:
    return bytes(value) if isinstance(value, memoryview) else value


def _opening_call() -> str:
    """The product call outside this package that reads a session in: ``file.py:function`` of the
    nearest caller and of the outermost one on this thread. For the memory sample."""
    frame, calls = sys._getframe(1), []
    while frame is not None:
        name = frame.f_code.co_filename.replace(os.sep, "/")
        if "openprogram" in name and "/runtime/execution/store/" not in name:
            calls.append(f"{name.rsplit('/', 1)[-1]}:{frame.f_code.co_name}")
        frame = frame.f_back
    if not calls:
        return "?"
    return calls[0] if len(calls) == 1 else f"{calls[0]} < {calls[-1]}"


class RowConflict(Exception):
    """A row broke a table's uniqueness rule."""


def _sorted_rows(rows: list[dict], order: Any) -> list[dict]:
    """``order`` is a column, ``-column``, several of those, or a key function."""
    if order is None:
        return rows
    if callable(order):
        return sorted(rows, key=order)
    for column in reversed((order,) if isinstance(order, str) else tuple(order)):
        name, reverse = column.lstrip("-"), column.startswith("-")
        rows = sorted(rows, key=lambda row: (row[name] is not None, row[name] if row[name] is not None else 0),
                      reverse=reverse)
    return rows


_NO_KEYS: set[tuple] = set()


def _is_many(value: Any) -> bool:
    return isinstance(value, (list, tuple, set, frozenset))


class TableHandle:
    """What the store classes read and change the tables through.

    ``equals`` filters on columns; a list, tuple or set means "any of these".
    ``where`` is a further test on the row. Rows are plain dicts: a copy, never
    the stored row. A value in ``update`` may be a function of the current row.
    """

    def __init__(self, tables: "RunTables"):
        self.tables = tables

    def rows(self, table: str, *, where=None, order=None, limit=None, offset: int = 0, **equals) -> list[dict]:
        with self.tables.lock:
            matched = self.tables.current(table, equals, where)
            ordered = _sorted_rows(matched, order)[offset:]
            sliced = ordered if limit is None else ordered[:limit]
            return [dict(row) for row in sliced]

    def first(self, table: str, *, where=None, order=None, **equals) -> dict | None:
        found = self.rows(table, where=where, order=order, limit=1, **equals)
        return found[0] if found else None

    def get(self, table: str, *key: Any) -> dict | None:
        with self.tables.lock:
            if self.tables.asks_for_locks or table in GLOBAL_TABLES:
                self.tables.current(table, dict(zip(TABLES[table].key, key, strict=True)), None)
            row = self.tables.stored[table].get(tuple(key))
            return None if row is None else dict(row)

    def count(self, table: str, *, where=None, **equals) -> int:
        with self.tables.lock:
            return len(self.tables.current(table, equals, where))

    def exists(self, table: str, *, where=None, **equals) -> bool:
        with self.tables.lock:
            return bool(self.tables.current(table, equals, where))

    def insert(self, table: str, values: dict, *, on_conflict: str = "error") -> dict | None:
        """Add a row and return it as stored; None when ``ignore`` found it present."""
        if on_conflict not in {"error", "ignore", "replace"}:
            raise ValueError(on_conflict)
        with self.tables.lock:
            self.tables.require_transaction()
            return self.tables.add_row(table, values, on_conflict)

    def update(self, table: str, values: dict, *, where=None, **equals) -> int:
        with self.tables.lock:
            self.tables.require_transaction()
            chosen = [dict(row) for row in self.tables.current(table, equals, where, changing=True)]
            for row in chosen:
                self.tables.change_row(table, row, {
                    name: value(row) if callable(value) else value for name, value in values.items()
                })
            return len(chosen)

    def delete(self, table: str, *, where=None, **equals) -> int:
        with self.tables.lock:
            self.tables.require_transaction()
            chosen = [dict(row) for row in self.tables.current(table, equals, where, changing=True)]
            for row in chosen:
                self.tables.remove_row(table, row)
            return len(chosen)

    def close(self) -> None:
        return None

    def commit(self) -> None:
        return None

    def __enter__(self) -> "TableHandle":
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None


class _Held:
    """What this process has read of the runs of one conversation."""

    __slots__ = ("asked_at", "content", "file", "opened_by", "seen")

    def __init__(self) -> None:
        self.seen = 0                           # the stamp of the record up to which its rows were taken in
        self.file: int | None = None            # the number of the file it was read from
        self.content: tuple | None = None       # what the files looked like then; nothing when they have to be asked
        self.asked_at = 0.0
        self.opened_by = "?"


class RunTables:
    """The tables, the one lock around them, and what of them each record holds.

    Lock order: the conversation lock, this lock, the lock of the record. A
    thread that is writing a conversation holds the last one, so it neither
    begins a transaction here nor asks for rows; the other way round, what a
    transaction here writes of the messages becomes part of it.
    """

    def __init__(self, records: RunRecords):
        self.records = records
        self.lock = threading.RLock()
        self.handle = TableHandle(self)
        self.stored: dict[str, dict[tuple, dict]] = {table: {} for table in TABLES}
        #: How many times each table's rows have been written or removed, and
        #: which rows the last changes touched, so an answer worked out from a
        #: table is kept and follows only what changed (``changed_since``).
        #: Every row change goes through ``_link`` or ``_unlink``.
        self.changes: dict[str, int] = {table: 0 for table in TABLES}
        self._recent: dict[str, deque[tuple]] = {table: deque(maxlen=RECENT_CHANGES) for table in TABLES}
        #: What readers worked out from these tables and keep, by the
        #: module that keeps it (``conversation_runs``): it goes with them.
        self.kept: dict[str, Any] = {}
        self._lookup: dict[str, dict[str, dict[Any, set[tuple]]]] = {
            table: {column: {} for column in spec.lookups} for table, spec in TABLES.items()
        }
        self._unique: dict[str, dict[tuple, dict[tuple, tuple]]] = {
            table: {columns: {} for columns in spec.unique} for table, spec in TABLES.items()
        }
        # A cursor saved before a restart must never meet a reused number.
        self._next_sequence: dict[str, int] = {"execution_events": int(time.time() * 1000)}
        self._held: dict[str, _Held] = {}
        #: The file of the global tables as it was read last, and how far.
        self._global: tuple[tuple[int, int] | None, int] = (None, 0)
        self._in_transaction = False
        self._durable = True
        self._undo: list[tuple[str, tuple, dict | None]] = []
        self._changed: dict[tuple[str, tuple], dict | None] = {}
        #: The records this transaction writes, and the lock of the global file when it changes those tables.
        self._writes: dict[str, tuple[AbstractContextManager, RunWrite]] = {}
        self._global_lock: AbstractContextManager | None = None
        self._before_commit: list[Callable[[], None]] = []
        self._after: list[Callable[[], None]] = []
        self.take_up_open()

    def take_up_open(self) -> None:
        """Take in what other processes changed, and the runs of every conversation with something unfinished.

        A start reads these conversations and no other.
        """
        found = self.records.left_open()
        with self.lock:
            self._follow_global()
            known = set(self._held)
        for session_id in dict.fromkeys((*known, *found)):
            self.ensure_session(session_id)
            if session_id not in known:
                # The lock is not fair: without a pause this loop takes it again before a waiting request does.
                time.sleep(0.0005)

    def require_transaction(self) -> None:
        if not self._in_transaction:
            raise RuntimeError("run state changes only inside a transaction, so that it reaches the record")

    @property
    def asks_for_locks(self) -> bool:
        return self._in_transaction

    def before_commit(self, step: Callable[[], None]) -> None:
        """Run ``step`` at the end of this transaction. What it writes of the conversation is part of it."""
        self.require_transaction()
        self._before_commit.append(step)

    def after_commit(self, step: Callable[[], None]) -> None:
        """Run ``step`` when this transaction is written and its locks are free."""
        self.require_transaction()
        self._after.append(step)

    def current(self, table: str, equals: dict, where, *, changing: bool = False) -> list[dict]:
        """The rows that match, as every process left them.

        Inside a transaction the conversations of the rows it asks for by name
        or changes are locked first, and the question is asked again of what
        another process left there. A question about the state of all rows,
        such as every queued Job, locks none: what is then changed is looked
        at again by the change.
        """
        if table in GLOBAL_TABLES:
            # Revisions never change. What is left of a budget is computed from the row that is read.
            if self._in_transaction and (changing or table == "budget_scopes"):
                self._take_global()
            elif self._global_lock is None:
                self._follow_global()
            rows = list(self.matching(table, equals, where))
            if rows or not self._in_transaction or self._global_lock is not None:
                return rows
            # It is about to be added: no other process may add it meanwhile.
            self._take_global()
            return list(self.matching(table, equals, where))
        if not self._in_transaction or not (changing or _NAMES.intersection(equals)):
            return list(self.matching(table, equals, where))
        while True:
            rows = list(self.matching(table, equals, where))
            sessions = {self._session_of(table, row) for row in rows}
            if isinstance(equals.get("session_id"), str):
                sessions.add(equals["session_id"])
            if not rows and isinstance(execution := equals.get("execution_id") or equals.get("job_id"), str):
                sessions.add(self._session_of(table, {"execution_id": execution}))
            new = sorted(session for session in sessions if session is not None and session not in self._writes)
            if not any([self._take(session_id) for session_id in new]):
                return rows

    # The rows

    def matching(self, table: str, equals: dict, where) -> Iterator[dict]:
        rows = self.stored[table]
        lookups = self._lookup[table]
        unique_maps = self._unique[table]
        own_key = TABLES[table].key
        # The rows come from the smallest group a lookup holds; every column is tested below.
        groups: list[set[tuple]] = []
        for column, wanted in equals.items():
            if column in lookups:
                index = lookups[column]
                groups.append({key for value in wanted for key in index.get(value, ())}
                              if _is_many(wanted) else index.get(wanted, _NO_KEYS))
            elif (column,) == own_key:
                groups.append({(value,) for value in (wanted if _is_many(wanted) else (wanted,)) if (value,) in rows})
            elif (column,) in unique_maps:
                umap = unique_maps[(column,)]
                values = wanted if _is_many(wanted) else (wanted,)
                if all(value is not None for value in values):
                    groups.append({umap[(value,)] for value in values if (value,) in umap})
        # A send is keyed by (session_id, client_request_id). Reuse the
        # composite uniqueness index instead of scanning every past input
        # on each admission. Partial indexes require the same predicate.
        for columns, index in unique_maps.items():
            if len(columns) < 2 or not all(column in equals for column in columns):
                continue
            condition = (TABLES[table].only_when or {}).get(columns)
            if condition is not None and equals.get(condition[0]) != condition[1]:
                continue
            values = tuple(equals[column] for column in columns)
            if all(value is not None and not _is_many(value) for value in values):
                groups.append({index[values]} if values in index else _NO_KEYS)
        candidates: Iterable[dict] = [rows[key] for key in min(groups, key=len)] if groups else rows.values()
        tests = [(column, set(wanted) if _is_many(wanted) else None, wanted) for column, wanted in equals.items()]
        for row in candidates:
            if all(row[column] in many if many is not None else row[column] == wanted
                   if wanted is not None else row[column] is None
                   for column, many, wanted in tests) and (where is None or where(row)):
                yield row

    def keys_with(self, table: str, column: str, value: Any) -> Set[tuple]:
        """The keys of the rows whose ``column``, one the table is looked up by, holds ``value``."""
        return self._lookup[table][column].get(value, _NO_KEYS)

    def changed_since(self, table: str, count: int) -> set[tuple] | None:
        """The keys of the rows written or removed since ``changes`` read
        ``count``; None when that is longer ago than the changes kept."""
        behind = self.changes[table] - count
        recent = self._recent[table]
        return None if behind > len(recent) else set(islice(reversed(recent), behind))

    @staticmethod
    def _group_value(table: str, columns: tuple, row: dict) -> tuple:
        """A row's values for a unique group; holding a None means the rule does not apply."""
        condition = (TABLES[table].only_when or {}).get(columns)
        if condition is not None and row[condition[0]] != condition[1]:
            return (None,)
        return tuple(row[column] for column in columns)

    def _link(self, table: str, key: tuple, row: dict) -> None:
        self.stored[table][key] = row
        self.changes[table] += 1
        self._recent[table].append(key)
        for column, index in self._lookup[table].items():
            index.setdefault(row[column], set()).add(key)
        for columns, seen in self._unique[table].items():
            value = self._group_value(table, columns, row)
            if None not in value:
                seen[value] = key

    def _unlink(self, table: str, key: tuple) -> dict | None:
        row = self.stored[table].pop(key, None)
        if row is None:
            return None
        self.changes[table] += 1
        self._recent[table].append(key)
        for column, index in self._lookup[table].items():
            holders = index.get(row[column])
            if holders is not None:
                holders.discard(key)
                if not holders:
                    del index[row[column]]
        for columns, seen in self._unique[table].items():
            value = self._group_value(table, columns, row)
            if None not in value and seen.get(value) == key:
                del seen[value]
        return row

    def _conflicts(self, table: str, row: dict, ignoring: tuple | None = None) -> list[tuple]:
        spec = TABLES[table]
        key = tuple(row[column] for column in spec.key)
        found = [key] if key != ignoring and key in self.stored[table] else []
        for columns, seen in self._unique[table].items():
            value = self._group_value(table, columns, row)
            holder = None if None in value else seen.get(value)
            if holder is not None and holder != ignoring and holder not in found:
                found.append(holder)
        return found

    def _constraint_text(self, table: str, row: dict, ignoring: tuple | None = None) -> str:
        spec = TABLES[table]
        key = tuple(row[column] for column in spec.key)
        if key != ignoring and key in self.stored[table]:
            columns = spec.key
        else:
            columns = next(c for c, seen in self._unique[table].items()
                           if None not in (v := self._group_value(table, c, row)) and seen.get(v) not in (None, ignoring))
        return "UNIQUE constraint failed: " + ", ".join(f"{table}.{column}" for column in columns)

    def _complete(self, table: str, values: dict) -> dict:
        spec = TABLES[table]
        unknown = set(values) - set(spec.columns)
        if unknown:
            raise ValueError(f"{table} has no column {sorted(unknown)[0]}")
        row = {column: _plain(values[column]) if column in values else default
               for column, default in spec.columns.items()}
        if spec.generated:
            column = spec.generated
            if row[column] is None:
                row[column] = self._next_sequence.get(table, 1)
            self._next_sequence[table] = max(self._next_sequence.get(table, 1), row[column] + 1)
        return row

    @staticmethod
    def _check_required(table: str, row: dict) -> None:
        for column in TABLES[table].required:
            if row[column] is None:
                raise RowConflict(f"NOT NULL constraint failed: {table}.{column}")

    def _remember(self, table: str, key: tuple, before: dict | None, added: dict | None = None) -> None:
        self._undo.append((table, key, before))
        event = before if before is not None else added
        if table not in MEMORY_TABLES or (event is not None and event["kind"] in LOGGED_EVENT_KINDS):
            # The latest change goes last, and a removed row still names its session.
            earlier = self._changed.pop((table, key), None)
            self._changed[(table, key)] = before if before is not None else earlier

    def add_row(self, table: str, values: dict, on_conflict: str) -> dict | None:
        if table in GLOBAL_TABLES:
            self._take_global()
        elif table not in MEMORY_TABLES or values.get("kind") in LOGGED_EVENT_KINDS:
            session_id = self._session_of(table, values)
            if session_id is None:
                raise RowConflict(f"FOREIGN KEY constraint failed: {table} names an execution that is not there")
            self._take(session_id, create=True)
        row = self._complete(table, values)
        self._check_required(table, row)
        conflicts = self._conflicts(table, row)
        if conflicts:
            if on_conflict == "ignore":
                return None
            if on_conflict == "error":
                raise RowConflict(self._constraint_text(table, row))
            for key in conflicts:
                self._remember(table, key, self._unlink(table, key))
        key = tuple(row[column] for column in TABLES[table].key)
        self._remember(table, key, None, added=row)
        self._link(table, key, row)
        return dict(row)

    def change_row(self, table: str, row: dict, values: dict) -> None:
        spec = TABLES[table]
        key = tuple(row[column] for column in spec.key)
        unknown = set(values) - set(spec.columns)
        if unknown:
            raise ValueError(f"{table} has no column {sorted(unknown)[0]}")
        updated = {**self.stored[table][key], **{name: _plain(value) for name, value in values.items()}}
        self._check_required(table, updated)
        if self._conflicts(table, updated, ignoring=key):
            raise RowConflict(self._constraint_text(table, updated, ignoring=key))
        new_key = tuple(updated[column] for column in spec.key)
        self._remember(table, key, self._unlink(table, key))
        if new_key != key:
            self._remember(table, new_key, None)
        self._link(table, new_key, updated)

    def remove_row(self, table: str, row: dict) -> None:
        key = tuple(row[column] for column in TABLES[table].key)
        self._remember(table, key, self._unlink(table, key))

    # Reading what the records hold

    def ensure_session(self, session_id: str) -> None:
        """Bring the runs of a conversation into memory as every process left them.

        When nobody wrote the record since, that costs a look at two files, and on Windows a read that finds nothing.
        """
        self._check_order()
        with self.lock:
            if session_id not in self._writes:
                self._follow(session_id)

    def ensure_execution(self, execution_id: str) -> None:
        """Bring an execution into memory, wherever it was written."""
        self._check_order()
        with self.lock:
            row = self.stored["executions"].get((execution_id,))
            session_id = self.records.session_of(execution_id) if row is None else row["session_id"]
            if session_id is not None and session_id not in self._writes:
                self._follow(session_id)

    def _check_order(self) -> None:
        if not self._writes and this_thread_writes():
            raise RuntimeError("the run tables are asked inside the write of a conversation, which waits for this lock "
                               "while a transaction of the run tables waits for that write")

    def _follow(self, session_id: str) -> None:
        """Take in what changed in a record since it was read."""
        held = self._held.get(session_id)
        content = self.records.content_of(session_id)
        if held is not None and content is not None and content == held.content:
            held.asked_at = time.time()
            return
        # A backup that was put back is another file. Its stamps say nothing of what was read from the one before.
        anew = held is None or (content is not None and held.file not in (None, content[0][0]))
        found = None if content is None else self.records.read(session_id, _KEPT, 0 if anew else held.seen)
        if found is None:
            if held is not None:
                self._drop(session_id)      # its owner deleted it
            return
        if held is None:
            held = self._held[session_id] = _Held()
            held.opened_by = _opening_call()
        elif anew:
            self._unlink_others(session_id, {(table, name) for table, name, _value in found[1]})
        held.seen, rows = found
        held.file = content[0][0]
        held.asked_at = time.time()
        # Times on Windows move in steps, and a journal that was folded is written over at the same size: commits
        # in one step cannot be told apart there. The record is asked each time for what changed since `seen`.
        held.content = None if os.name == "nt" else content
        self._fold(rows)

    def _fold(self, rows: Iterable[tuple[str, str, Any]]) -> None:
        for table, name, value in rows:
            spec = TABLES[table]
            if value is None:
                texts = [name] if len(spec.key) == 1 else loads(name)
                self._unlink(table, tuple(int(text) if column == spec.generated else text
                                          for column, text in zip(spec.key, texts, strict=True)))
                continue
            self._apply(table, {column: decode(cell) for column, cell in value.items()})

    def _apply(self, table: str, values: dict) -> None:
        """Hold a row as it is stored. What a newer version added to it is left out."""
        spec = TABLES[table]
        row = self._complete(table, {column: value for column, value in values.items() if column in spec.columns})
        key = tuple(row[column] for column in spec.key)
        if self.stored[table].get(key) == row:
            return
        for holder in self._conflicts(table, row):
            self._unlink(table, holder)
        self._link(table, key, row)

    def _follow_global(self) -> None:
        """Take in the lines other processes added to ``revisions.jsonl``, or the whole of it when it was written anew."""
        content, end = self._global
        now = self.records.global_content()
        if now == content:
            return
        anew = content is not None and (now is None or now[0] != content[0] or now[1] < end)
        end, rows = self.records.read_global(0 if anew else end)
        kept: set[tuple[str, tuple]] = set()
        for line in rows:
            table = line.get("t")
            if table not in GLOBAL_TABLES:
                continue        # the rows of a table that is no longer there
            key = tuple(line["gone"]) if "gone" in line else tuple(line["r"][column] for column in TABLES[table].key)
            if "gone" in line:
                kept.discard((table, key))
                self._unlink(table, key)
            else:
                kept.add((table, key))
                self._apply(table, {column: decode(cell) for column, cell in line["r"].items()})
        if anew:
            for table in GLOBAL_TABLES:
                for key in [key for key in self.stored[table] if (table, key) not in kept]:
                    self._unlink(table, key)
        self._global = now, end

    def opened_by(self) -> dict[str, str]:
        """Each conversation whose runs are in memory, with the call that first asked for them."""
        with self.lock:
            return {session_id: held.opened_by for session_id, held in self._held.items()}

    def forget_session(self, session_id: str) -> None:
        """Drop a conversation's runs from memory; its record still has them."""
        with self.lock:
            self._drop(session_id)

    def _drop(self, session_id: str) -> None:
        self._delete_session_rows(session_id)
        self._held.pop(session_id, None)

    def _unlink_others(self, session_id: str, kept: Set[tuple[str, str]]) -> None:
        """Drop the rows of a conversation that its record does not have. The live events were never in it."""
        for table, key in self._session_keys(session_id):
            if (table, row_key(key)) not in kept and (
                    table not in MEMORY_TABLES or self.stored[table][key]["kind"] in LOGGED_EVENT_KINDS):
                self._unlink(table, key)

    def _delete_session_rows(self, session_id: str) -> None:
        for table, key in self._session_keys(session_id):
            self._unlink(table, key)

    def _session_keys(self, session_id: str) -> list[tuple[str, tuple]]:
        found: list[tuple[str, tuple]] = []
        owned = {row["execution_id"] for row in self.matching("executions", {"session_id": session_id}, None)}
        for table, spec in TABLES.items():
            if table in GLOBAL_TABLES:
                continue
            for column, wanted in (("session_id", session_id), ("execution_id", owned), ("job_id", owned)):
                if column in spec.columns:
                    found += [(table, tuple(row[name] for name in spec.key))
                              for row in self.matching(table, {column: wanted}, None)]
                    break
        return found

    def forget_finished_sessions(self, idle_seconds: float, *, now: float | None = None) -> int:
        """Free the memory of conversations with nothing unfinished that have been quiet this long.

        Quiet means neither written nor asked for: the Job runner asks about
        every finished Job each pass, and a conversation dropped between two of
        its passes was read from its record again on each one.
        """
        cutoff = (time.time() if now is None else now) - idle_seconds
        with self.lock:
            if self._in_transaction:
                return 0
            newest: dict[str, float] = dict.fromkeys(self._held, 0.0)
            unfinished: set[str] = set()
            for row in self.stored["executions"].values():
                newest[row["session_id"]] = max(newest.get(row["session_id"], 0.0), row["updated_at"])
                if row["status"] not in ENDED or row["ending_owed"] is not None:
                    unfinished.add(row["session_id"])
            quiet = [session_id for session_id, updated in newest.items()
                     if session_id not in unfinished and updated < cutoff
                     and (session_id not in self._held or self._held[session_id].asked_at < cutoff)
                     and not self._owes_a_restart_answer(session_id)]
            for session_id in quiet:
                self._drop(session_id)
            self._trim_memory_events()
            return len(quiet)

    def _trim_memory_events(self) -> int:
        events = self.stored["execution_events"]
        total = len(events)
        if total <= MAX_MEMORY_EXECUTION_EVENTS:
            return 0
        target = (MAX_MEMORY_EXECUTION_EVENTS * 3) // 4
        to_drop = total - target
        victims = []
        for key, row in events.items():
            if row.get("kind") in LOGGED_EVENT_KINDS:
                continue
            victims.append(key)
            if len(victims) >= to_drop:
                break
        for key in victims:
            self._unlink("execution_events", key)
        return len(victims)

    # Writing

    @contextmanager
    def transaction(self, *, durable: bool = True) -> Iterator[TableHandle]:
        """One change of the tables: written whole or not at all, with the messages this thread writes meanwhile.

        Those come from a caller that took the conversation lock before. One
        that is not ``durable`` reaches the disk within a second and the
        catalog later: for what is done again when a power failure takes it.
        """
        if this_thread_writes():
            raise RuntimeError("a change of the run tables began inside the write of a conversation; begin it before")
        after: list[Callable[[], None]] = []
        with self.lock:
            if self._in_transaction:
                raise RuntimeError("a transaction is already open")
            self._in_transaction, self._durable = True, durable
            self._undo, self._changed, self._writes = [], {}, {}
            self._before_commit, self._after = [], after
            try:
                yield self.handle
                for step in self._before_commit:
                    step()
                tables = {table for table, _key in self._changed}
                self._write_changes()
                self._commit()
            except BaseException:
                self._roll_back()
                raise
            finally:
                self._in_transaction = False
                self._undo, self._changed, self._writes = [], {}, {}
                self._before_commit, self._after = [], []
            if len(self.stored["execution_events"]) > MAX_MEMORY_EXECUTION_EVENTS:
                self._trim_memory_events()
        # The rows are committed. Bringing them to the disk takes milliseconds, in which others may read them.
        failure: Exception | None = None
        for step in after:
            try:
                step()
            except Exception as error:  # noqa: BLE001 - one record that fails keeps no other from the disk
                failure = failure or error
        if tables:
            # The job dispatcher and reconciler wait on it.
            from openprogram.host._platform import changes
            changes.signal("run_tables", *sorted(tables))
        if failure is not None:
            raise failure

    def _take(self, session_id: str, *, create: bool = False) -> bool:
        """Make the record of a conversation part of this transaction. Whether its rows may be others now."""
        if session_id in self._writes:
            return False
        self._follow(session_id)
        held = self._held.get(session_id)
        if held is None and not create:
            return False
        writing = self.records.writing(session_id, self._after, durable=self._durable)
        write = writing.__enter__()
        self._writes[session_id] = writing, write
        if held is None:
            held = self._held[session_id] = _Held()
            held.opened_by = _opening_call()
        self._fold(write.rows_after(_KEPT, held.seen))
        held.seen, held.content, held.asked_at = write.newest(), None, time.time()
        return True

    def _take_global(self) -> None:
        if self._global_lock is None:
            lock = self.records.global_lock()
            lock.__enter__()
            self._global_lock = lock
            self._follow_global()

    def _session_of(self, table: str, row: dict) -> str | None:
        """The conversation a row belongs to."""
        if row.get("session_id"):
            return str(row["session_id"])
        execution_id = row.get("execution_id") or row.get("job_id")
        if execution_id is None:
            run = self.stored["runs"].get((row.get("run_id"),))
            return None if run is None else str(run["session_id"])
        found = self.stored["executions"].get((execution_id,))
        return str(found["session_id"]) if found is not None else self.records.session_of(str(execution_id))

    def _asked_by(self, execution_id: str | None) -> str | None:
        """The message a run answers."""
        anchor = self.stored["execution_inputs"].get((execution_id,))
        return None if anchor is None else anchor["user_message_id"]

    def _write_changes(self) -> None:
        for (table, key), before in self._changed.items():
            row = self.stored[table].get(key)
            if table in GLOBAL_TABLES:
                continue
            session_id = self._session_of(table, row if row is not None else before or {})
            if session_id is None:
                raise RuntimeError(f"{table} {key} belongs to no conversation")
            self._take(session_id, create=True)
            write = self._writes[session_id][1]
            write.put(table, row_key(key), None if row is None else _stored_form(table, row),
                      asked_by=self._asked_by(row["execution_id"]) if row is not None and table in WITH_TEXT else None)
            if table == "executions" and row is not None and row["status"] != "queued":
                # A run is admitted before the message it answers is written.
                message = self._asked_by(key[0])
                if message:
                    write.belongs(("execution_agent_turn_inputs",), row_key(key), message)

    def _commit(self) -> None:
        lines = [{"t": table, "gone": list(key)} if (row := self.stored[table].get(key)) is None else
                 {"t": table, "r": {column: encode(value) for column, value in row.items()}}
                 for table, key in self._changed if table in GLOBAL_TABLES]
        if lines:
            self.records.append_global(lines)
        written: list[str] = []
        try:
            while self._writes:
                session_id = next(iter(self._writes))
                seen = self._writes[session_id][1].newest()
                writing, _write = self._writes.pop(session_id)
                writing.__exit__(None, None, None)
                written.append(session_id)
                self._held[session_id].seen = seen
        except BaseException:
            for session_id in written:
                # It is written and stays; what is taken back in memory is read again.
                self._held[session_id].seen, self._held[session_id].content = 0, None
            if lines:
                self._take_back_global()
            raise
        self._release_global(read=bool(lines))

    def _take_back_global(self) -> None:
        first: dict[tuple[str, tuple], dict | None] = {}
        for table, key, before in self._undo:
            if table in GLOBAL_TABLES:
                first.setdefault((table, key), before)
        self.records.append_global([
            {"t": table, "gone": list(key)} if row is None else
            {"t": table, "r": {column: encode(value) for column, value in row.items()}}
            for (table, key), row in first.items()])

    def _release_global(self, *, read: bool) -> None:
        """``read``: this process added lines, and has their rows in memory."""
        lock, self._global_lock = self._global_lock, None
        if lock is None:
            return
        try:
            if read:
                content = self.records.global_content()
                self._global = content, content[1] if content is not None else 0
        finally:
            lock.__exit__(None, None, None)

    def _roll_back(self) -> None:
        """Take back what the transaction did, in the records and then in memory."""
        error = sys.exc_info()
        try:
            for writing, _write in self._writes.values():
                try:
                    writing.__exit__(*error)
                except BaseException as again:  # noqa: BLE001 - the block raises what it was left with
                    if again is not error[1]:
                        _log.warning("a write of run rows was not taken back cleanly", exc_info=True)
        finally:
            self._release_global(read=False)
            for table, key, before in reversed(self._undo):
                self._unlink(table, key)
                if before is not None:
                    self._link(table, key, before)

    # Upkeep

    def compact_global(self) -> int:
        """Drop the budget scopes of deleted conversations and the superseded lines of ``revisions.jsonl``. Lines dropped."""
        with self.lock:
            if self._in_transaction:
                return 0
            self._take_global()
            try:
                for key in [key for key, row in self.stored["budget_scopes"].items()
                            if row["session_id"] and self.records.session_gone(row["session_id"])]:
                    self._unlink("budget_scopes", key)
                _end, lines = self.records.read_global()
                rows = [{"t": table, "r": {column: encode(value) for column, value in row.items()}}
                        for table in sorted(GLOBAL_TABLES) for row in self.stored[table].values()]
                if len(rows) * 2 < len(lines):  # Most are superseded.
                    self.records.rewrite_global(iter(rows))
                    self._global = None, 0
                    return len(lines) - len(rows)
                return 0
            finally:
                self._release_global(read=False)
                self._follow_global()

    def _owes_a_restart_answer(self, session_id: str) -> bool:
        """A restart intent nothing answered; the next process must read it at start."""
        owned = {row["execution_id"] for row in self.matching("executions", {"session_id": session_id}, None)}
        events = list(self.matching("execution_events", {
            "execution_id": owned, "kind": [RESTART_REQUESTED, RESTART_SETTLED],
        }, None))
        answered = {json.loads(event["payload_json"]).get("request_sequence")
                    for event in events if event["kind"] == RESTART_SETTLED}
        return any(event["kind"] == RESTART_REQUESTED and event["sequence"] not in answered for event in events)


def _stored_form(table: str, row: dict) -> dict:
    """A row as its record holds it: the columns that say something other than their default."""
    defaults = TABLES[table].columns
    return {column: encode(value) for column, value in row.items() if value != defaults[column]}


_tables_by_root: "weakref.WeakValueDictionary[str, RunTables]" = weakref.WeakValueDictionary()
_tables_lock = threading.Lock()


def tables_for(records: RunRecords) -> RunTables:
    """The one set of tables a process keeps for a folder of records."""
    key = str(records.root.resolve())
    with _tables_lock:
        tables = _tables_by_root.get(key)
        if tables is None:
            tables = _tables_by_root[key] = RunTables(records)
        return tables


def all_tables() -> list[RunTables]:
    """The tables this process has, for what looks at its memory."""
    return list(_tables_by_root.values())


__all__ = ["GLOBAL_TABLES", "LOGGED_EVENT_KINDS", "LOGGED_TABLES", "MEMORY_TABLES", "RowConflict", "RunRecords", "RunTables",
           "TableHandle", "all_tables", "records_for", "tables_for"]
