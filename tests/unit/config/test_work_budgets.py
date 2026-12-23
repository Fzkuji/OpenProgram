"""What the checks of counted work refuse, and that their budget file is complete."""
from __future__ import annotations

import json

import pytest

from scripts.testing.perf import budgets, work_check
from scripts.testing.perf.page_work import PATHS as PAGE_PATHS
from scripts.testing.perf.work_paths import PATHS as WORKER_PATHS

WORK = {
    "tolerance": {"bytes_read": {"ratio": 0.1, "min": 100, "reason": "an index is read once more"}},
    "budgets": {"send": {
        "files_opened": {"most": 10, "reason": "the log", "from": {"log.py append": 6, "index.py write": 4}},
        "bytes_read": {"most": 5000, "reason": "the index", "from": {"index.py read": 5000}}}},
}


def _counted(**metrics: dict[str, int]) -> dict:
    return {"send": metrics}


def test_a_count_over_its_budget_is_named_with_both_numbers_and_what_grew_most() -> None:
    within = _counted(files_opened={"log.py append": 7, "index.py write": 3}, bytes_read={"index.py read": 5500})
    assert work_check.over_budget(WORK, within) == []

    (files, read) = work_check.over_budget(WORK, _counted(
        files_opened={"log.py append": 6, "index.py write": 4, "titles.py read": 3}, bytes_read={"index.py read": 5501}))
    assert files == ("send: files_opened is over its budget",
                     "budget 10, now 13; grew most: titles.py read: 3, was 0")
    assert read == ("send: bytes_read is over its budget",
                    "budget 5,000 (up to 5,500 passes), now 5,501; grew most: index.py read: 5,501, was 5,000")


def test_work_of_a_kind_or_on_a_path_without_a_budget_is_refused() -> None:
    assert work_check.over_budget(WORK, _counted(git_processes={"git.py run": 1})) == [
        ("send: git_processes is over its budget", "budget 0, now 1; grew most: git.py run: 1, was 0")]
    ((what, _how),) = work_check.over_budget(WORK, {"undo": {"files_opened": {"log.py": 1}}})
    assert what == "undo: no budgets for this path"


def test_what_grew_is_named_although_the_budget_keeps_only_the_largest() -> None:
    before = {name: 20 - index for index, name in enumerate("abcdef")}
    assert len(before) == work_check.KEPT
    budget = {"most": sum(before.values()) + 9, "from": before}
    small = {"g": 5, "h": 4}
    assert work_check.grew_most({**before, **small, "c": 40}, budget) == "c: 40, was 18"
    assert work_check.grew_most({**before, **small, "i": 14}, budget) == "i: 14, g: 5, h: 4 (each was at most 15)"


@pytest.mark.parametrize(("change", "refused"), [
    ({"most": 12}, "send: files_opened was raised under its old reason"),
    ({"most": 12, "reason": "the log, and the title is read"}, None),
    ({"most": 8}, None),
    ({"reason": " "}, "send: files_opened has a budget without a reason"),
    ({"reason": work_check.NO_REASON}, "send: files_opened has a budget without a reason"),
])
def test_a_budget_rises_only_with_a_new_reason(change: dict, refused: str | None) -> None:
    work = json.loads(json.dumps(WORK))
    work["budgets"]["send"]["files_opened"].update(change)
    assert [what for what, _how in work_check.raised(work, WORK)] == ([refused] if refused else [])


def test_a_tolerance_rises_only_with_a_new_reason() -> None:
    work = json.loads(json.dumps(WORK))
    work["tolerance"]["bytes_read"]["ratio"] = 0.5
    assert [what for what, _how in work_check.raised(work, WORK)] == ["tolerance: bytes_read needs a reason of its own"]
    work["tolerance"]["bytes_read"]["reason"] = "the index is read twice more"
    assert work_check.raised(work, WORK) == []


def test_of_the_modules_in_all_even_one_new_package_is_named() -> None:
    loaded = {f"library{number}": 100 - number for number in range(work_check.KEPT + 4)}
    held = work_check.updated({"tolerance": {}, "budgets": {}}, [{"warmed_up": {"modules_total": loaded}}], "all of it")
    assert held["budgets"]["warmed_up"]["modules_total"]["from"] == loaded
    [(what, numbers)] = work_check.over_budget(held, {"warmed_up": {"modules_total": {**loaded, "openprogram.new": 3}}})
    assert what == "warmed_up: modules_total is over its budget" and numbers.endswith("grew most: openprogram.new: 3, was 0")


def test_new_budgets_take_the_largest_run_and_lowered_ones_keep_their_reason() -> None:
    runs = [_counted(files_opened={"log.py append": 6}, bytes_read={"index.py read": 7000}, frames={}),
            _counted(files_opened={"log.py append": 8}, bytes_read={"index.py read": 6000}, frames={})]
    assert work_check.spread(runs) == ["send files_opened: 6..8", "send bytes_read: 6,000..7,000"]
    new = work_check.updated(WORK, runs, "two indexes")
    assert new["budgets"]["send"] == {
        "bytes_read": {"most": 7000, "least": 6000, "reason": "two indexes", "from": {"index.py read": 7000}},
        "files_opened": {"most": 8, "least": 6, "reason": "the log", "from": {"log.py append": 8}}}
    assert work_check.updated(WORK, runs[:1], None)["budgets"]["send"]["bytes_read"]["reason"] == work_check.NO_REASON
    # One run within what many showed says nothing new: lowered to it, the next run could fail.
    assert work_check.updated(new, runs[1:], None) == new
    # A count smaller than any before, beside others in the range, does not take the largest away.
    wider = work_check.updated(new, [_counted(files_opened={"log.py append": 5}), _counted(files_opened={"log.py append": 7})],
                               None)["budgets"]["send"]["files_opened"]
    assert wider == {"most": 8, "least": 5, "reason": "the log", "from": {"log.py append": 8}}
    lower = work_check.updated(new, [_counted(bytes_read={"index.py read": 500})], None)["budgets"]["send"]
    assert lower == {"bytes_read": {"most": 500, "reason": "two indexes", "from": {"index.py read": 500}}}


def test_a_path_that_was_not_counted_is_not_taken_for_a_pass() -> None:
    with pytest.raises(RuntimeError, match="did not count send"):
        work_check.main("worker", ["send"], lambda: [], [])


def test_every_path_has_budgets_with_reasons_in_the_one_file() -> None:
    work = budgets.load()["work"]
    assert set(work["budgets"]) == {*WORKER_PATHS, *PAGE_PATHS}
    assert work_check.raised(work, {}) == []
    unlisted = {metric for held in work["budgets"].values() for metric in held} - set(work["tolerance"])
    assert unlisted <= {"commits", "components", "requests", "socket_messages", "records_folded", "git_processes",
                        "other_processes", "network"}, "these are held exactly; a count that moves needs a tolerance"
