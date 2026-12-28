"""The long forms: every place, more runs, and conversations of 2,000 MB. For a nightly run."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from openprogram.state.store.record import Record, close_all
from tests.support.conversation_record import build
from tests.support.record_costs import LIMITS, costs_of
from tests.support.record_damage import Journal, salvage_runs, tear_fold, tear_journal, whole_record


@pytest.fixture(scope="module")
def journal(tmp_path_factory: pytest.TempPathFactory) -> Journal:
    made = Journal(tmp_path_factory.mktemp("journal") / "source")
    yield made
    close_all()


@pytest.fixture(scope="module")
def whole(tmp_path_factory: pytest.TempPathFactory) -> Path:
    made = whole_record(tmp_path_factory.mktemp("whole"))
    yield made
    close_all()


@pytest.mark.slow
@pytest.mark.timeout(1800)
def test_a_journal_torn_at_every_place_leaves_a_whole_beginning(journal: Journal, root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    tear_journal(journal, root / "torn", journal.places())


@pytest.mark.slow
@pytest.mark.timeout(600)
def test_a_fold_torn_in_many_ways_loses_nothing(journal: Journal, root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    tear_fold(journal, root / "torn", 1000)


@pytest.mark.slow
@pytest.mark.timeout(900)
@pytest.mark.parametrize("damaged", [1, 5, 20])
def test_what_damaged_pages_cost(whole: Path, root: Path, damaged: int) -> None:
    root.mkdir(parents=True, exist_ok=True)
    lost = salvage_runs(whole, root, damaged, 40)
    # There are about as many nodes as pages, so a page costs one node on average; which ones are hit is chance, and
    # changes with every line of the source, which the texts of the record are cut from: 40 single pages cost 0.5 to 1.5.
    assert lost["body"] <= 5 * damaged and lost["node"] <= (2 if damaged == 1 else 1.5 * damaged), lost


@pytest.mark.slow
@pytest.mark.timeout(3600)
def test_the_work_at_50_300_and_2000_megabytes(tmp_path: Path) -> None:
    found = []
    for megabytes in (50, 300, 2000):
        folder = tmp_path / str(megabytes)
        try:
            record = Record(folder, create=True)
            build(record, megabytes)
            record.rest()
            found.append(costs_of(folder))
        finally:
            shutil.rmtree(folder, ignore_errors=True)  # 5.9 GB when a stopped run leaves them
    for operation, (steps, statements) in LIMITS.items():
        first, *others = (costs[operation] for costs in found)
        assert first[0] <= steps and first[1] <= statements, (operation, first)
        for other in others:
            assert other[0] <= first[0] * 1.05 and other[1] <= first[1], (operation, first, other)
