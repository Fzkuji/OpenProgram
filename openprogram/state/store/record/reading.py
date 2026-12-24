"""The questions a record answers. Each function asks one connection, inside one read or write."""
from __future__ import annotations

import sqlite3
from collections.abc import Collection, Iterable, Iterator
from typing import Any

from .files import Files
from .nodes import Changes, File, Item, Message, Node, Part, Row
from .packing import loads, unpack, whole_pairs
from .schema import INPUT, NODE_COLUMNS, OUTPUT, SEEN_INPUT, SEEN_OUTPUT, SIDES

Db = sqlite3.Connection

NODE = ",".join(NODE_COLUMNS)
_CALL = ",".join(f"c.{column}" for column in NODE_COLUMNS)
_PARTS = (f"SELECT p.idx, p.type, p.form, p.text, p.attrs, {_CALL} "
          "FROM part p LEFT JOIN node c ON c.n=p.ref WHERE p.node=? ")
#: From a message back to its first one, or to ``?2``. SQLite yields it row by row.
CHAIN = """WITH RECURSIVE chain(n, predecessor, hidden) AS (
  SELECT n, predecessor, hidden FROM node WHERE n=?1 UNION ALL
  SELECT node.n, node.predecessor, node.hidden FROM chain JOIN node ON node.n=chain.predecessor
  WHERE chain.n IS NOT ?2) SELECT n, hidden FROM chain"""


def json_cell(cell: Any) -> Any:
    return None if cell is None else loads(unpack(cell))


def node_of(row: tuple[Any, ...]) -> Node:
    return Node(*row[:14], json_cell(row[14]) or {})


def node_by_n(db: Db, n: int) -> Node | None:
    row = db.execute(f"SELECT {NODE} FROM node WHERE n=?", (n,)).fetchone()
    return None if row is None else node_of(row)


def node_by_id(db: Db, id: str) -> Node | None:
    row = db.execute(f"SELECT {NODE} FROM node WHERE id=?", (id,)).fetchone()
    return None if row is None else node_of(row)


def bodies(db: Db, files: Files, n: int, *, seen: bool = False) -> dict[int, Any]:
    """The bodies of a node by side; with ``seen`` only those the model reads."""
    rows = db.execute("SELECT id - ?1, form, data FROM body WHERE id BETWEEN ?1 AND ?1 + 15", (n * SIDES,)).fetchall()
    return _values(files, rows, seen)


def _values(files: Files, rows: Iterable[tuple[int, str, Any]], seen: bool) -> dict[int, Any]:
    rows = list(rows)
    sides = {side for side, _form, _data in rows}
    covered = {INPUT: SEEN_INPUT, OUTPUT: SEEN_OUTPUT}
    return {side: files.value(form, data) for side, form, data in rows
            if not (seen and covered.get(side) in sides)}


def parts(db: Db, files: Files, node: Node, *, with_bodies: bool = False, seen: bool = False,
          before: int | None = None, last: int | None = None, after: int | None = None) -> list[Part]:
    """The parts of a node in order, or the last ``last`` of them before ``before``."""
    where, values = "", [node.n]
    if before is not None:
        where += "AND p.idx<? "
        values.append(before)
    if after is not None:
        where += "AND p.idx>? "
        values.append(after)
    rows = db.execute(_PARTS + where + "ORDER BY p.idx DESC" + (" LIMIT ?" if last is not None else ""),
                      (*values, last) if last is not None else values).fetchall()
    found: list[Part] = []
    for row in reversed(rows):
        idx, type, form, text, attrs = row[:5]
        part = Part(idx, type, None if form in (None, "open") else files.value(form, text), files.facts(attrs) or {},
                    open=form == "open")
        if row[5] is not None:
            part.node = node_of(row[5:])
        found.append(part)
    _fill(db, files, node.n, found, with_bodies, seen)
    return found


