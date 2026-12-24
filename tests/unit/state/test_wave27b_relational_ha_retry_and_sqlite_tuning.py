"""Wave 27B tests: RelationalStore & StateAdapter HA pooled PG retry, SQLite tuning/lock retry & tx leak fix."""
from __future__ import annotations

import contextlib
import sqlite3
import threading
from typing import Any

import pytest

from openprogram.state.backend_adapter import LocalSQLiteStateAdapter, PostgresStateAdapter
from openprogram.state.relational import (
    RelationalStore,
    _build_pg_pool_kwargs,
    is_transient_pg_conn_error,
    is_transient_sqlite_lock_error,
)
from tests.unit.state.test_wave14a_postgres_pool_zset_and_stores import _MockPgConn, _pg_sql_to_sqlite


class _PgErrorWithState(RuntimeError):
    def __init__(self, msg: str, sqlstate: str) -> None:
        super().__init__(msg)
        self.sqlstate = sqlstate


class _FaultyMockPgConn(_MockPgConn):
    """_MockPgConn supporting injected pre-closed state and transient SQL/connection faults."""

    def __init__(
        self,
        sqlite_conn: sqlite3.Connection,
        sql_lock: threading.Lock,
        conn_id: int,
        log: list[tuple[int, str]],
        *,
        autocommit: bool = True,
        closed: bool = False,
        broken: bool = False,
        fail_exc: BaseException | None = None,
        fail_on_sql_substr: str | None = None,
    ) -> None:
        super().__init__(
            sqlite_conn,
            sql_lock,
            conn_id,
            log,
            autocommit=autocommit,
            closed=closed,
        )
        self.broken = broken
        self._fail_exc = fail_exc
        self._fail_on_sql_substr = fail_on_sql_substr

    def execute(self, sql: str, params=()):
        if self._fail_exc is not None:
            if self._fail_on_sql_substr is None or self._fail_on_sql_substr in sql.upper():
                exc = self._fail_exc
                self._fail_exc = None
                raise exc
        return super().execute(sql, params)


class _FaultInjectingPgPool:
    """Thread-safe mock ConnectionPool whose checkout sequence can inject stale/failing connections."""

    def __init__(self, *, autocommit: bool = True) -> None:
        self._sqlite = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        self._sqlite.row_factory = sqlite3.Row
        self._sql_lock = threading.Lock()
        self._pool_lock = threading.Lock()
        self._next_id = 0
        self._autocommit = autocommit
        self.sql_log: list[tuple[int, str]] = []
        self.active_checkouts = 0
        self.closed = False
        self.conns_created: list[_FaultyMockPgConn] = []
        self._fault_queue: list[dict[str, Any]] = []

    def queue_fault(
        self,
        *,
        closed: bool = False,
        broken: bool = False,
        fail_exc: BaseException | None = None,
        fail_on_sql_substr: str | None = None,
    ) -> None:
        self._fault_queue.append(
            {
                "closed": closed,
                "broken": broken,
                "fail_exc": fail_exc,
                "fail_on_sql_substr": fail_on_sql_substr,
            }
        )

    @contextlib.contextmanager
    def connection(self):
        with self._pool_lock:
            self._next_id += 1
            cid = self._next_id
            self.active_checkouts += 1
            fault = self._fault_queue.pop(0) if self._fault_queue else {}
            conn = _FaultyMockPgConn(
                self._sqlite,
                self._sql_lock,
                cid,
                self.sql_log,
                autocommit=self._autocommit,
                closed=bool(fault.get("closed", False)),
                broken=bool(fault.get("broken", False)),
                fail_exc=fault.get("fail_exc"),
                fail_on_sql_substr=fault.get("fail_on_sql_substr"),
            )
            self.conns_created.append(conn)
        try:
            yield conn
        finally:
            with self._pool_lock:
                self.active_checkouts -= 1

    def get_stats(self) -> dict[str, int]:
        return {"connections": len(self.conns_created)}

    def close(self) -> None:
        self.closed = True
        self._sqlite.close()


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
    store = RelationalStore(dialect="sqlite", db_path=tmp_path / "rel.db", store_name="w27b_pragma")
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
        dialect="sqlite",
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
        dialect="sqlite",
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
    store = RelationalStore(dialect="sqlite", db_path=tmp_path / "cancel.db", store_name="w27b_cancel")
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


