"""``SessionStore(read_only=True)``: a second process reads the conversations another one owns.

It changes no byte but the checkpoints, which anyone may delete: no registry, no
lock file, no cleanup, no replayed rewind.
"""
from __future__ import annotations

import hashlib
import json
import multiprocessing as mp
import os
import threading
import traceback
from pathlib import Path

import pytest

from openprogram.state.store.session.files.session_log import SessionLog
from openprogram.state.store.session.session_store import ReadOnlyStoreError, SessionStore, UnfinishedRewindError
from openprogram.state.store.snapshot.checkpoint import CheckpointStore, manifest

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


def _stop_a_rewind(store: SessionStore, sid: str) -> Path:
    path = CheckpointStore(store._session_dir(sid))._rewind_intent_path("key")
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest.save(path, {
        "version": 1, "transaction_id": "rewind_test", "idempotency_key": "key", "turn_ids": [],
        "expected_head_id": "a1", "target_head_id": "a0", "target_msg_id": "u1", "status": "prepared",
        "actions": [], "conflicts": [], "unavailable": [], "error": None})
    return path


def _bytes(folder: Path) -> dict[str, str]:
    """Every file and folder of the profile with its content, except the derived checkpoints."""
    found = {}
    for path in sorted(folder.rglob("*")):
        name = path.relative_to(folder).as_posix()
        if "/checkpoint" not in name:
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
    "read_run_rows": lambda store: store.read_run_rows("plain"),
    "close": lambda store: store.close(),
}


def test_opening_and_reading_beside_a_store_that_writes_changes_no_byte(root, tmp_path):
    owner = SessionStore(root)
    for sid in ("plain", "stopped", "large"):
        _turns(owner, sid)
    owner.update_session("plain", unread=True)  # Its registry row waits for the deferred save.
    # What a start of the owner would clean up: a lock without a conversation, a shell without a log.
    (tmp_path / "locks").mkdir(exist_ok=True)
    (root / "shell").mkdir()
    index = json.loads((root / ".chats-index.json").read_text())
    index["shell"] = {"id": "shell", "title": "x", "created_at": 1.0}
    (root / ".chats-index.json").write_text(json.dumps(index))
    _stop_a_rewind(owner, "stopped")
    before = _bytes(tmp_path)
    store = SessionStore(root, read_only=True)
    assert _bytes(tmp_path) == before
    for name, read in READS.items():
        read(store)
        assert _bytes(tmp_path) == before, name
    assert (root / "default" / "chats" / "plain" / "checkpoint" / "facts.json").exists()
    assert owner.get_messages("plain") == SessionStore(root, read_only=True).get_messages("plain")
    owner.close()


def test_a_store_without_a_registry_or_a_folder_writes_neither(root, tmp_path):
    missing = SessionStore(root, read_only=True)
    assert missing.list_sessions() == [] and missing.get_messages("s") == [] and not root.exists()
    missing.close()
    owner = SessionStore(root)
    _turns(owner, "s")
    owner.close()
    (root / ".chats-index.json").unlink()
    before = _bytes(tmp_path)
    store = SessionStore(root, read_only=True)
    assert [row["id"] for row in store.list_sessions()] == ["s"]
    store.close()
    assert _bytes(tmp_path) == before


def test_an_unfinished_rewind_is_reported_and_left_to_the_owner(root, tmp_path):
    owner = SessionStore(root)
    _turns(owner, "s")
    held = SessionStore(root, read_only=True)
    held.get_messages("s")
    _stop_a_rewind(owner, "s")
    before = _bytes(tmp_path)
    for store in (held, SessionStore(root, read_only=True)):
        for read in (store.get_messages, store.get_session, store.list_branches, store.conversation_facts):
            with pytest.raises(UnfinishedRewindError, match="did not finish"):
                read("s")
        assert store.facts_for(["s"]) == {"s": None}
    assert _bytes(tmp_path) == before and CheckpointStore(owner._session_dir("s")).has_unfinished_rewind()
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
    assert SessionLog(owner._session_dir("s")).read_meta()["head_id"] == "u2"
