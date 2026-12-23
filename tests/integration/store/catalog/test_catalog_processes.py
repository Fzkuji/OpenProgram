"""The catalog and the index under several processes that write the same conversations."""
from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from openprogram.state.store.catalog import open_catalog, open_search
from openprogram.state.store.record import close_all, open_record, watch
from tests.support.conversation_catalog import beside, conversation, ids, index, rows
from tests.support.conversation_record import ROOT


class _Process:
    def __init__(self, root: Path, role: str, *arguments: object) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-m", "tests.support.catalog_worker", role, str(root), *map(str, arguments)], cwd=ROOT,
            env={**os.environ, "HOME": str(root.parent / "home"), "PYTHONPATH": str(ROOT)},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def hears(self) -> str:
        assert self.process.stdout is not None
        return self.process.stdout.readline().strip()

    def go_on(self) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write("\n")
        self.process.stdin.flush()

    def end(self) -> None:
        self.process.kill()
        self.process.communicate(timeout=60)


@pytest.fixture
def root(tmp_path: Path) -> Iterator[Path]:
    folder = tmp_path / "state" / "conversations"
    (tmp_path / "state" / "home").mkdir(parents=True)
    yield folder
    watch(folder, None)
    close_all()


def test_a_conversation_stays_in_open_while_one_of_two_writers_rests(root: Path) -> None:
    conversation(root, "shared", title="t")
    catalog = open_catalog(root)
    first, second = (_Process(root, "hold", name) for name in ("A", "B"))
    try:
        assert first.hears() == second.hears() == "writes"
        assert [id for id, _process in rows(catalog)["open"]] == ["shared", "shared"]
        first.go_on()
        assert first.hears().startswith("rests") and first.process.wait(60) == 0
        assert [id for id, _process in rows(catalog)["open"]] == ["shared"]
        assert catalog.left_open() == []        # and the other one lives, so there is nothing to settle
        second.process.kill()
        second.process.wait(60)
        assert catalog.left_open() == ["shared"]
    finally:
        first.end()
        second.end()
    record = open_record("shared", root=root)
    with record.write() as w:
        w.set(w.find("reply B"), status="interrupted")
    catalog.settled(record)
    assert catalog.left_open() == [] and rows(catalog)["open"] == []
    assert catalog.conversation("shared").status == "idle"


def test_processes_that_follow_the_same_conversation_end_with_one_truth(root: Path) -> None:
    conversation(root, "shared", title="t")
    processes = [_Process(root, "many", name, 60) for name in "AB"]
    try:
        assert [process.hears() for process in processes] == ["end", "end"]
        assert [process.process.wait(60) for process in processes] == [0, 0]
    finally:
        for process in processes:
            process.end()
    catalog, search = open_catalog(root), open_search(root)
    record = open_record("shared", root=root)
    assert rows(catalog)["open"] == [] and catalog.compare().changed == []
    assert catalog.conversation("shared").messages == 121
    assert not search.update(record) and search.due(catalog.stamps()) == []
    assert ids(search.find("wordB59").hits) == ["B59"] and len(index(search)[0]) == 121
    record.rest()
    assert beside(root) == {"record.lock", "record.sqlite"}


def test_a_process_that_just_ends_leaves_everything_at_rest(root: Path) -> None:
    process = _Process(root, "leave")
    try:
        assert process.hears() == "end" and process.process.wait(60) == 0
    finally:
        process.end()
    assert beside(root) == {"record.lock", "record.sqlite"}
    assert {path.name for path in root.parent.iterdir() if path.is_file()} == {
        "catalog.lock", "catalog.sqlite", "search.lock", "search.sqlite"}
    catalog = open_catalog(root)
    assert rows(catalog)["open"] == [] and catalog.count() == 5 and catalog.left_open() == []
    assert len(open_search(root).find("needle").hits) == 5
