"""Line ownership for the execution records, shared by reading and writing.

Selection compares the functions of every file changed since a recording, even
when a developer edits only one test. Both this check and recording a run need
line ranges and digests but no syntax trees. Keep these small facts under the
exact text and parser version in the same local database as the records.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
import hashlib
import json
import sqlite3
from typing import NamedTuple
import zlib

from scripts.testing import file_facts, source_units


class Function(NamedTuple):
    name: str
    first: int
    last: int
    digest: str
    imported: str


@dataclass
class Index:
    units: dict[str, Function]
    statements: list

    @classmethod
    def read(cls, text: str) -> Index | None:
        try:
            source = source_units.Source(text)
        except (SyntaxError, ValueError, RecursionError):
            return None
        return cls(
            {u.name: Function(u.name, u.first, u.last, u.digest, u.owner.partition(".")[0] or u.plain)
             for u in source.units.values()},
            [[s.first, s.last, s.owner.partition(".")[0] if s.owner else ",".join(sorted(set(s.binds)))]
             for s in source.statements],
        )

    @cached_property
    def at(self) -> dict[int, Function]:
        return {line: unit for unit in self.units.values() for line in range(unit.first, unit.last + 1)}

    def imported(self, line: int) -> str:
        if unit := self.at.get(line):
            return unit.imported
        return next((names for first, last, names in self.statements if first <= line <= last), "")


class Store:
    """Batch new entries in the caller's transaction. Failure to decode one is a cache miss."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.reader = file_facts.reader_version(source_units.__file__, __file__)
        self.pending: dict[str, bytes] = {}

    def index(self, text: str) -> Index | None:
        key = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
        row = self.db.execute("select data from line_index where blob = ? and reader = ?", (key, self.reader)).fetchone()
        if row:
            try:
                entries, statements = json.loads(zlib.decompress(row[0]))
                return Index({unit.name: unit for unit in map(Function._make, entries)}, statements)
            except (zlib.error, ValueError, TypeError, RecursionError):
                pass
        found = Index.read(text)
        if found is not None:
            data = json.dumps([list(found.units.values()), found.statements], separators=(",", ":"))
            self.pending[key] = zlib.compress(data.encode(), 1)
        return found

    def save(self, limit: int) -> None:
        if self.pending:
            self.db.executemany("insert or replace into line_index values (?, ?, ?)",
                                ((key, self.reader, data) for key, data in self.pending.items()))
            self.db.execute("delete from line_index where rowid <= (select max(rowid) from line_index) - ?", (limit,))
            self.pending.clear()
