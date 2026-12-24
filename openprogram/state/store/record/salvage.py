"""Reading a damaged record: every page by itself, without the trees above the pages.

SQLite reads a table from its root down, so one damaged page can hide all that
is below it. The rows themselves say what they are: a cell has as many values,
of such types, as only one table has. This follows the file format SQLite
documents and keeps stable (sqlite.org/fileformat2.html).
"""
from __future__ import annotations

import os
import struct
from bisect import bisect
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import zstandard

from openprogram.host._platform.filesystem import deep_directory, remove_tree

from .database import taking_place
from .packing import dumps, unpack
from .reading import json_cell
from .record import RECORD, Record, id_of
from .schema import COLUMNS, ENDED, OPEN, ROLES, SIDES

_TABLE_LEAF, _INDEX_LEAF, _INDEX_INNER = 13, 10, 2

#: What a repair leaves beside the record: the damaged file, and its work when it was killed.
DAMAGED = "record.damaged-"
WORK = "salvaged"


@dataclass(frozen=True)
class Salvaged:
    """What was found, by table, and the nodes that were lost and got an empty row."""

    rows: dict[str, int]
    lost: list[int]


def salvage(path: str | os.PathLike[str], target: str | os.PathLike[str]) -> Salvaged:
    """Write what can still be read of the record at ``path`` to the new folder ``target``.

    ``path`` is not changed, and what lies in ``files/`` stays there. A node
    that is lost gets an empty row where the others lead to one, so the
    conversation stays connected.
    """
    found = {table: {} for table in COLUMNS}    # type: dict[str, dict[Any, tuple[Any, ...]]]
    for table, key, row in _rows(_pages(os.fspath(path))):
        found[table][key] = row
    nodes = found["node"]
    ids: set[str] = set()
    for n in sorted(nodes):
        if nodes[n][1] in ids:
            del nodes[n]
        else:
            ids.add(nodes[n][1])
    lost = _lost_nodes(found)
    nodes.update(lost)
    session = found["item"].get(("field", "id"))
    record = Record(target, create=True)
    with record.write() as w:
        w.sql("DELETE FROM item")
        for table in COLUMNS:
            w.rows(table, (found[table][key] for key in sorted(found[table], key=repr)))
        if session is None:
            w.put("field", "id", id_of(Path(path).parent.name))
    record.rest()
    return Salvaged({table: len(rows) for table, rows in found.items()}, sorted(lost))


def repair(folder: str | os.PathLike[str]) -> Salvaged:
    """Put what can be read of a damaged record in its place. The damaged file stays beside it."""
    folder = deep_directory(folder)
    work = folder / WORK
    stamp = os.stat(folder / RECORD).st_mtime_ns // 1_000_000
    with taking_place(folder / RECORD) as put:      # what is written meanwhile would be lost
        if work.exists():
            remove_tree(work)       # of a repair that was killed
        result = salvage(folder / RECORD, work)
        for suffix in ("", "-wal"):
            source = folder / (RECORD + suffix)
            if source.exists() and source.stat().st_size:
                Path(folder, f"{DAMAGED}{stamp}.sqlite{suffix}").write_bytes(source.read_bytes())
        put(work / RECORD)
    remove_tree(work)
    return result


# -- pages ---------------------------------------------------------------------


def _pages(path: str) -> list[bytes]:
    """The pages of the file, with what the journal has committed laid over them."""
    with open(path, "rb") as handle:
        content = handle.read()
    size = Record.PAGE
    pages = [content[at:at + size] for at in range(0, len(content) - size + 1, size)]
    try:
        with open(path + "-wal", "rb") as handle:
            journal = handle.read()
    except FileNotFoundError:
        return pages
    for number, page in _committed(journal, size):
        pages.extend([bytes(size)] * (number - len(pages)))
        pages[number - 1] = page
    return pages


def _committed(journal: bytes, size: int) -> Iterator[tuple[int, bytes]]:
    """The pages of every whole transaction in the journal, up to the first damaged place."""
    if len(journal) < 32:
        return
    magic = int.from_bytes(journal[:4], "big")
    if magic & ~1 != 0x377F0682 or int.from_bytes(journal[8:12], "big") != size:
        return
    order = ">" if magic & 1 else "<"
    salt = journal[16:24]
    check = _checksum(journal[:24], order, (0, 0))
    waiting: list[tuple[int, bytes]] = []
    for at in range(32, len(journal) - 24 - size + 1, 24 + size):
        head, page = journal[at:at + 24], journal[at + 24:at + 24 + size]
        number, pages_after, *_salt, first, second = struct.unpack(">6I", head)
        check = _checksum(page, order, _checksum(head[:8], order, check))
        if head[8:16] != salt or check != (first, second) or not number:
            return
        waiting.append((number, page))
        if pages_after:     # the last page of a transaction
            yield from waiting
            waiting = []


