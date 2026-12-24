"""Deleting a conversation on a disk that takes no byte more."""
from __future__ import annotations

import errno
import json
import os
import sqlite3
from pathlib import Path

import pytest

from openprogram.host._platform.disk_space import DiskFull
from openprogram.state.store.catalog import open_catalog
from openprogram.state.store.catalog import removal as whole
from openprogram.state.store.record import Record, database, finish_deletions, is_deleted, open_record, removal
from tests.support.conversation_record import user


def _full(*_args, **_kwargs):
    raise OSError(errno.ENOSPC, "No space left on device")


def _full_database(*_args, **_kwargs):
    error = sqlite3.OperationalError("database or disk is full")
    error.sqlite_errorcode = sqlite3.SQLITE_FULL
    raise error


@pytest.fixture
def kept(root: Path) -> Record:
    """A conversation at rest with a file, that follows another agent's session."""
    record = open_record("kept", create=True, root=root)
    user(record, "a", "words")
    with record.write() as w:
        w.put("source", "codex:thread-1", {"at": 1})
    (Path(record.folder) / "files").mkdir(exist_ok=True)
    (Path(record.folder) / "files" / "picture").write_bytes(b"x" * 50_000)
    record.rest()
    return record


@pytest.fixture
def no_room(monkeypatch):
    """No write of a record and no note succeeds, until ``free()`` or until ``when_gone`` is off the disk."""
    state = {"full": True, "when_gone": None}
    connect, note = database.Database._connect, removal.write_json_atomic

    def full() -> bool:
        gone = state["when_gone"]
        return state["full"] and not (gone is not None and gone())
    monkeypatch.setattr(database.Database, "_connect", lambda self, mode: _full_database() if full() else connect(self, mode))
    monkeypatch.setattr(removal, "write_json_atomic", lambda *a, **k: _full() if full() else note(*a, **k))
    return state


def _mark(root: Path, name: str = "kept") -> dict:
    return json.loads((root / ".deleted" / name).read_text(encoding="utf-8"))


def test_what_the_conversation_held_makes_room_for_the_note(kept: Record, root: Path, no_room) -> None:
    no_room["when_gone"] = lambda: not list(root.glob(".trash/*/files/picture")) and not (root / "kept").exists()
    assert removal.delete(kept) is True
    assert not (root / "kept").exists() and not list((root / ".trash").iterdir())
    assert is_deleted(root, "kept")
    assert _mark(root)["id"] == "kept" and list(_mark(root)["sources"]) == ["codex:thread-1"], "read without a journal"


def test_a_deletion_that_could_not_be_noted_is_noted_by_the_next_pass(kept: Record, root: Path, no_room) -> None:
    assert removal.delete(kept) is False
    assert not (root / "kept").exists(), "the conversation is gone all the same"
    [left] = (root / ".trash").iterdir()
    assert left.name.startswith("kept.") and not list(left.iterdir()), "all that takes space is gone"
    assert not is_deleted(root, "kept")

    no_room["full"] = False
    assert finish_deletions(root) == 0
    assert is_deleted(root, "kept") and not list((root / ".trash").iterdir())


def test_one_put_back_from_a_backup_meanwhile_stays(kept: Record, root: Path, no_room) -> None:
    removal.delete(kept)
    no_room["full"] = False
    again = open_record("kept", create=True, root=root)
    user(again, "b", "put back")
    assert finish_deletions(root) == 0
    assert not is_deleted(root, "kept") and again.node("b") is not None


def test_a_conversation_that_cannot_be_moved_is_not_touched(kept: Record, root: Path, no_room, monkeypatch) -> None:
    monkeypatch.setattr(removal, "_move_away", lambda *_a, **_k: False)     # Windows, while another process has it open
    with pytest.raises(DiskFull):
        removal.delete(kept)
    no_room["full"] = False
    assert kept.node("a") is not None and kept.item("field", "removed") is None
    assert (root / "kept" / "files" / "picture").exists() and not is_deleted(root, "kept")


def test_a_deletion_noted_in_the_record_only_goes_on(kept: Record, root: Path, monkeypatch) -> None:
    """The record takes the mark, and then the disk is full."""
    monkeypatch.setattr(removal, "write_json_atomic", _full)
    assert removal.delete(kept) is False
    assert not (root / "kept").exists()
    monkeypatch.undo()
    finish_deletions(root)
    assert is_deleted(root, "kept")


def test_another_error_stays_an_error(kept: Record, root: Path, monkeypatch) -> None:
    def refused(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Access is denied")
    monkeypatch.setattr(removal, "write_json_atomic", refused)
    with pytest.raises(PermissionError):
        removal.delete(kept)
    assert (root / "kept").exists()


def test_a_catalog_without_room_does_not_undo_the_deletion(kept: Record, root: Path, monkeypatch) -> None:
    catalog = open_catalog(root)
    catalog.update(kept)
    monkeypatch.setattr(type(catalog), "forget", _full_database)
    assert whole.delete(kept) is False
    assert is_deleted(root, "kept") and catalog.conversation("kept") is not None
    monkeypatch.undo()
    whole.forget(root, "kept")
    assert catalog.conversation("kept") is None


def test_the_folder_of_a_long_name_is_found_again(root: Path, no_room) -> None:
    no_room["full"] = False
    record = open_record("slack:team.name.1", create=True, root=root)
    user(record, "a", "x")
    record.rest()
    no_room["full"] = True
    removal.delete(record)
    no_room["full"] = False
    finish_deletions(root)
    assert is_deleted(root, "slack:team.name.1")
    assert _mark(root, os.path.basename(record.folder))["id"] == "slack:team.name.1"
