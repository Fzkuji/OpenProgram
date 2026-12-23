"""Counting an edit's changed lines stays cheap in a file of repeated lines."""
from __future__ import annotations

import subprocess

import pytest

from openprogram.state.store.snapshot.checkpoint import store as module

ROWS = ["  {\n", '    "v": 1,\n', '    "w": 2\n', "  },\n"] * 7_500


@pytest.fixture
def stats(tmp_path, monkeypatch):
    """Count, and note how many line pairs the quadratic matcher was given."""
    pairs = []
    matcher = module.difflib.SequenceMatcher

    def counted(*, a, b, autojunk):
        pairs.append(len(a) * len(b))
        return matcher(a=a, b=b, autojunk=autojunk)

    monkeypatch.setattr(module.difflib, "SequenceMatcher", counted)

    def run(before, after):
        pairs.clear()
        (tmp_path / "before").write_text("".join(before))
        (tmp_path / "after").write_text("".join(after))
        value, state = module._line_stats(tmp_path / "before", tmp_path / "after")
        assert state == "available" and sum(pairs) <= module._STATS_MAX_PAIRS
        return value["added"], value["removed"]

    return run


def test_one_changed_line_is_matched_alone(stats):
    changed = [*ROWS]
    changed[15_001] = '    "v": 9,\n'
    assert stats(ROWS, changed) == (1, 1)


def test_an_inserted_repeat_and_a_removed_end(stats):
    assert stats(ROWS, ROWS + ROWS[:4]) == (4, 0)
    assert stats(ROWS, ROWS[:-3]) == (0, 3)
    assert stats([], ROWS[:4]) == (4, 0)


def _scattered():
    return [line if at % 7 else f"changed {at}\n" for at, line in enumerate(ROWS)]


def test_scattered_changes_are_counted_by_git(stats):
    count = sum(1 for at in range(len(ROWS)) if at % 7 == 0)
    assert stats(ROWS, _scattered()) == (count, count)


def test_scattered_changes_are_still_counted_without_git(stats, monkeypatch):
    def missing(*_args, **_kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", missing)
    count = sum(1 for at in range(len(ROWS)) if at % 7 == 0)
    assert stats(ROWS, _scattered()) == (count, count)