def _checksum(data: bytes, order: str, start: tuple[int, int]) -> tuple[int, int]:
    first, second = start
    words = struct.unpack(f"{order}{len(data) // 4}I", data)
    for at in range(0, len(words), 2):
        first = (first + words[at] + second) & 0xFFFFFFFF
        second = (second + words[at + 1] + first) & 0xFFFFFFFF
    return first, second


# -- rows ----------------------------------------------------------------------


def _rows(pages: list[bytes]) -> Iterator[tuple[str, Any, tuple[Any, ...]]]:
    size = Record.PAGE
    for page in pages[1:]:      # the first page holds the statements that made the tables
        kind = page[0]
        if kind not in (_TABLE_LEAF, _INDEX_LEAF, _INDEX_INNER):
            continue
        count = int.from_bytes(page[3:5], "big")
        head = 12 if kind == _INDEX_INNER else 8
        if count > size // 4:
            continue
        for cell in range(count):
            place = page[head + 2 * cell:head + 2 * cell + 2]
            try:
                found = _row(pages, page, int.from_bytes(place, "big"), kind)
            except (ValueError, IndexError, struct.error, zstandard.ZstdError):
                continue        # this cell is damaged; its neighbours need not be
            if found is not None:
                yield found


def _row(pages: list[bytes], page: bytes, at: int, kind: int) -> tuple[str, Any, tuple[Any, ...]] | None:
    if kind == _INDEX_INNER:
        at += 4
    length, at = _varint(page, at)
    number = None
    if kind == _TABLE_LEAF:
        number, at = _varint(page, at)
    values = _values(_payload(pages, page, at, length, kind == _TABLE_LEAF))
    for value in values:
        if isinstance(value, bytes):
            unpack(value)       # its checksum says whether it is whole
    if kind == _TABLE_LEAF:
        assert number is not None
        if _is_node(values):
            return "node", number, (number, *values[1:])
        if len(values) == 4 and values[1] in ("text", "json", "text-file", "json-file") and _is(values[2], int):
            return "body", number, (number, *values[1:])
        return None
    for table, shape in _SHAPES.items():
        if len(values) == len(shape) and all(_is(value, *types) for value, types in zip(values, shape)):
            return table, tuple(values[:_KEYS[table]]), tuple(values)
    return None


_NONE = type(None)
_SHAPES: dict[str, tuple[tuple[type, ...], ...]] = {
    "part": ((int,), (int,), (str,), (str, _NONE), (int, _NONE), (str, bytes, _NONE), (str, bytes, _NONE)),
    "stream": ((int,), (int,), (int,), (str, bytes)),
    "file": ((str,), (int,), (str, _NONE), (str, _NONE), (int, _NONE)),
    "item": ((str,), (str,), (str, bytes, _NONE), (int,), (int, _NONE)),
}
_KEYS = {"part": 2, "stream": 3, "file": 2, "item": 2}


def _is(value: Any, *types: type) -> bool:
    return isinstance(value, types)


def _is_node(values: list[Any]) -> bool:
    return len(values) == len(COLUMNS["node"]) and values[2] in ROLES and _is(values[1], str) \
        and values[10] in OPEN | ENDED and _is(values[7], int) and _is(values[12], int)


def _varint(data: bytes, at: int) -> tuple[int, int]:
    value = 0
    for _ in range(8):
        byte = data[at]
        at += 1
        value = value << 7 | byte & 127
        if byte < 128:
            return value, at
    return value << 8 | data[at], at + 1


def _values(record: bytes) -> list[Any]:
    """The values of one row: their types come first, then their bytes."""
    end, at = _varint(record, 0)
    types = []
    data = end
    while at < end:
        kind, at = _varint(record, at)
        types.append(kind)
    if at != end:
        raise ValueError("the types of a row do not fill their place")
    values: list[Any] = []
    for kind in types:
        if kind in (10, 11):
            raise ValueError("a type SQLite does not write")
        length = (0, 1, 2, 3, 4, 6, 8, 8, 0, 0)[kind] if kind < 10 else (kind - 12) // 2
        raw = record[data:data + length]
        if len(raw) < length:
            raise ValueError("a row that is cut")
        data += length
        if kind == 0:
            values.append(None)
        elif kind < 7:
            values.append(int.from_bytes(raw, "big", signed=True))
        elif kind == 7:
            values.append(struct.unpack(">d", raw)[0])
        elif kind < 10:
            values.append(kind - 8)
        else:
            values.append(raw if kind % 2 == 0 else raw.decode("utf-8"))
    if data != len(record):
        raise ValueError("a row with bytes left over")
    return values


