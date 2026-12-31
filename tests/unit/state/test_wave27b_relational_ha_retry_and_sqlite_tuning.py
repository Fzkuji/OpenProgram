"""Wave 27B tests: SQLite tuning of RelationalStore & StateAdapter, lock retry & tx leak fix."""
from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from openprogram.state.backend_adapter import LocalSQLiteStateAdapter
from openprogram.state.relational import (
    RelationalStore,
    is_transient_sqlite_lock_error,
)


class _FlakySqliteConn:
    """Wrapper around sqlite3.Connection that injects transient SQLite lock OperationalErrors."""

    def __init__(self, inner: sqlite3.Connection) -> None:
        self._inner = inner
        self.fail_rules: list[tuple[str | None, Exception]] = []

    def queue_lock_error(self, msg: str = "database is locked", *, match_sql: str | None = None) -> None:
        self.fail_rules.append((match_sql, sqlite3.OperationalError(msg)))

    def execute(self, sql: str, params=()):
        if self.fail_rules:
            match_sql, exc = self.fail_rules[0]
            if match_sql is None or match_sql in sql.upper():
                self.fail_rules.pop(0)
                raise exc
        return self._inner.execute(sql, params) if params else self._inner.execute(sql)

    def commit(self) -> None:
        self._inner.commit()

    def rollback(self) -> None:
        self._inner.rollback()

    def close(self) -> None:
        self._inner.close()

    def __getattr__(self, item: str) -> Any:
        return getattr(self._inner, item)


