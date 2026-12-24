"""The space kept for deleting: made while the disk is low, given back when a deletion needs it."""
from __future__ import annotations

import errno
import os
import sqlite3
from pathlib import Path

import pytest

from openprogram.host._platform import disk_space
from openprogram.operations.storage import clearing, limits
from openprogram.runtime.context.session_database import default_db
from openprogram.state import disk_reserve, disk_room
from openprogram.state.store.record import close_all


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home"
    state = home / ".openprogram"
    state.mkdir(parents=True)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.delenv("OPENPROGRAM_DATA_DIR", raising=False)
    # The process-wide store belongs to the state directory of whichever test asked first.
    monkeypatch.setattr("openprogram.state.store.session.session_store.shared._default_store", None)
    yield state
    close_all()


@pytest.fixture
def left(state, monkeypatch):
    """Set what the disk has left; the reserve takes its part of it."""
    disk = {"free": 10 ** 11}

    def space(_path) -> disk_space.Space:
        held = disk_reserve.BYTES if (state / disk_reserve.FILE).exists() else 0
        return disk_space.Space(disk["free"] - held, 10 ** 12)
    monkeypatch.setattr(disk_space, "space_of", space)
    return lambda free: disk.update(free=free)


def test_it_is_made_once_the_disk_is_low_and_given_back_when_it_is_full(state, left) -> None:
    kept = state / disk_reserve.FILE
    assert disk_room.has_room_for_a_turn() and not kept.exists(), "a disk with much space needs none yet"
    left(10 ** 9)
    assert disk_room.has_room_for_a_turn() and kept.stat().st_size == disk_reserve.BYTES
    assert disk_reserve.use() is False and kept.exists(), "there is room without it"

    left(disk_reserve.BYTES)        # nothing beside it
    assert disk_reserve.use() is True and not kept.exists()
    disk_reserve.keep()
    assert not kept.exists(), "what little there is goes to what is still to be written"
    assert disk_reserve.use() is False


def test_the_daily_pass_makes_it_on_any_disk(state, left) -> None:
    limits.apply()
    assert (state / disk_reserve.FILE).stat().st_size == disk_reserve.BYTES


def test_a_disk_that_refuses_it_stops_nothing(state, left, monkeypatch) -> None:
    def refuse(*_args):
        raise OSError(errno.ENOSPC, "No space left on device")
    left(10 ** 9)
    monkeypatch.setattr(os, "fsync", refuse)
    disk_reserve.keep()
    assert list(state.iterdir()) == []


def test_clearing_begins_with_it_and_makes_it_again(state, left, monkeypatch) -> None:
    disk_reserve.keep()
    (state / "logs").mkdir()
    (state / "logs" / "runtime.log").write_bytes(b"x" * 1000)
    left(disk_reserve.BYTES)
    seen = []

    def logs():
        seen.append((state / disk_reserve.FILE).exists())
        left(10 ** 9)
        return 1000, 0
    monkeypatch.setitem(clearing._CLEAR, "logs", logs)
    clearing.clear("logs")
    assert seen == [False] and (state / disk_reserve.FILE).exists()


def test_a_conversation_is_deleted_on_a_full_disk(state, left, monkeypatch) -> None:
    """Without the reserve, and with every database that is not open yet refusing."""
    from openprogram.state.store.record import database

    db = default_db()
    for name in ("one", "two"):
        db.create_session(name, "main", title=name)
        db.append_message(name, {"id": f"{name}-m", "role": "user", "content": "words"})
        db.catalog.update(db._open(name)[0].record)
    close_all()
    left(0)
    connect = database.Database._connect

    def full(self, mode):
        if Path(self.path).parent.parent.name == "conversations":
            error = sqlite3.OperationalError("disk I/O error")      # what the index of a journal gives
            error.sqlite_errorcode = 4874
            raise error
        return connect(self, mode)
    monkeypatch.setattr(database.Database, "_connect", full)
    db.delete_session("one")
    assert not db._session_dir("one").exists()
    assert [row["id"] for row in db.list_sessions()] == ["two"]
    db.create_session("one", "main")
    assert not db._session_dir("one").exists(), "nothing brings it back"
