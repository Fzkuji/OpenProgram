"""A record under several processes: killed, forked, folding, deleting, and without space."""
from __future__ import annotations

import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from openprogram.state.store.record import OUTPUT, Record, close_all, copy
from openprogram.state.store.record.database import Database
from tests.support.conversation_record import ROOT, content, texts, user
from tests.support.record_processes import Process, delete_beside_users, kill_writers, new_record, visit_many

posix = pytest.mark.skipif(os.name == "nt", reason="fork, resource limits and POSIX locks")


# -- kills ---------------------------------------------------------------------


def test_two_writers_that_are_killed_lose_nothing(home: Path) -> None:
    kill_writers(home, 12)


@posix
def test_a_child_of_a_dead_writer_does_not_hold_the_lock(home: Path) -> None:
    record = new_record(home / "record")
    user(record, "a", "x")
    process = Process(home, "hold", record.folder)
    said = process.end()
    child = int(said[0].split()[1])
    try:
        began = time.monotonic()
        user(record, "b", "y")
        assert time.monotonic() - began < 5
        assert texts(record) == ["x", "y"]
    finally:
        os.kill(child, signal.SIGKILL)


@posix
def test_forked_processes_do_not_share_connections(home: Path) -> None:
    record = new_record(home / "record")
    assert Process(home, "fork_and_write", record.folder).end(100)[-1] == "codes 0 0 0"
    assert len(content(record)["node"]) == 1 + 4 * 60
    assert [node.depth for node in record.chain()] == list(range(1, 242))


# -- what the guards are for ---------------------------------------------------


def _lose_locks(record: Record) -> None:
    """Any code of a process that opens and closes the file takes all locks of the process away.

    Another process then takes itself for the last one that has it open.
    """
    with open(record.path, "rb"):
        pass


@posix
@pytest.mark.parametrize("guarded", [True, False])
def test_no_connection_removes_the_journal_when_it_closes(
        home: Path, monkeypatch: pytest.MonkeyPatch, guarded: bool) -> None:
    """Guard 1: a look from another process ends while a write is under way."""
    monkeypatch.setattr(Database, "_keeps_journal", guarded)
    record = new_record(home / "record")
    user(record, "u0", "x")
    _lose_locks(record)
    with record.write() as w:
        w.node("u1", "user")
        assert Process(home, "look_and_close", record.folder, "yes" if guarded else "no").end() == ["1"]
    seen = Process(home, "look_and_close", record.folder).end()
    assert (seen == ["2"]) is guarded


@posix
@pytest.mark.parametrize("guarded", [True, False])
def test_a_write_goes_into_the_journal_that_is_there(
        home: Path, monkeypatch: pytest.MonkeyPatch, guarded: bool) -> None:
    """Guard 2: another process has closed the record at rest and removed the journal, inside the lock."""
    monkeypatch.setattr(Database, "_checks_journal", guarded)
    record = new_record(home / "record")
    user(record, "u0", "x")
    _lose_locks(record)
    assert Process(home, "rest", record.folder).end() == ["rest True"]
    for i in range(1, 6):
        user(record, f"u{i}", "y")
    seen = Process(home, "look_and_close", record.folder).end()
    assert (seen == ["6"]) is guarded


@posix
@pytest.mark.parametrize("guarded", [True, False])
def test_the_guard_of_a_read_that_lost_its_lock(home: Path, monkeypatch: pytest.MonkeyPatch, guarded: bool) -> None:
    """Guard 3. Without its lock on ``-shm`` a read does not stop another process from folding the journal under it."""
    record = new_record(home / "record")
    with record.write(False) as w:
        for i in range(400):
            w.part(w.node(f"u{i}", "user"), "text", "a" * 400)
    if not guarded:
        monkeypatch.setattr(record, "_folds", lambda: None)
    runs = []

    def look(db: sqlite3.Connection) -> bool:
        runs.append(1)
        question = "SELECT count(*), sum(changed), sum(length(brief)) FROM node"
        before = db.execute(question).fetchone()
        if len(runs) == 1:
            with open(record.path + "-shm", "rb"):
                pass
            Process(home, "fold_under_a_reader", record.folder).end()
        return before == db.execute(question).fetchone() and db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    try:
        right = record.read(look, long=True)
    except Exception:
        right = False
    assert right is guarded
    assert len(runs) == (2 if guarded else 1)