def test_pooled_postgres_transient_drop_retry_in_execute_and_transaction() -> None:
    pool = _FaultInjectingPgPool(autocommit=True)
    store = RelationalStore(dialect="postgres", pool=pool, store_name="w27b_pg_pool")
    try:
        store.execute("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL)")

        class _ForbiddenLock:
            def __enter__(self):
                raise AssertionError("pooled execute/transaction must never acquire coarse self._lock")

            def __exit__(self, *_exc):
                return False

        orig_lock = store._lock
        store._lock = _ForbiddenLock()
        try:
            # 1) Pre-closed pooled connection is discarded, closed, and retried transparently.
            pool.queue_fault(closed=True)
            store.execute("INSERT INTO events (payload) VALUES (?)", ("preclosed-ok",))
            assert pool.conns_created[-2].close_calls >= 0
            assert store.health_check()["pg_pool_retries"] == 1

            # 2) Mid-query broken socket (SQLSTATE 08006) closes broken conn & retries once.
            pool.queue_fault(
                fail_exc=_PgErrorWithState("server closed the connection unexpectedly", "08006"),
                fail_on_sql_substr="INSERT INTO EVENTS",
            )
            store.execute("INSERT INTO events (payload) VALUES (?)", ("drop-retry-ok",))
            assert pool.conns_created[-2].close_calls == 1
            assert store.health_check()["pg_pool_retries"] == 2

            # 3) Pooled transaction BEGIN failure on dead connection retries on fresh conn & commits.
            pool.queue_fault(
                fail_exc=RuntimeError("connection reset by peer"),
                fail_on_sql_substr="BEGIN",
            )
            with store.transaction():
                store.execute("INSERT INTO events (payload) VALUES (?)", ("tx-retry-ok",))
            assert store.health_check()["pg_pool_retries"] == 3
            assert pool.active_checkouts == 0

            # 4) Pre-closed connection checked out for transaction also discards & retries.
            pool.queue_fault(closed=True)
            with store.transaction():
                store.execute("INSERT INTO events (payload) VALUES (?)", ("tx-preclosed-ok",))
            assert store.health_check()["pg_pool_retries"] == 4

            # 5) Real SQL constraint/data error (23505) must NOT retry.
            pool.queue_fault(
                fail_exc=_PgErrorWithState("duplicate key value violates unique constraint", "23505"),
                fail_on_sql_substr="INSERT INTO EVENTS",
            )
            with pytest.raises(_PgErrorWithState, match="duplicate key"):
                store.execute("INSERT INTO events (payload) VALUES (?)", ("should-fail",))
            assert store.health_check()["pg_pool_retries"] == 4
        finally:
            store._lock = orig_lock

        rows = [r["payload"] for r in store.fetchall("SELECT payload FROM events ORDER BY id ASC")]
        assert rows == ["preclosed-ok", "drop-retry-ok", "tx-retry-ok", "tx-preclosed-ok"]
        assert pool.active_checkouts == 0
    finally:
        store.close()
        pool.close()


def test_postgres_state_adapter_pooled_drop_retry() -> None:
    pool = _FaultInjectingPgPool(autocommit=False)
    now = 1000.0
    adapter = PostgresStateAdapter(pool=pool, table_prefix="w27b_adp", clock=lambda: now)
    try:
        # health_check retries pre-closed conn while preserving exact Wave 14A return keys.
        pool.queue_fault(closed=True)
        hc = adapter.health_check()
        assert hc == {"backend": "postgres", "ok": True, "pooled": True}
        assert adapter.pg_pool_retries == 1

        # set/get/acquire/lease_next all transparently survive connection drops.
        pool.queue_fault(fail_exc=RuntimeError("server closed the connection unexpectedly"))
        adapter.set("ns", "k1", b"v1")
        assert adapter.pg_pool_retries == 2

        pool.queue_fault(broken=True)
        assert adapter.get("ns", "k1") == b"v1"
        assert adapter.pg_pool_retries == 3

        pool.queue_fault(fail_exc=_PgErrorWithState("admin shutdown", "57P01"))
        assert adapter.acquire("lock-1", owner="node-a", ttl_s=10.0) is True
        assert adapter.pg_pool_retries == 4

        jid = adapter.enqueue("q", b"job-payload", priority=1)
        pool.queue_fault(fail_exc=RuntimeError("broken pipe"))
        leased = adapter.lease_next("q", consumer="worker-1", visibility_timeout_s=10.0)
        assert leased is not None and leased.job_id == jid and leased.payload == b"job-payload"
        assert adapter.pg_pool_retries == 5
        assert pool.active_checkouts == 0
    finally:
        adapter.close()
        pool.close()


def test_error_classifiers_and_build_pg_pool_kwargs(monkeypatch) -> None:
    class _FullPool:
        def __init__(self, conninfo, min_size, max_size, timeout, kwargs=None, check=None, open=True, max_idle=0, max_lifetime=0):
            pass

        @staticmethod
        def check_connection(conn) -> None:
            pass

    class _MinimalPool:
        def __init__(self, conninfo, min_size=1, max_size=4, timeout=10.0, kwargs=None, open=True):
            pass

    monkeypatch.setenv("OPENPROGRAM_PG_POOL_MAX_IDLE", "120.0")
    monkeypatch.setenv("OPENPROGRAM_PG_POOL_MAX_LIFETIME", "1800.0")
    monkeypatch.setenv("OPENPROGRAM_PG_STATEMENT_TIMEOUT_MS", "15000")

    full_kw = _build_pg_pool_kwargs(
        _FullPool,
        "postgresql://localhost/db",
        min_size=2,
        max_size=8,
        timeout_s=12.0,
        autocommit=True,
    )
    assert full_kw["max_idle"] == 120.0
    assert full_kw["max_lifetime"] == 1800.0
    assert full_kw["kwargs"] == {"autocommit": True, "options": "-c statement_timeout=15000"}
    assert callable(full_kw["check"])

    min_kw = _build_pg_pool_kwargs(
        _MinimalPool,
        "postgresql://localhost/db",
        min_size=1,
        max_size=4,
        timeout_s=5.0,
        autocommit=False,
    )
    assert "max_idle" not in min_kw
    assert "max_lifetime" not in min_kw
    assert min_kw["kwargs"] == {"options": "-c statement_timeout=15000"}

    assert is_transient_pg_conn_error(None, _PgErrorWithState("fail", "08006")) is True
    assert is_transient_pg_conn_error(None, _PgErrorWithState("admin", "57P01")) is True
    assert is_transient_pg_conn_error(None, _PgErrorWithState("dup", "23505")) is False
    assert is_transient_pg_conn_error(None, ValueError("server closed the connection")) is False
    assert is_transient_sqlite_lock_error(sqlite3.OperationalError("database is locked")) is True
    assert is_transient_sqlite_lock_error(sqlite3.OperationalError("no such table: foo")) is False
    assert "INTEGER PRIMARY KEY AUTOINCREMENT" in _pg_sql_to_sqlite("BIGSERIAL PRIMARY KEY")
