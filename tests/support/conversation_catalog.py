"""Conversations under a catalog and a search index, for the tests of ``openprogram.state.store.catalog``."""
from __future__ import annotations

import os
import random
import shutil
import sqlite3
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from openprogram.state.store.catalog import Catalog, Search
from openprogram.state.store.catalog.catalog import COLUMNS, RULE
from openprogram.state.store.record import Record, open_record
from openprogram.state.store.record.packing import dumps
from tests.support.conversation_record import user


def conversation(root: Path, id: str, text: str = "x", **fields: Any) -> Record:
    """A conversation with one message, at rest."""
    record = open_record(id, create=True, root=root)
    with record.write(False) as w:
        for name, value in {"created": 1000, **fields}.items():
            w.put("field", name, value)
    user(record, "u1", text)
    record.rest()
    return record


def fields(record: Record, **values: Any) -> None:
    with record.write(False) as w:
        for name, value in values.items():
            w.put("field", name, value)


def fill(catalog: Catalog, count: int) -> None:
    """Rows as a comparison would write them, without the conversations."""
    chance = random.Random(3)
    names = ("listed", "changed")
    with catalog.write(False) as w:
        for i in range(count):
            row = (f"c{i:05}", f"p{i % 40}", "main", None, f"Title {i} of a conversation", "What does this do? " * 5, 1000 + i,
                   1000 + chance.randrange(10**6), int(i % 7 == 0), 0, 0, "idle", 40, dumps({"group": "x"}), 50_000, i, RULE)
            w.sql(f"INSERT INTO conversation({','.join((*COLUMNS, *names))}) VALUES({','.join('?' * (len(COLUMNS) + 2))})",
                  (*row, 1, w.stamp))


def rows(catalog: Catalog) -> dict[str, list[tuple[Any, ...]]]:
    """Everything the records say, without what only this file knows: when a row was written."""
    queries = {
        "conversation": f"SELECT {','.join(COLUMNS)}, listed FROM conversation WHERE gone=0 ORDER BY id",
        "execution": "SELECT id, conversation FROM execution ORDER BY id",
        "source": "SELECT key, conversation, fate FROM source WHERE fate<>'left_out' ORDER BY key",
        "project": "SELECT id, facts FROM project ORDER BY id",
        "open": "SELECT conversation, process FROM open ORDER BY 1, 2"}
    return catalog.ask(lambda db: {table: db.execute(query).fetchall() for table, query in queries.items()})


def index(search: Search) -> tuple[list[Any], ...]:
    """What the search index holds, without the numbers it gave: pieces, and in how many rows each word is."""
    return search.ask(lambda db: (
        db.execute("SELECT c.id, p.node, p.part, p.created, p.called FROM piece p JOIN conversation c "
                   "ON c.number=p.conversation ORDER BY 1, 2, 3").fetchall(),
        db.execute("SELECT * FROM said_words").fetchall(), db.execute("SELECT * FROM ran_words").fetchall()))


def everything(root: Path) -> bytes:
    """Every byte of the two files and what lies beside them."""
    return b"".join(path.read_bytes() for path in sorted(root.parent.iterdir()) if path.is_file())


def lowest(use: Callable[[], Any], runs: int = 5) -> float:
    """CPU seconds of the quickest run."""
    found = []
    for _ in range(runs):
        began = time.process_time()
        use()
        found.append(time.process_time() - began)
    return min(found)


def copies(root: Path, count: int) -> None:
    """``count`` conversations at rest."""
    seed = Record(root.parent / "seed", create=True)
    fields(seed, created=1000, title="A title")
    user(seed, "u1", "What is this?")
    seed.rest()
    for i in range(count):
        shutil.copytree(seed.folder, root / f"c{i}")


def beside(root: Path) -> set[str]:
    """The names of the files in the folders of the conversations."""
    return {name for folder in root.iterdir() if folder.name[0] != "." for name in os.listdir(folder)}


def counting(database: Any) -> Callable[[Callable[[], Any]], tuple[int, int]]:
    """Count the steps of the virtual machine and the statements of every connection the object opens from now on."""
    counts = [0, 0]
    connect = database._connect
    database.close()

    def counted(mode: str) -> sqlite3.Connection:
        connection = connect(mode)

        def step() -> int:
            counts[0] += 1
            return 0

        def statement(_text: str) -> None:
            counts[1] += 1
        connection.set_progress_handler(step, 1)
        connection.set_trace_callback(statement)
        return connection
    database._connect = counted

    def count(use: Callable[[], Any]) -> tuple[int, int]:
        counts[:] = 0, 0
        use()
        return counts[0], counts[1]
    return count


def ids(hits: Iterable[Any]) -> list[str]:
    return [hit.id for hit in hits]
