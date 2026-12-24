"""What the operations of ``SessionStore`` cost, counted by SQLite itself and by the nodes that are made.

None of it may depend on how long the conversation is: a client that opens it, a
turn that is prepared, a message, a call and a piece of text cost the same in one
of 6 MB, of 36 MB and, in the slow form, of 2,000 MB. The limits are those of
docs/reference/design/runtime/session/storage.html.
"""
from __future__ import annotations

import shutil
import time
import tracemalloc
from pathlib import Path

import pytest

from tests.support.store_costs import LIMITS, SID, costs_of, long_conversation, opened, prepared


def _within(costs: list[dict[str, tuple[int, int, int]]]) -> None:
    for operation, limits in LIMITS.items():
        first, *longer = (found[operation] for found in costs)
        assert all(cost <= limit for cost, limit in zip(first, limits, strict=True)), (operation, first, limits)
        for cost in longer:
            assert cost[0] <= first[0] * 1.1 and cost[1] <= first[1] * 1.05 and cost[2] <= first[2], (operation, first, cost)


def test_no_operation_costs_more_in_a_longer_conversation(tmp_path: Path) -> None:
    costs = []
    for megabytes in (6, 36):
        root = long_conversation(tmp_path / str(megabytes), megabytes)
        with pytest.MonkeyPatch.context() as patch:
            costs.append(costs_of(root, patch))
    _within(costs)


@pytest.mark.slow
@pytest.mark.timeout(3600)
def test_the_work_at_50_300_and_2000_megabytes(tmp_path: Path) -> None:
    costs = []
    for megabytes in (50, 300, 2000):
        folder = tmp_path / str(megabytes)
        try:
            root = long_conversation(folder, megabytes)
            with pytest.MonkeyPatch.context() as patch:
                costs.append(costs_of(root, patch))
        finally:
            shutil.rmtree(folder, ignore_errors=True)
    _within(costs)


@pytest.mark.slow
@pytest.mark.timeout(900)
def test_the_last_screen_and_a_turn_of_300_megabytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = long_conversation(tmp_path / "store", 300)
    with opened(root, monkeypatch) as store:
        for use, milliseconds in ((lambda: store.screen(SID, items=60), 15), (lambda: prepared(store), 100)):
            use()
            taken = []
            for _ in range(5):
                started = time.process_time()
                use()
                taken.append((time.process_time() - started) * 1000)
            assert min(taken) <= milliseconds, taken
            tracemalloc.start()
            try:
                use()
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            assert peak <= 10_000_000, peak
