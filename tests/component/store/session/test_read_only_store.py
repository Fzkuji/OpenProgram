"""``SessionStore(read_only=True)``: a second process reads the conversations another one owns.

It changes no conversation: no write to a record, no lock file, no cleanup, no
replayed rewind. The catalog, the search index and ``facts.json`` are derived,
anyone may delete them, and it keeps them up to date like every reader.
"""
from __future__ import annotations

import contextlib
import hashlib
import multiprocessing as mp
import os
import sqlite3
import threading
import traceback
from pathlib import Path

import pytest

from openprogram.state.store.record import close_all
from openprogram.state.store.session.session_store import ReadOnlyStoreError, SessionStore, UnfinishedRewindError
from openprogram.state.store.snapshot.checkpoint import CheckpointStore
from tests.support.rewinds import note_rewind

WATCHDOG = 60.0


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    return tmp_path / "sessions"


def _turns(store: SessionStore, sid: str, count: int = 2) -> None:
    store.create_session(sid, "main", title=f"title of {sid}")
    before = None
    for i in range(count):
        for role, name in (("user", f"u{i}"), ("assistant", f"a{i}")):
            store.append_message(sid, {"id": name, "role": role, "content": f"text {i}", "predecessor": before})
            before = name


def _stop_a_rewind(store: SessionStore, sid: str) -> None:
    note_rewind(store._session_dir(sid))