def test_sqlite_wal_high_concurrency_pragmas_enabled(tmp_path) -> None:
    store = RelationalStore(db_path=tmp_path / "rel.db", store_name="w27b_pragma")
    try:
        assert str(store.fetchone("PRAGMA journal_mode")[0]).lower() == "wal"
        assert int(store.fetchone("PRAGMA synchronous")[0]) == 1  # NORMAL
        assert int(store.fetchone("PRAGMA busy_timeout")[0]) == 10000
        assert int(store.fetchone("PRAGMA temp_store")[0]) == 2  # MEMORY
        assert int(store.fetchone("PRAGMA cache_size")[0]) == -16000
    finally:
        store.close()

    adapter = LocalSQLiteStateAdapter(tmp_path / "adapter.db")
    try:
        assert str(adapter._conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert int(adapter._conn.execute("PRAGMA synchronous").fetchone()[0]) == 1
        assert int(adapter._conn.execute("PRAGMA busy_timeout").fetchone()[0]) == 10000
        assert int(adapter._conn.execute("PRAGMA temp_store").fetchone()[0]) == 2
        assert int(adapter._conn.execute("PRAGMA cache_size").fetchone()[0]) == -16000
        reader = adapter._get_reader_conn()
        assert int(reader.execute("PRAGMA busy_timeout").fetchone()[0]) == 10000
        assert int(reader.execute("PRAGMA temp_store").fetchone()[0]) == 2
        assert int(reader.execute("PRAGMA cache_size").fetchone()[0]) == -8000
        assert int(reader.execute("PRAGMA query_only").fetchone()[0]) == 1
    finally:
        adapter.close()


def test_sqlite_transient_lock_retry_and_tx_state_leak_fix() -> None:
    raw = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
    raw.row_factory = sqlite3.Row
    flaky = _FlakySqliteConn(raw)
    store = RelationalStore(
        conn=flaky,
        store_name="w27b_sqlite_retry",
        sqlite_lock_max_retries=3,
        sqlite_lock_base_delay_s=0.0,
    )
    try:
        store.execute("CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, val TEXT NOT NULL)")

        # Transient busy/locked failures on execute() retry and succeed cleanly.
        flaky.queue_lock_error("database is locked", match_sql="INSERT INTO ITEMS")
        flaky.queue_lock_error("database schema is busy", match_sql="INSERT INTO ITEMS")
        store.execute("INSERT INTO items (val) VALUES (?)", ("ok-1",))
        assert store.health_check()["sqlite_lock_retries"] == 2

        # Transient lock failures on transaction() BEGIN IMMEDIATE also retry cleanly.
        flaky.queue_lock_error("database is locked", match_sql="BEGIN IMMEDIATE")
        with store.transaction():
            store.execute("INSERT INTO items (val) VALUES (?)", ("ok-2",))
        assert store.health_check()["sqlite_lock_retries"] == 3
        assert len(store.fetchall("SELECT val FROM items")) == 2

        # Non-lock OperationalError must NEVER retry.
        with pytest.raises(sqlite3.OperationalError):
            store.execute("SELECT * FROM does_not_exist_w27b")
        assert store.health_check()["sqlite_lock_retries"] == 3
    finally:
        store.close()

    # Exhausted BEGIN IMMEDIATE retries must NOT leak _in_tx=True or _tx_depth > 0.
    raw2 = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
    raw2.row_factory = sqlite3.Row
    flaky2 = _FlakySqliteConn(raw2)
    store2 = RelationalStore(
        conn=flaky2,
        store_name="w27b_tx_leak",
        sqlite_lock_max_retries=1,
        sqlite_lock_base_delay_s=0.0,
    )
    try:
        store2.execute("CREATE TABLE t (v TEXT)")
        flaky2.queue_lock_error("database is locked", match_sql="BEGIN IMMEDIATE")
        flaky2.queue_lock_error("database is locked", match_sql="BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            with store2.transaction():
                raise AssertionError("body must not run when BEGIN IMMEDIATE fails")
        assert store2._in_tx is False
        assert store2._tx_depth == 0
        # Subsequent transaction succeeds without leaked depth or savepoint errors.
        with store2.transaction():
            store2.execute("INSERT INTO t (v) VALUES (?)", ("recovered",))
        assert [r["v"] for r in store2.fetchall("SELECT v FROM t")] == ["recovered"]
    finally:
        store2.close()


class _FakeCancelledError(BaseException):
    """Simulates asyncio.CancelledError / KeyboardInterrupt BaseException abort."""


def test_sqlite_transaction_base_exception_rollback_safety(tmp_path) -> None:
    store = RelationalStore(db_path=tmp_path / "cancel.db", store_name="w27b_cancel")
    try:
        store.execute("CREATE TABLE t (v TEXT)")
        with pytest.raises(_FakeCancelledError):
            with store.transaction():
                store.execute("INSERT INTO t (v) VALUES (?)", ("uncommitted",))
                raise _FakeCancelledError("cancelled")
        assert store._in_tx is False
        assert store._tx_depth == 0
        assert store.fetchall("SELECT v FROM t") == []
    finally:
        store.close()


def test_sqlite_runs_one_statement_for_all_rows(tmp_path, monkeypatch) -> None:
    """``executemany`` is one statement for SQLite, whole or not at all, inside a transaction or not."""
    store = RelationalStore(db_path=tmp_path / "many.db", store_name="many")
    store.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    single = []
    real = store.execute
    monkeypatch.setattr(store, "execute", lambda sql, params=(): single.append(sql) or real(sql, params))
    assert store.executemany("INSERT INTO t VALUES (?, ?)", ((i, "a") for i in range(100))).rowcount == 100
    with store.transaction():
        assert store.executemany("UPDATE t SET v = ? WHERE id = ?", [("b", 1), ("b", 500)]).rowcount == 1
    with pytest.raises(sqlite3.IntegrityError):
        store.executemany("INSERT INTO t VALUES (?, ?)", [(100, "c"), (1, "c")])
    assert not single
    assert [tuple(row) for row in real("SELECT count(*), max(id) FROM t").fetchall()] == [(100, 99)]
    store.close()


def test_only_a_locked_database_is_tried_again() -> None:
    assert is_transient_sqlite_lock_error(sqlite3.OperationalError("database is locked")) is True
    assert is_transient_sqlite_lock_error(sqlite3.OperationalError("no such table: foo")) is False