def _payload(pages: list[bytes], page: bytes, at: int, length: int, table: bool) -> bytes:
    """The bytes of a row, which go on in other pages when they are many."""
    size = Record.PAGE
    most = size - 35 if table else (size - 12) * 64 // 255 - 23
    least = (size - 12) * 32 // 255 - 23
    if length <= most:
        return page[at:at + length]
    if length > len(pages) * size:
        raise ValueError("a row longer than the file")
    here = least + (length - least) % (size - 4)
    here = here if here <= most else least
    pieces = [page[at:at + here]]
    following = int.from_bytes(page[at + here:at + here + 4], "big")
    left = length - here
    while left > 0:
        if not 0 < following <= len(pages):
            raise ValueError("a row that is cut")
        more = pages[following - 1]
        following = int.from_bytes(more[:4], "big")
        pieces.append(more[4:4 + min(left, size - 4)])
        left -= size - 4
    return b"".join(pieces)


# -- what is missing -----------------------------------------------------------


def _lost_nodes(found: dict[str, dict[Any, tuple[Any, ...]]]) -> dict[int, tuple[Any, ...]]:
    """An empty row for each node that others name, in the place its neighbours leave for it.

    A lost page takes nodes that follow each other. Who their message before
    was is not written anywhere else, so it is the nearest one that fits.
    """
    nodes = {n: dict(zip(COLUMNS["node"], row)) for n, row in found["node"].items()}
    callers: dict[int, int] = {}
    types: dict[int, set[str]] = {}
    for (node, _idx), row in found["part"].items():
        types.setdefault(node, set()).add(row[2])
        if row[2] == "call" and row[4] is not None:
            callers[row[4]] = node
    depths = {node["predecessor"]: node["depth"] - 1 for node in nodes.values() if node["predecessor"] is not None}
    heads = {(json_cell(row[2]) or {}).get("head") for (space, _key), row in found["item"].items() if space == "branch"}
    named = {*depths, *callers, *types, *(id // SIDES for id in found["body"]), *heads,
             *(node["caller"] for node in nodes.values())} - {None}
    lost = sorted(named - nodes.keys())
    messages = [n for n in lost if n not in callers and n * SIDES not in found["body"]]
    before = _places(nodes, messages, depths)
    rows: dict[int, tuple[Any, ...]] = {}
    created = 0
    known = iter(sorted(nodes))
    earlier = next(known, None)
    for n in lost:
        while earlier is not None and earlier < n:
            created, earlier = max(created, nodes[earlier]["created"]), next(known, None)
        role = "code" if n not in before else "user" if types.get(n, {"text"}) <= {"text", "file"} else "llm"
        values = dict.fromkeys(COLUMNS["node"])
        values.update(n=n, id=f"lost-{n}", role=role, predecessor=before.get(n), caller=callers.get(n),
                      depth=depths.get(n, 1), created=created, ended=created, status="interrupted", changed=created,
                      attrs=dumps({"lost": True}))
        rows[n] = tuple(values.values())
    return rows


def _places(nodes: dict[int, dict[str, Any]], messages: list[int], depths: dict[int, int]) -> dict[int, int | None]:
    """The message before each lost one. ``depths`` holds what is known of them, and gets the rest."""
    at_depth: dict[int, list[int]] = {}
    kept = []
    for n in sorted(nodes):
        if nodes[n]["caller"] is None and nodes[n]["kind"] is None:
            at_depth.setdefault(nodes[n]["depth"], []).append(n)
            kept.append(n)
    before: dict[int, int | None] = {}
    # Down from a message that is there: the nearest one of the right depth, or a lost one that is nearer.
    for i in range(len(messages) - 1, -1, -1):
        n = messages[i]
        if n not in depths or depths[n] <= 1:
            continue
        there = at_depth.get(depths[n] - 1, [])
        place = bisect(there, n)
        nearest = there[place - 1] if place else None
        for m in reversed(messages[:i]):
            if nearest is not None and m < nearest:
                break
            if depths.get(m, depths[n] - 1) == depths[n] - 1:
                nearest = m
                depths[m] = depths[n] - 1
                break
        before[n] = nearest
    # What is left was at the end of a branch: it follows the message written before it.
    for i, n in enumerate(messages):
        if n in before or depths.get(n) == 1:
            before.setdefault(n, None)
            continue
        place = bisect(kept, n)
        candidates = [*kept[place - 1:place], *messages[max(0, i - 1):i]]
        nearest = before[n] = max(candidates, default=None)
        depth = 0 if nearest is None else nodes[nearest]["depth"] if nearest in nodes else depths[nearest]
        depths[n] = depth + 1
    return before


__all__ = ["DAMAGED", "Salvaged", "WORK", "repair", "salvage"]
