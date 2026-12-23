"""A copied or moved state directory keeps to its own conversations."""
from __future__ import annotations

import shutil
from pathlib import Path

from openprogram.state.store.record import close_all
from openprogram.state.store.session.session_store import SessionStore


def _files(folder: Path) -> dict[str, bytes]:
    return {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def test_a_copy_never_writes_the_conversation_it_was_copied_from(tmp_path):
    original = SessionStore(tmp_path / "original" / "projects")
    original.create_session("s1", "main", title="kept")
    close_all()
    shutil.copytree(tmp_path / "original", tmp_path / "copy")
    folder = original._session_dir("s1")
    before = _files(folder)

    copy = SessionStore(tmp_path / "copy" / "projects")
    assert copy._session_dir("s1") == tmp_path / "copy" / folder.relative_to(tmp_path / "original")
    copy.append_message("s1", {"id": "m1", "role": "user", "content": "only in the copy"})
    copy.update_session("s1", title="renamed in the copy")
    close_all()

    assert _files(folder) == before
    assert [row["title"] for row in original.list_sessions()] == ["kept"]
    assert [row["title"] for row in copy.list_sessions()] == ["renamed in the copy"]
