"""A private conversation is in no list, search or backup, and its deletion leaves nothing."""
from __future__ import annotations

import tarfile
import time
from pathlib import Path

import pytest

from openprogram.state.store.record import close_all, open_record
from openprogram.state.store.session.session_store import SessionStore

PRIVATE = {"title": "Private chat", "private": True, "_user_titled": True}


@pytest.fixture
def store(tmp_path: Path):
    store = SessionStore(tmp_path / "state" / "projects")
    for id, word, fields in (("local_open", "zebra", {"title": "Open"}), ("local_hidden", "giraffe", PRIVATE)):
        store.create_session(id, "main", **fields)
        store.append_message(id, {"id": f"{id}-1", "role": "user", "content": f"hello {word}", "timestamp": time.time()})
    yield store
    store.close()
    close_all()


def test_no_list_has_it_and_its_row_holds_nothing_it_says(store):
    assert [row["id"] for row in store.list_sessions()] == ["local_open"]
    assert store.count_sessions() == 1
    [row] = store.private_sessions()
    assert (row["id"], row["title"], row.get("preview") or "") == ("local_hidden", "Private chat", "")
    store.catalog.compare()
    assert [row["id"] for row in store.list_sessions()] == ["local_open"]


def test_the_search_index_has_none_of_its_words(store):
    index = store.get_search_index()
    for id in ("local_open", "local_hidden"):
        index.update(open_record(id, root=store.conversations_path))
    assert [hit.conversation for hit in index.find("zebra").hits] == ["local_open"]
    assert list(index.find("giraffe").hits) == []


def test_its_folder_goes_with_it(store):
    folder = Path(store.conversations_path) / "local_hidden"
    assert folder.exists()
    store.delete_session("local_hidden")
    assert not folder.exists()
    assert store.private_sessions() == []


def test_a_backup_leaves_it_out(store, tmp_path, monkeypatch):
    from openprogram.operations import backup

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    with tarfile.open(backup.create_backup(label="x")) as archive:
        names = archive.getnames()
    assert any("local_open" in name for name in names)
    assert not any("local_hidden" in name for name in names)
