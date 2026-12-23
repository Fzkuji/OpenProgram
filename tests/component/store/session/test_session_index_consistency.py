from __future__ import annotations

from openprogram.state.store.session.files.session_log import SessionLog, encode_record
import json
import threading
import time
from pathlib import Path

import pytest

from openprogram.state.store.session.nodes import Call
from openprogram.state.store.session.session_store import SessionStore, index as index_module
from openprogram.state.store.session.session_node_writer import SessionNodeWriter


def test_metadata_updates_preserve_activity_time_and_order(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("older", "main", title="old", updated_at=10.0)
    store.create_session("newer", "main", title="new", updated_at=20.0)

    store.update_session("older", title="renamed", pinned=True, unread=False)

    assert store.get_session("older")["updated_at"] == 10.0
    assert [row["id"] for row in store.list_sessions()] == ["newer", "older"]
    on_disk = SessionLog(tmp_path / "sessions" / "default" / "chats" / "older").read_meta()
    assert on_disk["updated_at"] == 10.0


def test_list_sessions_returns_row_snapshots(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main", title="original", updated_at=10.0)

    rows = store.list_sessions()
    rows[0]["title"] = "caller mutation"

    assert store.list_sessions()[0]["title"] == "original"


def test_append_advances_meta_and_registry_with_one_timestamp(
    tmp_path: Path,
    monkeypatch,
) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main", updated_at=10.0)
    monkeypatch.setattr(
        'openprogram.state.store.session.session_store.shared.time.time',
        lambda: 30.0,
    )

    store.append_message("s1", {
        "id": "m1",
        "role": "user",
        "content": "hello",
        "predecessor": "",
    })

    assert store.get_session("s1")["updated_at"] == 30.0
    assert store.list_sessions()[0]["updated_at"] == 30.0
    on_disk = SessionLog(tmp_path / "sessions" / "default" / "chats" / "s1").read_meta()
    assert on_disk["updated_at"] == 30.0


def test_side_branch_append_syncs_meta_and_registry(
    tmp_path: Path,
    monkeypatch,
) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main", updated_at=10.0)
    store.append_message("s1", {
        "id": "m1", "role": "user", "content": "root", "predecessor": "",
    })
    store.append_message("s1", {
        "id": "m2", "role": "assistant", "content": "main", "predecessor": "m1",
    })
    monkeypatch.setattr(
        'openprogram.state.store.session.session_store.shared.time.time',
        lambda: 40.0,
    )

    store.append_message("s1", {
        "id": "b1", "role": "assistant", "content": "side", "predecessor": "m1",
    })

    assert store.get_session("s1")["updated_at"] == 40.0
    assert store.list_sessions()[0]["updated_at"] == 40.0
    on_disk = SessionLog(tmp_path / "sessions" / "default" / "chats" / "s1").read_meta()
    assert on_disk["updated_at"] == 40.0


def test_set_head_preserves_activity_time(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main", updated_at=10.0)

    store.set_head("s1", None)

    assert store.get_session("s1")["updated_at"] == 10.0
    assert store.list_sessions()[0]["updated_at"] == 10.0
    on_disk = SessionLog(tmp_path / "sessions" / "default" / "chats" / "s1").read_meta()
    assert on_disk["updated_at"] == 10.0


@pytest.mark.parametrize(
    ("caller", "advance_head"),
    [("ROOT", True), ("", False)],
)
def test_node_append_syncs_activity_time_without_advancing_head(
    tmp_path: Path,
    caller: str,
    advance_head: bool,
) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main", updated_at=10.0)

    SessionNodeWriter(store, "s1", advance_head=advance_head).append(Call(
        id="n1",
        role="tool" if caller else "user",
        output="content",
        caller=caller,
    ))

    activity_at = store.get_session("s1")["updated_at"]
    assert activity_at > 10.0
    assert store.list_sessions()[0]["updated_at"] == activity_at
    on_disk = SessionLog(tmp_path / "sessions" / "default" / "chats" / "s1").read_meta()
    assert on_disk["updated_at"] == activity_at


def test_update_during_deferred_write_remains_dirty_for_next_flush(
    tmp_path: Path,
    monkeypatch,
) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main", title="initial", updated_at=10.0)
    store._update_index_entry("s1", title="old snapshot")
    assert store._index_dirty

    import openprogram.state.store.session.session_store as session_store_module

    real_write = session_store_module.shared.atomic_write_text
    old_write_started = threading.Event()
    release_old_write = threading.Event()

    def delayed_write(path, text):
        if Path(path) == store._index_path() and '"old snapshot"' in text:
            old_write_started.set()
            assert release_old_write.wait(30)
        real_write(path, text)

    monkeypatch.setattr(session_store_module.shared, "atomic_write_text", delayed_write)

    deferred = threading.Thread(target=store._do_deferred_flush)
    deferred.start()
    assert old_write_started.wait(30)

    store._update_index_entry("s1", title="new snapshot")
    release_old_write.set()
    deferred.join(30)

    assert not deferred.is_alive()
    assert store._index_dirty
    store._flush_index()
    persisted = json.loads(store._index_path().read_text())
    assert persisted["s1"]["title"] == "new snapshot"


def test_concurrent_direct_saves_cannot_restore_an_older_snapshot(
    tmp_path: Path,
    monkeypatch,
) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main", title="initial", updated_at=10.0)

    import openprogram.state.store.session.session_store as session_store_module

    real_write = session_store_module.shared.atomic_write_text
    old_write_started = threading.Event()
    release_old_write = threading.Event()

    def delayed_write(path, text):
        if Path(path) == store._index_path() and '"older write"' in text:
            old_write_started.set()
            assert release_old_write.wait(30)
        real_write(path, text)

    monkeypatch.setattr(session_store_module.shared, "atomic_write_text", delayed_write)

    older = threading.Thread(
        target=store.update_session,
        args=("s1",),
        kwargs={"title": "older write"},
    )
    older.start()
    assert old_write_started.wait(30)

    newer = threading.Thread(
        target=store.update_session,
        args=("s1",),
        kwargs={"title": "newer write"},
    )
    newer.start()
    release_old_write.set()
    older.join(1)
    newer.join(30)

    assert not older.is_alive()
    assert not newer.is_alive()
    persisted = json.loads(store._index_path().read_text())
    assert persisted["s1"]["title"] == "newer write"


# The registry and the logs


def _chats(tmp_path: Path) -> Path:
    return tmp_path / "sessions" / "default" / "chats"


def _filed(store: SessionStore) -> dict:
    return json.loads(store._index_path().read_text(encoding="utf-8"))


def _registry_without(tmp_path: Path, *ids: str) -> None:
    path = tmp_path / "sessions" / ".chats-index.json"
    rows = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({sid: row for sid, row in rows.items() if sid not in ids}), encoding="utf-8")


def _as_an_earlier_version_left_it(tmp_path: Path) -> None:
    (tmp_path / "sessions" / ".chats-reconciled.json").unlink()


def test_every_metadata_write_brings_the_whole_row_along(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main", title="t", updated_at=10.0)
    store.update_session("s1", model_override="m1", harness="codex")
    store.update_session_dict("s1", "external_archive_sync", lambda _now: {"state": "done"})
    store.clear_session_field("s1", "model_override", when=lambda _meta: True)
    store.close()

    row = _filed(store)["s1"]
    assert row["external_archive_sync"] == {"state": "done"}
    assert row["harness"] == "codex" and "model_override" not in row
    assert row["updated_at"] == 10.0


def test_the_row_is_keyed_by_the_folder(tmp_path: Path) -> None:
    """Conversations written before ``id`` was a field keep their folder's name."""
    store = SessionStore(tmp_path / "sessions")
    store.append_message("s1", {"id": "m1", "role": "user", "content": "hello"})
    assert "id" not in store.read_disk_meta("s1")
    store.update_session("s1", title="named")
    assert [(row["id"], row["title"]) for row in store.list_sessions()] == [("s1", "named")]


def test_the_first_sweep_corrects_rows_and_adds_none(tmp_path: Path, caplog) -> None:
    store = SessionStore(tmp_path / "sessions")
    for sid in ("listed", "unlisted", "deleted"):
        store.create_session(sid, "main", title=sid)
    store.update_session("draft", permission_mode="ask")
    store.close()
    _registry_without(tmp_path, "unlisted")
    _as_an_earlier_version_left_it(tmp_path)
    SessionLog(_chats(tmp_path) / "listed").write_meta({
        **SessionLog(_chats(tmp_path) / "listed").read_meta(), "title": "written by another process"})
    leftover = SessionLog(_chats(tmp_path) / "deleted").read_meta()

    reopened = SessionStore(tmp_path / "sessions")
    reopened.delete_session("deleted")
    SessionLog(_chats(tmp_path) / "deleted").write_meta(leftover)  # a writer the delete did not stop
    with caplog.at_level("INFO"):
        assert reopened.reconcile_index() == {"listed"}
        assert reopened.reconcile_index() == set()
    assert [row["title"] for row in reopened.list_sessions()] == ["written by another process"]
    assert list(_filed(reopened)) == ["listed"]
    assert len([record for record in caplog.records if "no registry row" in record.message]) == 1
    recorded = json.loads((tmp_path / "sessions" / ".chats-reconciled.json").read_text(encoding="utf-8"))
    assert recorded["unlisted"] == 1

    # Any write but a message leaves it unlisted.
    reopened.update_session("unlisted", title="renamed")
    assert [row["id"] for row in reopened.list_sessions()] == ["listed"]
    reopened.append_message("unlisted", {"id": "m1", "role": "user", "content": "hi"})
    assert {row["id"] for row in reopened.list_sessions()} == {"listed", "unlisted"}


def test_a_later_conversation_without_a_row_is_added(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("before", "main", title="before", created_at=5.0)
    store.reconcile_index()
    store.create_session("after", "main")
    store.append_message("after", {"id": "m1", "role": "user", "content": "the question"})
    store.close()
    _registry_without(tmp_path, "before", "after")

    reopened = SessionStore(tmp_path / "sessions")
    assert reopened.reconcile_index() == {"after"}
    [row] = reopened.list_sessions()
    assert (row["id"], row["preview"]) == ("after", "the question")


def test_an_idle_sweep_reads_no_metadata(tmp_path: Path, monkeypatch) -> None:
    store = SessionStore(tmp_path / "sessions")
    for sid in ("s1", "s2", "s3"):
        store.create_session(sid, "main", title=sid)
    store.close()
    store = SessionStore(tmp_path / "sessions")
    store.reconcile_index()
    read: list[str] = []
    read_meta = SessionLog.read_meta
    monkeypatch.setattr(SessionLog, "read_meta", lambda log: (read.append(log.path.name), read_meta(log))[1])
    store.reconcile_index()
    assert read == []
    SessionStore(tmp_path / "sessions").update_session("s2", title="changed elsewhere")
    read.clear()
    assert store.reconcile_index() == {"s2"}
    assert set(read) == {"s2"}


def test_a_sweep_leaves_a_row_this_process_changed_meanwhile(tmp_path: Path, monkeypatch) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main", title="before")
    store.close()
    store = SessionStore(tmp_path / "sessions")
    read_meta = SessionLog.read_meta
    raced: list[bool] = []

    def read_then_renamed(log):
        meta = read_meta(log)
        if not raced:
            raced.append(True)
            store.update_session("s1", title="renamed meanwhile")
        return meta

    monkeypatch.setattr(SessionLog, "read_meta", read_then_renamed)
    store.reconcile_index()
    assert raced and store.list_sessions()[0]["title"] == "renamed meanwhile"
    assert _filed(store)["s1"]["title"] == "renamed meanwhile"


@pytest.mark.parametrize("damage", [
    lambda path: path.unlink(), lambda path: path.write_text("{", encoding="utf-8"),
], ids=["missing", "damaged"])
def test_a_lost_registry_is_made_from_metadata_alone(tmp_path: Path, monkeypatch, damage) -> None:
    store = SessionStore(tmp_path / "sessions")
    for sid in ("s1", "s2"):
        store.create_session(sid, "main", title=f"title {sid}")
        store.append_message(sid, {"id": "m1", "role": "user", "content": f"question {sid}"})
        store.append_message(sid, {"id": "m2", "role": "assistant", "content": "answer", "predecessor": "m1"})
    store.append_message("no meta id", {"id": "m1", "role": "user", "content": "hello"})
    store.update_session("draft", permission_mode="ask")
    store.set_archived("s2", True)
    store.close()
    before = _filed(store)
    damage(store._index_path())

    folded: list[str] = []
    monkeypatch.setattr(SessionLog, "list_history", lambda log: folded.append(log.path.name) or [])
    rebuilt = SessionStore(tmp_path / "sessions")
    assert folded == []
    rows = {row["id"]: row for row in rebuilt.list_sessions(limit=None, include_archived=True)}
    created = rows["no meta id"].pop("created_at")  # never recorded: the log file's time
    assert created is not None and rows == before


def test_postgres_gets_only_the_changed_rows(tmp_path: Path) -> None:
    from contextlib import contextmanager

    class Registry:
        def __init__(self):
            self.statements: list[tuple[str, str]] = []

        @contextmanager
        def transaction(self):
            yield

        def execute(self, sql, params):
            self.statements.append((sql.split()[0], params[0]))

        def close(self):
            pass

    store = SessionStore(tmp_path / "sessions")
    for sid in ("s1", "s2", "s3"):
        store.create_session(sid, "main", title=sid)
    store._pg_registry_store = registry = Registry()
    told: list[str] = []
    store._publish_remote_invalidation = lambda _sid=None, *, kind="index": told.append(kind)
    store.update_session("s2", title="new")
    assert registry.statements == [("INSERT", "s2")] and told == ["index"]
    store._save_index()  # nothing changed since
    assert registry.statements == [("INSERT", "s2")] and told == ["index"]


# What the rows were made from, over a restart


def _swept(tmp_path: Path, monkeypatch) -> tuple[SessionStore, list[str]]:
    """A new process's store after its first sweep, and whose metadata that sweep read."""
    from openprogram.state.store.session.files.session_log import SessionLog

    store = SessionStore(tmp_path / "sessions")
    read: list[str] = []
    real = SessionLog.read_meta
    with monkeypatch.context() as patch:
        patch.setattr(SessionLog, "read_meta", lambda self: read.append(self.path.name) or real(self))
        store.reconcile_index()
    return store, read


def test_a_restart_reads_only_the_conversations_that_changed(tmp_path: Path, monkeypatch) -> None:
    ids = [f"s{n}" for n in range(index_module._ROW_LOGS_AFTER)]
    store = SessionStore(tmp_path / "sessions")
    for sid in ids:
        store.create_session(sid, "main", title=sid, updated_at=10.0)
    store.close()

    store, read = _swept(tmp_path, monkeypatch)
    assert sorted(set(read)) == sorted(ids), "nothing is known yet"
    store.close()
    store, read = _swept(tmp_path, monkeypatch)
    assert read == []
    store.close()

    # Another program renames one in its log only, and one row is edited in the file.
    log = _chats(tmp_path) / "s1" / "main.jsonl"
    with open(log, "ab") as handle:
        handle.write(encode_record(time.time_ns(), "meta.patch", {"set": {"title": "renamed"}}))
    rows = _filed(store)
    rows["s2"]["title"] = "not what the log says"
    store._index_path().write_text(json.dumps(rows), encoding="utf-8")

    store, read = _swept(tmp_path, monkeypatch)
    assert set(read) == {"s1", "s2"}
    assert store._index["s1"]["title"] == "renamed"
    assert store._index["s2"]["title"] == "s2"
    store.close()


@pytest.mark.parametrize("module", ["index", "service", "files.session_log"])
def test_rows_made_by_other_code_are_made_again(tmp_path: Path, monkeypatch, module: str) -> None:
    """A version that adds a field to the rows changes ``service`` alone; without
    it here, a conversation nobody writes to would never get that field."""
    import importlib

    ids = [f"s{n}" for n in range(index_module._ROW_LOGS_AFTER)]
    store = SessionStore(tmp_path / "sessions")
    for sid in ids:
        store.create_session(sid, "main", title=sid, updated_at=10.0)
    store.reconcile_index()
    store._keep_row_logs()
    store.close()
    another = tmp_path / "another_version.py"
    another.write_text("", encoding="utf-8")
    package = "openprogram.state.store.session."
    name = package + (module if "." in module else f"session_store.{module}")
    monkeypatch.setattr(importlib.import_module(name), "__file__", str(another))
    store, read = _swept(tmp_path, monkeypatch)
    assert sorted(set(read)) == sorted(ids)
    store.close()


def test_a_damaged_list_of_read_logs_only_costs_reading_again(tmp_path: Path, monkeypatch) -> None:
    ids = [f"s{n}" for n in range(index_module._ROW_LOGS_AFTER)]
    store = SessionStore(tmp_path / "sessions")
    for sid in ids:
        store.create_session(sid, "main", title=sid, updated_at=10.0)
    store.reconcile_index()
    store._keep_row_logs()
    store.close()
    path = store.root_path / index_module._ROW_LOGS_FILE
    whole = path.read_text(encoding="utf-8")
    entry = json.loads(whole)
    entry["rows"] = {sid: [row[0], 5, *row[2:]] for sid, row in entry["rows"].items()}
    for damage in (whole[:-20], "[]", json.dumps(entry)):
        path.write_text(damage, encoding="utf-8")
        store, read = _swept(tmp_path, monkeypatch)
        assert sorted(set(read)) == sorted(ids)
        store.close()
