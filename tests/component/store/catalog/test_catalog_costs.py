"""What the catalog and the index cost: CPU time where the plan names it, else work counted by SQLite itself."""
from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from openprogram.state.store.catalog import Catalog, Search
from openprogram.state.store.record import Record, close_all
from tests.support.conversation_catalog import beside, conversation, copies, counting, fields, fill, lowest
from tests.support.conversation_record import build, call, reply, result, user


@pytest.fixture
def full(root: Path, catalog: Catalog) -> Catalog:
    fill(catalog, 5000)
    catalog.rest()
    return catalog


def test_opening_and_the_first_hundred_of_5000(root: Path, full: Catalog) -> None:
    def first() -> None:
        fresh = Catalog(root)
        assert len(fresh.conversations(limit=100)) == 100
        fresh.close()
    assert lowest(first) <= 0.005
    assert lowest(lambda: full.conversations(limit=100)) <= 0.002


def test_one_changed_row_of_5000(root: Path, full: Catalog) -> None:
    record = conversation(root, "c")
    full.update(record)
    times = []
    for i in range(20):
        fields(record, title=f"t{i}")
        times.append(lowest(lambda: full.update(record), 1))
    assert min(times) <= 0.001, times


def test_the_work_of_the_list_does_not_grow_with_it(root: Path, full: Catalog) -> None:
    """The indexes answer: no scan of all rows, and no sorting."""
    count = counting(full)
    questions: dict[str, Any] = {
        "first hundred": lambda: full.conversations(limit=100),
        "of a project": lambda: full.conversations(project="p3", limit=20),
        "one": lambda: full.conversation("c00007"),
        "no change": lambda: full.changes(1 << 60),
        "left open": full.left_open}
    limits = {"first hundred": 2800, "of a project": 600, "one": 45, "no change": 25,
              "left open": 32}  # at 5 conversations as at 5000; the number differs by version of SQLite
    for name, ask in questions.items():
        ask()
        steps, _statements = count(ask)
        assert steps <= limits[name], (name, steps)


def test_the_row_of_a_goal_that_runs_for_days(root: Path, catalog: Catalog) -> None:
    """Its line is what a person asked thousands of messages ago: these are walked, not read."""
    record = conversation(root, "c", "do it all")
    with record.write(False) as w:
        node = w.head("main")
        for i in range(2000):
            node = w.node(f"n{i}", "user" if i % 2 else "llm", predecessor=node, status="done",
                          attrs={"display": "runtime"} if i % 2 else None)
        w.advance("main", node)
    count = counting(record)
    _steps, statements = count(lambda: catalog.update(record))
    row = catalog.conversation("c")
    assert row is not None and (row.preview, row.messages) == ("do it all", 2001)
    assert statements <= 40, statements


