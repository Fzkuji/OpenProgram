"""WAL SQLite relational store and versioned SQL migration runner."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Iterable, Iterator, Sequence

_log = logging.getLogger(__name__)

_CREATE_TRIGGER_RE = re.compile(r"\bCREATE\s+(?:(?:TEMP|TEMPORARY)\s+)?TRIGGER\b", re.IGNORECASE)
_TX_CONTROL_RE = re.compile(r"^\s*(?:BEGIN|COMMIT|END|ROLLBACK)\b", re.IGNORECASE)


@dataclass(frozen=True)
class SchemaMigration:
    """One versioned DDL/DML migration step registered by a relational store."""

    version: int
    description: str
    sql_sqlite: str


class RowProxy:
    """Hybrid mapping/index row wrapper with the ergonomics of ``sqlite3.Row`` and ``get``."""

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


class _Result:
    """The rows of one statement, read in full, with its row count and last row id."""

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


def _read_int_env(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def is_transient_sqlite_lock_error(exc: BaseException) -> bool:
    """Return True when a SQLite error is a transient busy/locked contention failure."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


class RelationalStore:
    """Thread-safe WAL SQLite store with versioned migrations."""

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        conn: Any = None,
        store_name: str = "default",
        sqlite_lock_max_retries: int | None = None,
        sqlite_lock_base_delay_s: float = 0.015,
    ) -> None:
        self.store_name = str(store_name or "default")
        self.db_path = Path(db_path) if db_path is not None else None
        self._lock = threading.RLock()
        self._migration_lock = threading.Lock()
        self._sqlite_lock_retries = 0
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

        if conn is not None:
            self._conn = conn
        elif self.db_path is None:
            raise ValueError("RelationalStore needs db_path or conn")
        else:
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

    def _execute_with_lock_retry(self, sql: str, params: Sequence[Any] = ()) -> Any:
        attempt = 0
        while True:
            try:
                return self._conn.execute(sql, tuple(params)) if params else self._conn.execute(sql)
            except sqlite3.OperationalError as exc:
                if attempt >= self._sqlite_lock_max_retries or not is_transient_sqlite_lock_error(exc):
                    raise
                self._sqlite_lock_retries += 1
                delay = min(0.5, self._sqlite_lock_base_delay_s * (2**attempt))
                attempt += 1
                if delay > 0.0:
                    time.sleep(delay)

    def execute(self, sql: str, params: Sequence[Any] = ()) -> _Result:
        with self._lock:
            if self._closed:
                raise RuntimeError("RelationalStore is closed")
            if self._in_tx:
                cur = self._conn.execute(sql, tuple(params)) if params else self._conn.execute(sql)
            else:
                cur = self._execute_with_lock_retry(sql, params)
            cols = tuple(str(d[0]) for d in cur.description or ())
            return _Result(
                [RowProxy(cols, tuple(row)) for row in cur.fetchall()] if cols else [],
                rowcount=cur.rowcount,
                lastrowid=cur.lastrowid,
            )

    def fetchone(self, sql: str, params: Sequence[Any] = ()) -> RowProxy | None:
        return self.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[RowProxy]:
        return self.execute(sql, params).fetchall()

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> _Result:
        """One statement run for every row by SQLite itself."""
        rows = list(seq_of_params)
        if not rows:
            return _Result([], rowcount=0)
        with contextlib.nullcontext() if self._in_tx else self.transaction(), self._lock:
            if self._closed:
                raise RuntimeError("RelationalStore is closed")
            cur = self._conn.executemany(sql, map(tuple, rows))
        return _Result([], rowcount=max(cur.rowcount, 0))

    def executescript(self, script: str) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("RelationalStore is closed")
            if not self._in_tx and not self._conn.in_transaction:
                self._conn.executescript(script)
                return
            for stmt in _split_sql_statements(script):
                if _TX_CONTROL_RE.match(stmt):
                    raise sqlite3.OperationalError(
                        "executescript cannot issue explicit BEGIN/COMMIT/ROLLBACK inside an active transaction"
                    )
                self.execute(stmt)

    def commit(self) -> None:
        self._conn.commit()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        with self._lock:
            prev_in_tx = self._in_tx
            depth = self._tx_depth
            sp_name = f"op_sp_{depth}"
            if depth == 0:
                self._execute_with_lock_retry("BEGIN IMMEDIATE")
            else:
                self._conn.execute(f"SAVEPOINT {sp_name}")
            self._in_tx = True
            self._tx_depth = depth + 1
            try:
                yield
            except BaseException:
                try:
                    if depth == 0:
                        self._conn.execute("ROLLBACK")
                    else:
                        self._conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                        self._conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                except Exception:
                    _log.debug("sqlite rollback failed", exc_info=True)
                raise
            else:
                if depth == 0:
                    try:
                        self._execute_with_lock_retry("COMMIT")
                    except BaseException:
                        try:
                            self._conn.execute("ROLLBACK")
                        except Exception:
                            _log.debug("sqlite rollback on commit error failed", exc_info=True)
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
        with self._migration_lock, self._lock:
            done = set(self.applied_versions(store_name))
            for mig in sorted(migrations, key=lambda m: int(m.version)):
                ver = int(mig.version)
                if ver in done:
                    continue
                with self.transaction():
                    for stmt in _split_sql_statements(mig.sql_sqlite):
                        self.execute(stmt)
                    self.execute(
                        "INSERT OR IGNORE INTO op_schema_migrations (store_name, version, description, applied_at) "
                        "VALUES (?, ?, ?, ?)",
                        (store_name, ver, mig.description, time.time()),
                    )
                applied_now.append(ver)
                done.add(ver)
        return applied_now

    def health_check(self) -> dict[str, Any]:
        row = self.fetchone("SELECT 1 AS ok")
        return {
            "store_name": self.store_name,
            "ok": bool(row is not None and int(row["ok"]) == 1),
            "sqlite_lock_retries": self._sqlite_lock_retries,
        }

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()


def open_relational_store(store_name: str, sqlite_path: Path | str) -> RelationalStore:
    return RelationalStore(db_path=sqlite_path, store_name=store_name)


__all__ = [
    "RelationalStore",
    "RowProxy",
    "SchemaMigration",
    "is_transient_sqlite_lock_error",
    "open_relational_store",
]
