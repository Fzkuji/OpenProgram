"""One conversation, read from its record when something asks, and written in one transaction.

``SessionStore`` opens one for each call and lets it go again. What it has read
it keeps for as long as it lives, and forgets when it writes. The nodes that did
not change since the last one read them are handed on (``kept_nodes.py``). The
record answers every question by an index.

Inside :meth:`Conversation.writing` all reads of this thread see what the write
has done so far. A second :meth:`writing` inside it is part of the same write.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional, TypeVar

from openprogram.host._platform import changes
from openprogram.state.store import recordings
from openprogram.state.store.record import reading
from openprogram.state.store.record.database import WAIT, database_path
from openprogram.state.store.record.documents import DOCUMENT, NAMED, is_open
from openprogram.state.store.record.packing import dumps
from openprogram.state.store.record.record import Record
from openprogram.state.store.record.write import Write
from openprogram.state.store.snapshot.checkpoint.operations import OPEN_KEY, OPEN_SPACE

from . import change_notices
from .kept_nodes import KeptNodes
from .nodes import ROLE_CODE, ROLE_USER, Call
from .record_form import JOINED, MAIN, NODE_ROW, SUMMARY, call_of_row, fields_of, items_of
from .record_nodes import ROOT, WAITING, add_node, change_node, grow_node, keep_from_purge, set_edges, withdraw

T = TypeVar("T")
_FIRST, _MOST = 32, 1024
_NOT_CONVERSATION = ("announced", "deleted")
#: The writes of this thread, by record: a read of it must see what the write did, and a write in it is part of it.
_active = threading.local()
#: The last stamp of each record this process wrote or was told of, by its path.
_known: dict[str, int] = {}


def _writes() -> dict[str, "Conversation"]:
    try:
        return _active.writes
    except AttributeError:
        _active.writes = {}
        return _active.writes


def being_written(path: str) -> Optional["Conversation"]:
    """The conversation this thread is writing, when its record is the one at ``path``."""
    return _writes().get(database_path(path))


def this_thread_writes() -> bool:
    """Whether this thread is inside the write of a conversation."""
    return bool(_writes())


def _leads_back(db: sqlite3.Connection, n: int, to: int) -> bool:
    """Whether node ``to`` is on the chain that ends at node ``n``."""
    depth = db.execute("SELECT depth FROM node WHERE n=?", (to,)).fetchone()[0]
    return db.execute(
        "WITH RECURSIVE up(n, before, depth) AS (SELECT n, predecessor, depth FROM node WHERE n=?1 UNION ALL "
        "SELECT node.n, node.predecessor, node.depth FROM up JOIN node ON node.n=up.before WHERE up.depth>?3) "
        "SELECT EXISTS(SELECT 1 FROM up WHERE n=?2)", (n, to, depth)).fetchone()[0] == 1


class _Nodes(Mapping[str, Call]):
    """The nodes of a conversation by id, each read when it is asked for.

    Who walks from a message to the one before it is given longer and longer
    stretches of the chain at once.
    """

    def __init__(self, conversation: "Conversation") -> None:
        self._of = conversation
        self._held: dict[str, Optional[Call]] = {}
        self._next: Optional[str] = None
        self._stretch = _FIRST

    def get(self, id: Any, default: Any = None) -> Any:
        if id in self._held:
            found = self._held[id]
        elif not isinstance(id, str) or self._of._all is not None:
            return default
        elif id == self._next:
            self._read_back(id)
            found = self._held.get(id)
        else:
            found = self._held[id] = self._of._one("n.id=?", (id,))
            self._next, self._stretch = found.predecessor if found is not None else None, _FIRST
        return default if found is None else found

    def _read_back(self, id: str) -> None:
        nodes = self._of._select(
            "WITH RECURSIVE up(m, before, left) AS (SELECT n, predecessor, ?2 FROM node WHERE id=?1 UNION ALL "
            "SELECT node.n, node.predecessor, up.left - 1 FROM up JOIN node ON node.n=up.before WHERE up.left > 1) "
            f"SELECT {NODE_ROW} FROM up JOIN {JOINED} WHERE n.n=up.m ORDER BY up.left DESC", (id, self._stretch))
        for node in nodes:
            self._held.setdefault(node.id, node)
        self._held.setdefault(id, None)
        self._next = nodes[-1].predecessor if nodes else None
        self._stretch = min(self._stretch * 4, _MOST)

    def __getitem__(self, id: str) -> Call:
        found = self.get(id)
        if found is None:
            raise KeyError(id)
        return found

    def __contains__(self, id: object) -> bool:
        return self.get(id) is not None

    def __iter__(self) -> Iterator[str]:
        return iter([node.id for node in self._of.nodes_by_seq])

    def __len__(self) -> int:
        return len(self._of.nodes_by_seq)


class _Children(Mapping[str, list[str]]):
    """The ids of the nodes that follow a node, or that it called, in their order."""

    def __init__(self, conversation: "Conversation", edge: str) -> None:
        self._of = conversation
        self._edge = edge
        self._held: dict[str, list[str]] = {}

    def get(self, id: Any, default: Any = None) -> Any:
        if id not in self._held:
            self._held[id] = self._of._after(id, self._edge) if isinstance(id, str) else []
        return self._held[id] or default

    def __getitem__(self, id: str) -> list[str]:
        found = self.get(id)
        if not found:
            raise KeyError(id)
        return found

    def __contains__(self, id: object) -> bool:
        return bool(self.get(id))

    def _whole(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for node in self._of.nodes_by_seq:
            if to := getattr(node, self._edge):
                found.setdefault(to, []).append(node.id)
        self._held.update(found)
        return found

    def __iter__(self) -> Iterator[str]:
        return iter(self._whole())

    def __len__(self) -> int:
        return len(self._whole())


class Conversation:
    """The nodes and fields of one conversation. See the module."""

    def __init__(self, record: Record, session_id: str, *, read_only: bool = False,
                 written: Callable[["Conversation"], None] | None = None) -> None:
        self.record = record
        self.session_id = session_id
        self.path = Path(record.folder)
        self.read_only = read_only
        #: Called after each write that may change what a list shows.
        self._written = written
        self._write: Write | None = None
        self._owner: int | None = None
        self._notices: list[change_notices.Notice] = []
        self._for_catalog = False       # this write changed what the catalog knows of a document
        self.foreign = False    # another process had written it before the write under way
        self._run_rows = 0
        self._kept: KeptNodes | None = None
        self._half_way: bool | None = None      # None: it was not looked at
        self.forget()

    def forget(self) -> None:
        """Read everything anew from now on."""
        self.nodes_by_id = _Nodes(self)
        self.children_by_predecessor = _Children(self, "predecessor")
        self.children_by_caller = _Children(self, "caller")
        self._all: Optional[list[Call]] = None
        self._beside: Optional[list[Call]] = None
        self._meta: Optional[dict[str, Any]] = None
        self._gone: Optional[dict[int, tuple[str, Optional[int]]]] = None
        self._hidden: Optional[frozenset[str]] = None
        self._summaries: Optional[list[Call]] = None

    # -- asking ----------------------------------------------------------------

    def ask(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """``fn(db)`` in one read, or in the write this thread is in."""
        writer = _writes().get(self.record.path)
        if writer is not None and writer._write is not None:
            return fn(writer._write._db)
        return self.record.read(fn)

    def _select(self, statement: str, values: tuple[Any, ...] = ()) -> list[Call]:
        # Two steps: a node may ask the record itself (``before``), and a read inside a read is another connection.
        rows = self.ask(lambda db: db.execute(statement, values).fetchall())
        return [node for row in rows if (node := self._node(row)) is not None]

    def _node(self, row: tuple[Any, ...]) -> Optional[Call]:
        attrs = row[14]
        if row[10] == "purged":
            return None
        if isinstance(attrs, str) and any(f'"{mark}"' in attrs for mark in _NOT_CONVERSATION) or isinstance(attrs, bytes):
            form = (reading.json_cell(attrs) or {}).get("form") or {}
            if any(mark in form for mark in _NOT_CONVERSATION):
                return None
        if row[17] is not None and row[5] in self._deleted():
            node = call_of_row(self, row)
            node.predecessor = self._standing(row[5])
            return node
        kept = self._kept
        # An open node grows, a summary is made from others, and a write may yet be taken back.
        if kept is None or row[9] is None or row[3] is not None or self.record.path in _writes():
            return call_of_row(self, row)
        node = kept.get(row)
        if node is None:
            node = call_of_row(kept.reader, row)
            kept.keep(row, node)
        return node

    def _one(self, where: str, values: tuple[Any, ...]) -> Optional[Call]:
        found = self._select(f"SELECT {NODE_ROW} FROM {JOINED} WHERE {where}", values)
        return found[0] if found else None

    def _deleted(self) -> dict[int, tuple[str, Optional[int]]]:
        """number → id and predecessor, of the messages the owner deleted. What followed one follows the one before it."""
        if self._gone is None:
            rows = self.ask(lambda db: db.execute(
                "SELECT n, id, predecessor, attrs FROM node INDEXED BY node_hidden WHERE hidden IS NOT NULL "
                "AND (typeof(attrs)='blob' OR instr(attrs, '\"deleted\"') OR status='purged') ORDER BY n").fetchall())
            self._gone = {n: (id, before) for n, id, before, attrs in rows
                          if attrs is None or "deleted" in ((reading.json_cell(attrs) or {}).get("form") or {})}
        return self._gone

    @property
    def hidden(self) -> frozenset[str]:
        """The ids of what a rewind withdrew. It stays in the record, no branch leads to it, and undo brings it back."""
        if self._hidden is None:
            deleted = self._deleted()
            self._hidden = frozenset(id for n, id in self.ask(lambda db: db.execute(
                "SELECT n, id FROM node INDEXED BY node_hidden WHERE hidden IS NOT NULL").fetchall()) if n not in deleted)
        return self._hidden

    def _standing(self, n: Optional[int]) -> Optional[str]:
        """The id of node ``n``, or of the nearest one before it that was not deleted."""
        deleted = self._deleted()
        while n in deleted:
            n = deleted[n][1]
        return None if n is None else self.ask(lambda db: db.execute("SELECT id FROM node WHERE n=?", (n,)).fetchone())[0]

    def before(self, n: Optional[int]) -> Optional[str]:
        """The id of what came before node ``n``."""
        row = self.ask(lambda db: db.execute("SELECT predecessor FROM node WHERE n=?", (n,)).fetchone())
        if row is None or row[0] is None:
            node = self._one("n.n=?", (n,)) if row is not None else None
            return None if node is None else node.predecessor
        return self._standing(row[0])

    def covered(self, attrs: Mapping[str, Any]) -> list[str]:
        """The ids of the messages a summary stands for."""
        def read(db: sqlite3.Connection) -> list[str]:
            numbers = reading.covers(db, attrs.get("first"), attrs.get("last"))  # type: ignore[arg-type]
            ids = {n: id for piece in reading.in_pieces(numbers, 500) for n, id in db.execute(
                f"SELECT n, id FROM node WHERE n IN ({','.join('?' * len(piece))})", piece)}
            return [ids[n] for n in numbers]
        return self.ask(read)

    def covered_by(self, n: int) -> list[str]:
        """The ids of the messages the summary with number ``n`` stands for."""
        node = self.node_at(n)
        return [] if node is None else list((node.metadata or {}).get("covers_ids") or ())

    def _after(self, id: str, edge: str) -> list[str]:
        """The nodes whose ``edge`` leads to this id."""
        if self._all is not None:
            return [node.id for node in self._all if getattr(node, edge) == id]
        deleted = self._deleted()

        def read(db: sqlite3.Connection) -> list[int]:
            if id == ROOT:      # every chain begins there; no index holds what leads to no node
                return [n for n, in db.execute(
                    f"SELECT n FROM node WHERE {edge} IS NULL AND (typeof(attrs)='blob' OR instr(attrs, '\"{ROOT}\"')) ORDER BY n")]
            target = db.execute("SELECT n FROM node WHERE id=?", (id,)).fetchone()
            if target is None:
                return list(reading.item(db, WAITING, id) or ())
            found, todo = [], [target[0]]
            while todo:
                for n, gone in db.execute(f"SELECT n, hidden FROM node WHERE {edge}=?", (todo.pop(),)):
                    (todo if gone is not None and edge == "predecessor" and n in deleted else found).append(n)
            return sorted(found)
        numbers = self.ask(read)
        nodes = self._by_number(numbers)
        if edge == "predecessor":
            nodes = sorted({node.seq: node for node in (
                *nodes, *(node for node in self.summaries() if node.predecessor == id))}.values(), key=lambda node: node.seq)
        for node in nodes:
            self.nodes_by_id._held.setdefault(node.id, node)
        return [node.id for node in nodes if getattr(node, edge) == id]

    def _by_number(self, numbers: list[int]) -> list[Call]:
        found: list[Call] = []
        for piece in reading.in_pieces(numbers, 500):
            found += self._select(f"SELECT {NODE_ROW} FROM {JOINED} WHERE n.n IN ({','.join('?' * len(piece))}) ORDER BY n.n",
                                  tuple(piece))
        return found

    def summaries(self) -> list[Call]:
        """The summaries, oldest first."""
        if self._summaries is None:
            self._summaries = self._select(f"SELECT {NODE_ROW} FROM {JOINED} WHERE n.kind='{SUMMARY}' ORDER BY n.n")
        return self._summaries

    def has_loose_summaries(self) -> bool:
        """Whether a summary here covers messages that are no one stretch of a chain."""
        return any("covers_ids" in (reading.json_cell(attrs) or {}) for attrs, in self.ask(lambda db: db.execute(
            "SELECT attrs FROM node INDEXED BY node_summary WHERE kind='summary'").fetchall()))

    def summary_on(self, head_id: str, upto: Optional[int] = None) -> Optional[tuple[int, int, int]]:
        """The summary in effect on the chain that ends at ``head_id``: its number, and those of the first and
        the last message it stands for. Of the summaries whose messages are all on that chain it is the one
        that reaches furthest, a later one before an earlier one; one that covers a rewound message, or none
        that is still there, does not count. No later one than number ``upto`` does either."""
        def read(db: sqlite3.Connection) -> Optional[tuple[int, int, int]]:
            row = db.execute("SELECT n, depth FROM node WHERE id=?", (head_id,)).fetchone()
            found = []
            for n, attrs in db.execute("SELECT n, attrs FROM node INDEXED BY node_summary "
                                       "WHERE kind='summary' AND hidden IS NULL AND status<>'purged'").fetchall():
                facts = reading.json_cell(attrs) or {}
                first, last = facts.get("first"), facts.get("last")
                while last in deleted and last != first:
                    last = deleted[last][1]
                if row is None or None in (first, last) or last in deleted or (upto is not None and max(n, last) > upto):
                    continue
                depth = db.execute("SELECT depth FROM node WHERE n=?", (last,)).fetchone()[0]
                if depth <= row[1]:
                    found.append((depth, n, first, last))
            withdrawn = db.execute("SELECT n, depth FROM node INDEXED BY node_hidden WHERE hidden IS NOT NULL").fetchall() \
                if found else []
            for depth, n, first, last in sorted(found, reverse=True):
                if not _leads_back(db, row[0], last):
                    continue
                if db.execute("SELECT EXISTS(SELECT 1 FROM node WHERE predecessor=?)", (n,)).fetchone()[0] and _leads_back(db, row[0], n):
                    continue        # it is a message of this chain itself
                start = db.execute("SELECT depth FROM node WHERE n=?", (first,)).fetchone()[0]
                if near := {each for each, its in withdrawn if start <= its <= depth}:
                    if any(each not in deleted for each in near.intersection(reading.covers(db, first, last))):
                        continue        # the owner took back a message it was made from
                return n, first, last
            return None
        deleted = self._deleted()
        return self.ask(read)

    def chain(self, head_id: Optional[str], *, after: Optional[int] = None) -> list[Call]:
        """The messages that lead to ``head_id``, oldest first: from the beginning, or from the one after number ``after``."""
        found: dict[str, Call] = {}
        while head_id and head_id not in found:
            nodes = self._select(
                "WITH RECURSIVE up(m, before, at) AS (SELECT n, predecessor, 0 FROM node WHERE id=?1 AND n IS NOT ?2 UNION ALL "
                "SELECT node.n, node.predecessor, up.at + 1 FROM up JOIN node ON node.n=up.before WHERE up.before IS NOT ?2) "
                f"SELECT {NODE_ROW} FROM up JOIN {JOINED} WHERE n.n=up.m ORDER BY up.at", (head_id, after))
            head_id = None
            for node in nodes:
                node = self.nodes_by_id._held.setdefault(node.id, node) or node
                if node.id not in found:
                    found[node.id] = node
                    head_id = node.predecessor
            if after is not None:
                break
        return list(found.values())[::-1]

    def chain_numbers(self, head_id: str) -> list[tuple[str, int]]:
        """The ids and numbers of the messages that lead to ``head_id``, oldest first. Reads nothing else of them."""
        found: dict[str, int] = {}
        at: Optional[str] = head_id
        while at and at not in found:
            rows = self.ask(lambda db, at=at: db.execute(
                "WITH RECURSIVE up(n, id, before, at) AS (SELECT n, id, predecessor, 0 FROM node WHERE id=? UNION ALL "
                "SELECT node.n, node.id, node.predecessor, up.at + 1 FROM up JOIN node ON node.n=up.before) "
                "SELECT id, n FROM up ORDER BY at", (at,)).fetchall())
            found.update((id, n) for id, n in rows if id not in found)
            at = self.before(rows[-1][1]) if rows else None
        deleted = self._deleted()
        return [(id, n) for id, n in found.items() if n not in deleted][::-1]

    def marked_in_chain(self, head_id: str, *words: str) -> list[Call]:
        """The messages on the chain that ends at ``head_id`` whose facts may hold one of these words."""
        said = " OR ".join("instr(attrs, ?)" for _ in words)
        numbers = [n for _id, n in self.chain_numbers(head_id)]
        found: list[Call] = []
        for piece in reading.in_pieces(numbers, 500):
            rows = self.ask(lambda db, piece=piece: db.execute(
                f"SELECT n FROM node WHERE n IN ({','.join('?' * len(piece))}) AND (typeof(attrs)='blob' OR {said})",
                (*piece, *(f'"{word}"' for word in words))).fetchall())
            found += self.nodes_at([n for n, in rows])
        return found

    def count_user_turns(self, ids: Iterable[str]) -> int:
        """Count visible non-runtime user nodes among ``ids`` without hydrating node payloads."""
        unique = list(dict.fromkeys(ids))
        if not unique:
            return 0

        def read(db: sqlite3.Connection) -> int:
            total = 0
            for piece in reading.in_pieces(unique, 500):
                marks = ",".join("?" * len(piece))
                # Only transfer attrs when compressed or mentioning markers that could exclude the row.
                rows = db.execute(
                    "SELECT CASE "
                    "WHEN attrs IS NULL THEN NULL "
                    "WHEN typeof(attrs)='text' "
                    "AND instr(attrs, '\"runtime\"')=0 "
                    "AND instr(attrs, '\"announced\"')=0 "
                    "AND instr(attrs, '\"deleted\"')=0 "
                    "THEN NULL ELSE attrs END "
                    f"FROM node WHERE id IN ({marks}) AND role='user' AND status<>'purged'",
                    tuple(piece),
                ).fetchall()
                for (attrs,) in rows:
                    if attrs is None:
                        total += 1
                        continue
                    parsed = reading.json_cell(attrs) or {}
                    form = parsed.get("form") or {}
                    if "announced" in form or "deleted" in form:
                        continue
                    if parsed.get("display") == "runtime":
                        continue
                    total += 1
            return total

        return self.ask(read)

    def by_ids(self, ids: Iterable[str]) -> dict[str, Call]:
        """Those of these nodes that are here, read together."""
        held, wanted = self.nodes_by_id._held, list(dict.fromkeys(ids))
        for piece in reading.in_pieces([id for id in wanted if id not in held], 500) if self._all is None else ():
            marks = ",".join("?" * len(piece))
            for node in self._select(f"SELECT {NODE_ROW} FROM {JOINED} WHERE n.id IN ({marks})", tuple(piece)):
                held.setdefault(node.id, node)
        return {id: node for id in wanted if (node := held.get(id)) is not None}

    def nodes_at(self, numbers: list[int]) -> list[Call]:
        """The nodes with these numbers, in their order."""
        return [self.nodes_by_id._held.setdefault(node.id, node) or node for node in self._by_number(numbers)]

    def node_at(self, n: int) -> Optional[Call]:
        return next(iter(self.nodes_at([n])), None)

    def called_from(self, numbers: list[int]) -> list[Call]:
        """The nodes these called, in their order."""
        found: list[Call] = []
        for piece in reading.in_pieces(numbers, 500):
            found += self._select(f"SELECT {NODE_ROW} FROM {JOINED} WHERE n.caller IN ({','.join('?' * len(piece))}) "
                                  "ORDER BY n.n", tuple(piece))
        return [self.nodes_by_id._held.setdefault(node.id, node) or node for node in sorted(found, key=lambda node: node.seq)]

    def last_seq(self) -> int:
        """The number of the newest node; -1 for none."""
        return self.ask(lambda db: db.execute("SELECT coalesce(max(n), -1) FROM node").fetchone()[0])

    def newest_node(self) -> Optional[Call]:
        return next(self.newest("1"), None)

    @property
    def nodes_by_seq(self) -> list[Call]:
        """Every node, in order. Reads the whole table of nodes, without what they hold."""
        if self._all is None:
            held = self.nodes_by_id._held
            self._all = [held.get(node.id) or node for node in self._select(f"SELECT {NODE_ROW} FROM {JOINED} ORDER BY n.n")]
            held.update((node.id, node) for node in self._all)
        return self._all

    def all_nodes(self) -> list[Call]:
        return list(self.nodes_by_seq)

    def nodes_after(self, seq: int) -> list[Call]:
        """The nodes written after number ``seq``."""
        return self._select(f"SELECT {NODE_ROW} FROM {JOINED} WHERE n.n>? ORDER BY n.n", (seq,))

    def beside_calls(self) -> list[Call]:
        """Every node but the calls a node made: a tenth of a long conversation."""
        if self._beside is None:
            self._beside = [node for node in self.nodes_by_seq if node.role != ROLE_CODE or (node.caller or ROOT) == ROOT] \
                if self._all is not None else self._select(
                    f"SELECT {NODE_ROW} FROM {JOINED} WHERE n.role<>'code' OR n.caller IS NULL ORDER BY n.n")
        return self._beside

    def beside_plain_calls(self) -> list[Call]:
        """Every node but the calls nothing hangs from: all a map without calls is drawn from."""
        found = {node.id: node for node in self.beside_calls()}
        waiting = list(found.values())
        while waiting:
            named = {id for node in waiting for id in (node.caller, node.predecessor) if id and id not in found}
            waiting = [node for id, node in self.by_ids(named).items() if id not in found]
            found.update((node.id, node) for node in waiting)
        return sorted(found.values(), key=lambda node: node.seq)

    def newest(self, where: str, values: tuple[Any, ...] = ()) -> Iterator[Call]:
        """The nodes for which ``where`` holds, newest first, read in pieces as they are asked for."""
        last = 1 << 62
        while True:
            rows = self.ask(lambda db, last=last: db.execute(
                f"SELECT {NODE_ROW} FROM {JOINED} WHERE ({where}) AND n.n<{last} ORDER BY n.n DESC LIMIT 32", values).fetchall())
            if not rows:
                return
            for row in rows:
                if (node := self._node(row)) is not None:
                    yield node
            last = rows[-1][0]

    def named(self, name: str) -> Iterator[Call]:
        """The nodes with this name, newest first. What a request was made with (``context/…``) has an index."""
        if not name.startswith("context/"):
            yield from self.newest("n.name=?", (name,))
            return
        numbers = self.ask(lambda db: db.execute(
            "SELECT n FROM node INDEXED BY node_context WHERE name>='context/' AND name<'context0' AND name=? "
            "ORDER BY n DESC", (name,)).fetchall())
        for n, in numbers:
            if (node := self.node_at(n)) is not None:
                yield node

    def calls_named(self, names: Iterable[str], numbers: Optional[list[int]] = None) -> list[Call]:
        """The calls with one of these names, in their order; those the nodes with these ``numbers`` made, or all."""
        said = ",".join("?" * len(names := sorted(names)))
        found: list[Call] = []
        for piece in [None] if numbers is None else reading.in_pieces(numbers, 500):
            made = "" if piece is None else f" AND n.caller IN ({','.join('?' * len(piece))})"
            found += self._select(f"SELECT {NODE_ROW} FROM {JOINED} WHERE n.role='code' AND n.name IN ({said}){made} "
                                  "ORDER BY n.n", (*names, *(piece or ())))
        return found

    def open_nodes(self) -> list[Call]:
        """The nodes that have not ended, in their order."""
        return self._select(f"SELECT {NODE_ROW} FROM {JOINED} WHERE n.n IN "
                            "(SELECT n FROM node INDEXED BY node_open WHERE ended IS NULL) ORDER BY n.n")

    def get(self, id: str) -> Optional[Call]:
        return self.nodes_by_id.get(id)

    def get_branch(self, head_id: Optional[str], get_edge: Callable[[Call], Optional[str]]) -> list[Call]:
        """From the first message to ``head_id``, or to the head."""
        chain: list[Call] = []
        at = head_id or self.head_id
        seen: set[str] = set()
        while at is not None and at not in seen and (node := self.nodes_by_id.get(at)) is not None:
            seen.add(at)
            chain.append(node)
            at = get_edge(node)
        return chain[::-1]

    def leads_back(self, from_id: Optional[str], to_id: Optional[str]) -> bool:
        """Whether ``to_id`` is on the chain that ends at ``from_id``. Reads only what lies between them."""
        def read(db: sqlite3.Connection) -> bool:
            row = db.execute("SELECT (SELECT n FROM node WHERE id=?), (SELECT n FROM node WHERE id=?)", (from_id, to_id)).fetchone()
            return None not in row and _leads_back(db, *row)
        if from_id and to_id == ROOT:       # the edge to it is kept by its id, not by its number
            return any(id == ROOT for id, _n in self.chain_numbers(from_id))
        return bool(from_id and to_id) and self.ask(read)

    # -- its fields ------------------------------------------------------------

    def exists(self) -> bool:
        return os.path.exists(self.record.path)

    def has_nodes(self) -> bool:
        return self.ask(lambda db: db.execute("SELECT EXISTS(SELECT 1 FROM node)").fetchone())[0] == 1

    def is_first_message(self, node: Call) -> bool:
        """Whether no message of a conversation's own came before this node."""
        for earlier in self._select(
                f"SELECT {NODE_ROW} FROM {JOINED} WHERE n.role IN ('user', 'llm') AND n.caller IS NULL AND n.n<? "
                "ORDER BY n.n LIMIT 64", (node.seq if node.seq >= 0 else 1 << 62,)):
            if (earlier.caller or ROOT) == ROOT and (earlier.metadata or {}).get("display") != "root":
                return False
        return True

    def read_meta(self) -> dict[str, Any]:
        """The fields of the conversation, a copy the caller may change."""
        def read(db: sqlite3.Connection) -> dict[str, Any]:
            fields, branches = reading.items(db, "field"), reading.items(db, "branch")
            heads = {branch.get("head") for branch in branches.values()} - {None}
            ids = {n: db.execute("SELECT id FROM node WHERE n=?", (n,)).fetchone()[0] for n in heads}
            return fields_of(fields, branches, ids, self.session_id)
        return self.ask(read)

    @property
    def meta(self) -> dict[str, Any]:
        if self._meta is None:
            self._meta = self.read_meta()
        return self._meta

    @property
    def head_id(self) -> Optional[str]:
        """The message the conversation goes on from. A head on a call is the reply that made it."""
        at = self.meta.get("head_id")
        for _ in range(10000):
            # The row alone says what it is; its text is not read for a list.
            role = self.ask(lambda db, at=at: db.execute("SELECT role FROM node WHERE id=?", (at,)).fetchone()) if at else None
            node = self.nodes_by_id.get(at) if role == (ROLE_CODE,) else None
            if node is None or node.predecessor or not node.caller or node.caller not in self.nodes_by_id:
                break
            at = node.caller
        return at

    def stamp(self) -> int:
        """Of the last write of any process."""
        return self.ask(self._newest_stamp)

    @staticmethod
    def _newest_stamp(db: sqlite3.Connection) -> int:
        return db.execute(
            "SELECT max(coalesce((SELECT max(changed) FROM node), 0), coalesce((SELECT max(changed) FROM item), 0))").fetchone()[0]

    def items(self, space: str, begins: str = "") -> dict[str, Any]:
        """The named values of a space of the record, or those whose name begins so."""
        return self.ask(lambda db: reading.items(db, space, begins))

    @property
    def token(self) -> str:
        """Which record this is: another one at the same place, made anew or put back, is another."""
        try:
            return f"{self.record.path}:{os.stat(self.record.path).st_ino}"
        except OSError:
            return self.record.path

    def changed_since(self, stamp: int) -> tuple[int, int, list[Call], list[str]]:
        """What any process changed after ``stamp``: the stamp to ask from next, the number of the newest node,
        the changed nodes as they are now, in their order, and the ids of those that are not, or no longer, of it."""
        def read(db: sqlite3.Connection) -> tuple[int, int, list[tuple[Any, ...]]]:
            rows = db.execute(f"SELECT {NODE_ROW} FROM node n INDEXED BY node_changed LEFT JOIN node p ON p.n=n.predecessor "
                              "LEFT JOIN node c ON c.n=n.caller WHERE n.changed>? ORDER BY n.n", (stamp,)).fetchall()
            return self._newest_stamp(db), db.execute("SELECT coalesce(max(n), 0) FROM node").fetchone()[0], rows
        now, last, rows = self.ask(read)
        found, gone = [], []
        for row in rows:
            node = self._node(row)
            gone.append(row[1]) if node is None else found.append(node)
        return now, last, found, gone

    # -- writing ---------------------------------------------------------------

    @contextmanager
    def writing(self, *, durable: bool = True, wait: float = WAIT,
                after: list[Callable[[], None]] | None = None) -> Iterator[Write]:
        """One write of the conversation. Inside another one of this thread it is part of that one.

        With ``after`` it ends when it is committed, and what follows is added
        to that list: bringing it to the disk and telling who listens. The
        caller, who holds a lock of its own meanwhile, runs that without it.
        """
        writer = _writes().get(self.record.path)
        if writer is not None:
            assert writer._write is not None
            w = writer._write
            w.sql("SAVEPOINT inner")
            self.forget()
            try:
                yield w
            except BaseException:
                w.sql("ROLLBACK TO inner")
                w.sql("RELEASE inner")
                self._taken_back()
                writer.forget()
                self.forget()
                raise
            w.sql("RELEASE inner")
            writer.forget()
            return
        change_notices.check_may_write(self.session_id)
        with self.record.write(durable=durable and after is None, wait=wait) as w:
            self.forget()
            self._write, self._notices, self._for_catalog = w, [], False
            _writes()[self.record.path] = self
            before = _known.get(self.record.path)
            self.foreign = foreign = before is not None and self.stamp() > before
            try:
                yield w
                newest = w.newest()     # that of the write before when this one changed nothing
            except BaseException:
                self._taken_back()
                raise
            finally:
                _writes().pop(self.record.path, None)
                self._write = None
                self.forget()
        _known[self.record.path] = newest
        self._kept = None       # who opens it next lets go of what this changed

        def follow() -> None:
            if durable and after is not None:
                self.record.flush()
            if foreign:
                change_notices.report_foreign_change(self.session_id)
            self._tell(durable)
        if after is None:
            follow()
        else:
            after.append(follow)

    def _taken_back(self) -> None:
        if (kept := self.record.kept) is not None:
            kept.let_go()

    def _tell(self, durable: bool) -> None:
        notices, self._notices = self._notices, []
        for_catalog, self._for_catalog = self._for_catalog, False
        if notices and durable:
            change_notices.tell(self.session_id, notices)
        if (notices and durable or for_catalog) and self._written is not None:
            self._written(self)
        if not notices:
            return
        changes.signal(change_notices.RECORDS_TOPIC, self.session_id)
        if change_notices.line_moved(notices):
            changes.signal(change_notices.LINE_MOVED_TOPIC, self.session_id)

    def round_now(self) -> int:
        return 0

    def was_read(self, source: Any, bodies: dict[int, Any], parts: list[Any], began: int) -> None:
        """What a node holds was read through this, from the round ``began`` on."""

    def _look(self) -> int:
        """The stamp of the last write, and what it changed is no longer among the kept nodes."""
        kept = self.record.kept
        if kept is None:
            kept = self.record.kept = KeptNodes(self.record, self.session_id)
        self._kept = kept
        since = kept.stamp

        def read(db: sqlite3.Connection) -> tuple[int, Any, bool]:
            stamp = self._newest_stamp(db)
            return stamp, kept.changed_since(since, db) if stamp > since else None, bool(reading.item(db, OPEN_SPACE, OPEN_KEY))
        stamp, changed, self._half_way = self.ask(read)
        if stamp != since:
            kept.follow(stamp, since, changed)
        return stamp

    @property
    def settled(self) -> bool:
        """Whether no file operation had anything left to do when it was opened."""
        return self._half_way is False

    def notice_foreign(self) -> bool:
        """Say so when another process wrote since this one last looked. Whether it did."""
        if self.record.path in _writes():
            return False
        stamp = self._look()
        before = _known.get(self.record.path)
        _known[self.record.path] = max(stamp, before or 0)
        if before is None or stamp <= before:
            return False
        change_notices.report_foreign_change(self.session_id)
        return True

    def _changed(self, kind: str, ids: Iterable[str], keys: Iterable[str]) -> None:
        writer = _writes()[self.record.path]
        writer._notices.append((kind, tuple(ids), frozenset(keys)))

    def add(self, node: Call) -> int:
        """Write a new node; its number, which the node then has as ``seq``."""
        with self.writing() as w:
            there = w.sql("SELECT n FROM node WHERE id=? AND hidden IS NOT NULL", (node.id,)).fetchone()
            if there is not None:       # it was deleted, and what is written now counts
                withdraw(w, there, back=True)
                keep_from_purge(w, there[0], node.id)
                change_node(w, there[0], {"name": node.name, "input": node.input, "output": node.output, "reads": node.reads,
                                          "predecessor": node.predecessor, "caller": node.caller}, node.metadata or {})
                node.seq = there[0]
            else:
                node.seq = add_node(w, node)
            if node.role == ROLE_USER and (shown := recordings.named_in(node.output)):
                for recording in shown:
                    w.put(recordings.SPACE, f"{recording}/{node.id}", True, node=node.seq)
                _writes()[self.record.path]._for_catalog = True
            self._changed("node.put", (node.id,), node.__dataclass_fields__)
            self.forget()
        return node.seq

    def change(self, id: str, fields: Mapping[str, Any], metadata: Mapping[str, Any]) -> None:
        """Set fields of a node and merge ``metadata`` into its own."""
        with self.writing() as w:
            n = w.find(id)
            if n is None:
                return
            change_node(w, n, fields, metadata)
            self._changed("node.patch", (id,), (*fields, *metadata))
            self.forget()

    def grow(self, id: str, change: Mapping[str, Any], fields: Mapping[str, Any], metadata: Mapping[str, Any],
             *, quiet: bool) -> None:
        """Write what a running reply added since the last time (``record_nodes.grow_node``)."""
        with self.writing(durable=not quiet) as w:
            n = w.find(id)
            if n is None:
                return
            if metadata:
                change_node(w, n, {}, metadata)
            grow_node(w, n, change, fields)
            self._changed("node.patch", (id,), {"extra", *(("output",) if change.keys() & {"output", "output_tail"} else ()),
                                                *metadata})
            self.forget()

    def write_meta(self, meta: Mapping[str, Any]) -> None:
        """Make the fields of the conversation these. Only what differs is written."""
        with self.writing() as w:
            fields, branches = items_of(meta, w.find)
            changed = set()
            for space, wanted in (("field", fields), ("branch", branches)):
                held = reading.items(w._db, space)
                if space == "field":
                    was_on = held.get("branch") or MAIN
                elif ((held.get(was_on) or {}).get("head") != (wanted.get(fields.get("branch") or MAIN) or {}).get("head")):
                    changed.add("head_id")
                for key in held.keys() | wanted.keys():
                    if key == "id" and space == "field":
                        continue
                    value = wanted.get(key)
                    if space == "branch" and value and value.get("merged_into"):
                        into = (held.get(key) or {}).get("merged_into") or meta.get("active_branch_id") or MAIN
                        value = {**value, "merged_into": into}
                    if key not in held or value is None or dumps(held[key]) != dumps(value):
                        w.put(space, key, value)
                        changed.add(key if space == "field" else "branch_refs")
            if changed:
                self._changed("meta.patch", (), changed)
            self.forget()

    def show_line(self, numbers: Iterable[int], shown: bool) -> int:
        """Withdraw these nodes, or bring them back, with the stamp of this write; how many changed.

        What the owner deleted stays deleted, and what was purged is no message any more.
        """
        changed = 0
        with self.writing() as w:
            deleted = self._deleted()
            for piece in reading.in_pieces([n for n in numbers if n not in deleted], 500):
                changed += w.sql(f"UPDATE node SET hidden=?, changed=? WHERE n IN ({','.join('?' * len(piece))}) "
                                 f"AND hidden IS {'NOT ' if shown else ''}NULL AND status<>'purged'",
                                 (None if shown else w.stamp, w.stamp, *piece)).rowcount
            if changed:
                self._changed("meta.patch", (), ("hidden",))
            self.forget()
        return changed

    def delete_nodes(self, ids: Iterable[str]) -> None:
        """Take nodes out. What followed them follows the one before; the text stays until it is purged."""
        with self.writing() as w:
            ids = tuple(ids)
            withdraw(w, [n for id in ids if (n := w.find(id)) is not None])
            self._changed("node.delete", ids, ())
            self.forget()

    def bring_back(self, ids: Iterable[str]) -> None:
        with self.writing() as w:
            ids = tuple(ids)
            withdraw(w, [n for id in ids if (n := w.find(id)) is not None], back=True)
            self._changed("node.put", ids, ())
            self._changed("meta.patch", (), ("hidden",))
            self.forget()

    def patch_node(self, id: str, fields: Mapping[str, Any], metadata: Mapping[str, Any] | None = None) -> None:
        """:meth:`change`; an edge that already leads there past deleted nodes is left as it is."""
        node = self.nodes_by_id.get(id)
        fields = {key: value for key, value in fields.items()
                  if not (key == "predecessor" and node is not None and node.predecessor == value)}
        if fields or metadata:
            self.change(id, fields, metadata or {})

    def wrote_node(self, ids: Iterable[str]) -> bool:
        """Whether one of these was ever written, also when it was deleted since."""
        for id in ids:
            attrs = self.ask(lambda db, id=id: db.execute("SELECT attrs FROM node WHERE id=?", (id,)).fetchone())
            if attrs is not None and "announced" not in ((reading.json_cell(attrs[0]) or {}).get("form") or {}):
                return True
        return False

    # -- the steps of turns and the small documents ---------------------------

    def write_turn(self, reply_id: str, write: Callable[[Write], T], *, durable: bool) -> T:
        """One step of the turn that writes this reply (``record_turns.py``)."""
        with self.writing(durable=durable) as w:
            value = write(w)
            self._changed("node.patch", (reply_id,), ("extra",))
            self.forget()
            return value

    def documents(self) -> dict[str, str]:
        """The small documents of the conversation (space ``document``), by name."""
        return self.ask(lambda db: reading.items(db, "document"))

    def document(self, name: str) -> Optional[str]:
        return self.ask(lambda db: reading.item(db, "document", name))

    def change_document(self, name: str, fn: Callable[[Optional[str]], Optional[str]]) -> Optional[str]:
        """Set a document to ``fn(its content now)``; no other writer comes between. ``None`` removes it."""
        with self.writing() as w:
            before = w.get(DOCUMENT, name) if name in NAMED else None
            text = w.change(DOCUMENT, name, fn)
            if name in NAMED and _left_open(name, before) != _left_open(name, text):
                _writes()[self.record.path]._for_catalog = True
            return text


def _left_open(name: str, text: Optional[str]) -> Optional[bool]:
    return None if text is None else is_open(name, text)


def plain_json(value: Any) -> Any:
    """A value as it comes back from the record."""
    return json.loads(dumps(value))


__all__ = ["Conversation", "being_written", "plain_json"]
