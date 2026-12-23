"""The operating system's part of file changes, and the hub on top of it.

A busy system tells of a change seconds later, or never. So the tests of a
source write again and again until they are told, and those of the hub leave
it the time to look itself; what our code does with a notice is asked in
``tests/unit/host/test_file_events.py``.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time

import pytest

from openprogram.host._platform import changes, file_events
from openprogram.host._platform.file_event_sources import Batch, FSEvents, Source, Watchfiles, for_this_platform
from tests.support.waiting import wait_until

#: How often the hub of these tests asks whether notices arrive, and looks for lost ones; a
#: minute each time would not fit into the time limit of a test that waits for several.
PROBE_SECONDS = 5.0
TOLD_SECONDS = 35.0


@pytest.fixture(params=["here", "watchfiles"])
def source(request):
    if request.param == "watchfiles" and sys.platform != "darwin":
        pytest.skip("the source of this system already")
    source = for_this_platform() if request.param == "here" else Watchfiles()
    source.begin()
    yield source
    source.close()
    source.forget_probes()


@pytest.fixture
def watching(monkeypatch):
    monkeypatch.setattr(file_events, "_watched", [])
    monkeypatch.setattr(file_events, "PROBE_SECONDS", PROBE_SECONDS)
    yield file_events.start()
    file_events.stop()


def _told_of(source: Source, write, enough) -> Batch:
    """``write(n)`` again and again until what was told is ``enough``."""
    seen = Batch()
    until = time.monotonic() + TOLD_SECONDS
    for number in range(1, 10_000):
        write(number)
        batch = source.wait(0.5)
        seen.paths += batch.paths
        seen.probes += batch.probes
        seen.unsettled |= batch.unsettled
        if enough(seen) or time.monotonic() > until:
            break
    return seen


def test_the_system_tells_of_a_file_in_a_tree_and_of_the_probe(tmp_path, source):
    root = os.path.realpath(tmp_path)
    tree = os.path.join(root, "tree")
    inside = os.path.join(tree, "a", "b")
    os.makedirs(inside)
    placed = source.place({root}, {tree}, False)
    assert placed.replaced and not placed.refused

    def write(number):
        with open(os.path.join(inside, f"f{number}"), "wb"):
            pass
        source.probe(number)

    def in_tree(seen):
        return [path for path in seen.paths if path.startswith(os.path.join(inside, "f"))]

    seen = _told_of(source, write, lambda seen: in_tree(seen) and seen.probes)
    assert in_tree(seen) and seen.probes
    assert not any(source.probes in path for path in seen.paths)


def test_a_folder_that_did_not_exist_is_told_of_once_it_does(tmp_path, source):
    later = os.path.join(os.path.realpath(tmp_path), "not", "there")
    source.place({later}, set(), False)

    def write(number):
        os.makedirs(later, exist_ok=True)
        with open(os.path.join(later, f"f{number}"), "wb"):
            pass

    def found(seen):
        if seen.unsettled:  # the folder watched so far was the nearest one that exists
            seen.unsettled = False
            source.place({later}, set(), False)
        return any(path.startswith(os.path.join(later, "f")) for path in seen.paths)

    assert found(_told_of(source, write, found))
    if isinstance(source, FSEvents):
        assert source.made == 1


def test_a_change_in_a_tree_and_in_a_folder_made_later_reaches_its_topic(tmp_path, watching):
    root, later = tmp_path / "skills", tmp_path / "a" / "b"
    (root / "x").mkdir(parents=True)
    changes.watch(root, "tree", recursive=True)
    changes.watch(later, "later")
    with changes.listen("tree") as tree, changes.listen("later") as made:
        (root / "x" / "SKILL.md").write_text("x", encoding="utf-8")
        assert tree.wait(TOLD_SECONDS) == {"tree"}
        later.mkdir(parents=True)
        assert made.wait(TOLD_SECONDS) == {"later"}
        (later / "f").write_text("x", encoding="utf-8")
        assert made.wait(TOLD_SECONDS) == {"later"}


def test_reading_a_database_wakes_no_one_and_writing_it_does(tmp_path, watching):
    path = tmp_path / "records.db"

    def run(sql):
        db = sqlite3.connect(path)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            with db:
                return db.execute(sql).fetchall()
        finally:
            db.close()

    run("CREATE TABLE t (x)")
    changes.watch_database(path, "records")
    changes.watch(tmp_path, "control", names={"after"})
    with changes.listen("records") as records, changes.listen("control") as control:
        run("SELECT * FROM t")
        # What came before the control file is told before it, or with it.
        (tmp_path / "after").write_text("x", encoding="utf-8")
        assert control.wait(TOLD_SECONDS) == {"control"}
        assert records.wait(0) == set()
        run("INSERT INTO t VALUES (1)")
        assert records.wait(TOLD_SECONDS) == {"records"}


def test_registrations_from_many_threads_ask_the_system_a_few_times(tmp_path, watching):
    # 160 folders made 12,880 streams when each registration started every watcher again.
    took = []

    def register(index):
        for step in range(20):
            folder = tmp_path / f"t{index}-{step}"
            folder.mkdir()
            began = time.thread_time()
            changes.watch(folder, f"topic-{index}", recursive=bool(step % 2))
            took.append(time.thread_time() - began)

    began = time.monotonic()
    workers = [threading.Thread(target=register, args=(index,)) for index in range(8)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    registering = time.monotonic() - began
    assert wait_until(lambda: all(entry.placed for entry in file_events._watched))
    assert len(file_events._watched) == 160
    allowed = 2 + registering / file_events.SETTLE_SECONDS
    if sys.platform != "darwin":
        allowed = 80 + 2 * allowed  # one watcher per tree, and one for all folders per request
    assert watching.source.made <= allowed
    assert sorted(took)[len(took) // 2] < 0.002, "a registration is a few looks at its folder"
