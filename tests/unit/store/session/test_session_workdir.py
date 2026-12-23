"""A conversation has a folder of its own for files, made when it is asked for."""
from __future__ import annotations

from openprogram.state.store.session.session_store import SessionStore


def test_the_folder_lies_beside_the_record_and_is_made_when_asked_for(tmp_path):
    store = SessionStore(tmp_path / "sessions")
    assert store.session_workdir("s1") is None
    store.create_session("s1", "main")
    folder = store._session_dir("s1") / "work"
    assert not folder.exists()
    assert store.session_workdir("s1") == folder and folder.is_dir()
