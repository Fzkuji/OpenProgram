"""Another app's SQLite database, read while the app writes to it."""
from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from openprogram.models.gateway.edit.text import open_untouched


@pytest.fixture
def store(tmp_path) -> Path:
    path = tmp_path / "app.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("CREATE TABLE seen (value)")
        conn.execute("INSERT INTO seen VALUES (1)")
    conn.close()
    return path


def _value(path: Path):
    with open_untouched(path) as conn:
        return conn.execute("SELECT value FROM seen").fetchone()[0]


def test_what_only_the_write_ahead_log_holds_is_read(store) -> None:
    app = sqlite3.connect(store)
    try:
        app.execute("UPDATE seen SET value = 2")
        app.commit()
        beside = sorted(p.name for p in store.parent.iterdir())
        assert "app.sqlite-wal" in beside and _value(store) == 2
        assert sorted(p.name for p in store.parent.iterdir()) == beside
    finally:
        app.close()


def test_a_log_the_app_moves_into_its_database_meanwhile_is_no_error(store, monkeypatch) -> None:
    """The app closes between the look at its log and the copy of it: SQLite
    then writes the log into the database and deletes it."""
    app = sqlite3.connect(store)
    app.execute("UPDATE seen SET value = 3")
    app.commit()
    copy, copied = shutil.copyfile, []

    def closes_first(source, target):
        copied.append(Path(source).name)
        if len(copied) == 2:
            app.close()
        return copy(source, target)

    monkeypatch.setattr(shutil, "copyfile", closes_first)
    assert _value(store) == 3
    assert copied == ["app.sqlite", "app.sqlite-wal"] and not store.with_name("app.sqlite-wal").exists()


def test_a_database_that_is_none_is_an_error(tmp_path) -> None:
    (tmp_path / "x.sqlite").write_bytes(b"no database" * 100)
    with pytest.raises(sqlite3.Error):
        _value(tmp_path / "x.sqlite")