@pytest.fixture(scope="module")
def sizes(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """The same conversation at 6 and at 36 MB of text, both indexed."""
    root = tmp_path_factory.mktemp("sizes")
    for megabytes in (6, 36):
        folder = root / str(megabytes) / "conversations"
        record = Record(folder / "c", create=True)
        total = build(record, megabytes)
        record.rest()
        for store in (Search(folder), Catalog(folder)):
            store.update(record)
            store.rest()
        (root / f"{megabytes}.total").write_text(str(total), encoding="ascii")
    yield root
    close_all()


def test_what_follows_one_message_does_not_grow_with_the_conversation(sizes: Path) -> None:
    """Only the changed nodes are read, whatever is in the conversation or in the index already."""
    found = []
    for name in ("6", "36"):
        root = sizes / name / "conversations"
        record, catalog, search = Record(root / "c"), Catalog(root), Search(root)
        stores = {"record": counting(record), "catalog": counting(catalog), "search": counting(search)}
        user(record, "warm", "x")
        catalog.update(record)
        search.update(record)
        node = reply(record, "answer")
        for i in range(3):
            result(record, call(record, node, f"new{i}", {"command": "ls"}), "one two three")
        costs = {}
        for what, use in (("catalog", lambda: catalog.update(record)), ("search", lambda: search.update(record))):
            for whose in ("record", what):
                fields(record, title=f"{name}{what}{whose}")
                catalog.update(record)
                user(record, f"{what}{whose}", "what is this?")
                costs[what, whose] = stores[whose](use)[0]
        costs["search", "nothing new"] = stores["record"](lambda: search.update(record))[0]
        found.append(costs)
        for store in (record, catalog, search):
            store.rest()
    small, large = found
    limits = {("catalog", "record"): 650, ("catalog", "catalog"): 270, ("search", "record"): 900,
              ("search", "search"): 300, ("search", "nothing new"): 125}
    for step, limit in limits.items():
        assert small[step] <= limit and large[step] <= small[step] * 1.1 + 20, (step, small[step], large[step])


def test_the_size_of_the_index(sizes: Path) -> None:
    """No text is stored: the plan allows a fifth of it."""
    for name in ("6", "36"):
        total = int((sizes / f"{name}.total").read_text(encoding="ascii"))
        size = os.path.getsize(sizes / name / "search.sqlite")
        assert size <= 0.2 * total, size / total


def test_a_reply_that_grows_is_indexed_once(root: Path, search: Search) -> None:
    """Each update reads the parts that came since; before, every one read the whole reply."""
    record = conversation(root, "c")
    node = reply(record, "a")
    count = counting(record)
    record.screen()
    costs = []
    for i in range(300):
        with record.write(False) as w:
            w.part(node, "text", f"part{i} of the answer")
        costs.append(count(lambda: search.update(record))[0])
    assert max(costs[1:]) <= min(costs[1:]) * 1.1 + 20, (min(costs), max(costs))
    assert len(search.find("part299").hits) == 1


def test_a_comparison_leaves_no_file_beside_a_record(root: Path, catalog: Catalog) -> None:
    compare(root, catalog, 300)


def test_the_work_of_a_comparison_for_each_conversation(root: Path, catalog: Catalog,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """CPU seconds depend on the load and on the kind of core, these counts do not."""
    counts = [0, 0]
    connect = sqlite3.connect

    def step() -> int:
        counts[0] += 1
        return 0

    def statement(_sql: str) -> None:
        counts[1] += 1

    def counted(*arguments: Any, **named: Any) -> sqlite3.Connection:
        connection = connect(*arguments, **named)
        connection.set_progress_handler(step, 1)
        connection.set_trace_callback(statement)
        return connection

    catalog.close()
    monkeypatch.setattr(sqlite3, "connect", counted)
    each: list[list[float]] = []
    for number, folder in ((50, root), (400, root.parent / "more" / "conversations")):
        folder.mkdir(parents=True, exist_ok=True)
        copies(folder, number)
        listed = Catalog(folder)
        listed.count()
        for changed in (number, 0):
            counts[:] = 0, 0
            assert len(listed.compare().changed) == changed
            each.append([count / number for count in counts])
        listed.close()
    few, few_same, many, many_same = each
    assert many[0] <= 1000 and many[1] <= 30, each
    assert many_same[0] <= 850 and many_same[1] <= 20, each
    assert many[0] <= few[0] * 1.1 and many_same[0] <= few_same[0] * 1.1, each


@pytest.mark.slow
@pytest.mark.much_disk
@pytest.mark.timeout(1200)
def test_a_comparison_of_ten_thousand_conversations(root: Path, catalog: Catalog) -> None:
    compare(root, catalog, 10_000)


def opened_alone(root: Path) -> float:
    """CPU seconds to open the two files of each conversation and ask SQLite one question."""
    began = time.process_time()
    for folder in root.iterdir():
        os.close(os.open(folder / "record.lock", os.O_RDWR))
        connection = sqlite3.connect(f"{(folder / 'record.sqlite').as_uri()}?mode=ro&immutable=1", uri=True)
        connection.execute("SELECT max(changed) FROM node").fetchone()
        connection.close()
    return time.process_time() - began


def compare(root: Path, catalog: Catalog, count: int) -> None:
    copies(root, count)
    for changed in (count, 0):
        began = time.process_time()
        compared = catalog.compare()
        used = time.process_time() - began
        assert (compared.looked, len(compared.changed)) == (count, changed)
        limit = 0.001 * count + 0.05
        if used > limit:
            # A second of a busy machine, or of a slow core, does less work: compared with opening the same files now.
            # Windows also charges the process for the filters every opened file passes. The test above counts the work.
            limit = (10 if changed else 5) * opened_alone(root) + 0.05
        assert used <= limit, used
    assert beside(root) == {"record.lock", "record.sqlite"}
