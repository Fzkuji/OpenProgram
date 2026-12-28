"""The file under a record: locks, connections, folds, flushes and errors, inside one process."""
from __future__ import annotations

import contextlib
import errno
import os
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from openprogram.state.store.record import Busy, Deleted, NotSaved, Record, close_all, open_record, removal, visit, watch
from openprogram.state.store.record import database as database_module
from openprogram.state.store.record.database import flush_file
from tests.support.conversation_record import content, raw, reply, texts, user


class _Failing:
    """A connection whose next statement of one kind fails."""

    def __init__(self, connection: sqlite3.Connection, statement: str) -> None:
        self._connection, self._statement = connection, statement

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def execute(self, statement: str, *values: Any) -> sqlite3.Cursor:
        if self._statement and statement == self._statement:
            self._statement = ""
            raise sqlite3.OperationalError("disk I/O error (simulated)")
        return self._connection.execute(statement, *values)


@contextlib.contextmanager
def _open_read(record: Record) -> Iterator[sqlite3.Connection]:
    """A reader that does not end: another program, or a read that takes too long."""
    connection = sqlite3.connect(record.path, isolation_level=None)
    try:
        connection.execute("BEGIN")
        connection.execute("SELECT count(*) FROM node").fetchone()
        yield connection
    finally:
        connection.close()


def test_a_write_is_there_whole_or_not_at_all(record: Record) -> None:
    before = content(record)
    with pytest.raises(ValueError, match="mine"):
        with record.write() as w:
            w.advance("main", w.node("u", "user"))
            raise ValueError("mine")
    assert content(record) == before
    with pytest.raises(RuntimeError, match="over"):
        w.put("field", "title", "late")
    user(record, "u", "now")
    assert texts(record) == ["now"]


def test_the_write_after_a_failed_commit_works(record: Record) -> None:
    user(record, "a", "one")
    record._writer_connection = _Failing(record._writer(), "COMMIT")  # type: ignore[assignment]
    with pytest.raises(sqlite3.OperationalError, match="simulated"):
        user(record, "b", "two")
    user(record, "c", "three")
    assert texts(record) == ["one", "three"]


def test_a_connection_that_cannot_roll_back_is_replaced(record: Record) -> None:
    user(record, "a", "one")
    failing = record._writer_connection = _Failing(record._writer(), "ROLLBACK")  # type: ignore[assignment]
    with pytest.raises(ValueError, match="mine"):
        with record.write() as w:
            w.node("b", "user")
            raise ValueError("mine")
    assert record._writer_connection is not failing
    user(record, "c", "three")
    assert texts(record) == ["one", "three"]


def test_a_full_disk_is_named_and_the_next_write_works(record: Record) -> None:
    node = reply(record, "a")
    pages = record._writer().execute("PRAGMA page_count").fetchone()[0]
    record._writer().execute(f"PRAGMA max_page_count={pages + 3}")
    with pytest.raises(sqlite3.OperationalError, match="full"):
        with record.write() as w:
            w.body(node, 0, os.urandom(20_000).hex())
    assert not record._writer().in_transaction
    record._writer().execute("PRAGMA max_page_count=1000000")
    with record.write() as w:
        w.body(node, 0, "fits")
    found = record.node("a")
    assert found is not None and found.input == "fits"


def test_a_write_inside_a_write_is_refused(record: Record) -> None:
    with record.write(False) as w:
        w.put("field", "title", "outer")
        with pytest.raises(RuntimeError, match="inside"):
            with record.write():
                pass
    assert record.item("field", "title") == "outer"