@posix
@pytest.mark.parametrize("counted", ["twice", "once"])
def test_the_guard_of_a_read_that_began_during_a_fold(home: Path, counted: str) -> None:
    """Guard 3 again. The journal is written over after the fold, so a count before it alone would not tell."""
    record = new_record(home / "record")
    with record.write(False) as w:
        for i in range(400):
            w.part(w.node(f"u{i}", "user"), "text", "a" * 400)
    other = Process(home, "fold_as_a_read_begins", record.folder, home / "go", counted)
    other.wait_for(1)
    runs = []

    def look(db: sqlite3.Connection) -> bool:
        runs.append(1)
        db.execute("PRAGMA cache_size=1")       # it reads the pages again, as a large conversation makes it do
        question = "SELECT count(*), sum(changed), sum(length(brief)) FROM node"
        before = db.execute(question).fetchone()
        if len(runs) == 1:
            with open(record.path + "-shm", "rb"):
                pass
            (home / "go").touch()
            other.wait_for(3)
        return before == db.execute(question).fetchone() and db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    try:
        right = record.read(look, long=True)
    except Exception:
        right = False
    finally:
        other.kill()
    assert right is (counted == "twice")
    assert len(runs) == (2 if counted == "twice" else 1)


# -- copies and deletion -------------------------------------------------------


def test_a_copy_beside_a_writer_is_whole(home: Path) -> None:
    record = new_record(home / "record")
    writer = Process(home, "grow", record.folder)
    try:
        for i in range(8):
            writer.wait_for(5 * i + 5)
            known = len(writer.said())
            (home / "copy").mkdir()
            copy(record, home / "copy" / "record.sqlite")
            assert os.listdir(home / "copy") == ["record.sqlite"]
            assert len(content(Record(home / "copy"))["node"]) >= known
            close_all()
            shutil.rmtree(home / "copy")
    finally:
        writer.kill()


def test_a_conversation_deleted_under_a_writer_and_a_reader(home: Path) -> None:
    delete_beside_users(home, 3)


# -- no space ------------------------------------------------------------------


def _check_full(record: Record, said: list[str]) -> None:
    errors = [line.split(" ", 3)[1:] for line in said if line.startswith("error")]
    assert errors and {step for step, *_ in errors} == {"full"}, errors[:3]
    assert {kind for _, kind, _ in errors} <= {"OperationalError", "NotSaved"}
    assert not any("transaction" in text for *_, text in errors)       # the real one, not what followed from it
    assert [line.split()[1] for line in said if line.startswith("read")] == ["before", "full", "after"]
    acknowledged = {line.split()[1] for line in said if line.startswith("ok")}
    assert acknowledged <= {row[1] for row in content(record)["node"]}
    assert sum(id.startswith("after") for id in acknowledged) == 300


@posix
def test_no_file_may_grow(home: Path) -> None:
    record = new_record(home / "record")
    _check_full(record, Process(home, "full", record.folder, 700_000).end(100))


# -- many ----------------------------------------------------------------------


def test_a_look_at_many_conversations_leaves_nothing(home: Path) -> None:
    visit_many(home, 200)


def test_the_package_brings_nothing_along(home: Path) -> None:
    """The bulk process and the command line start with it: it depends on the platform layer only."""
    script = ("import sys, openprogram.state.store as s; before = set(sys.modules); import openprogram.state.store.record; "
              "print(sorted(m for m in set(sys.modules) - before if m.startswith('openprogram') and '.record' not in m))")
    found = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True, cwd=ROOT,
                           env={**os.environ, "HOME": str(home / "home"), "PYTHONPATH": str(ROOT)})
    assert found.stdout.strip() == "[]"


def test_a_result_written_here_is_read_there(home: Path) -> None:
    record = new_record(home / "record")
    with record.write() as w:
        w.body(w.node("c", "code"), OUTPUT, "x")
    assert Process(home, "look_and_close", record.folder).end() == ["1"]
