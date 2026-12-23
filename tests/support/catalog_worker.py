"""The other processes of ``tests/integration/store/catalog``: ``python -m tests.support.catalog_worker <role> <root>``.

Each prints a line once what it did is done, and goes on when it gets a line.
"""
from __future__ import annotations

import sys
from pathlib import Path

from openprogram.state.store.catalog import Catalog, Search, open_catalog, open_search
from openprogram.state.store.record import Record, open_record
from tests.support.conversation_record import reply, user


def say(*words: object) -> None:
    sys.stdout.write(" ".join(map(str, words)) + "\n")
    sys.stdout.flush()


def hold(root: Path, catalog: Catalog, _search: Search) -> None:
    """Begin a reply in `shared` and keep it open until told to end; then rest it."""
    catalog.attach()
    record = open_record("shared", root=root)
    node = reply(record, f"reply {sys.argv[3]}", branch=sys.argv[3])
    say("writes")
    sys.stdin.readline()
    with record.write() as w:
        w.set(node, status="done")
    say("rests", record.rest())


def many(root: Path, catalog: Catalog, search: Search) -> None:
    """Messages in `shared`, each followed by the row and the index, beside others who do the same."""
    catalog.attach()
    record: Record = open_record("shared", root=root)
    for i in range(int(sys.argv[4])):
        user(record, f"{sys.argv[3]}{i}", f"word{sys.argv[3]}{i} and more")
        catalog.update(record)
        search.update(record)
        if i % 10 == 9:
            record.rest()
    record.rest()
    say("end")


def leave(root: Path, catalog: Catalog, search: Search) -> None:
    """Write several conversations and end like any program, without closing anything."""
    catalog.attach()
    for i in range(5):
        record = open_record(f"left{i}", create=True, root=root)
        with record.write() as w:
            w.put("field", "created", 1)
        user(record, "u", f"needle {i}")
        search.update(record)
    say("end")


if __name__ == "__main__":
    folder = Path(sys.argv[2])
    {"hold": hold, "many": many, "leave": leave}[sys.argv[1]](folder, open_catalog(folder), open_search(folder))
