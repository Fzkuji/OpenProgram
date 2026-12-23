"""A conversation's folder is looked for once, and again whenever it can be another."""
from __future__ import annotations

import shutil

import pytest

from openprogram.state.store.project import project_store
from openprogram.state.store.session.files.placement import nested_session_dir, record_delete_intent
from openprogram.state.store.session.session_store import SessionStore, shared


@pytest.fixture
def searches(monkeypatch):
    """How often a store looked for a folder."""
    made: list[str] = []
    find = shared.resolve_existing_dir

    def counted(root, session_id, **kwargs):
        made.append(session_id)
        return find(root, session_id, **kwargs)

    monkeypatch.setattr(shared, "resolve_existing_dir", counted)
    # The registry is only relied on once it is older than this.
    monkeypatch.setattr(project_store, "_SNAPSHOT_SETTLE_NS", 0)
    return made


def _reply(store: SessionStore, session_id: str = "s") -> None:
    store.create_session(session_id, "main")
    store.append_message(session_id, {"id": "r", "role": "assistant", "content": ""})


@pytest.mark.parametrize("own_root", [True, False])
def test_the_pieces_of_a_streamed_reply_look_for_the_folder_once(tmp_path, searches, own_root):
    store = SessionStore(tmp_path / "sessions") if own_root else SessionStore()
    _reply(store)
    store.get_session("s")
    searches.clear()
    for index in range(50):
        store.update_stream_progress("s", "r", change={"stream_seq": index}, output="x" * index)
    assert len(searches) <= 1
    assert store.get_node("s", "r").output == "x" * 49


def test_a_conversation_bound_to_a_project_is_looked_for_again(tmp_path, searches):
    store = SessionStore()
    _reply(store)
    home = store._session_dir("s")
    assert store._session_dir("s") == home
    folder = tmp_path / "work"
    folder.mkdir()
    project = project_store.resolve_project(folder)
    project_store.bind_session("s", project.id)
    moved = nested_session_dir(store.root_path, project.id, "s")
    moved.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(home, moved)
    assert store._session_dir("s") == moved


def test_a_folder_another_store_recorded_is_found(tmp_path, searches):
    store, other = SessionStore(tmp_path / "sessions"), SessionStore(tmp_path / "sessions")
    _reply(store)
    home = store._session_dir("s")
    elsewhere = tmp_path / "elsewhere" / "s"
    shutil.copytree(home, elsewhere)
    other._save_locations({"s": str(elsewhere)})
    assert store._session_dir("s") == elsewhere


def test_a_deleted_conversation_takes_no_more_of_its_reply(tmp_path, searches):
    store = SessionStore(tmp_path / "sessions")
    _reply(store)
    log = store._session_dir("s") / "main.jsonl"
    before = log.read_bytes()
    record_delete_intent(store.root_path, "s", {})
    with pytest.raises(RuntimeError, match="session deleted"):
        store.update_stream_progress("s", "r", change={"stream_seq": 1}, output="late")
    assert log.read_bytes() == before


def test_the_places_remembered_are_bounded(tmp_path, searches, monkeypatch):
    monkeypatch.setattr(shared, "PLACED_LIMIT", 3)
    store = SessionStore(tmp_path / "sessions")
    for index in range(8):
        store.create_session(f"s{index}", "main")
        store._session_dir(f"s{index}")
        assert len(store._placed) <= 3