def _held(folder: Path) -> dict[str, str]:
    """What the profile holds but the derived files: each file with its bytes, of a record all rows."""
    found = {}
    for path in sorted(folder.rglob("*")):
        name = path.relative_to(folder).as_posix()
        if path.name.startswith(("catalog.sqlite", "search.sqlite")) or path.name == "facts.json":
            continue
        if path.name == "record.sqlite":
            with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
                tables = [table for table, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                found[name] = repr([db.execute(f'SELECT * FROM "{table}"').fetchall() for table in sorted(tables)])
        elif os.name == "nt" and path.suffix == ".lock":
            found[name] = "lock"    # who takes it writes a byte there
        elif not path.name.startswith("record.sqlite"):
            found[name] = "folder" if path.is_dir() else hashlib.sha256(path.read_bytes()).hexdigest()
    return found


READS = {
    "list_sessions": lambda store: store.list_sessions(include_archived=True),
    "count_sessions": lambda store: store.count_sessions(),
    "reconcile_index": lambda store: store.reconcile_index(),
    "get_session": lambda store: store.get_session("plain"),
    "get_messages": lambda store: store.get_messages("plain"),
    "get_branch": lambda store: store.get_branch("plain"),
    "list_branches": lambda store: store.list_branches("plain"),
    "merged_heads": lambda store: store.merged_heads("plain"),
    "conversation_facts": lambda store: store.conversation_facts("plain"),
    "facts_for": lambda store: store.facts_for(["plain", "stopped"]),
    "session_workdir": lambda store: store.session_workdir("plain"),
    "close": lambda store: store.close(),
}


def test_opening_and_reading_beside_a_store_that_writes_changes_nothing(root, tmp_path):
    owner = SessionStore(root)
    for sid in ("plain", "stopped", "large"):
        _turns(owner, sid)
    # What the first look of the owner would clean up.
    (root / ".locks" / "nobody.lock").touch()
    _stop_a_rewind(owner, "stopped")
    before = _held(tmp_path)
    store = SessionStore(root, read_only=True)
    assert _held(tmp_path) == before
    for name, read in READS.items():
        read(store)
        assert _held(tmp_path) == before, name
    assert owner.get_messages("plain") == SessionStore(root, read_only=True).get_messages("plain")
    owner.close()


def test_a_store_without_a_folder_writes_no_conversation_and_a_lost_catalog_is_made_again(root, tmp_path):
    missing = SessionStore(root, read_only=True)
    assert missing.list_sessions() == [] and missing.get_messages("s") == []
    assert not [path for path in tmp_path.rglob("*") if path.name.startswith("record.sqlite")]
    owner = SessionStore(root)
    _turns(owner, "s")
    folder = Path(owner.catalog.path).parent
    close_all()     # Windows deletes no open file, and asking the store for its catalog opens it
    for path in folder.glob("catalog.sqlite*"):
        path.unlink()
    before = _held(tmp_path)
    assert [row["id"] for row in SessionStore(root, read_only=True).list_sessions()] == ["s"]
    assert _held(tmp_path) == before


def test_an_unfinished_rewind_is_reported_and_left_to_the_owner(root, tmp_path):
    owner = SessionStore(root)
    _turns(owner, "s")
    held = SessionStore(root, read_only=True)
    held.get_messages("s")
    _stop_a_rewind(owner, "s")
    before = _held(tmp_path)
    for store in (held, SessionStore(root, read_only=True)):
        for read in (store.get_messages, store.get_session, store.list_branches, store.conversation_facts):
            with pytest.raises(UnfinishedRewindError, match="did not finish"):
                read("s")
        assert store.facts_for(["s"]) == {"s": None}
    assert _held(tmp_path) == before and CheckpointStore(owner._session_dir("s")).has_unfinished_rewind()
    # The owner's next open replays it, and the conversation can be read again.
    finished = SessionStore(root).get_branch("s")
    assert not CheckpointStore(owner._session_dir("s")).has_unfinished_rewind()
    assert finished and held.get_branch("s") == finished


@pytest.mark.parametrize("method", sorted(SessionStore._WRITES))
def test_every_write_is_refused(root, method):
    SessionStore(root).create_session("s", "main")
    store = SessionStore(root, read_only=True)
    with pytest.raises(ReadOnlyStoreError):
        getattr(store, method)("s")


def test_a_write_around_the_methods_is_refused(root):
    _turns(SessionStore(root), "s")
    store = SessionStore(root, read_only=True)
    with pytest.raises(ReadOnlyStoreError):
        store._open("new", create_if_missing=True)
    log, _index = store._open("s")
    with pytest.raises(ReadOnlyStoreError), store._head_file_lock(log):
        pass


def _hold(root: str, sid: str, pipe) -> None:
    """A Worker in the middle of a write: it holds the conversation's lock."""
    try:
        import openprogram.state.paths as paths
        paths.get_state_dir = lambda: Path(root).parent
        store = SessionStore(Path(root))
        log, _index = store._open(sid)
        with store._head_file_lock(log):
            pipe.send("held")
            pipe.recv()
        os._exit(0)
    except BaseException:  # noqa: BLE001 - reported to the test
        pipe.send(traceback.format_exc())


def test_a_reader_waits_for_no_lock_of_the_owner(root):
    _turns(SessionStore(root), "s")
    context = mp.get_context("spawn")
    ours, theirs = context.Pipe()
    owner = context.Process(target=_hold, args=(str(root), "s", theirs), daemon=True)
    owner.start()
    try:
        assert ours.poll(WATCHDOG)
        assert ours.recv() == "held"
        answers: list = []
        reader = threading.Thread(target=lambda: answers.append(
            SessionStore(root, read_only=True).conversation_facts("s")), daemon=True)
        reader.start()
        reader.join(WATCHDOG)
        assert answers and answers[0]["preview"] == "text 1"
    finally:
        ours.close()
        owner.join(5)
        if owner.is_alive():
            owner.kill()
            owner.join(5)


def test_what_the_owner_writes_later_is_read(root):
    owner = SessionStore(root)
    _turns(owner, "s")
    store = SessionStore(root, read_only=True)
    assert len(store.get_messages("s")) == 4
    owner.append_message("s", {"id": "u2", "role": "user", "content": "later", "predecessor": "a1"})
    assert store.get_messages("s")[-1]["id"] == "u2"
    assert store.conversation_facts("s")["preview"] == "later"
