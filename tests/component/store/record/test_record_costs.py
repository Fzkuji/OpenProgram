"""What each operation costs, counted by SQLite itself: steps of its virtual machine, and statements.

The numbers do not depend on the machine or its load, and must not depend on
the length of the conversation. The limits are those of section "Automatic
checks" of the design page.
"""
from __future__ import annotations

import os
import tracemalloc
from collections.abc import Iterator
from pathlib import Path

import pytest

from openprogram.state.store.record import OUTPUT, Record, close_all, purge
from tests.support.conversation_record import build, call, reply, result
from tests.support.record_costs import LIMITS, Counted, costs_of, delta


@pytest.fixture(scope="module")
def sizes(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """The same conversation at 6 and at 36 MB of text, both with replies of 1,200 calls."""
    root = tmp_path_factory.mktemp("sizes")
    for megabytes in (6, 36):
        record = Record(root / str(megabytes), create=True)
        total = build(record, megabytes)
        record.rest()
        (root / f"{megabytes}.total").write_text(str(total), encoding="ascii")
    yield root
    close_all()


@pytest.fixture(scope="module")
def costs(sizes: Path) -> list[dict[str, tuple[int, int]]]:
    return [costs_of(sizes / name) for name in ("6", "36")]


@pytest.mark.parametrize("operation", LIMITS)
def test_the_work_of_an_operation(costs: list[dict[str, tuple[int, int]]], operation: str) -> None:
    small, large = (found[operation] for found in costs)
    steps, statements = LIMITS[operation]
    assert small[0] <= steps and small[1] <= statements, small
    assert large[0] <= small[0] * 1.05 and large[1] <= small[1], (small, large)


def test_a_purge_costs_what_it_removes(sizes: Path) -> None:
    """Its transaction does not grow with the conversation; only the unused parts of all pages are overwritten, in pieces."""
    steps = []
    for name in ("6", "36"):
        record = Counted(sizes / name)
        with record.write(False) as w:
            node = w.node("p", "llm", status="running")
        for i in range(10):
            result(record, call(record, node, f"p{i}", {"command": "ls"}), "x" * 3000)
        steps.append(record.count(lambda: purge(record, ["p"]))[0])
        record.rest()
    pieces = (sizes / "36" / "record.sqlite").stat().st_size // (Record.PAGE * 4096)
    assert steps[1] <= steps[0] * 1.05 + 250 * pieces, steps


def test_the_size_of_the_file(sizes: Path) -> None:
    total = int((sizes / "36.total").read_text(encoding="ascii"))
    size = (sizes / "36" / "record.sqlite").stat().st_size
    assert size <= 0.65 * total, size / total


def _journal(record: Record) -> int:
    return os.path.getsize(record._journal)


def test_what_the_journal_gets(record: Record) -> None:
    node = reply(record, "a")
    with record.write(False) as w:
        idx = w.open_part(node, "text")
    before = _journal(record)
    for frame in range(200):
        delta(record, node, idx, frame, "y" * 100)
    per_delta = (_journal(record) - before) / 200
    before = _journal(record)
    for i in range(20):
        number = call(record, node, f"c{i}", {"command": "make"})
        with record.write(False) as w:
            w.body(number, OUTPUT, "x = compute(1)\n" * 40)
            w.set(number, status="done")
    per_call = (_journal(record) - before) / 20
    assert per_delta <= 5_000 and per_call <= 40_000, (per_delta, per_call)


def test_the_memory_of_a_screen(sizes: Path) -> None:
    record = Record(sizes / "36")
    record.structure()
    tracemalloc.start()
    try:
        record.screen()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
        record.rest()
    assert peak < 5_000_000


def test_a_request_is_read_message_by_message(sizes: Path) -> None:
    """The memory it needs is that of its longest reply, not of the conversation."""
    peaks = []
    for name in ("6", "36"):
        record = Record(sizes / name)
        tracemalloc.start()
        try:
            for _message in record.request():
                pass
            peaks.append(tracemalloc.get_traced_memory()[1])
        finally:
            tracemalloc.stop()
            record.rest()
    assert peaks[1] <= 2 * peaks[0], peaks
