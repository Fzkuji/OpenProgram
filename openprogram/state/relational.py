"""Shared WAL SQLite / PostgreSQL relational store and versioned SQL migration runner."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
import inspect
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Iterable, Iterator, Literal, Sequence

_log = logging.getLogger(__name__)

_INSERT_OR_IGNORE_RE = re.compile(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", re.IGNORECASE)
_PRAGMA_RE = re.compile(r"^\s*PRAGMA\b", re.IGNORECASE)
_CREATE_TRIGGER_RE = re.compile(r"\bCREATE\s+(?:(?:TEMP|TEMPORARY)\s+)?TRIGGER\b", re.IGNORECASE)
_TX_CONTROL_RE = re.compile(r"^\s*(?:BEGIN|COMMIT|END|ROLLBACK)\b", re.IGNORECASE)
_JSONB_HINT_RE = re.compile(r"/\*\s*jsonb\s*\*/", re.IGNORECASE)
_JSONB_FOLLOW_TEXT_RE = re.compile(r"\s*TEXT\b", re.IGNORECASE)
_MISSING = object()
_SAFE_SQL_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validate_identifier(name: str) -> str:
    clean = str(name or "").strip()
    if not _SAFE_SQL_IDENTIFIER_RE.fullmatch(clean):
        raise ValueError(f"invalid SQL identifier: {name!r}")
    return clean


def jsonb_value(raw: Any, default: Any = None) -> Any:
    """Decode a JSON/JSONB column returned either pre-parsed (Postgres JSONB) or as JSON text (SQLite)."""
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, memoryview):
        raw = bytes(raw)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return default
        try:
            return json.loads(stripped)
        except ValueError:
            return default
    return default


@dataclass(frozen=True)
class SchemaMigration:
    """One versioned DDL/DML migration step registered by a relational store."""

    version: int
    description: str
    sql_sqlite: str
    sql_postgres: str | None = None


class RowProxy:
    """Hybrid mapping/index row wrapper matching ``sqlite3.Row`` ergonomics across dialects."""

    __slots__ = ("_cols", "_data", "_values")

    def __init__(self, cols: tuple[str, ...], values: Sequence[Any]) -> None:
        self._cols = cols
        self._values = tuple(values)
        self._data = dict(zip(cols, self._values))

    def keys(self) -> tuple[str, ...]:
        return self._cols

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return self._data[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def __contains__(self, key: object) -> bool:
        return key in self._data

    def __len__(self) -> int:
        return len(self._values)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._values)

    def __repr__(self) -> str:
        return f"RowProxy({self._data!r})"


class _CursorProxy:
    """Adapter around DB-API cursor returning :class:`RowProxy` rows."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        desc = getattr(inner, "description", None) or ()
        self._cols = tuple(str(d[0]) for d in desc) if desc else ()

    @property
    def rowcount(self) -> int:
        return int(getattr(self._inner, "rowcount", -1) or 0)

    @property
    def lastrowid(self) -> int | None:
        val = getattr(self._inner, "lastrowid", None)
        return int(val) if val is not None else None

    def _wrap(self, row: Any) -> RowProxy | None:
        if row is None:
            return None
        if isinstance(row, RowProxy):
            return row
        if isinstance(row, sqlite3.Row):
            return RowProxy(tuple(row.keys()), tuple(row))
        if self._cols:
            return RowProxy(self._cols, tuple(row))
        return RowProxy(tuple(str(i) for i in range(len(row))), tuple(row))

    def fetchone(self) -> RowProxy | None:
        fn = getattr(self._inner, "fetchone", None)
        if not callable(fn):
            return None
        return self._wrap(fn())

    def fetchall(self) -> list[RowProxy]:
        fn = getattr(self._inner, "fetchall", None)
        if not callable(fn):
            return []
        rows = fn() or ()
        return [w for r in rows if (w := self._wrap(r)) is not None]

    def __iter__(self) -> Iterator[RowProxy]:
        return iter(self.fetchall())


class _MaterializedCursorProxy:
    """Cursor wrapper holding materialized rows so pooled connections return immediately."""

    def __init__(
        self,
        rows: list[RowProxy],
        *,
        rowcount: int = -1,
        lastrowid: int | None = None,
    ) -> None:
        self._rows = list(rows)
        self._idx = 0
        self.rowcount = int(rowcount)
        self.lastrowid = lastrowid

    def fetchone(self) -> RowProxy | None:
        if self._idx >= len(self._rows):
            return None
        row = self._rows[self._idx]
        self._idx += 1
        return row

    def fetchall(self) -> list[RowProxy]:
        if self._idx >= len(self._rows):
            return []
        rest = self._rows[self._idx :]
        self._idx = len(self._rows)
        return rest

    def __iter__(self) -> Iterator[RowProxy]:
        return iter(self.fetchall())


class _NoOpCursor:
    rowcount: int = 0
    lastrowid: int | None = None

    def fetchone(self) -> None:
        return None

    def fetchall(self) -> list[RowProxy]:
        return []

    def __iter__(self) -> Iterator[RowProxy]:
        return iter(())


def _rewrite_unquoted_pg_segment(seg: str) -> str:
    out = seg.replace("%", "%%").replace("?", "%s")
    out = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", "BIGSERIAL PRIMARY KEY", out, flags=re.IGNORECASE)
    out = re.sub(r"\bREAL\b", "DOUBLE PRECISION", out, flags=re.IGNORECASE)
    out = re.sub(r"\bBLOB\b", "BYTEA", out, flags=re.IGNORECASE)
    return out


def _has_executable_sql(stmt: str) -> bool:
    """True when ``stmt`` contains SQL tokens beyond whitespace and SQL comments."""
    i = 0
    n = len(stmt)
    while i < n:
        ch = stmt[i]
        if ch.isspace():
            i += 1
        elif ch == "-" and i + 1 < n and stmt[i + 1] == "-":
            end = stmt.find("\n", i + 2)
            i = n if end == -1 else end + 1
        elif ch == "/" and i + 1 < n and stmt[i + 1] == "*":
            end = stmt.find("*/", i + 2)
            i = n if end == -1 else end + 2
        else:
            return True
    return False