def test_the_stamp_rises_while_the_clock_goes_back(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    from openprogram.state.store.record import record as record_module
    real = record_module.now
    user(record, "a", "x")
    seen = record.changes(0).stamp
    monkeypatch.setattr(record_module, "now", lambda: real() - 365 * 86_400_000)
    user(record, "b", "y")
    user(record, "c", "z")
    changes = record.changes(seen)
    assert [node.id for node in changes.nodes] == ["b", "c"]
    assert changes.stamp == seen + 2


# -- readers and folds ---------------------------------------------------------


def test_nobody_waits_for_a_reader_that_stays(record: Record) -> None:
    """In the first prototype each writer waited 10 s beside one open read."""
    record.LONGEST_JOURNAL = 200_000
    for i in range(20):
        user(record, f"u{i}", "x")
    waits = []
    with _open_read(record):
        for i in range(150):
            began = time.perf_counter()
            user(record, f"v{i}", os.urandom(1000).hex())
            waits.append(time.perf_counter() - began)
        assert os.path.getsize(record._journal) > record.LONGEST_JOURNAL     # it could not be emptied
        began = time.perf_counter()
        assert record.rest() is False
        assert time.perf_counter() - began < 1
    assert sorted(waits)[len(waits) // 2] < 0.1
    assert record.rest() is True
    assert sorted(os.listdir(record.folder)) == ["record.lock", "record.sqlite"]


def test_a_pure_read_rest_skips_writer_and_fold(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pure read leaves a 0-byte -wal file; resting it must close readers without opening a writer or folding."""
    user(record, "u", "x")
    assert record.rest() is True
    assert sorted(os.listdir(record.folder)) == ["record.lock", "record.sqlite"]

    assert record.read(lambda db: db.execute("SELECT count(*) FROM node").fetchone()[0]) == 1
    assert record._writer_connection is None
    assert len(record._readers) == 1
    assert os.path.exists(record._journal) and os.path.getsize(record._journal) == 0

    folds_before = record._folds()
    called: list[str] = []
    real_writer, real_fold, real_count = record._writer, record._fold, record._count_fold
    monkeypatch.setattr(record, "_writer", lambda: called.append("writer") or real_writer())
    monkeypatch.setattr(record, "_fold", lambda mode: called.append(f"fold:{mode}") or real_fold(mode))
    monkeypatch.setattr(record, "_count_fold", lambda: called.append("count") or real_count())

    # Without an external reader, closing the last reader with NO_CKPT_ON_CLOSE=False unlinks the empty
    # -wal/-shm files directly without opening a writer, running PRAGMAs, or bumping the fold count.
    assert record.rest() is True
    assert called == []
    assert record._folds() == folds_before
    assert record._readers == [] and record._writer_connection is None and record._gate is None
    assert sorted(os.listdir(record.folder)) == ["record.lock", "record.sqlite"]

    # Even with an external concurrent reader open, an empty journal needs no checkpoint or fold count bump.
    assert record.read(lambda db: db.execute("SELECT count(*) FROM node").fetchone()[0]) == 1
    assert os.path.exists(record._journal) and os.path.getsize(record._journal) == 0
    with _open_read(record):
        assert record.rest() is True
    assert called == []
    assert record._folds() == folds_before
    assert record._readers == [] and record._writer_connection is None and record._gate is None

    # A non-empty journal written by another handle still opens a writer, folds, and removes the journal.
    other = Record(record.folder)
    user(other, "v", "y")
    other.close()
    assert os.path.getsize(record._journal) > 0
    assert record.rest() is True
    assert "writer" in called and "fold:TRUNCATE" in called and "count" in called
    assert sorted(os.listdir(record.folder)) == ["record.lock", "record.sqlite"]

    # An unsure flush state still forces a fold even if the journal is empty.
    called.clear()
    record._unsure = True
    assert record.rest() is True
    assert "writer" in called and "fold:TRUNCATE" in called
    assert record._unsure is False


def test_a_fold_that_a_reader_holds_up_is_not_tried_at_each_write(record: Record) -> None:
    record.LONGEST_JOURNAL = record._fold_from = 100_000
    folds = []
    real = record._fold
    record._fold = lambda mode: folds.append(mode) or real(mode)  # type: ignore[method-assign,func-returns-value]
    user(record, "u", "x")
    with _open_read(record):
        for i in range(200):
            user(record, f"v{i}", os.urandom(500).hex())
        size = os.path.getsize(record._journal)
    assert size > 1_000_000
    assert 2 <= len(folds) <= size / (record.LONGEST_JOURNAL / 4) + 1


def test_the_journal_is_folded_when_it_is_long(record: Record) -> None:
    """Its length has a limit, however much is written."""
    record.LONGEST_JOURNAL = record._fold_from = 200_000
    longest = 0
    for i in range(300):
        user(record, f"u{i}", os.urandom(1000).hex())
        longest = max(longest, os.path.getsize(record._journal))
    assert longest < 2 * record.LONGEST_JOURNAL
    assert len(texts(record)) == 300


def test_a_failed_fold_does_not_fail_the_write(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    record.LONGEST_JOURNAL = record._fold_from = 1

    def full(mode: str) -> Any:
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(record, "_fold", full)
    user(record, "u", "x", durable=True)
    monkeypatch.undo()
    assert texts(record) == ["x"]


def test_writes_and_closes_at_the_same_time(record: Record) -> None:
    """In the first prototype most of these writes failed with a closed lock file."""
    errors: Counter[str] = Counter()
    done = threading.Event()

    def write(name: str) -> None:
        for i in range(150):
            try:
                user(record, f"{name}{i}", "x")
            except Exception as error:
                errors[repr(error)] += 1

    def close() -> None:
        while not done.is_set():
            try:
                record.rest()
            except Exception as error:
                errors[repr(error)] += 1
            done.wait(0.0005)

    def read() -> None:
        while not done.is_set():
            try:
                record.screen()
            except Exception as error:
                errors[repr(error)] += 1

    writers = [threading.Thread(target=write, args=(name,)) for name in "ab"]
    others = [threading.Thread(target=close), threading.Thread(target=read)]
    for thread in writers + others:
        thread.start()
    for thread in writers:
        thread.join()
    done.set()
    for thread in others:
        thread.join()
    assert not errors
    assert len(texts(record)) == 300


def test_a_read_that_a_fold_disturbed_runs_again(record: Record) -> None:
    user(record, "u", "x")
    runs = []

    def look(db: sqlite3.Connection) -> int:
        runs.append(1)
        if len(runs) == 1:
            with record._locked():
                record._writer()
                record._fold("PASSIVE")
        return db.execute("SELECT count(*) FROM node").fetchone()[0]
    assert record.read(look) == 1
    assert len(runs) == 2


def test_a_read_that_is_disturbed_each_time_ends_inside_the_lock(record: Record) -> None:
    user(record, "u", "x")
    other = Record(record.folder)
    runs = []

    def look(db: sqlite3.Connection) -> int:
        runs.append(record._inside)
        if not record._inside:
            with other._locked():
                other._writer()
                other._fold("PASSIVE")
        return db.execute("SELECT count(*) FROM node").fetchone()[0]
    assert record.read(look) == 1
    assert runs == [False, False, True]
    other.close()


def test_a_fold_by_another_one_disturbs_a_read_on_a_kept_connection(record: Record) -> None:
    user(record, "u", "x")
    other = Record(record.folder)
    count = "SELECT count(*) FROM node"
    assert record.read(lambda db: db.execute(count).fetchone()[0]) == 1
    runs = []

    def look(db: sqlite3.Connection) -> int:
        runs.append(1)
        if len(runs) == 1:
            user(other, "v", "y")
            with other._locked():
                other._writer()
                other._fold("PASSIVE")
        return db.execute(count).fetchone()[0]
    assert record.read(look) == 2 and len(runs) == 2
    other.close()


@pytest.mark.skipif(os.name != "nt", reason="elsewhere a file that is open can be replaced, so the paths are looked at")
def test_a_read_on_a_kept_connection_looks_at_no_path(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    user(record, "u", "x")
    count = "SELECT count(*) FROM node"
    record.read(lambda db: db.execute(count).fetchone())
    asked = []
    for name in ("stat", "open"):
        real = getattr(os, name)
        monkeypatch.setattr(os, name, lambda path, *rest, real=real, **named: asked.append(path) or real(path, *rest, **named))
    assert record.read(lambda db: db.execute(count).fetchone()[0]) == 1 and asked == []
    monkeypatch.undo()
    # What the kept connection relies on: nobody replaces, removes or moves what it has open.
    beside = Path(record.folder).parent / "other"
    beside.write_bytes(b"x")
    for path in (record.path, record._journal, record._lock_path):
        with pytest.raises(PermissionError):
            os.replace(beside, path)
        with pytest.raises(PermissionError):
            os.unlink(path)
    with pytest.raises(PermissionError):
        os.rename(record.folder, record.folder + "-moved")
    record.close()
    os.rename(record.folder, record.folder + "-moved")


@pytest.mark.skipif(os.name != "nt", reason="a junction is a folder of Windows")
def test_a_kept_connection_does_not_outlive_the_link_that_led_to_it(record: Record, tmp_path: Path) -> None:
    import _winapi

    user(record, "u", "x")
    other = Record(tmp_path / "another", create=True)
    user(other, "v", "y")
    user(other, "w", "z")
    link, later = tmp_path / "link", tmp_path / "later"
    _winapi.CreateJunction(record.folder, str(link))
    _winapi.CreateJunction(other.folder, str(later))
    through = Record(link)
    count = "SELECT count(*) FROM node"
    assert [through.read(lambda db: db.execute(count).fetchone()[0]) for _ in range(2)] == [1, 1]
    os.rename(link, tmp_path / "earlier")
    os.rename(later, link)
    assert through.read(lambda db: db.execute(count).fetchone()[0]) == 2
    through.close()
    other.close()
    # A path on another computer is never held, also not one that leads back to this one.
    assert database_module._leads_by_itself(record.path)
    assert not database_module._leads_by_itself("\\\\localhost\\" + record.path.replace(":", "$", 1))


def test_a_read_cannot_write(record: Record) -> None:
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        record.read(lambda db: db.execute("DELETE FROM node"))
    user(record, "u", "x")


def test_a_look_leaves_no_file_behind(record: Record) -> None:
    user(record, "u", "x")
    record.rest()
    count = "SELECT count(*) FROM node"
    assert Record(record.folder).visit(lambda db: db.execute(count).fetchone()[0]) == 1
    assert sorted(os.listdir(record.folder)) == ["record.lock", "record.sqlite"]
    # Beside a journal it is an ordinary read, or it would miss what is only there.
    user(record, "v", "y")
    assert Record(record.folder).visit(lambda db: db.execute(count).fetchone()[0]) == 2


def test_a_look_at_one_in_use_does_not_end_its_journal(root: Path) -> None:
    other = Record(root / "used", create=True)      # as another process has it
    user(other, "u", "x")
    journal = os.stat(other._journal)
    assert visit(root / "used", lambda db: db.execute("SELECT count(*) FROM node").fetchone()[0]) == 1
    assert (os.stat(other._journal).st_ino, os.stat(other._journal).st_size) == (journal.st_ino, journal.st_size)
    other.close()


@pytest.mark.parametrize("used", [False, True])
def test_a_look_that_holds_keeps_writers_out(record: Record, used: bool) -> None:
    user(record, "u", "x")
    if not used:
        record.rest()
    other = Record(record.folder)

    def look(db: sqlite3.Connection) -> int:
        with pytest.raises(Busy), other._locked(0.05):
            pass
        return db.execute("SELECT count(*) FROM node").fetchone()[0]
    assert record.visit(look, hold=True) == 1
    with pytest.raises(sqlite3.OperationalError):
        record.visit(lambda db: db.execute("DELETE FROM node"), hold=True)
    user(record, "v", "y")


# -- who uses it ---------------------------------------------------------------


class _Watcher:
    def __init__(self) -> None:
        self.told: list[tuple[str, int]] = []
        self.answer = True

    def _note(self, what: str, connection: sqlite3.Connection) -> bool:
        self.told.append((what, connection.execute("SELECT count(*) FROM node").fetchone()[0]))
        return self.answer

    def begins(self, _database: database_module.Database, connection: sqlite3.Connection) -> bool:
        return self._note("begins", connection)

    def ends(self, _database: database_module.Database, connection: sqlite3.Connection) -> bool:
        return self._note("ends", connection)


def test_a_watcher_is_told_before_the_first_write_and_at_rest(root: Path) -> None:
    watcher = _Watcher()
    before = open_record("before", create=True, root=root)
    watch(root, watcher)
    for record in (before, open_record("after", create=True, root=root)):
        watcher.told.clear()
        record.screen()
        record.rest()
        assert watcher.told == []       # reading is no use of this kind
        for id in "abc":
            user(record, id, "x")
        assert watcher.told == [("begins", 0)]
        with _open_read(record):
            assert record.rest() is False
        assert watcher.told == [("begins", 0)]      # a journal stays, so it is still in use
        assert record.rest() is True and record.rest() is True
        assert watcher.told == [("begins", 0), ("ends", 3)]
        user(record, "d", "x")
        assert watcher.told[2:] == [("begins", 3)]
        record.rest()
    watch(root, None)
    watcher.told.clear()
    user(before, "e", "x")
    assert watcher.told == []


def test_a_watcher_that_could_not_note_it_is_asked_again(root: Path) -> None:
    watcher = _Watcher()
    watch(root, watcher)
    record = open_record("r", create=True, root=root)
    watcher.answer = False
    user(record, "a", "x")
    user(record, "b", "x")
    assert watcher.told == [("begins", 0), ("begins", 1)]
    watcher.answer = True
    user(record, "c", "x")
    watcher.answer = False
    record.rest()
    watcher.answer = True
    record.rest()       # it has nothing open any more, and is still counted as in use
    assert watcher.told[2:] == [("begins", 2), ("ends", 3), ("ends", 3)]
    watch(root, None)


# -- the disk ------------------------------------------------------------------


def test_what_another_process_wrote_can_be_flushed_before_it_is_noted(
        record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    flushes = []
    monkeypatch.setattr(database_module, "flush_file", lambda descriptor: flushes.append(1) or flush_file(descriptor))
    user(record, "u", "x", durable=True)
    flushes.clear()
    record.flush(of_all=True)
    assert flushes == []        # nothing came since
    other = Record(record.folder)
    user(other, "v", "y")
    flushes.clear()
    record.flush()
    assert flushes == []        # it answers for its own writes
    record.flush(of_all=True)
    record.flush(of_all=True)
    assert flushes == [1]
    other.close()


def test_a_durable_write_returns_after_all_of_it_is_flushed(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    flushed = []

    def measured(descriptor: int) -> None:
        flushed.append(os.fstat(descriptor).st_size)
        flush_file(descriptor)
    monkeypatch.setattr(database_module, "flush_file", measured)
    for i in range(5):
        user(record, f"a{i}", "x" * 3000)
        assert flushed == []
    for i in range(5):
        user(record, f"b{i}", "x" * 3000, durable=True)
        assert len(flushed) == i + 1 and flushed[-1] == os.path.getsize(record._journal)


def test_what_is_not_durable_is_flushed_within_a_second(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(database_module, "FLUSH_WITHIN", 0.05)
    flushed = threading.Event()
    real = record.flush
    monkeypatch.setattr(record, "flush", lambda upto=None: (real(upto), flushed.set()))
    user(record, "u", "x")
    assert flushed.wait(5)
    assert record._flushed == record._commits


def test_writers_that_wait_together_share_a_flush(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    flushes = []
    first, go = threading.Event(), threading.Event()

    def slow(descriptor: int) -> None:
        flushes.append(1)
        first.set()
        go.wait(10)
        flush_file(descriptor)
    monkeypatch.setattr(database_module, "flush_file", slow)
    threads = [threading.Thread(target=user, args=(record, f"u{i}", "x"), kwargs={"durable": True}) for i in range(8)]
    threads[0].start()
    assert first.wait(10)
    commits = record._commits
    for thread in threads[1:]:
        thread.start()
    end = time.monotonic() + 10
    while record._commits < commits + 7 and time.monotonic() < end:
        time.sleep(0.005)
    go.set()
    for thread in threads:
        thread.join()
    assert len(flushes) == 2
    assert len(texts(record)) == 8


def test_a_new_folder_is_flushed_with_its_first_write(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A file the folder does not name after a power failure is lost, whatever was flushed into it."""
    folders = []
    monkeypatch.setattr(database_module, "sync_directory", lambda folder: folders.append(os.path.realpath(folder)))
    record = open_record("new", create=True, root=root)
    user(record, "u", "x", durable=True)
    expected = {os.path.realpath(folder) for folder in (record.folder, root, root.parent)}
    assert expected <= set(folders)
    folders.clear()
    user(record, "v", "x", durable=True)
    assert folders == []                                # known by now
    record.rest()
    user(record, "w", "x", durable=True)
    assert folders == [os.path.realpath(record.folder)]     # a new journal


def test_a_new_journal_with_the_number_of_the_old_one_is_flushed_too(
        record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    """Linux gives the next file the number of the one that was just removed."""
    folders = []
    monkeypatch.setattr(database_module, "sync_directory", folders.append)
    monkeypatch.setattr(database_module, "_identity", lambda _status: (1, 1))
    user(record, "u", "x", durable=True)
    record.rest()
    folders.clear()
    user(record, "v", "x", durable=True)
    assert folders == [record.folder]


def test_a_new_file_is_named_on_the_disk_before_anything_is_in_it(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another process may fold and remove the journal before its first flush, which then finds nothing to do."""
    folders = []
    monkeypatch.setattr(database_module, "sync_directory", lambda folder: folders.append(os.path.realpath(folder)))
    record = open_record("new", create=True, root=root)
    assert {os.path.realpath(folder) for folder in (record.folder, root, root.parent)} <= set(folders)


def test_a_failed_flush_is_reported_and_then_settled(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    """After a failed flush the next one that succeeds proves nothing: only a complete fold does."""
    def fails(descriptor: int) -> None:
        raise OSError(errno.EIO, "simulated")
    monkeypatch.setattr(database_module, "flush_file", fails)
    with pytest.raises(NotSaved):
        user(record, "u", "x", durable=True)
    monkeypatch.undo()
    folds = []
    real = record._fold
    monkeypatch.setattr(record, "_fold", lambda mode: folds.append(mode) or real(mode))
    user(record, "v", "y", durable=True)
    assert folds == ["PASSIVE"]
    user(record, "w", "z", durable=True)
    assert folds == ["PASSIVE"]
    assert texts(record) == ["x", "y", "z"]


# -- the folder ----------------------------------------------------------------


def test_reading_and_opening_make_no_file(root: Path) -> None:
    with pytest.raises(FileNotFoundError):
        open_record("nobody", root=root)
    assert not root.exists()


def test_a_folder_that_went_away_does_not_come_back(record: Record) -> None:
    import shutil
    user(record, "u", "x")
    record.close()
    shutil.rmtree(record.folder)
    with pytest.raises(Deleted):
        user(record, "v", "y")
    with pytest.raises(Deleted):
        record.screen()
    assert not os.path.exists(record.folder)


def test_a_creation_that_was_interrupted_is_finished_by_the_next_one(root: Path) -> None:
    folder = root / "half"
    folder.mkdir(parents=True)
    (folder / "record.lock").touch()
    (folder / "record.sqlite.new").write_bytes(b"half of a page")
    with pytest.raises(FileNotFoundError):
        open_record("half", root=root)
    record = open_record("half", create=True, root=root)
    user(record, "u", "x")
    assert texts(record) == ["x"]


def test_a_missing_lock_file_is_made_again(record: Record) -> None:
    user(record, "u", "x")
    record.rest()
    os.unlink(record._lock_path)
    user(record, "v", "y")
    assert texts(record) == ["x", "y"]


def test_waiting_for_the_lock_ends(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    other = Record(record.folder)
    with other._locked():
        with pytest.raises(Busy):
            with record._locked(0.05):
                pass
    other.close()
    user(record, "u", "x")


def test_a_process_keeps_few_of_them_open(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(database_module, "MOST_OPEN", 3)
    records = [open_record(f"r{i}", create=True, root=root) for i in range(8)]
    end = time.monotonic() + 10
    while sum(record._writer_connection is not None for record in records) > 3 and time.monotonic() < end:
        time.sleep(0.01)
    assert sum(record._writer_connection is not None for record in records) <= 3
    for record in records:
        user(record, "u", "x")


def test_an_unused_one_is_closed(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(database_module, "REST_AFTER", 0.05)
    user(record, "u", "x")
    end = time.monotonic() + 10
    while os.path.exists(record._journal) and time.monotonic() < end:
        time.sleep(0.01)
    assert sorted(os.listdir(record.folder)) == ["record.lock", "record.sqlite"]
    assert record._gate is None and record._writer_connection is None


def test_closing_all_ends_the_thread_and_the_next_use_starts_it_again(root: Path) -> None:
    record = open_record("c", create=True, root=root)
    user(record, "a", "x")
    close_all()
    assert "record-upkeep" not in {thread.name for thread in threading.enumerate()}
    user(record, "b", "y")
    assert "record-upkeep" in {thread.name for thread in threading.enumerate()}


def test_a_look_at_one_in_use_waits_for_no_writer(record: Record) -> None:
    user(record, "a", "x")
    held, release = threading.Event(), threading.Event()

    def write() -> None:
        with record.write() as w:
            w.node("b", "user")
            held.set()
            assert release.wait(30)
    writer = threading.Thread(target=write)
    writer.start()
    try:
        assert held.wait(10)
        began = time.monotonic()
        assert record.visit(lambda db: db.execute("SELECT count(*) FROM node").fetchone()[0]) == 1
        assert time.monotonic() - began < 5
    finally:
        release.set()
        writer.join()


def test_what_was_withdrawn_is_found_without_a_walk(record: Record) -> None:
    """Every read of a chain asks for it."""
    plan = record.read(lambda db: db.execute("EXPLAIN QUERY PLAN SELECT n FROM node WHERE hidden IS NOT NULL").fetchall())
    assert "node_hidden" in str(plan)


def test_one_conversation_is_one_object(root: Path) -> None:
    made: list[Record] = []
    start = threading.Barrier(6)

    def go() -> None:
        start.wait()
        made.append(open_record("same", create=True, root=root))
    threads = [threading.Thread(target=go) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len({id(record) for record in made}) == 1
    assert made[0].session_id == "same"


def test_an_open_one_does_not_hold_up_the_others(root: Path) -> None:
    held = open_record("held", create=True, root=root)
    other = Record(held.folder)
    held.close()
    del held
    with other._locked():
        waiting = threading.Thread(target=lambda: open_record("held", create=True, root=root))
        waiting.start()
        began = time.monotonic()
        user(open_record("free", create=True, root=root), "u", "x")
        assert time.monotonic() - began < 5
    waiting.join()
    other.close()


@pytest.mark.parametrize("replaced", [True, False])
def test_an_interrupted_replacement_leaves_one_whole_state(
    record: Record, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replaced: bool,
) -> None:
    """The one before with its last writes, or the new one without them; and nothing beside it."""
    from openprogram.state.store.record import copy, put_in_place

    user(record, "u1", "in both")
    copy(record, tmp_path / "backup.sqlite")
    user(record, "u2", "only in the journal")
    replace = database_module.replace_file

    def interrupted(source: Any, target: Any) -> None:
        last = str(source).endswith("backup.sqlite")
        if replaced or not last:
            replace(source, target)
        if last:
            raise KeyboardInterrupt
    monkeypatch.setattr(database_module, "replace_file", interrupted)
    with pytest.raises(KeyboardInterrupt):
        put_in_place(tmp_path / "backup.sqlite", record.path)
    monkeypatch.undo()
    assert texts(record) == (["in both"] if replaced else ["in both", "only in the journal"])
    assert not Path(record.path + "-wal.old").exists()


def test_a_purge_removes_the_journal_a_killed_replacement_left(record: Record) -> None:
    user(record, "u1", "secret words")
    left = Path(record.path + "-wal.old")
    left.write_bytes(b"secret words")
    assert removal.purge(record, ["u1"])
    assert not left.exists()


def test_an_old_journal_is_not_applied_to_a_file_put_in_place(record: Record, tmp_path: Path) -> None:
    from openprogram.state.store.record import copy, put_in_place
    user(record, "a", "kept")
    copy(record, tmp_path / "backup.sqlite")
    user(record, "b", "later")
    assert [name for name in os.listdir(tmp_path) if name.startswith("backup")] == ["backup.sqlite"]
    put_in_place(tmp_path / "backup.sqlite", record.path)
    assert texts(record) == ["kept"]
    assert content(record)["node"][0][1] == "a"
    user(record, "c", "after")
    assert texts(record) == ["kept", "after"]
    assert b"after" in raw(record.folder)