def _fill(db: Db, files: Files, n: int, found: list[Part], with_bodies: bool, seen: bool) -> None:
    """What parts need from other tables; asked only when there is such a part."""
    if any(part.open for part in found):
        live = streamed(db, n)
        for part in found:
            if part.open:
                part.text, part.frame = live.get(part.idx, ("", None))
    if any(part.type == "file" for part in found):
        named = {row[0]: File(*row) for row in db.execute(
            "SELECT stored, name, type, size FROM file WHERE node=?", (n,))}
        for part in found:
            if part.type == "file":
                part.file = named.get(part.attrs.get("file", ""))
    for part in found:
        if part.type == "steer" and part.node is not None and part.text is None:
            part.text = "".join(unpack_text(files, form, text) for form, text in db.execute(
                "SELECT form, text FROM part WHERE node=? AND type='text' ORDER BY idx", (part.node.n,)))
    calls = {part.node.n: part.node for part in found if part.type == "call" and part.node is not None}
    for id, size in _sizes(db, sorted(calls)):
        if id // SIDES in calls:
            calls[id // SIDES].sizes[id % SIDES] = size
    if with_bodies and calls:
        first, last = found[0].idx, found[-1].idx
        rows: dict[int, list[tuple[int, str, Any]]] = {}
        for id, form, data in db.execute(
                "SELECT b.id, b.form, b.data FROM part p JOIN body b ON b.id BETWEEN p.ref*16 AND p.ref*16+15 "
                "WHERE p.node=? AND p.type='call' AND p.idx BETWEEN ? AND ?", (n, first, last)):
            rows.setdefault(id // SIDES, []).append((id % SIDES, form, data))
        for number, cells in rows.items():
            calls[number].bodies = _values(files, cells, seen)


def _sizes(db: Db, numbers: list[int]) -> Iterator[tuple[int, int]]:
    """The sizes of the inputs and outputs of these calls."""
    if not numbers:
        return
    if numbers[-1] - numbers[0] < 2 * len(numbers):     # as a reply writes them: one look at the index finds them all
        yield from (row for row in db.execute(
            "SELECT id, size FROM body WHERE id BETWEEN ? AND ?", (numbers[0] * SIDES, numbers[-1] * SIDES + OUTPUT))
            if row[0] % SIDES <= OUTPUT)
        return
    for piece in in_pieces([n * SIDES + side for n in numbers for side in (INPUT, OUTPUT)], 500):
        yield from db.execute(f"SELECT id, size FROM body WHERE id IN ({','.join('?' * len(piece))})", piece)


def unpack_text(files: Files, form: str | None, text: Any) -> str:
    return "" if form in (None, "open") else files.value(form, text)


def streamed(db: Db, n: int, after: int = -1) -> dict[int, tuple[str, int]]:
    """Text that is still arriving, by part: what came after piece ``after``, and the last piece."""
    pieces: dict[int, list[str]] = {}
    last: dict[int, int] = {}
    for idx, frame, text in db.execute(
            "SELECT idx, frame, text FROM stream WHERE node=? AND frame>? ORDER BY idx, frame", (n, after)):
        pieces.setdefault(idx, []).append(unpack(text))
        last[idx] = frame
    return {idx: (whole_pairs("".join(texts)), last[idx]) for idx, texts in pieces.items()}


def item(db: Db, space: str, key: str) -> Any:
    row = db.execute("SELECT value FROM item WHERE space=? AND key=?", (space, key)).fetchone()
    return None if row is None else json_cell(row[0])


def items(db: Db, space: str, begins: str = "") -> dict[str, Any]:
    """The values of a space, or those whose key begins so."""
    return {key: json_cell(value) for key, value in db.execute(
        "SELECT key, value FROM item WHERE space=? AND key>=? AND key<? AND value IS NOT NULL ORDER BY key",
        (space, begins, f"{begins}\U0010ffff"))}


def head_of(db: Db, at: str) -> int | None:
    """The number of the last message of a branch, or of the node with this id."""
    branch = item(db, "branch", at)
    if branch is not None:
        return branch.get("head")
    row = db.execute("SELECT n FROM node WHERE id=?", (at,)).fetchone()
    return None if row is None else row[0]


def screen(db: Db, files: Files, at: str, count: int, before: tuple[str, int] | None) -> list[Message]:
    messages: list[Message] = []
    if before is None:
        number, node, limit = head_of(db, at), None, None
    else:
        node, limit = node_by_id(db, before[0]), before[1]
        number = None if node is None else node.n
    while number is not None and count > 0:
        node = node if node is not None and node.n == number else node_by_n(db, number)
        if node is None:
            break
        if node.hidden is None and limit != 0:
            found = parts(db, files, node, before=limit, last=count)
            count -= max(1, len(found))
            messages.append(Message(node, found))
        number, limit = node.predecessor, None
    return messages[::-1]


def chain(db: Db, head: int, *, to_summary: bool = True, without: Collection[int] = ()) -> list[int]:
    """The messages a branch shows, first to last, with the summary in effect in place of what it covers.

    A summary stands for the messages from its ``first`` to its ``last`` on
    every branch that holds them. The one that reaches furthest is in effect.
    Its place is looked up with the withdrawn messages counted: deleting one
    that it covers does not switch it off. ``without`` are summaries that do not count.
    """
    summaries: dict[int, tuple[int, int]] = {}
    if to_summary:
        for n, attrs in db.execute("SELECT n, attrs FROM node INDEXED BY node_summary "
                                   "WHERE kind='summary' AND hidden IS NULL AND status='done' ORDER BY n"):
            facts = json_cell(attrs) or {}
            if n not in without and facts.get("last") is not None and facts.get("first") is not None:
                summaries[facts["last"]] = (n, facts["first"])      # a later one replaces an earlier one
    shown: list[int] = []
    start: int | None = head
    while start is not None:
        first = None
        for n, hidden in db.execute(CHAIN, (start, None)):
            if n in summaries:
                summary, first = summaries[n]
                shown.append(summary)
                break
            if hidden is None:
                shown.append(n)
        if first is None:
            break
        # What it covers need not be walked: edges never change, and `first` was before `last` when it was written.
        summaries = {}
        row = db.execute("SELECT predecessor FROM node WHERE n=?", (first,)).fetchone()
        start = None if row is None else row[0]
    return shown[::-1]


def summaries_after(db: Db, head: int, until: int) -> set[int]:
    """The summaries that were not there yet when the model was asked for what node ``head`` holds from part ``until`` on.

    The calls the model made from there were written after them or before
    them. Where it made none, the times say which came first.
    """
    call, = db.execute("SELECT min(ref) FROM part WHERE node=? AND idx>=? AND type='call'", (head, until)).fetchone()
    if call is not None:
        return {n for n, in db.execute("SELECT n FROM node INDEXED BY node_summary WHERE kind='summary' AND n>?", (call,))}
    return {n for n, in db.execute(
        "SELECT n FROM node INDEXED BY node_summary WHERE kind='summary' AND n>?1 "
        "AND ended>(SELECT ended FROM node WHERE n=?1)", (head,))}


def covers(db: Db, first: int, last: int) -> list[int]:
    """The messages from ``first`` to ``last``, or none when one does not lead to the other."""
    walked = [n for n, _hidden in db.execute(CHAIN, (last, first))]
    return walked[::-1] if walked and walked[-1] == first else []


def views(db: Db, files: Files, numbers: Iterable[int],
          until: tuple[int, int] | None = None) -> dict[int, tuple[str, str | None]]:
    """How the model reads each shortened result by now: the last ``view`` on the chain says."""
    states: dict[int, tuple[str, str | None]] = {}
    for n in numbers:
        for idx, form, text in db.execute(
                "SELECT idx, form, text FROM part INDEXED BY part_view WHERE node=? AND type='view' ORDER BY idx", (n,)):
            if until is not None and n == until[0] and idx >= until[1]:
                break
            for call, state, stub in loads(files.value(form, text)):
                states[call] = (state, stub)
    return states


def sent(found: list[Part], states: dict[int, tuple[str, str | None]]) -> list[Part]:
    """The parts of a request: without the rounds that were asked again, but with what
    the user said during them, and results as they are read by now."""
    kept: list[Part] = []
    round_from = 0
    for part in found:
        if part.type == "round":
            if part.attrs.get("failed"):
                kept[round_from:] = [part for part in kept[round_from:] if part.type == "steer"]
                continue
            kept.append(part)
            round_from = len(kept)
        elif part.type != "view":
            if part.node is not None and part.type == "call":
                part.view = states.get(part.node.n)
            kept.append(part)
    return kept


def structure(db: Db) -> list[Row]:
    return [Row._make(row) for row in db.execute(
        "SELECT n, id, role, kind, name, predecessor, caller, depth, status, hidden, changed, brief FROM node ORDER BY n")]


def changes(db: Db, stamp: int) -> Changes:
    nodes = [node_of(row) for row in db.execute(
        f"SELECT {NODE} FROM node WHERE changed>? ORDER BY changed, n", (stamp,))]
    found = [Item(space, key, json_cell(value), changed) for space, key, value, changed in db.execute(
        "SELECT space, key, value, changed FROM item WHERE changed>? ORDER BY changed, space, key", (stamp,))]
    return Changes(nodes, found, max([stamp, *(node.changed for node in nodes[-1:]), *(i.changed for i in found[-1:])]))


#: In ``attrs`` of a node: the last corrections of its parts, each with its stamp and the first part it touched.
REPLACED = "replaced_parts"
REPLACED_KEPT = 4


def replaced_since(attrs: dict[str, Any], stamp: int) -> int | None:
    """The first part of a node that was replaced after ``stamp``; 0 when more happened than was noted, None for none."""
    noted = attrs.get(REPLACED) or []
    if len(noted) == REPLACED_KEPT and noted[0][0] > stamp:
        return 0
    return min((idx for at, idx in noted if at > stamp), default=None)


def belonging(db: Db, numbers: Iterable[int], *, shown_too: bool = False) -> list[int]:
    """These nodes, everything they called, however deep, and the messages that arrived during them.

    One of those that follows a message is itself shown on a branch and does
    not go with the reply it arrived in; ``shown_too`` names it all the same.
    """
    arrived = "SELECT ref FROM part WHERE node=?1 AND type='steer'" + (
        "" if shown_too else " AND EXISTS(SELECT 1 FROM node WHERE n=ref AND predecessor IS NULL)")
    todo, seen = list(numbers), set()
    while todo:
        n = todo.pop()
        if n not in seen:
            seen.add(n)
            todo += [row[0] for row in db.execute(
                f"SELECT n FROM node WHERE caller=?1 UNION ALL {arrived}", (n,))]
    return sorted(seen)


def summaries_of(db: Db, gone: set[int]) -> set[int]:
    """The summaries that were written from one of these messages."""
    found = set()
    for n, attrs in db.execute("SELECT n, attrs FROM node INDEXED BY node_summary "
                               "WHERE kind='summary' AND status<>'purged'").fetchall():
        facts = json_cell(attrs) or {}
        if n not in gone and not gone.isdisjoint(
                loose_covers(db, facts["covers_ids"]) if "covers_ids" in facts else covers(db, facts.get("first"), facts.get("last"))):
            found.add(n)
    return found


def loose_covers(db: Db, ids: list[str]) -> list[int]:
    """The numbers of the messages of a summary that names each, because they are not one stretch of a chain."""
    return [n for piece in in_pieces(ids, 500) for n, in db.execute(
        f"SELECT n FROM node WHERE id IN ({','.join('?' * len(piece))})", piece)]


def is_begun(db: Db) -> bool:
    """Whether it holds anything but its id. A record without more is what a creation that failed leaves."""
    return bool(db.execute("SELECT EXISTS(SELECT 1 FROM node) OR EXISTS(SELECT 1 FROM item WHERE value IS NOT NULL "
                           "AND NOT (space='field' AND key='id'))").fetchone()[0])


def is_used(db: Db) -> bool:
    """Whether it holds anything but its fields and settings: a message, a run, what it follows."""
    return bool(db.execute("SELECT EXISTS(SELECT 1 FROM node) OR EXISTS(SELECT 1 FROM item WHERE value IS NOT NULL "
                           "AND space NOT IN ('field','branch'))").fetchone()[0])


def withdrawn(db: Db) -> set[int]:
    """The messages that were deleted or rewound, with what they called and what arrived during them."""
    return set(belonging(db, [n for n, in db.execute("SELECT n FROM node WHERE hidden IS NOT NULL")]))


def in_pieces(numbers: list[Any], size: int) -> Iterator[list[Any]]:
    for at in range(0, len(numbers), size):
        yield numbers[at:at + size]