def _split_sql_statements(script: str) -> list[str]:
    stmts: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(script)
    while i < n:
        ch = script[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if script[j] == "'":
                    if j + 1 < n and script[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            buf.append(script[i:j])
            i = j
        elif ch == '"':
            j = i + 1
            while j < n:
                if script[j] == '"':
                    if j + 1 < n and script[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            buf.append(script[i:j])
            i = j
        elif ch == "-" and i + 1 < n and script[i + 1] == "-":
            end = script.find("\n", i + 2)
            j = n if end == -1 else end + 1
            buf.append(script[i:j])
            i = j
        elif ch == "/" and i + 1 < n and script[i + 1] == "*":
            end = script.find("*/", i + 2)
            j = n if end == -1 else end + 2
            buf.append(script[i:j])
            i = j
        elif ch == ";":
            candidate = "".join(buf)
            if _CREATE_TRIGGER_RE.search(candidate) and not sqlite3.complete_statement(candidate + ";"):
                buf.append(";")
                i += 1
                continue
            stmt = candidate.strip()
            if stmt and _has_executable_sql(stmt):
                stmts.append(stmt)
            buf.clear()
            i += 1
        else:
            buf.append(ch)
            i += 1
    tail = "".join(buf).strip()
    if tail and _has_executable_sql(tail):
        stmts.append(tail)
    return stmts


def _translate_sql_to_postgres(sql: str) -> str:
    """Token-aware SQLite-to-PostgreSQL translator preserving literals, identifiers, and comments."""
    parts: list[str] = []
    plain_start = 0
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            if i > plain_start:
                parts.append(_rewrite_unquoted_pg_segment(sql[plain_start:i]))
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            parts.append(sql[i:j])
            i = j
            plain_start = i
        elif ch == '"':
            if i > plain_start:
                parts.append(_rewrite_unquoted_pg_segment(sql[plain_start:i]))
            j = i + 1
            while j < n:
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            parts.append(sql[i:j])
            i = j
            plain_start = i
        elif ch == "-" and i + 1 < n and sql[i + 1] == "-":
            if i > plain_start:
                parts.append(_rewrite_unquoted_pg_segment(sql[plain_start:i]))
            end = sql.find("\n", i + 2)
            j = n if end == -1 else end + 1
            parts.append(sql[i:j])
            i = j
            plain_start = i
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            if i > plain_start:
                parts.append(_rewrite_unquoted_pg_segment(sql[plain_start:i]))
            end = sql.find("*/", i + 2)
            j = n if end == -1 else end + 2
            comment = sql[i:j]
            if _JSONB_HINT_RE.fullmatch(comment):
                m_text = _JSONB_FOLLOW_TEXT_RE.match(sql, j)
                if m_text:
                    parts.append("JSONB")
                    i = m_text.end()
                    plain_start = i
                    continue
            parts.append(comment)
            i = j
            plain_start = i
        else:
            i += 1
    if plain_start < n:
        parts.append(_rewrite_unquoted_pg_segment(sql[plain_start:n]))

    stmt = "".join(parts).strip()
    has_semi = stmt.endswith(";")
    if has_semi:
        stmt = stmt[:-1].rstrip()
    if _INSERT_OR_IGNORE_RE.search(stmt):
        stmt = _INSERT_OR_IGNORE_RE.sub("INSERT INTO", stmt, count=1)
        if "ON CONFLICT" not in stmt.upper():
            stmt = f"{stmt} ON CONFLICT DO NOTHING"
    return f"{stmt};" if has_semi else stmt


class _TxState(threading.local):
    """Per-thread transaction / pinned pooled-connection state."""

    def __init__(self) -> None:
        super().__init__()
        self.conn: Any = None
        self.cm: Any = None
        self.depth: int = 0


def _read_int_env(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _read_float_env(name: str, default: float, *, minimum: float = 0.5) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    if not math.isfinite(val):
        return default
    return max(minimum, val)


_PG_CONN_DROP_MARKERS: tuple[str, ...] = (
    "connection is closed",
    "connection already closed",
    "server closed the connection",
    "consuming input failed",
    "connection reset",
    "broken pipe",
    "admin shutdown",
    "crash shutdown",
    "terminating connection",
    "ssl syscall error",
    "unexpected eof",
    "not connected",
    "the connection is closed",
)
_PG_TRANSIENT_SHUTDOWN_SQLSTATES: frozenset[str] = frozenset({"57P01", "57P02", "57P03"})


def is_transient_pg_conn_error(conn: Any, exc: BaseException) -> bool:
    """Return True when a PostgreSQL failure indicates a dropped/stale connection rather than SQL error."""
    if isinstance(exc, (ValueError, TypeError, KeyError, AttributeError)):
        return False
    sqlstate = str(getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None) or "").strip().upper()
    if sqlstate:
        return sqlstate.startswith("08") or sqlstate in _PG_TRANSIENT_SHUTDOWN_SQLSTATES
    if conn is not None and (bool(getattr(conn, "closed", False)) or bool(getattr(conn, "broken", False))):
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _PG_CONN_DROP_MARKERS)


def is_transient_sqlite_lock_error(exc: BaseException) -> bool:
    """Return True when a SQLite error is a transient busy/locked contention failure."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _mark_broken_pooled_conn(conn: Any) -> None:
    if conn is None or bool(getattr(conn, "closed", False)):
        return
    close_fn = getattr(conn, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            _log.debug("broken pooled pg conn close failed", exc_info=True)


def _pg_statement_timeout_ms() -> int:
    val = _read_int_env("OPENPROGRAM_PG_STATEMENT_TIMEOUT_MS", 0, minimum=0)
    if val <= 0:
        return 0
    return max(100, min(3_600_000, val))


def _build_pg_pool_kwargs(
    pool_cls: Any,
    dsn: str,
    *,
    min_size: int,
    max_size: int,
    timeout_s: float,
    autocommit: bool,
) -> dict[str, Any]:
    """Build ConnectionPool kwargs with health checks, idle lifetime bounds, and optional statement_timeout."""
    conn_kwargs: dict[str, Any] = {}
    if autocommit:
        conn_kwargs["autocommit"] = True
    stmt_ms = _pg_statement_timeout_ms()
    if stmt_ms > 0:
        conn_kwargs["options"] = f"-c statement_timeout={stmt_ms}"
    kwargs: dict[str, Any] = {
        "conninfo": dsn,
        "min_size": min_size,
        "max_size": max(min_size, max_size),
        "timeout": timeout_s,
        "open": True,
    }
    if conn_kwargs:
        kwargs["kwargs"] = conn_kwargs
    check_fn = getattr(pool_cls, "check_connection", None)
    if callable(check_fn):
        kwargs["check"] = check_fn
    try:
        sig = inspect.signature(pool_cls.__init__)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params = {}
        has_var_kw = False
    if has_var_kw or "max_idle" in params:
        kwargs["max_idle"] = _read_float_env("OPENPROGRAM_PG_POOL_MAX_IDLE", 300.0, minimum=10.0)
    if has_var_kw or "max_lifetime" in params:
        kwargs["max_lifetime"] = _read_float_env("OPENPROGRAM_PG_POOL_MAX_LIFETIME", 3600.0, minimum=60.0)
    return kwargs


_SHARED_PG_POOLS_LOCK = threading.Lock()
_SHARED_PG_POOLS: dict[tuple[str, int, int], Any] = {}


def _open_pg_pool(dsn: str, *, min_size: int, max_size: int, timeout_s: float) -> Any | None:
    try:
        from psycopg_pool import ConnectionPool  # type: ignore[import-not-found]
    except ImportError:
        return None
    kwargs = _build_pg_pool_kwargs(
        ConnectionPool,
        dsn,
        min_size=min_size,
        max_size=max_size,
        timeout_s=timeout_s,
        autocommit=True,
    )
    return ConnectionPool(**kwargs)


def _get_shared_pg_pool(dsn: str, *, min_size: int, max_size: int, timeout_s: float) -> Any | None:
    key = (str(dsn), int(min_size), int(max(min_size, max_size)))
    with _SHARED_PG_POOLS_LOCK:
        existing = _SHARED_PG_POOLS.get(key)
        if existing is not None and not getattr(existing, "closed", False):
            return existing
        pool = _open_pg_pool(dsn, min_size=min_size, max_size=max_size, timeout_s=timeout_s)
        if pool is not None:
            _SHARED_PG_POOLS[key] = pool
        return pool


def close_shared_postgres_pools() -> None:
    """Close and clear all shared process-wide PostgreSQL connection pools."""
    with _SHARED_PG_POOLS_LOCK:
        pools = list(_SHARED_PG_POOLS.values())
        _SHARED_PG_POOLS.clear()
    for pool in pools:
        close_fn = getattr(pool, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                _log.debug("shared postgres pool close failed", exc_info=True)


class RelationalStore:
    """Thread-safe dual-dialect relational store (WAL SQLite or PostgreSQL + versioned migrations)."""

    def __init__(
        self,
        *,
        dialect: Literal["sqlite", "postgres"] = "sqlite",
        db_path: Path | str | None = None,
        dsn: str | None = None,
        conn: Any = None,
        pool: Any = None,
        pool_min_size: int | None = None,
        pool_max_size: int | None = None,
        pool_timeout_s: float | None = None,
        share_pool: bool = True,
        store_name: str = "default",
        sqlite_lock_max_retries: int | None = None,
        sqlite_lock_base_delay_s: float = 0.015,
        read_dsn: str | None = None,
        read_pool: Any = None,
        read_your_writes_window_s: float = 2.0,
    ) -> None:
        self.dialect: Literal["sqlite", "postgres"] = (
            "postgres" if str(dialect or "").strip().lower() == "postgres" else "sqlite"
        )
        self.store_name = str(store_name or "default")
        self.db_path = Path(db_path) if db_path is not None else None
        self._lock = threading.RLock()
        self._migration_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._sqlite_lock_retries = 0
        self._pg_pool_retries = 0
        self._pg_reconnects = 0
        self._read_ro_hits = 0
        self._read_primary_fallbacks = 0
        self._last_write_mono = 0.0
        self._ryw_window_s = max(0.0, float(read_your_writes_window_s))
        self._sqlite_lock_max_retries = (
            max(0, min(10, int(sqlite_lock_max_retries)))
            if sqlite_lock_max_retries is not None
            else min(10, _read_int_env("OPENPROGRAM_SQLITE_LOCK_RETRIES", 3, minimum=0))
        )
        raw_base_delay = float(sqlite_lock_base_delay_s)
        self._sqlite_lock_base_delay_s = (
            max(0.0, min(0.5, raw_base_delay)) if math.isfinite(raw_base_delay) else 0.015
        )
        self._closed = False
        self._in_tx = False
        self._tx_depth = 0
        self._pool: Any = None
        self._owns_pool = False
        self._read_pool: Any = read_pool
        self._owns_read_pool = False
        self._read_dsn: str | None = None
        self._conn: Any = None
        self._dsn: str | None = None
        self._tx_local = _TxState()

        if pool is not None:
            self._pool = pool
        elif conn is not None:
            self._conn = conn
        elif self.dialect == "sqlite":
            if self.db_path is None:
                from openprogram.state.paths import get_state_dir

                self.db_path = get_state_dir() / f"{self.store_name}.sqlite"
            raw = str(self.db_path)
            if raw != ":memory:" and not raw.startswith("file::memory:"):
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(raw, check_same_thread=False, isolation_level=None, timeout=10.0)
            self._conn.row_factory = sqlite3.Row
            with self._lock:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
                self._conn.execute("PRAGMA busy_timeout=10000")
                self._conn.execute("PRAGMA temp_store=MEMORY")
                self._conn.execute("PRAGMA cache_size=-16000")
        else:
            eff_dsn = dsn or os.environ.get("OPENPROGRAM_POSTGRES_DSN", "")
            self._dsn = eff_dsn
            min_sz = (
                max(1, int(pool_min_size))
                if pool_min_size is not None
                else _read_int_env("OPENPROGRAM_PG_POOL_MIN", 1)
            )
            max_sz = (
                max(min_sz, int(pool_max_size))
                if pool_max_size is not None
                else _read_int_env("OPENPROGRAM_PG_POOL_MAX", 10)
            )
            if pool_timeout_s is not None and math.isfinite(float(pool_timeout_s)):
                timeout = max(0.5, float(pool_timeout_s))
            else:
                timeout = _read_float_env("OPENPROGRAM_PG_POOL_TIMEOUT", 30.0)
            if share_pool:
                pg_pool = _get_shared_pg_pool(eff_dsn, min_size=min_sz, max_size=max_sz, timeout_s=timeout)
                if pg_pool is not None:
                    self._pool = pg_pool
                    self._owns_pool = False
            else:
                pg_pool = _open_pg_pool(eff_dsn, min_size=min_sz, max_size=max_sz, timeout_s=timeout)
                if pg_pool is not None:
                    self._pool = pg_pool
                    self._owns_pool = True
            if self._pool is None:
                try:
                    import psycopg  # type: ignore[import-not-found]
                except ImportError as exc:
                    raise RuntimeError(
                        "OPENPROGRAM_RELATIONAL_BACKEND=postgres requires the optional 'psycopg' package"
                    ) from exc
                conn_opts: dict[str, Any] = {"autocommit": True}
                stmt_ms = _pg_statement_timeout_ms()
                if stmt_ms > 0:
                    conn_opts["options"] = f"-c statement_timeout={stmt_ms}"
                self._conn = psycopg.connect(eff_dsn, **conn_opts)
            if self._read_pool is None:
                eff_ro = (read_dsn if read_dsn is not None else os.environ.get("OPENPROGRAM_POSTGRES_READ_DSN", "")).strip()
                if eff_ro and eff_ro != eff_dsn:
                    self._read_dsn = eff_ro
                    if share_pool:
                        ro_pool = _get_shared_pg_pool(eff_ro, min_size=min_sz, max_size=max_sz, timeout_s=timeout)
                        if ro_pool is not None:
                            self._read_pool = ro_pool
                            self._owns_read_pool = False
                    else:
                        ro_pool = _open_pg_pool(eff_ro, min_size=min_sz, max_size=max_sz, timeout_s=timeout)
                        if ro_pool is not None:
                            self._read_pool = ro_pool
                            self._owns_read_pool = True

        self._ensure_migration_table()

    def _ensure_migration_table(self) -> None:
        ddl = (
            "CREATE TABLE IF NOT EXISTS op_schema_migrations ("
            "store_name TEXT NOT NULL, "
            "version INTEGER NOT NULL, "
            "description TEXT NOT NULL DEFAULT '', "
            "applied_at REAL NOT NULL, "
            "PRIMARY KEY (store_name, version))"
        )
        self.execute(ddl)

    def _prepare(self, sql: str) -> str:
        if self.dialect == "postgres":
            return _translate_sql_to_postgres(sql)
        return sql

    def _reconnect_single_pg(self) -> bool:
        if self.dialect != "postgres" or self._pool is not None or not self._dsn:
            return False
        try:
            import psycopg  # type: ignore[import-not-found]
        except ImportError:
            return False
        old = self._conn
        try:
            conn_opts: dict[str, Any] = {"autocommit": True}
            stmt_ms = _pg_statement_timeout_ms()
            if stmt_ms > 0:
                conn_opts["options"] = f"-c statement_timeout={stmt_ms}"
            self._conn = psycopg.connect(self._dsn, **conn_opts)
        except Exception:
            return False
        with self._stats_lock:
            self._pg_reconnects += 1
        close_fn = getattr(old, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                _log.debug("old pg conn close failed", exc_info=True)
        return True

    def _execute_sqlite_with_lock_retry(self, sql: str, params: Sequence[Any] = ()) -> Any:
        attempt = 0
        while True:
            try:
                return self._conn.execute(sql, tuple(params)) if params else self._conn.execute(sql)
            except sqlite3.OperationalError as exc:
                if attempt >= self._sqlite_lock_max_retries or not is_transient_sqlite_lock_error(exc):
                    raise
                with self._stats_lock:
                    self._sqlite_lock_retries += 1
                delay = min(0.5, self._sqlite_lock_base_delay_s * (2**attempt))
                attempt += 1
                if delay > 0.0:
                    time.sleep(delay)

    @staticmethod
    def _materialize_on_conn(
        conn: Any,
        prepared: str,
        params: Sequence[Any],
        dialect: Literal["sqlite", "postgres"],
        commit_state: dict[str, bool] | None = None,
    ) -> _MaterializedCursorProxy:
        try:
            cur = conn.execute(prepared, tuple(params)) if params else conn.execute(prepared)
        except Exception:
            if dialect == "postgres" and not bool(getattr(conn, "autocommit", False)):
                rb = getattr(conn, "rollback", None)
                if callable(rb):
                    try:
                        rb()
                    except Exception:
                        _log.debug("pooled pg rollback failed", exc_info=True)
            raise
        if dialect == "postgres" and not bool(getattr(conn, "autocommit", False)):
            stripped = prepared.lstrip().upper()
            if stripped.startswith(("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP")):
                cm_fn = getattr(conn, "commit", None)
                if callable(cm_fn):
                    if commit_state is not None:
                        commit_state["attempted"] = True
                    cm_fn()
        proxy = _CursorProxy(cur)
        desc = getattr(cur, "description", _MISSING)
        rows = proxy.fetchall() if desc is _MISSING or desc is not None else []
        return _MaterializedCursorProxy(
            rows,
            rowcount=proxy.rowcount,
            lastrowid=proxy.lastrowid,
        )

    def execute(self, sql: str, params: Sequence[Any] = ()) -> _CursorProxy | _MaterializedCursorProxy | _NoOpCursor:
        if self._closed:
            raise RuntimeError("RelationalStore is closed")
        if self.dialect == "postgres" and _PRAGMA_RE.match(sql):
            return _NoOpCursor()
        prepared = self._prepare(sql)
        stripped_op = prepared.lstrip().upper()
        if stripped_op.startswith(("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP", "TRUNCATE", "MERGE")):
            self._last_write_mono = time.monotonic()

        if self._pool is not None:
            tx = self._tx_local
            pinned = getattr(tx, "conn", None)
            if pinned is not None:
                try:
                    cur = pinned.execute(prepared, tuple(params)) if params else pinned.execute(prepared)
                except Exception:
                    if self.dialect == "postgres" and int(getattr(tx, "depth", 0)) == 0:
                        rb = getattr(pinned, "rollback", None)
                        if callable(rb) and not bool(getattr(pinned, "autocommit", False)):
                            try:
                                rb()
                            except Exception:
                                _log.debug("pinned pg rollback failed", exc_info=True)
                    raise
                return _CursorProxy(cur)
            for attempt in range(2):
                commit_state = {"attempted": False}
                with self._pool.connection() as conn:
                    if (
                        attempt == 0
                        and self.dialect == "postgres"
                        and (bool(getattr(conn, "closed", False)) or bool(getattr(conn, "broken", False)))
                    ):
                        _mark_broken_pooled_conn(conn)
                        with self._stats_lock:
                            self._pg_pool_retries += 1
                        continue
                    try:
                        return self._materialize_on_conn(
                            conn,
                            prepared,
                            params,
                            self.dialect,
                            commit_state=commit_state,
                        )
                    except Exception as exc:
                        transient = (
                            self.dialect == "postgres"
                            and is_transient_pg_conn_error(conn, exc)
                        )
                        if transient:
                            _mark_broken_pooled_conn(conn)
                        if attempt == 0 and transient and not commit_state["attempted"]:
                            with self._stats_lock:
                                self._pg_pool_retries += 1
                            _log.debug(
                                "pooled postgres execute retrying after transient connection drop (store=%s): %s",
                                self.store_name,
                                exc,
                            )
                            continue
                        raise

        with self._lock:
            if self._closed:
                raise RuntimeError("RelationalStore is closed")
            if self.dialect == "postgres" and not self._in_tx and bool(getattr(self._conn, "closed", False)):
                self._reconnect_single_pg()
            try:
                if self.dialect == "sqlite" and not self._in_tx:
                    cur = self._execute_sqlite_with_lock_retry(prepared, params)
                else:
                    cur = self._conn.execute(prepared, tuple(params)) if params else self._conn.execute(prepared)
            except Exception as exc:
                if (
                    self.dialect == "postgres"
                    and not self._in_tx
                    and is_transient_pg_conn_error(self._conn, exc)
                    and self._reconnect_single_pg()
                ):
                    cur = self._conn.execute(prepared, tuple(params)) if params else self._conn.execute(prepared)
                else:
                    if self.dialect == "postgres" and not self._in_tx:
                        self.rollback()
                    raise
            if (
                self.dialect == "postgres"
                and not self._in_tx
                and not bool(getattr(self._conn, "autocommit", False))
            ):
                stripped = prepared.lstrip().upper()
                if stripped.startswith(("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP")):
                    self.commit()
            proxy = _CursorProxy(cur)
            desc = getattr(cur, "description", _MISSING)
            rows = proxy.fetchall() if desc is _MISSING or desc is not None else []
            return _MaterializedCursorProxy(
                rows,
                rowcount=proxy.rowcount,
                lastrowid=proxy.lastrowid,
            )

    def fetchone(self, sql: str, params: Sequence[Any] = ()) -> RowProxy | None:
        return self.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[RowProxy]:
        return self.execute(sql, params).fetchall()

    def _can_use_read_replica(self) -> bool:
        if self.dialect != "postgres" or self._read_pool is None:
            return False
        tx = self._tx_local
        if int(getattr(tx, "depth", 0)) > 0 or getattr(tx, "conn", None) is not None or self._in_tx:
            return False
        return (time.monotonic() - self._last_write_mono) >= self._ryw_window_s

    def _execute_ro(self, sql: str, params: Sequence[Any] = ()) -> _MaterializedCursorProxy | _CursorProxy | _NoOpCursor:
        if self._can_use_read_replica():
            prepared = self._prepare(sql)
            try:
                with self._read_pool.connection() as conn:
                    res = self._materialize_on_conn(conn, prepared, params, "postgres")
                with self._stats_lock:
                    self._read_ro_hits += 1
                return res
            except Exception:
                _log.debug("read-replica query falling back to primary (store=%s)", self.store_name, exc_info=True)
        with self._stats_lock:
            self._read_primary_fallbacks += 1
        return self.execute(sql, params)

    def fetchone_ro(self, sql: str, params: Sequence[Any] = ()) -> RowProxy | None:
        """Fetch one read-only row via read-replica when eligible (respecting RYW window)."""
        return self._execute_ro(sql, params).fetchone()

    def fetchall_ro(self, sql: str, params: Sequence[Any] = ()) -> list[RowProxy]:
        """Fetch all read-only rows via read-replica when eligible (respecting RYW window)."""
        return self._execute_ro(sql, params).fetchall()

    def pool_stats(self) -> dict[str, Any]:
        with self._stats_lock:
            out: dict[str, Any] = {
                "dialect": self.dialect,
                "store_name": self.store_name,
                "has_primary_pool": bool(self._pool is not None),
                "has_read_replica": bool(self._read_pool is not None),
                "read_ro_hits": self._read_ro_hits,
                "read_primary_fallbacks": self._read_primary_fallbacks,
                "sqlite_lock_retries": self._sqlite_lock_retries,
                "pg_pool_retries": self._pg_pool_retries,
                "pg_reconnects": self._pg_reconnects,
            }
        for label, pool in (("primary_pool", self._pool), ("read_pool", self._read_pool)):
            if pool is not None:
                stats_fn = getattr(pool, "get_stats", None)
                if callable(stats_fn):
                    try:
                        out[label] = stats_fn()
                    except Exception:
                        _log.debug("%s get_stats failed", label, exc_info=True)
        return out

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> _NoOpCursor:
        rows = list(seq_of_params)
        if not rows:
            return _NoOpCursor()
        in_tx = (
            int(getattr(self._tx_local, "depth", 0)) > 0
            if self._pool is not None
            else self._in_tx
        )
        if self.dialect == "sqlite" and self._pool is None:
            return self._executemany_sqlite(sql, rows, in_tx)
        total = 0
        if in_tx:
            for params in rows:
                cur = self.execute(sql, params)
                if cur.rowcount > 0:
                    total += cur.rowcount
        else:
            with self.transaction():
                for params in rows:
                    cur = self.execute(sql, params)
                    if cur.rowcount > 0:
                        total += cur.rowcount
        res = _NoOpCursor()
        res.rowcount = total
        return res

    def _executemany_sqlite(self, sql: str, rows: list[Sequence[Any]], in_tx: bool) -> _NoOpCursor:
        """One statement run for every row by SQLite itself."""
        with contextlib.nullcontext() if in_tx else self.transaction(), self._lock:
            if self._closed:
                raise RuntimeError("RelationalStore is closed")
            self._last_write_mono = time.monotonic()
            cur = self._conn.executemany(sql, map(tuple, rows))
        res = _NoOpCursor()
        res.rowcount = max(cur.rowcount, 0)
        return res

    def executescript(self, script: str) -> None:
        if self._closed:
            raise RuntimeError("RelationalStore is closed")
        if self._pool is not None:
            stmts = [
                s
                for s in _split_sql_statements(script)
                if not (self.dialect == "postgres" and _PRAGMA_RE.match(s))
            ]
            if not stmts:
                return
            if int(getattr(self._tx_local, "depth", 0)) > 0 or getattr(self._tx_local, "conn", None) is not None:
                for stmt in stmts:
                    self.execute(stmt)
                return
            with self.transaction():
                for stmt in stmts:
                    self.execute(stmt)
            return

        with self._lock:
            if self._closed:
                raise RuntimeError("RelationalStore is closed")
            active_sqlite_tx = self.dialect == "sqlite" and (
                self._in_tx or bool(getattr(self._conn, "in_transaction", False))
            )
            if (
                self.dialect == "sqlite"
                and not active_sqlite_tx
                and hasattr(self._conn, "executescript")
            ):
                self._conn.executescript(script)
                return
            stmts = [
                stmt
                for stmt in _split_sql_statements(script)
                if not (self.dialect == "postgres" and _PRAGMA_RE.match(stmt))
            ]
            if not stmts:
                return
            for stmt in stmts:
                if active_sqlite_tx and _TX_CONTROL_RE.match(stmt):
                    raise sqlite3.OperationalError(
                        "executescript cannot issue explicit BEGIN/COMMIT/ROLLBACK inside an active transaction"
                    )
                self.execute(stmt)
            if not self._in_tx and not active_sqlite_tx:
                self.commit()

    def commit(self) -> None:
        conn = getattr(self._tx_local, "conn", None) if self._pool is not None else self._conn
        fn = getattr(conn, "commit", None)
        if callable(fn):
            fn()

    def rollback(self) -> None:
        conn = getattr(self._tx_local, "conn", None) if self._pool is not None else self._conn
        fn = getattr(conn, "rollback", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                _log.debug("relational rollback failed", exc_info=True)

    @contextlib.contextmanager
    def _pooled_transaction(self) -> Iterator[None]:
        tx = self._tx_local
        depth = int(getattr(tx, "depth", 0))
        cm: Any = None
        entered = False
        conn: Any = None
        sp_name = ""
        if depth == 0:
            if getattr(tx, "conn", None) is None:
                for attempt in range(2):
                    cm = self._pool.connection()
                    conn = cm.__enter__()
                    if (
                        attempt == 0
                        and self.dialect == "postgres"
                        and (bool(getattr(conn, "closed", False)) or bool(getattr(conn, "broken", False)))
                    ):
                        _mark_broken_pooled_conn(conn)
                        cm.__exit__(None, None, None)
                        with self._stats_lock:
                            self._pg_pool_retries += 1
                        continue
                    if bool(getattr(conn, "autocommit", False)):
                        try:
                            conn.execute("BEGIN")
                        except BaseException as exc:
                            transient = (
                                self.dialect == "postgres"
                                and isinstance(exc, Exception)
                                and is_transient_pg_conn_error(conn, exc)
                            )
                            if transient:
                                _mark_broken_pooled_conn(conn)
                            else:
                                # The connection goes back to the pool: whatever BEGIN left
                                # open is rolled back first.
                                try:
                                    conn.execute("ROLLBACK")
                                except Exception:
                                    _log.debug("rollback after failed BEGIN failed", exc_info=True)
                            try:
                                cm.__exit__(type(exc), exc, exc.__traceback__)
                            except Exception:
                                if not (transient and attempt == 0):
                                    raise
                                _log.debug("cm.__exit__ failed while discarding broken conn", exc_info=True)
                            if transient and attempt == 0:
                                with self._stats_lock:
                                    self._pg_pool_retries += 1
                                continue
                            raise
                    entered = True
                    tx.cm = cm
                    tx.conn = conn
                    tx.depth = 1
                    break
            else:
                conn = tx.conn
                if bool(getattr(conn, "autocommit", False)):
                    conn.execute("BEGIN")
                tx.depth = 1
        else:
            conn = tx.conn
            sp_name = f"op_sp_{depth}"
            conn.execute(f"SAVEPOINT {sp_name}")
            tx.depth = depth + 1

        try:
            yield
        except BaseException as exc:
            if depth == 0:
                if conn is not None:
                    try:
                        if bool(getattr(conn, "autocommit", False)):
                            conn.execute("ROLLBACK")
                        else:
                            rb = getattr(conn, "rollback", None)
                            if callable(rb):
                                rb()
                    except Exception:
                        _log.debug("relational rollback failed", exc_info=True)
                tx.depth = 0
                if entered and cm is not None:
                    tx.conn = None
                    tx.cm = None
                    cm.__exit__(type(exc), exc, exc.__traceback__)
            else:
                if conn is not None and sp_name:
                    try:
                        conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                        conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                    except Exception:
                        _log.debug("relational savepoint rollback failed", exc_info=True)
                tx.depth = depth
            raise
        else:
            if depth == 0:
                try:
                    if bool(getattr(conn, "autocommit", False)):
                        conn.execute("COMMIT")
                    else:
                        cm_fn = getattr(conn, "commit", None)
                        if callable(cm_fn):
                            cm_fn()
                except BaseException as exc:
                    try:
                        if bool(getattr(conn, "autocommit", False)):
                            conn.execute("ROLLBACK")
                        else:
                            rb = getattr(conn, "rollback", None)
                            if callable(rb):
                                rb()
                    except Exception:
                        _log.debug("relational pooled rollback on commit error failed", exc_info=True)
                    tx.depth = 0
                    if entered and cm is not None:
                        tx.conn = None
                        tx.cm = None
                        cm.__exit__(type(exc), exc, exc.__traceback__)
                    raise
                tx.depth = 0
                if entered and cm is not None:
                    tx.conn = None
                    tx.cm = None
                    cm.__exit__(None, None, None)
            else:
                try:
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                finally:
                    tx.depth = depth

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        if self._pool is not None:
            with self._pooled_transaction():
                yield
            return

        with self._lock:
            prev_in_tx = self._in_tx
            depth = self._tx_depth
            sp_name = f"op_sp_{depth}"
            if depth == 0:
                if self.dialect == "sqlite":
                    self._execute_sqlite_with_lock_retry("BEGIN IMMEDIATE")
                else:
                    if bool(getattr(self._conn, "closed", False)):
                        self._reconnect_single_pg()
                    if bool(getattr(self._conn, "autocommit", False)):
                        try:
                            self._conn.execute("BEGIN")
                        except Exception as exc:
                            if is_transient_pg_conn_error(self._conn, exc) and self._reconnect_single_pg():
                                self._conn.execute("BEGIN")
                            else:
                                raise
            else:
                self._conn.execute(f"SAVEPOINT {sp_name}")
            self._in_tx = True
            self._tx_depth = depth + 1
            try:
                yield
            except BaseException:
                if depth == 0:
                    if self.dialect == "sqlite":
                        try:
                            self._conn.execute("ROLLBACK")
                        except Exception:
                            _log.debug("sqlite rollback failed", exc_info=True)
                    elif bool(getattr(self._conn, "autocommit", False)):
                        try:
                            self._conn.execute("ROLLBACK")
                        except Exception:
                            self.rollback()
                    else:
                        self.rollback()
                else:
                    try:
                        self._conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                        self._conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                    except Exception:
                        _log.debug("savepoint rollback failed", exc_info=True)
                raise
            else:
                if depth == 0:
                    try:
                        if self.dialect == "sqlite":
                            self._execute_sqlite_with_lock_retry("COMMIT")
                        elif bool(getattr(self._conn, "autocommit", False)):
                            self._conn.execute("COMMIT")
                        else:
                            self.commit()
                    except BaseException:
                        if self.dialect == "sqlite":
                            try:
                                self._conn.execute("ROLLBACK")
                            except Exception:
                                _log.debug("sqlite rollback on commit error failed", exc_info=True)
                        elif bool(getattr(self._conn, "autocommit", False)):
                            try:
                                self._conn.execute("ROLLBACK")
                            except Exception:
                                self.rollback()
                        else:
                            self.rollback()
                        raise
                else:
                    self._conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            finally:
                self._tx_depth = depth
                self._in_tx = prev_in_tx

    def applied_versions(self, store_name: str | None = None) -> tuple[int, ...]:
        target = store_name or self.store_name
        rows = self.fetchall(
            "SELECT version FROM op_schema_migrations WHERE store_name = ? ORDER BY version ASC",
            (target,),
        )
        return tuple(int(r["version"]) for r in rows)

    def apply_migrations(
        self,
        store_name: str,
        migrations: Sequence[SchemaMigration],
    ) -> list[int]:
        applied_now: list[int] = []
        ordered = sorted(migrations, key=lambda m: int(m.version))

        def _run_migrations() -> None:
            locked = False
            if self.dialect == "postgres":
                try:
                    self.execute("SELECT pg_advisory_lock(hashtext(?))", (store_name,))
                    locked = True
                except Exception:
                    _log.debug("pg_advisory_lock skipped/unavailable for %s", store_name, exc_info=True)
            try:
                done = set(self.applied_versions(store_name))
                for mig in ordered:
                    ver = int(mig.version)
                    if ver in done:
                        continue
                    ddl = (
                        mig.sql_postgres
                        if self.dialect == "postgres" and mig.sql_postgres is not None
                        else mig.sql_sqlite
                    )
                    with self.transaction():
                        if ddl.strip():
                            for stmt in _split_sql_statements(ddl):
                                if self.dialect == "postgres" and _PRAGMA_RE.match(stmt):
                                    continue
                                self.execute(stmt)
                        self.execute(
                            "INSERT OR IGNORE INTO op_schema_migrations (store_name, version, description, applied_at) "
                            "VALUES (?, ?, ?, ?)",
                            (store_name, ver, mig.description, time.time()),
                        )
                    applied_now.append(ver)
                    done.add(ver)
            finally:
                if locked:
                    try:
                        self.execute("SELECT pg_advisory_unlock(hashtext(?))", (store_name,))
                    except Exception:
                        _log.debug("pg_advisory_unlock failed for %s", store_name, exc_info=True)

        with self._migration_lock:
            if self._pool is not None:
                tx = self._tx_local
                if getattr(tx, "conn", None) is None:
                    with self._pool.connection() as conn:
                        tx.conn = conn
                        tx.depth = 0
                        try:
                            _run_migrations()
                        finally:
                            tx.conn = None
                            tx.depth = 0
                else:
                    _run_migrations()
            else:
                with self._lock:
                    _run_migrations()
        return applied_now

    @contextlib.contextmanager
    def tenant_scope(
        self,
        *,
        workspace_id: str | None = None,
        org_id: str | None = None,
    ) -> Iterator[None]:
        """Bind transaction-local Postgres tenant settings (``app.workspace_id`` / ``app.org_id``) for RLS."""
        with self.transaction():
            prev_ws: str | None = None
            prev_org: str | None = None
            if self.dialect == "postgres":
                if workspace_id is not None:
                    row = self.fetchone("SELECT current_setting('app.workspace_id', true) AS v")
                    prev_ws = str(row["v"]) if row and row["v"] is not None else ""
                    self.execute("SELECT set_config('app.workspace_id', ?, true)", (str(workspace_id),))
                if org_id is not None:
                    row = self.fetchone("SELECT current_setting('app.org_id', true) AS v")
                    prev_org = str(row["v"]) if row and row["v"] is not None else ""
                    self.execute("SELECT set_config('app.org_id', ?, true)", (str(org_id),))
            try:
                yield
            finally:
                if self.dialect == "postgres":
                    if prev_ws is not None:
                        with contextlib.suppress(Exception):
                            self.execute("SELECT set_config('app.workspace_id', ?, true)", (prev_ws,))
                    if prev_org is not None:
                        with contextlib.suppress(Exception):
                            self.execute("SELECT set_config('app.org_id', ?, true)", (prev_org,))

    def ensure_tenant_rls(
        self,
        table: str,
        *,
        column: str = "workspace_id",
        setting: str = "app.workspace_id",
        allow_empty_setting: bool = True,
    ) -> bool:
        """Enable idempotent PostgreSQL Row-Level Security policy on ``table`` (no-op on SQLite)."""
        if self.dialect != "postgres":
            return False
        tbl = _validate_identifier(table)
        col = _validate_identifier(column)
        setting_name = str(setting or "").strip()
        if not re.fullmatch(r"[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*", setting_name):
            raise ValueError(f"invalid PostgreSQL setting name: {setting!r}")
        policy_name = f"{tbl}_{col}_rls"
        empty_clause = (
            f"COALESCE(current_setting('{setting_name}', true), '') = '' OR "
            if allow_empty_setting
            else ""
        )
        expr = f"({empty_clause}{col} = current_setting('{setting_name}', true))"
        with self.transaction():
            self.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY")
            existing = self.fetchone(
                "SELECT 1 FROM pg_policies WHERE tablename = ? AND policyname = ? LIMIT 1",
                (tbl, policy_name),
            )
            if existing is None:
                self.execute(f"CREATE POLICY {policy_name} ON {tbl} USING {expr} WITH CHECK {expr}")
        return True

    def health_check(self) -> dict[str, Any]:
        row = self.fetchone("SELECT 1 AS ok")
        with self._stats_lock:
            sqlite_lock_retries = self._sqlite_lock_retries
            pg_pool_retries = self._pg_pool_retries
            pg_reconnects = self._pg_reconnects
        payload: dict[str, Any] = {
            "dialect": self.dialect,
            "store_name": self.store_name,
            "ok": bool(row is not None and int(row["ok"]) == 1),
            "pooled": bool(self._pool is not None),
            "sqlite_lock_retries": sqlite_lock_retries,
            "pg_pool_retries": pg_pool_retries,
            "pg_reconnects": pg_reconnects,
        }
        if self._pool is not None:
            stats_fn = getattr(self._pool, "get_stats", None)
            if callable(stats_fn):
                try:
                    payload["pool_stats"] = stats_fn()
                except Exception:
                    _log.debug("pool get_stats failed", exc_info=True)
        return payload

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._read_pool is not None and self._owns_read_pool:
                close_ro = getattr(self._read_pool, "close", None)
                if callable(close_ro):
                    close_ro()
            if self._pool is not None:
                if self._owns_pool:
                    close_pool = getattr(self._pool, "close", None)
                    if callable(close_pool):
                        close_pool()
                return
            close_fn = getattr(self._conn, "close", None)
            if callable(close_fn):
                close_fn()


def configured_relational_dialect() -> Literal["sqlite", "postgres"]:
    raw = (
        os.environ.get("OPENPROGRAM_RELATIONAL_BACKEND")
        or os.environ.get("OPENPROGRAM_STATE_BACKEND")
        or "sqlite"
    ).strip().lower()
    if raw == "postgres" and os.environ.get("OPENPROGRAM_POSTGRES_DSN", "").strip():
        return "postgres"
    return "sqlite"


def open_relational_store(
    store_name: str,
    sqlite_path: Path | str,
    *,
    dialect: Literal["sqlite", "postgres"] | None = None,
    share_pool: bool = True,
) -> RelationalStore:
    eff_dialect = dialect or configured_relational_dialect()
    if eff_dialect == "postgres":
        return RelationalStore(dialect="postgres", store_name=store_name, share_pool=share_pool)
    return RelationalStore(dialect="sqlite", db_path=sqlite_path, store_name=store_name)


__all__ = [
    "RelationalStore",
    "RowProxy",
    "SchemaMigration",
    "close_shared_postgres_pools",
    "configured_relational_dialect",
    "is_transient_pg_conn_error",
    "is_transient_sqlite_lock_error",
    "jsonb_value",
    "open_relational_store",
]
