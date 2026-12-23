from __future__ import annotations

import threading
from pathlib import Path

import pytest

from openprogram.state.store.session.nodes import Call
from openprogram.state.store.record import close_all
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.session.session_node_writer import SessionNodeWriter


def test_metadata_updates_preserve_activity_time_and_order(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("older", "main", title="old", updated_at=10.0)
    store.create_session("newer", "main", title="new", updated_at=20.0)

    store.update_session("older", title="renamed", pinned=True, unread=False)

    assert store.get_session("older")["updated_at"] == 10.0
    assert [row["id"] for row in store.list_sessions()] == ["newer", "older"]
    on_disk = SessionStore(tmp_path / "sessions").read_disk_meta("older")
    assert on_disk["updated_at"] == 10.0


def test_list_sessions_returns_row_snapshots(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main", title="original", updated_at=10.0)

    rows = store.list_sessions()
    rows[0]["title"] = "caller mutation"

    assert store.list_sessions()[0]["title"] == "original"


def test_append_advances_the_field_and_the_row_with_one_time(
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
    on_disk = SessionStore(tmp_path / "sessions").read_disk_meta("s1")
    assert on_disk["updated_at"] == 30.0


def test_side_branch_append_moves_both(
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
    on_disk = SessionStore(tmp_path / "sessions").read_disk_meta("s1")
    assert on_disk["updated_at"] == 40.0


def test_set_head_preserves_activity_time(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main", updated_at=10.0)

    store.set_head("s1", None)

    assert store.get_session("s1")["updated_at"] == 10.0
    assert store.list_sessions()[0]["updated_at"] == 10.0
    on_disk = SessionStore(tmp_path / "sessions").read_disk_meta("s1")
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
    on_disk = SessionStore(tmp_path / "sessions").read_disk_meta("s1")
    assert on_disk["updated_at"] == activity_at


def test_the_row_of_the_later_write_stays_when_the_catalog_is_written_in_the_other_order(tmp_path, monkeypatch) -> None:
    """The one that writes a row reads the record then, so that the order of the two does not matter."""
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main", title="initial", updated_at=10.0)
    note, held, go_on = store._note_written, threading.Event(), threading.Event()

    def late(conversation):
        if conversation.read_meta()["title"] == "older write":
            held.set()
            assert go_on.wait(30)
        note(conversation)

    monkeypatch.setattr(store, "_note_written", late)
    older = threading.Thread(target=store.update_session, args=("s1",), kwargs={"title": "older write"})
    older.start()
    assert held.wait(30)
    newer = threading.Thread(target=SessionStore(store.root_path).update_session, args=("s1",),
                             kwargs={"title": "newer write"})
    newer.start()
    go_on.set()
    older.join(30), newer.join(30)
    assert not older.is_alive() and not newer.is_alive()
    assert store.list_sessions()[0]["title"] == "newer write"


# The list and the records


def test_every_metadata_write_brings_the_whole_row_along(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main", title="t", updated_at=10.0)
    store.update_session("s1", model_override="m1", harness="codex")
    store.update_session_dict("s1", "external_archive_sync", lambda _now: {"state": "done"})
    store.clear_session_field("s1", "model_override", when=lambda _meta: True)
    [row] = store.list_sessions()
    assert row["external_archive_sync"] == {"state": "done"}
    assert row["harness"] == "codex" and row.get("model_override") is None
    assert row["updated_at"] == 10.0


def test_a_conversation_begun_with_a_message_is_listed(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.append_message("s1", {"id": "m1", "role": "user", "content": "hello"})
    store.update_session("s1", title="named")
    assert [(row["id"], row["title"]) for row in store.list_sessions()] == [("s1", "named")]


def test_an_idle_look_reads_no_conversation(tmp_path: Path, monkeypatch) -> None:
    from openprogram.state.store.session.conversation import Conversation

    store = SessionStore(tmp_path / "sessions")
    for sid in ("s1", "s2", "s3"):
        store.create_session(sid, "main", title=sid)
    store.reconcile_index()
    read: list[str] = []
    ask = Conversation.ask
    monkeypatch.setattr(Conversation, "ask", lambda self, *args: (read.append(self.session_id), ask(self, *args))[1])
    assert store.reconcile_index() == set() and read == []


@pytest.mark.parametrize("damage", [
    lambda path: path.unlink(), lambda path: path.write_text("{", encoding="utf-8"),
], ids=["missing", "damaged"])
def test_a_lost_catalog_is_made_from_the_records(tmp_path: Path, damage) -> None:
    store = SessionStore(tmp_path / "sessions")
    for sid in ("s1", "s2"):
        store.create_session(sid, "main", title=f"title {sid}")
        store.append_message(sid, {"id": "m1", "role": "user", "content": f"question {sid}"})
        store.append_message(sid, {"id": "m2", "role": "assistant", "content": "answer", "predecessor": "m1"})
    store.append_message("no title", {"id": "m1", "role": "user", "content": "hello"})
    store.update_session("draft", permission_mode="ask")
    store.set_archived("s2", True)
    before = store.list_sessions(limit=None, include_archived=True)
    assert {row["id"] for row in before} == {"s1", "s2", "no title"}
    file = Path(store.catalog.path)
    close_all()
    for path in file.parent.glob("catalog.sqlite-*"):
        path.unlink()
    damage(file)

    assert SessionStore(tmp_path / "sessions").list_sessions(limit=None, include_archived=True) == before
