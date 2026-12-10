"""Pluggable storage, distributed lock, rate-limit counter, and pub/sub replay adapters."""
from __future__ import annotations

import base64
import contextlib
from dataclasses import dataclass
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Callable, Iterator, Protocol, TypeVar, runtime_checkable
import uuid

from openprogram.state.relational import (
    _build_pg_pool_kwargs,
    _mark_broken_pooled_conn,
    _pg_statement_timeout_ms,
    _read_float_env,
    is_transient_pg_conn_error,
)

_log = logging.getLogger(__name__)
_T = TypeVar("_T")


def distributed_coordination_enabled() -> bool:
    """Return whether multi-worker distributed coordination (locks, pubsub, KV) is active."""
    backend = os.environ.get("OPENPROGRAM_STATE_BACKEND", "").strip().lower()
    if backend in {"redis", "postgres"}:
        return True
    for env_var in ("OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE", "OPENPROGRAM_SHARED_LIMITERS"):
        if os.environ.get(env_var, "").strip().lower() in {"1", "true", "yes", "on"}:
            return True
    return False


@dataclass(frozen=True)
class QueuedJob:
    """Leased or pending item managed by a :class:`DistributedQueueAdapter`."""

    job_id: str
    queue: str
    payload: bytes
    priority: int
    attempts: int
    lease_owner: str | None
    visible_at: float
    created_at: float
    dedupe_key: str | None = None


@runtime_checkable
class KVStateAdapter(Protocol):
    """Namespace-scoped key-value store with atomic Compare-And-Swap (CAS)."""

    def get(self, namespace: str, key: str) -> bytes | None: ...

    def set(self, namespace: str, key: str, value: bytes, *, ttl_s: float | None = None) -> None: ...

    def cas(
        self,
        namespace: str,
        key: str,
        expected: bytes | None,
        value: bytes,
        *,
        ttl_s: float | None = None,
    ) -> bool: ...

    def delete(self, namespace: str, key: str) -> bool: ...

    def list_prefix(self, namespace: str, prefix: str = "") -> list[str]: ...


@runtime_checkable
class DistributedLockAdapter(Protocol):
    """Lease-backed mutual exclusion lock across workers."""

    def acquire(self, name: str, *, owner: str, ttl_s: float = 30.0) -> bool: ...

    def release(self, name: str, *, owner: str) -> bool: ...

    def renew(self, name: str, *, owner: str, ttl_s: float = 30.0) -> bool: ...


@runtime_checkable
class RateLimitCountersAdapter(Protocol):
    """Sliding-window atomic counters for multi-worker RPM/TPM/spend limits."""

    def incr_window(self, bucket_key: str, amount: int = 1, *, window_s: float = 60.0) -> int: ...

    def get_window(self, bucket_key: str, *, window_s: float = 60.0) -> int: ...


@runtime_checkable
class PubSubReplayAdapter(Protocol):
    """Ordered channel event log supporting cursor replay."""

    def publish(self, channel: str, payload: str) -> int: ...

    def replay_since(self, channel: str, after_seq: int, *, limit: int = 200) -> list[tuple[int, str]]: ...


@runtime_checkable
class DistributedQueueAdapter(Protocol):
    """Visibility-timeout work queue with priority, dedupe, ack, and nack."""

    def enqueue(
        self,
        queue: str,
        payload: bytes,
        *,
        priority: int = 0,
        delay_s: float = 0.0,
        dedupe_key: str | None = None,
    ) -> str: ...

    def lease_next(
        self,
        queue: str,
        *,
        consumer: str,
        visibility_timeout_s: float = 30.0,
    ) -> QueuedJob | None: ...

    def ack(self, queue: str, job_id: str, *, consumer: str) -> bool: ...

    def nack(
        self,
        queue: str,
        job_id: str,
        *,
        consumer: str,
        delay_s: float = 0.0,
    ) -> bool: ...

    def queue_depth(self, queue: str) -> dict[str, int]: ...


_PUBSUB_MAX_PER_CHANNEL = 5000


class LocalSQLiteStateAdapter:
    """Default WAL SQLite adapter implementing KV, lease locks, sliding counters, and replay."""

    _KV_PRUNE_INTERVAL_S = 30.0
    _KV_PRUNE_EVERY_WRITES = 256

    def __init__(self, db_path: Path | str, *, clock=time.time) -> None:
        raw_path = str(db_path)
        self._is_memory = raw_path == ":memory:" or raw_path.startswith("file::memory:")
        self.path = Path(db_path) if not self._is_memory else Path(raw_path)
        if not self._is_memory:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._lock = threading.Lock()
        self._reader_lock = threading.Lock()
        self._reader_local = threading.local()
        self._reader_conns: dict[int, tuple[sqlite3.Connection, threading.Thread]] = {}
        self._write_ops = 0
        self._last_prune_ts = 0.0
        self._conn = sqlite3.connect(raw_path, check_same_thread=False, isolation_level=None, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=10000")
            self._conn.execute("PRAGMA temp_store=MEMORY")
            self._conn.execute("PRAGMA cache_size=-16000")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS adapter_kv (
                    namespace TEXT NOT NULL,
                    k TEXT NOT NULL,
                    val BLOB NOT NULL,
                    expires_at REAL,
                    PRIMARY KEY (namespace, k)
                );
                CREATE INDEX IF NOT EXISTS idx_adapter_kv_expires
                    ON adapter_kv(expires_at) WHERE expires_at IS NOT NULL;
                CREATE TABLE IF NOT EXISTS adapter_locks (
                    name TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS adapter_counter_buckets (
                    bucket_key TEXT NOT NULL,
                    slot INTEGER NOT NULL,
                    count INTEGER NOT NULL,
                    PRIMARY KEY (bucket_key, slot)
                );
                CREATE INDEX IF NOT EXISTS idx_adapter_counter_buckets_slot
                    ON adapter_counter_buckets(bucket_key, slot);
                CREATE TABLE IF NOT EXISTS adapter_pubsub (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    ts REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_adapter_pubsub_chan
                    ON adapter_pubsub(channel, seq);
                CREATE TABLE IF NOT EXISTS adapter_queue (
                    job_id TEXT PRIMARY KEY,
                    queue TEXT NOT NULL,
                    payload BLOB NOT NULL,
                    priority INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    lease_owner TEXT,
                    visible_at REAL NOT NULL,
                    created_at REAL NOT NULL,
                    dedupe_key TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_adapter_queue_poll
                    ON adapter_queue(queue, visible_at, priority DESC, created_at ASC);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_adapter_queue_dedupe
                    ON adapter_queue(queue, dedupe_key)
                    WHERE dedupe_key IS NOT NULL;
                """
            )

    def _reap_dead_readers_locked(self) -> None:
        dead_ids = [
            tid
            for tid, (_conn, thread) in self._reader_conns.items()
            if not thread.is_alive()
        ]
        for tid in dead_ids:
            entry = self._reader_conns.pop(tid, None)
            if entry is not None:
                try:
                    entry[0].close()
                except sqlite3.Error:
                    pass

    def _get_reader_conn(self) -> sqlite3.Connection:
        conn = getattr(self._reader_local, "conn", None)
        if conn is not None:
            return conn
        conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-8000")
        conn.execute("PRAGMA query_only=ON")
        self._reader_local.conn = conn
        tid = threading.get_ident()
        cur_thread = threading.current_thread()
        with self._reader_lock:
            self._reap_dead_readers_locked()
            self._reader_conns[tid] = (conn, cur_thread)
        return conn

    def _read_query(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        if self._is_memory:
            with self._lock:
                return fn(self._conn)
        return fn(self._get_reader_conn())

    def close(self) -> None:
        with self._reader_lock:
            readers = [conn for conn, _thread in self._reader_conns.values()]
            self._reader_conns.clear()
        for rconn in readers:
            try:
                rconn.close()
            except sqlite3.Error:
                pass
        with self._lock:
            self._conn.close()

    # -- KVStateAdapter -------------------------------------------------------

    def _prune_kv_locked(self, now: float) -> int:
        cur = self._conn.execute(
            "DELETE FROM adapter_kv WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (now,),
        )
        self._last_prune_ts = now
        return int(cur.rowcount or 0)

    def _maybe_prune_kv_locked(self, now: float) -> None:
        self._write_ops += 1
        if (
            self._write_ops >= self._KV_PRUNE_EVERY_WRITES
            or (now - self._last_prune_ts) >= self._KV_PRUNE_INTERVAL_S
        ):
            self._write_ops = 0
            self._prune_kv_locked(now)

    def purge_expired(self, now: float | None = None) -> int:
        """Explicitly prune expired KV entries and leases."""
        ts = float(self._clock()) if now is None else float(now)
        with self._lock:
            kv_deleted = self._prune_kv_locked(ts)
            lk_deleted = int(
                self._conn.execute("DELETE FROM adapter_locks WHERE expires_at <= ?", (ts,)).rowcount
                or 0
            )
            return kv_deleted + lk_deleted

    def health_check(self) -> dict[str, Any]:
        row = self._read_query(lambda conn: conn.execute("SELECT 1").fetchone())
        return {"backend": "sqlite", "ok": bool(row is not None), "path": str(self.path)}

    def get(self, namespace: str, key: str) -> bytes | None:
        now = float(self._clock())
        row = self._read_query(
            lambda conn: conn.execute(
                "SELECT val FROM adapter_kv WHERE namespace = ? AND k = ? "
                "AND (expires_at IS NULL OR expires_at > ?)",
                (namespace, key, now),
            ).fetchone()
        )
        return bytes(row["val"]) if row is not None else None

    def set(self, namespace: str, key: str, value: bytes, *, ttl_s: float | None = None) -> None:
        now = float(self._clock())
        expires_at = None if ttl_s is None else now + max(0.001, float(ttl_s))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO adapter_kv (namespace, k, val, expires_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(namespace, k) DO UPDATE SET val = excluded.val, expires_at = excluded.expires_at
                """,
                (namespace, key, sqlite3.Binary(bytes(value)), expires_at),
            )
            self._maybe_prune_kv_locked(now)

    def cas(
        self,
        namespace: str,
        key: str,
        expected: bytes | None,
        value: bytes,
        *,
        ttl_s: float | None = None,
    ) -> bool:
        now = float(self._clock())
        expires_at = None if ttl_s is None else now + max(0.001, float(ttl_s))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT val FROM adapter_kv WHERE namespace = ? AND k = ? "
                    "AND (expires_at IS NULL OR expires_at > ?)",
                    (namespace, key, now),
                ).fetchone()
                current = bytes(row["val"]) if row is not None else None
                if current != expected:
                    self._conn.execute("ROLLBACK")
                    return False
                self._conn.execute(
                    """
                    INSERT INTO adapter_kv (namespace, k, val, expires_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(namespace, k) DO UPDATE SET val = excluded.val, expires_at = excluded.expires_at
                    """,
                    (namespace, key, sqlite3.Binary(bytes(value)), expires_at),
                )
                self._maybe_prune_kv_locked(now)
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def delete(self, namespace: str, key: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM adapter_kv WHERE namespace = ? AND k = ?",
                (namespace, key),
            )
            return cur.rowcount > 0

    def list_prefix(self, namespace: str, prefix: str = "") -> list[str]:
        now = float(self._clock())
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = self._read_query(
            lambda conn: conn.execute(
                "SELECT k FROM adapter_kv WHERE namespace = ? AND k LIKE ? ESCAPE '\\' "
                "AND (expires_at IS NULL OR expires_at > ?) ORDER BY k ASC",
                (namespace, f"{escaped}%", now),
            ).fetchall()
        )
        return [str(r["k"]) for r in rows]

    # -- DistributedLockAdapter -----------------------------------------------

    def acquire(self, name: str, *, owner: str, ttl_s: float = 30.0) -> bool:
        now = float(self._clock())
        expires_at = now + max(0.1, float(ttl_s))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM adapter_locks WHERE expires_at <= ?", (now,))
                row = self._conn.execute(
                    "SELECT owner FROM adapter_locks WHERE name = ?", (name,)
                ).fetchone()
                if row is not None and str(row["owner"]) != owner:
                    self._conn.execute("ROLLBACK")
                    return False
                self._conn.execute(
                    """
                    INSERT INTO adapter_locks (name, owner, expires_at) VALUES (?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET owner = excluded.owner, expires_at = excluded.expires_at
                    """,
                    (name, owner, expires_at),
                )
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def release(self, name: str, *, owner: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM adapter_locks WHERE name = ? AND owner = ?",
                (name, owner),
            )
            return cur.rowcount > 0

    def renew(self, name: str, *, owner: str, ttl_s: float = 30.0) -> bool:
        now = float(self._clock())
        expires_at = now + max(0.1, float(ttl_s))
        with self._lock:
            cur = self._conn.execute(
                "UPDATE adapter_locks SET expires_at = ? WHERE name = ? AND owner = ? AND expires_at > ?",
                (expires_at, name, owner, now),
            )
            return cur.rowcount == 1

    # -- RateLimitCountersAdapter (fixed-cardinality 1s bucketed counters) ----

    def incr_window(self, bucket_key: str, amount: int = 1, *, window_s: float = 60.0) -> int:
        now = float(self._clock())
        win = max(1.0, float(window_s))
        slot = int(math.floor(now))
        min_slot = int(math.floor(now - win))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "DELETE FROM adapter_counter_buckets WHERE bucket_key = ? AND slot <= ?",
                    (bucket_key, min_slot),
                )
                if int(amount) != 0:
                    self._conn.execute(
                        """
                        INSERT INTO adapter_counter_buckets (bucket_key, slot, count)
                        VALUES (?, ?, ?)
                        ON CONFLICT(bucket_key, slot) DO UPDATE SET count = count + excluded.count
                        """,
                        (bucket_key, slot, int(amount)),
                    )
                row = self._conn.execute(
                    "SELECT COALESCE(SUM(count), 0) AS total FROM adapter_counter_buckets "
                    "WHERE bucket_key = ? AND slot > ?",
                    (bucket_key, min_slot),
                ).fetchone()
                self._conn.execute("COMMIT")
                return int(row["total"] if row is not None else 0)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_window(self, bucket_key: str, *, window_s: float = 60.0) -> int:
        now = float(self._clock())
        min_slot = int(math.floor(now - max(1.0, float(window_s))))
        row = self._read_query(
            lambda conn: conn.execute(
                "SELECT COALESCE(SUM(count), 0) AS total FROM adapter_counter_buckets "
                "WHERE bucket_key = ? AND slot > ?",
                (bucket_key, min_slot),
            ).fetchone()
        )
        return int(row["total"] if row is not None else 0)

    # -- PubSubReplayAdapter --------------------------------------------------

    def head_seq(self, channel: str) -> int:
        row = self._read_query(
            lambda conn: conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM adapter_pubsub WHERE channel = ?",
                (channel,),
            ).fetchone()
        )
        return int(row["m"] if row is not None else 0)

    def publish(self, channel: str, payload: str) -> int:
        now = float(self._clock())
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO adapter_pubsub (channel, payload, ts) VALUES (?, ?, ?)",
                (channel, str(payload), now),
            )
            seq = int(cur.lastrowid or 0)
            if seq > _PUBSUB_MAX_PER_CHANNEL and seq % 100 == 0:
                self._conn.execute(
                    "DELETE FROM adapter_pubsub WHERE channel = ? AND seq <= ?",
                    (channel, seq - _PUBSUB_MAX_PER_CHANNEL),
                )
            return seq

    def replay_since(self, channel: str, after_seq: int, *, limit: int = 200) -> list[tuple[int, str]]:
        rows = self._read_query(
            lambda conn: conn.execute(
                "SELECT seq, payload FROM adapter_pubsub WHERE channel = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                (channel, max(0, int(after_seq)), max(1, int(limit))),
            ).fetchall()
        )
        return [(int(r["seq"]), str(r["payload"])) for r in rows]

    # -- DistributedQueueAdapter ---------------------------------------------

    @staticmethod
    def _row_to_queued_job(row: sqlite3.Row) -> QueuedJob:
        return QueuedJob(
            job_id=str(row["job_id"]),
            queue=str(row["queue"]),
            payload=bytes(row["payload"]),
            priority=int(row["priority"]),
            attempts=int(row["attempts"]),
            lease_owner=str(row["lease_owner"]) if row["lease_owner"] is not None else None,
            visible_at=float(row["visible_at"]),
            created_at=float(row["created_at"]),
            dedupe_key=str(row["dedupe_key"]) if row["dedupe_key"] is not None else None,
        )

    def enqueue(
        self,
        queue: str,
        payload: bytes,
        *,
        priority: int = 0,
        delay_s: float = 0.0,
        dedupe_key: str | None = None,
    ) -> str:
        now = float(self._clock())
        visible_at = now + max(0.0, float(delay_s))
        job_id = f"job_{uuid.uuid4().hex[:16]}"
        clean_dedupe = str(dedupe_key).strip() if dedupe_key else None
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if clean_dedupe:
                    existing = self._conn.execute(
                        "SELECT job_id FROM adapter_queue WHERE queue = ? AND dedupe_key = ? LIMIT 1",
                        (queue, clean_dedupe),
                    ).fetchone()
                    if existing is not None:
                        self._conn.execute("ROLLBACK")
                        return str(existing["job_id"])
                self._conn.execute(
                    """
                    INSERT INTO adapter_queue (
                        job_id, queue, payload, priority, attempts, lease_owner,
                        visible_at, created_at, dedupe_key
                    ) VALUES (?, ?, ?, ?, 0, NULL, ?, ?, ?)
                    """,
                    (
                        job_id,
                        queue,
                        sqlite3.Binary(bytes(payload)),
                        int(priority),
                        visible_at,
                        now,
                        clean_dedupe,
                    ),
                )
                self._conn.execute("COMMIT")
                return job_id
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def lease_next(
        self,
        queue: str,
        *,
        consumer: str,
        visibility_timeout_s: float = 30.0,
    ) -> QueuedJob | None:
        now = float(self._clock())
        next_visible = now + max(0.1, float(visibility_timeout_s))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    """
                    SELECT job_id FROM adapter_queue
                     WHERE queue = ? AND visible_at <= ?
                     ORDER BY priority DESC, created_at ASC
                     LIMIT 1
                    """,
                    (queue, now),
                ).fetchone()
                if row is None:
                    self._conn.execute("ROLLBACK")
                    return None
                jid = str(row["job_id"])
                self._conn.execute(
                    """
                    UPDATE adapter_queue
                       SET lease_owner = ?, visible_at = ?, attempts = attempts + 1
                     WHERE job_id = ?
                    """,
                    (consumer, next_visible, jid),
                )
                updated = self._conn.execute(
                    "SELECT * FROM adapter_queue WHERE job_id = ?", (jid,)
                ).fetchone()
                self._conn.execute("COMMIT")
                assert updated is not None
                return self._row_to_queued_job(updated)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def ack(self, queue: str, job_id: str, *, consumer: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM adapter_queue WHERE queue = ? AND job_id = ? AND lease_owner = ?",
                (queue, job_id, consumer),
            )
            return int(cur.rowcount or 0) == 1

    def nack(
        self,
        queue: str,
        job_id: str,
        *,
        consumer: str,
        delay_s: float = 0.0,
    ) -> bool:
        now = float(self._clock())
        visible_at = now + max(0.0, float(delay_s))
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE adapter_queue
                   SET lease_owner = NULL, visible_at = ?
                 WHERE queue = ? AND job_id = ? AND lease_owner = ?
                """,
                (visible_at, queue, job_id, consumer),
            )
            return int(cur.rowcount or 0) == 1

    def queue_depth(self, queue: str) -> dict[str, int]:
        now = float(self._clock())
        row = self._read_query(
            lambda conn: conn.execute(
                """
                SELECT COUNT(*) AS total,
                       COALESCE(SUM(CASE WHEN visible_at <= ? THEN 1 ELSE 0 END), 0) AS ready,
                       COALESCE(SUM(CASE WHEN lease_owner IS NOT NULL AND visible_at > ? THEN 1 ELSE 0 END), 0) AS leased
                  FROM adapter_queue
                 WHERE queue = ?
                """,
                (now, now, queue),
            ).fetchone()
        )
        if row is None:
            return {"ready": 0, "leased": 0, "total": 0}
        return {
            "ready": int(row["ready"]),
            "leased": int(row["leased"]),
            "total": int(row["total"]),
        }


_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")

_REDIS_CAS_LUA = """
local cur = redis.call('get', KEYS[1])
if ARGV[1] == '__NONE__' then
  if cur ~= false and cur ~= nil then return 0 end
else
  if cur ~= ARGV[1] then return 0 end
end
if tonumber(ARGV[3]) > 0 then
  redis.call('set', KEYS[1], ARGV[2], 'EX', tonumber(ARGV[3]))
else
  redis.call('set', KEYS[1], ARGV[2])
end
return 1
"""

_REDIS_LOCK_ACQUIRE_LUA = """
local cur = redis.call('get', KEYS[1])
if cur == false or cur == nil or cur == ARGV[1] then
  redis.call('set', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]))
  return 1
end
return 0
"""

_REDIS_LOCK_RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""

_REDIS_LOCK_RENEW_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('expire', KEYS[1], tonumber(ARGV[2]))
end
return 0
"""

_REDIS_INCR_WINDOW_LUA = """
local val = redis.call('incrby', KEYS[1], tonumber(ARGV[1]))
if redis.call('ttl', KEYS[1]) < 0 then
  redis.call('expire', KEYS[1], tonumber(ARGV[2]))
end
return val
"""


class RedisStateAdapter:
    """Optional Redis-backed KV/lock/counter/pubsub adapter (requires ``redis`` package or injected client)."""

    def __init__(
        self,
        *,
        url: str | None = None,
        client: Any = None,
        key_prefix: str = "op:",
        clock=time.time,
    ) -> None:
        self._prefix = key_prefix
        self._clock = clock
        if client is not None:
            self._client = client
        else:
            try:
                import redis  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "OPENPROGRAM_STATE_BACKEND=redis requires the optional 'redis' package"
                ) from exc
            self._client = redis.Redis.from_url(url or os.environ.get("OPENPROGRAM_REDIS_URL", "redis://127.0.0.1:6379/0"))

    def _k(self, namespace: str, key: str) -> str:
        return f"{self._prefix}kv:{namespace}:{key}"

    @staticmethod
    def _to_bytes(val: Any) -> bytes | None:
        if val is None:
            return None
        if isinstance(val, (bytes, bytearray)):
            return bytes(val)
        if isinstance(val, str):
            return val.encode("utf-8")
        return bytes(val)

    def _bucket_key(self, bucket_key: str, window_s: float) -> tuple[str, int]:
        win = max(1, int(window_s))
        epoch = int(float(self._clock()) // win)
        return f"{self._prefix}cnt:{bucket_key}:{epoch}", win * 2

    def health_check(self) -> dict[str, Any]:
        ok = bool(self._client.ping())
        return {"backend": "redis", "ok": ok}

    def get(self, namespace: str, key: str) -> bytes | None:
        return self._to_bytes(self._client.get(self._k(namespace, key)))

    def set(self, namespace: str, key: str, value: bytes, *, ttl_s: float | None = None) -> None:
        k = self._k(namespace, key)
        if ttl_s is not None:
            self._client.set(k, value, ex=max(1, int(ttl_s)))
        else:
            self._client.set(k, value)

    def cas(
        self,
        namespace: str,
        key: str,
        expected: bytes | None,
        value: bytes,
        *,
        ttl_s: float | None = None,
    ) -> bool:
        k = self._k(namespace, key)
        ttl_i = max(1, int(ttl_s)) if ttl_s is not None else 0
        eval_fn = getattr(self._client, "eval", None)
        if callable(eval_fn) and expected != b"__NONE__":
            exp_arg: Any = "__NONE__" if expected is None else expected
            return bool(eval_fn(_REDIS_CAS_LUA, 1, k, exp_arg, value, ttl_i))
        if expected is None:
            if ttl_i > 0:
                return bool(self._client.set(k, value, nx=True, ex=ttl_i))
            return bool(self._client.set(k, value, nx=True))
        cur = self.get(namespace, key)
        if cur != expected:
            return False
        self.set(namespace, key, value, ttl_s=ttl_s)
        return True

    def delete(self, namespace: str, key: str) -> bool:
        return bool(self._client.delete(self._k(namespace, key)))

    def list_prefix(self, namespace: str, prefix: str = "") -> list[str]:
        ns_base = self._k(namespace, "")
        full_prefix = f"{ns_base}{prefix}"
        scan_fn = getattr(self._client, "scan_iter", None)
        if callable(scan_fn):
            raw_keys = list(scan_fn(match=f"{full_prefix}*"))
        else:
            keys_fn = getattr(self._client, "keys", None)
            raw_keys = list(keys_fn(f"{full_prefix}*")) if callable(keys_fn) else []
        out: list[str] = []
        for rk in raw_keys:
            s = rk.decode("utf-8", errors="replace") if isinstance(rk, (bytes, bytearray)) else str(rk)
            if s.startswith(full_prefix):
                out.append(s[len(ns_base):])
        return sorted(out)

    def acquire(self, name: str, *, owner: str, ttl_s: float = 30.0) -> bool:
        k = f"{self._prefix}lock:{name}"
        ttl_i = max(1, int(ttl_s))
        eval_fn = getattr(self._client, "eval", None)
        if callable(eval_fn):
            return bool(eval_fn(_REDIS_LOCK_ACQUIRE_LUA, 1, k, owner, ttl_i))
        if self._client.set(k, owner, nx=True, ex=ttl_i):
            return True
        cur = self._to_bytes(self._client.get(k))
        if cur is not None and cur.decode("utf-8", errors="replace") == owner:
            exp_fn = getattr(self._client, "expire", None)
            if callable(exp_fn):
                exp_fn(k, ttl_i)
            return True
        return False

    def release(self, name: str, *, owner: str) -> bool:
        k = f"{self._prefix}lock:{name}"
        eval_fn = getattr(self._client, "eval", None)
        if callable(eval_fn):
            return bool(eval_fn(_REDIS_LOCK_RELEASE_LUA, 1, k, owner))
        cur = self._to_bytes(self._client.get(k))
        if cur is not None and cur.decode("utf-8", errors="replace") == owner:
            return bool(self._client.delete(k))
        return False

    def renew(self, name: str, *, owner: str, ttl_s: float = 30.0) -> bool:
        k = f"{self._prefix}lock:{name}"
        ttl_i = max(1, int(ttl_s))
        eval_fn = getattr(self._client, "eval", None)
        if callable(eval_fn):
            return bool(eval_fn(_REDIS_LOCK_RENEW_LUA, 1, k, owner, ttl_i))
        cur = self._to_bytes(self._client.get(k))
        if cur is not None and cur.decode("utf-8", errors="replace") == owner:
            return bool(self._client.expire(k, ttl_i))
        return False

    def incr_window(self, bucket_key: str, amount: int = 1, *, window_s: float = 60.0) -> int:
        k, ttl_i = self._bucket_key(bucket_key, window_s)
        amt = int(amount)
        eval_fn = getattr(self._client, "eval", None)
        if callable(eval_fn):
            return int(eval_fn(_REDIS_INCR_WINDOW_LUA, 1, k, amt, ttl_i))
        total = int(self._client.incrby(k, amt))
        ttl_fn = getattr(self._client, "ttl", None)
        if callable(ttl_fn):
            if int(ttl_fn(k)) < 0:
                self._client.expire(k, ttl_i)
        elif total == amt:
            self._client.expire(k, ttl_i)
        return total

    def get_window(self, bucket_key: str, *, window_s: float = 60.0) -> int:
        k, _ = self._bucket_key(bucket_key, window_s)
        val = self._client.get(k)
        return int(val) if val is not None else 0

    def head_seq(self, channel: str) -> int:
        raw = self._client.get(f"{self._prefix}ps_seq:{channel}")
        return int(raw) if raw is not None else 0

    def publish(self, channel: str, payload: str) -> int:
        seq = int(self._client.incrby(f"{self._prefix}ps_seq:{channel}", 1))
        entry = json.dumps({"seq": seq, "payload": str(payload)}, ensure_ascii=False)
        log_key = f"{self._prefix}ps_log:{channel}"
        rpush_fn = getattr(self._client, "rpush", None)
        if callable(rpush_fn):
            rpush_fn(log_key, entry)
        ltrim_fn = getattr(self._client, "ltrim", None)
        if callable(ltrim_fn):
            max_log = 64 if str(channel).startswith("visual:") else _PUBSUB_MAX_PER_CHANNEL
            ltrim_fn(log_key, -max_log, -1)
        pub_fn = getattr(self._client, "publish", None)
        if callable(pub_fn):
            pub_fn(f"{self._prefix}ps:{channel}", entry)
        return seq

    def replay_since(self, channel: str, after_seq: int, *, limit: int = 200) -> list[tuple[int, str]]:
        floor_seq = max(0, int(after_seq))
        head = self.head_seq(channel)
        if head <= floor_seq:
            return []
        lrange_fn = getattr(self._client, "lrange", None)
        if not callable(lrange_fn):
            return []
        cap = max(1, int(limit))
        max_log = 64 if str(channel).startswith("visual:") else _PUBSUB_MAX_PER_CHANNEL
        tail = min(max_log, max(cap, head - floor_seq + 8))
        raw_items = lrange_fn(f"{self._prefix}ps_log:{channel}", -tail, -1) or ()
        out: list[tuple[int, str]] = []
        for raw in raw_items:
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            obj = json.loads(text)
            seq = int(obj["seq"])
            if seq > floor_seq:
                out.append((seq, str(obj["payload"])))
                if len(out) >= cap:
                    break
        return out

    def _scan_keys(self, pattern: str) -> list[str]:
        scan_fn = getattr(self._client, "scan_iter", None)
        if callable(scan_fn):
            raw_keys = list(scan_fn(match=pattern))
        else:
            keys_fn = getattr(self._client, "keys", None)
            raw_keys = list(keys_fn(pattern)) if callable(keys_fn) else []
        return [
            rk.decode("utf-8", errors="replace") if isinstance(rk, (bytes, bytearray)) else str(rk)
            for rk in raw_keys
        ]

    @staticmethod
    def _decode_redis_job(raw: bytes | None) -> QueuedJob | None:
        if raw is None:
            return None
        try:
            obj = json.loads(raw.decode("utf-8"))
            return QueuedJob(
                job_id=str(obj["job_id"]),
                queue=str(obj["queue"]),
                payload=base64.b64decode(obj["payload_b64"].encode("ascii")),
                priority=int(obj["priority"]),
                attempts=int(obj["attempts"]),
                lease_owner=obj.get("lease_owner"),
                visible_at=float(obj["visible_at"]),
                created_at=float(obj["created_at"]),
                dedupe_key=obj.get("dedupe_key"),
            )
        except Exception:
            return None

    @staticmethod
    def _encode_redis_job(job: QueuedJob) -> bytes:
        return json.dumps(
            {
                "job_id": job.job_id,
                "queue": job.queue,
                "payload_b64": base64.b64encode(job.payload).decode("ascii"),
                "priority": job.priority,
                "attempts": job.attempts,
                "lease_owner": job.lease_owner,
                "visible_at": job.visible_at,
                "created_at": job.created_at,
                "dedupe_key": job.dedupe_key,
            },
            separators=(",", ":"),
        ).encode("utf-8")

    def _acquire_queue_lock(
        self,
        lock_name: str,
        lock_owner: str,
        *,
        ttl_s: float = 5.0,
        attempts: int = 8,
    ) -> bool:
        waiter: threading.Event | None = None
        for idx in range(max(1, attempts)):
            if self.acquire(lock_name, owner=lock_owner, ttl_s=ttl_s):
                return True
            if idx + 1 < attempts:
                if waiter is None:
                    waiter = threading.Event()
                waiter.wait(min(0.02, 0.002 * (idx + 1)))
        return False

    def _vis_key(self, queue: str, priority: int | None = None) -> str:
        if priority is None:
            return f"{self._prefix}q_vis:{queue}"
        return f"{self._prefix}q_vis:{queue}:p:{int(priority)}"

    def _pri_key(self, queue: str) -> str:
        return f"{self._prefix}q_pri:{queue}"

    def _supports_zset(self) -> bool:
        return all(
            callable(getattr(self._client, name, None))
            for name in ("zadd", "zrangebyscore", "zrem", "zcard", "zcount")
        )

    def _supports_priority_buckets(self) -> bool:
        return self._supports_zset() and all(
            callable(getattr(self._client, name, None))
            for name in ("sadd", "smembers", "srem")
        )

    def _get_jobs_batch(self, keys: list[str]) -> list[QueuedJob | None]:
        if not keys:
            return []
        mget_fn = getattr(self._client, "mget", None)
        if callable(mget_fn):
            raws = mget_fn(keys)
            return [self._decode_redis_job(self._to_bytes(raw)) for raw in raws]
        return [self._decode_redis_job(self._to_bytes(self._client.get(k))) for k in keys]

    def _active_vis_keys(self, queue: str) -> list[tuple[int | None, str]]:
        if self._supports_priority_buckets():
            raw_pris = self._client.smembers(self._pri_key(queue)) or ()
            pris: list[int] = []
            for raw_p in raw_pris:
                s = raw_p.decode("utf-8", errors="replace") if isinstance(raw_p, (bytes, bytearray)) else str(raw_p)
                try:
                    pris.append(int(s))
                except ValueError:
                    pass
            pris.sort(reverse=True)
            out = [(p, self._vis_key(queue, p)) for p in pris]
            return out
        if self._supports_zset():
            return [(None, self._vis_key(queue))]
        return []

    def enqueue(
        self,
        queue: str,
        payload: bytes,
        *,
        priority: int = 0,
        delay_s: float = 0.0,
        dedupe_key: str | None = None,
    ) -> str:
        now = float(self._clock())
        clean_dedupe = str(dedupe_key).strip() if dedupe_key else None
        if clean_dedupe:
            dk = f"{self._prefix}q_dedupe:{queue}:{clean_dedupe}"
            existing = self._to_bytes(self._client.get(dk))
            if existing is not None:
                return existing.decode("utf-8", errors="replace")
        job_id = f"job_{uuid.uuid4().hex[:16]}"
        pri = int(priority)
        job = QueuedJob(
            job_id=job_id,
            queue=queue,
            payload=bytes(payload),
            priority=pri,
            attempts=0,
            lease_owner=None,
            visible_at=now + max(0.0, float(delay_s)),
            created_at=now,
            dedupe_key=clean_dedupe,
        )
        job_key = f"{self._prefix}q:{queue}:{job_id}"
        self._client.set(job_key, self._encode_redis_job(job))
        if clean_dedupe:
            dk = f"{self._prefix}q_dedupe:{queue}:{clean_dedupe}"
            if not self._client.set(dk, job_id.encode("utf-8"), nx=True):
                self._client.delete(job_key)
                existing = self._to_bytes(self._client.get(dk))
                if existing is not None:
                    return existing.decode("utf-8", errors="replace")
                if not self._client.set(dk, job_id.encode("utf-8"), nx=True):
                    existing = self._to_bytes(self._client.get(dk))
                    if existing is not None:
                        return existing.decode("utf-8", errors="replace")
                    raise RuntimeError(f"concurrent dedupe contention for {queue}:{clean_dedupe}")
                self._client.set(job_key, self._encode_redis_job(job))
        if self._supports_priority_buckets():
            self._client.sadd(self._pri_key(queue), str(pri))
            self._client.zadd(self._vis_key(queue, pri), {job_id: job.visible_at})
        elif self._supports_zset():
            self._client.zadd(self._vis_key(queue), {job_id: job.visible_at})
        return job_id

    def lease_next(
        self,
        queue: str,
        *,
        consumer: str,
        visibility_timeout_s: float = 30.0,
    ) -> QueuedJob | None:
        lock_name = f"q_lease:{queue}"
        lock_owner = f"{consumer}:{uuid.uuid4().hex[:8]}"
        if not self._acquire_queue_lock(lock_name, lock_owner, ttl_s=5.0, attempts=8):
            return None
        try:
            now = float(self._clock())
            prefix = f"{self._prefix}q:{queue}:"
            use_zset = self._supports_zset()
            use_pri = self._supports_priority_buckets()
            candidates: list[QueuedJob] = []
            if use_zset:
                for pri_val, vis_key in self._active_vis_keys(queue):
                    raw_ids = self._client.zrangebyscore(vis_key, "-inf", now, start=0, num=64)
                    if not raw_ids:
                        if use_pri and pri_val is not None and int(self._client.zcard(vis_key) or 0) == 0:
                            self._client.srem(self._pri_key(queue), str(pri_val))
                        continue
                    jids = [
                        raw_id.decode("utf-8", errors="replace") if isinstance(raw_id, (bytes, bytearray)) else str(raw_id)
                        for raw_id in raw_ids
                    ]
                    jobs = self._get_jobs_batch([f"{prefix}{jid}" for jid in jids])
                    bucket_cands: list[QueuedJob] = []
                    for jid, job in zip(jids, jobs):
                        if job is None:
                            self._client.zrem(vis_key, jid)
                        elif job.visible_at <= now:
                            bucket_cands.append(job)
                    if bucket_cands:
                        candidates.extend(bucket_cands)
                        if use_pri:
                            break
            else:
                keys = list(self._scan_keys(f"{prefix}*"))
                for job in self._get_jobs_batch(keys):
                    if job is not None and job.visible_at <= now:
                        candidates.append(job)
            if not candidates:
                return None
            candidates.sort(key=lambda j: (-j.priority, j.created_at, j.job_id))
            picked = candidates[0]
            leased = QueuedJob(
                job_id=picked.job_id,
                queue=picked.queue,
                payload=picked.payload,
                priority=picked.priority,
                attempts=picked.attempts + 1,
                lease_owner=consumer,
                visible_at=now + max(0.1, float(visibility_timeout_s)),
                created_at=picked.created_at,
                dedupe_key=picked.dedupe_key,
            )
            self._client.set(f"{prefix}{picked.job_id}", self._encode_redis_job(leased))
            if use_pri:
                self._client.zadd(self._vis_key(queue, picked.priority), {picked.job_id: leased.visible_at})
            elif use_zset:
                self._client.zadd(self._vis_key(queue), {picked.job_id: leased.visible_at})
            return leased
        finally:
            self.release(lock_name, owner=lock_owner)

    def ack(self, queue: str, job_id: str, *, consumer: str) -> bool:
        lock_name = f"q_lease:{queue}"
        lock_owner = f"{consumer}:{uuid.uuid4().hex[:8]}"
        if not self._acquire_queue_lock(lock_name, lock_owner, ttl_s=5.0, attempts=24):
            return False
        try:
            k = f"{self._prefix}q:{queue}:{job_id}"
            job = self._decode_redis_job(self._to_bytes(self._client.get(k)))
            if job is None or job.lease_owner != consumer:
                return False
            self._client.delete(k)
            if self._supports_priority_buckets():
                vis_key = self._vis_key(queue, job.priority)
                self._client.zrem(vis_key, job_id)
                if int(self._client.zcard(vis_key) or 0) == 0:
                    self._client.srem(self._pri_key(queue), str(job.priority))
            elif self._supports_zset():
                self._client.zrem(self._vis_key(queue), job_id)
            if job.dedupe_key:
                self._client.delete(f"{self._prefix}q_dedupe:{queue}:{job.dedupe_key}")
            return True
        finally:
            self.release(lock_name, owner=lock_owner)

    def nack(
        self,
        queue: str,
        job_id: str,
        *,
        consumer: str,
        delay_s: float = 0.0,
    ) -> bool:
        lock_name = f"q_lease:{queue}"
        lock_owner = f"{consumer}:{uuid.uuid4().hex[:8]}"
        if not self._acquire_queue_lock(lock_name, lock_owner, ttl_s=5.0, attempts=24):
            return False
        try:
            now = float(self._clock())
            k = f"{self._prefix}q:{queue}:{job_id}"
            job = self._decode_redis_job(self._to_bytes(self._client.get(k)))
            if job is None or job.lease_owner != consumer:
                return False
            updated = QueuedJob(
                job_id=job.job_id,
                queue=job.queue,
                payload=job.payload,
                priority=job.priority,
                attempts=job.attempts,
                lease_owner=None,
                visible_at=now + max(0.0, float(delay_s)),
                created_at=job.created_at,
                dedupe_key=job.dedupe_key,
            )
            self._client.set(k, self._encode_redis_job(updated))
            if self._supports_priority_buckets():
                self._client.zadd(self._vis_key(queue, job.priority), {job_id: updated.visible_at})
            elif self._supports_zset():
                self._client.zadd(self._vis_key(queue), {job_id: updated.visible_at})
            return True
        finally:
            self.release(lock_name, owner=lock_owner)

    def queue_depth(self, queue: str) -> dict[str, int]:
        now = float(self._clock())
        prefix = f"{self._prefix}q:{queue}:"
        if self._supports_zset():
            total = 0
            ready = 0
            leased = 0
            for _pri, vis_key in self._active_vis_keys(queue):
                total += int(self._client.zcard(vis_key) or 0)
                ready += int(self._client.zcount(vis_key, "-inf", now) or 0)
                future_ids = [
                    raw_id.decode("utf-8", errors="replace") if isinstance(raw_id, (bytes, bytearray)) else str(raw_id)
                    for raw_id in self._client.zrangebyscore(vis_key, f"({now}", "+inf")
                ]
                for job in self._get_jobs_batch([f"{prefix}{jid}" for jid in future_ids]):
                    if job is not None and job.lease_owner is not None:
                        leased += 1
            return {"ready": ready, "leased": leased, "total": total}
        ready = 0
        leased = 0
        total = 0
        for key in self._scan_keys(f"{prefix}*"):
            job = self._decode_redis_job(self._to_bytes(self._client.get(key)))
            if job is None:
                continue
            total += 1
            if job.visible_at <= now:
                ready += 1
            elif job.lease_owner is not None:
                leased += 1
        return {"ready": ready, "leased": leased, "total": total}


class PostgresStateAdapter:
    """Optional PostgreSQL-backed KV/lock/counter/pubsub adapter (pooled via ``psycopg_pool`` when available)."""

    def __init__(
        self,
        *,
        dsn: str | None = None,
        conn: Any = None,
        pool: Any = None,
        table_prefix: str = "op_state",
        clock=time.time,
    ) -> None:
        cleaned_prefix = str(table_prefix or "op_state").strip()
        if not _IDENT_RE.fullmatch(cleaned_prefix):
            raise ValueError(f"invalid Postgres table_prefix: {table_prefix!r}")
        self._t_kv = f"{cleaned_prefix}_kv"
        self._t_locks = f"{cleaned_prefix}_locks"
        self._t_cnt = f"{cleaned_prefix}_counters"
        self._t_ps = f"{cleaned_prefix}_pubsub"
        self._t_q = f"{cleaned_prefix}_queue"
        self._clock = clock
        self._lock = threading.Lock()
        self._schema_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._op_local = threading.local()
        self._pg_pool_retries = 0
        self._schema_ready = False
        self._pool: Any = None
        self._owns_pool = False
        self._conn: Any = None
        if pool is not None:
            self._pool = pool
        elif conn is not None:
            self._conn = conn
        else:
            eff_dsn = dsn or os.environ.get("OPENPROGRAM_POSTGRES_DSN", "")
            pg_pool = self._open_pg_pool(eff_dsn)
            if pg_pool is not None:
                self._pool = pg_pool
                self._owns_pool = True
            else:
                try:
                    import psycopg  # type: ignore[import-not-found]
                except ImportError as exc:
                    raise RuntimeError(
                        "OPENPROGRAM_STATE_BACKEND=postgres requires the optional 'psycopg' package"
                    ) from exc
                conn_opts: dict[str, Any] = {}
                stmt_ms = _pg_statement_timeout_ms()
                if stmt_ms > 0:
                    conn_opts["options"] = f"-c statement_timeout={stmt_ms}"
                self._conn = psycopg.connect(eff_dsn, **conn_opts)

    @property
    def pg_pool_retries(self) -> int:
        with self._stats_lock:
            return self._pg_pool_retries

    @staticmethod
    def _open_pg_pool(dsn: str) -> Any | None:
        try:
            from psycopg_pool import ConnectionPool  # type: ignore[import-not-found]
        except ImportError:
            return None
        try:
            min_sz = max(1, int(os.environ.get("OPENPROGRAM_PG_POOL_MIN", "1") or "1"))
        except ValueError:
            min_sz = 1
        try:
            max_sz = max(min_sz, int(os.environ.get("OPENPROGRAM_PG_POOL_MAX", "10") or "10"))
        except ValueError:
            max_sz = max(min_sz, 10)
        timeout_s = _read_float_env("OPENPROGRAM_PG_POOL_TIMEOUT", 30.0, minimum=0.5)
        kwargs = _build_pg_pool_kwargs(
            ConnectionPool,
            dsn,
            min_size=min_sz,
            max_size=max_sz,
            timeout_s=timeout_s,
            autocommit=False,
        )
        return ConnectionPool(**kwargs)

    @contextlib.contextmanager
    def _checkout(self) -> Iterator[Any]:
        if self._pool is not None:
            with self._pool.connection() as conn:
                yield conn
        else:
            with self._lock:
                yield self._conn

    def _run_op(self, fn: Callable[[Any], _T], *, ensure_schema: bool = True) -> _T:
        if self._pool is not None:
            for attempt in range(2):
                self._op_local.commit_attempted = False
                with self._pool.connection() as conn:
                    if attempt == 0 and (
                        bool(getattr(conn, "closed", False)) or bool(getattr(conn, "broken", False))
                    ):
                        _mark_broken_pooled_conn(conn)
                        with self._stats_lock:
                            self._pg_pool_retries += 1
                        continue
                    try:
                        if ensure_schema:
                            self._ensure_schema_on(conn)
                        return fn(conn)
                    except Exception as exc:
                        self._rollback_conn(conn)
                        transient = is_transient_pg_conn_error(conn, exc)
                        if transient:
                            _mark_broken_pooled_conn(conn)
                        if (
                            attempt == 0
                            and transient
                            and not bool(getattr(self._op_local, "commit_attempted", False))
                        ):
                            with self._stats_lock:
                                self._pg_pool_retries += 1
                            _log.debug("PostgresStateAdapter retrying op after transient connection drop: %s", exc)
                            continue
                        raise
            raise RuntimeError("unreachable PostgresStateAdapter retry exit")
        with self._lock:
            self._op_local.commit_attempted = False
            try:
                if ensure_schema:
                    self._ensure_schema_on(self._conn)
                return fn(self._conn)
            except Exception:
                self._rollback_conn(self._conn)
                raise

    def _commit_conn(self, conn: Any) -> None:
        self._op_local.commit_attempted = True
        commit_fn = getattr(conn, "commit", None)
        if callable(commit_fn):
            commit_fn()

    @staticmethod
    def _rollback_conn(conn: Any) -> None:
        rollback_fn = getattr(conn, "rollback", None)
        if callable(rollback_fn):
            try:
                rollback_fn()
            except Exception:
                _log.debug("postgres rollback failed", exc_info=True)

    def _ensure_schema_on(self, conn: Any) -> None:
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            stmts = (
                f"CREATE TABLE IF NOT EXISTS {self._t_kv} (namespace TEXT NOT NULL, k TEXT NOT NULL, val BYTEA NOT NULL, expires_at DOUBLE PRECISION, PRIMARY KEY (namespace, k))",
                f"CREATE TABLE IF NOT EXISTS {self._t_locks} (name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at DOUBLE PRECISION NOT NULL)",
                f"CREATE TABLE IF NOT EXISTS {self._t_cnt} (bucket_key TEXT NOT NULL, ts DOUBLE PRECISION NOT NULL, amount BIGINT NOT NULL)",
                f"CREATE TABLE IF NOT EXISTS {self._t_ps} (seq BIGSERIAL PRIMARY KEY, channel TEXT NOT NULL, payload TEXT NOT NULL, ts DOUBLE PRECISION NOT NULL)",
                (
                    f"CREATE TABLE IF NOT EXISTS {self._t_q} ("
                    "job_id TEXT PRIMARY KEY, queue TEXT NOT NULL, payload BYTEA NOT NULL, "
                    "priority INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, "
                    "lease_owner TEXT, visible_at DOUBLE PRECISION NOT NULL, "
                    "created_at DOUBLE PRECISION NOT NULL, dedupe_key TEXT)"
                ),
                f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{self._t_q}_dedupe ON {self._t_q} (queue, dedupe_key) WHERE dedupe_key IS NOT NULL",
            )
            try:
                for stmt in stmts:
                    conn.execute(stmt)
                self._commit_conn(conn)
                self._schema_ready = True
            except Exception:
                self._rollback_conn(conn)
                raise

    def close(self) -> None:
        if self._pool is not None:
            if self._owns_pool:
                close_fn = getattr(self._pool, "close", None)
                if callable(close_fn):
                    close_fn()
            return
        with self._lock:
            close_fn = getattr(self._conn, "close", None)
            if callable(close_fn):
                close_fn()

    def health_check(self) -> dict[str, Any]:
        def _op(conn: Any) -> dict[str, Any]:
            cur = conn.execute("SELECT 1")
            ok = bool(cur.fetchone())
            self._rollback_conn(conn)
            return {"backend": "postgres", "ok": ok, "pooled": bool(self._pool is not None)}

        return self._run_op(_op, ensure_schema=False)

    def get(self, namespace: str, key: str) -> bytes | None:
        now = float(self._clock())

        def _op(conn: Any) -> bytes | None:
            row = conn.execute(
                f"SELECT val, expires_at FROM {self._t_kv} WHERE namespace = %s AND k = %s",
                (namespace, key),
            ).fetchone()
            if row is None:
                self._rollback_conn(conn)
                return None
            exp = row[1]
            if exp is not None and float(exp) <= now:
                conn.execute(
                    f"DELETE FROM {self._t_kv} WHERE namespace = %s AND k = %s",
                    (namespace, key),
                )
                self._commit_conn(conn)
                return None
            val = bytes(row[0])
            self._rollback_conn(conn)
            return val

        return self._run_op(_op)

    def set(self, namespace: str, key: str, value: bytes, *, ttl_s: float | None = None) -> None:
        now = float(self._clock())
        exp = None if ttl_s is None else now + max(0.01, float(ttl_s))

        def _op(conn: Any) -> None:
            conn.execute(
                f"""
                INSERT INTO {self._t_kv} (namespace, k, val, expires_at) VALUES (%s, %s, %s, %s)
                ON CONFLICT (namespace, k) DO UPDATE SET val = EXCLUDED.val, expires_at = EXCLUDED.expires_at
                """,
                (namespace, key, bytes(value), exp),
            )
            self._commit_conn(conn)

        self._run_op(_op)

    def cas(
        self,
        namespace: str,
        key: str,
        expected: bytes | None,
        value: bytes,
        *,
        ttl_s: float | None = None,
    ) -> bool:
        now = float(self._clock())
        exp = None if ttl_s is None else now + max(0.01, float(ttl_s))

        def _op(conn: Any) -> bool:
            if expected is None:
                row = conn.execute(
                    f"""
                    INSERT INTO {self._t_kv} (namespace, k, val, expires_at) VALUES (%s, %s, %s, %s)
                    ON CONFLICT (namespace, k) DO UPDATE
                    SET val = EXCLUDED.val, expires_at = EXCLUDED.expires_at
                    WHERE {self._t_kv}.expires_at IS NOT NULL AND {self._t_kv}.expires_at <= %s
                    RETURNING k
                    """,
                    (namespace, key, bytes(value), exp, now),
                ).fetchone()
                self._commit_conn(conn)
                return row is not None
            cur = conn.execute(
                f"""
                UPDATE {self._t_kv}
                SET val = %s, expires_at = %s
                WHERE namespace = %s AND k = %s AND val = %s AND (expires_at IS NULL OR expires_at > %s)
                """,
                (bytes(value), exp, namespace, key, bytes(expected), now),
            )
            self._commit_conn(conn)
            return int(getattr(cur, "rowcount", 0) or 0) == 1

        return self._run_op(_op)

    def delete(self, namespace: str, key: str) -> bool:
        def _op(conn: Any) -> bool:
            cur = conn.execute(
                f"DELETE FROM {self._t_kv} WHERE namespace = %s AND k = %s",
                (namespace, key),
            )
            self._commit_conn(conn)
            return int(getattr(cur, "rowcount", 0) or 0) > 0

        return self._run_op(_op)

    def list_prefix(self, namespace: str, prefix: str = "") -> list[str]:
        now = float(self._clock())
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

        def _op(conn: Any) -> list[str]:
            conn.execute(f"DELETE FROM {self._t_kv} WHERE expires_at IS NOT NULL AND expires_at <= %s", (now,))
            rows = conn.execute(
                f"SELECT k FROM {self._t_kv} WHERE namespace = %s AND k LIKE %s ESCAPE '\\' ORDER BY k ASC",
                (namespace, f"{escaped}%"),
            ).fetchall()
            self._commit_conn(conn)
            return [str(r[0]) for r in rows]

        return self._run_op(_op)

    def acquire(self, name: str, *, owner: str, ttl_s: float = 30.0) -> bool:
        now = float(self._clock())
        exp = now + max(0.1, float(ttl_s))

        def _op(conn: Any) -> bool:
            row = conn.execute(
                f"""
                INSERT INTO {self._t_locks} (name, owner, expires_at) VALUES (%s, %s, %s)
                ON CONFLICT (name) DO UPDATE
                SET owner = EXCLUDED.owner, expires_at = EXCLUDED.expires_at
                WHERE {self._t_locks}.expires_at <= %s OR {self._t_locks}.owner = %s
                RETURNING owner
                """,
                (name, owner, exp, now, owner),
            ).fetchone()
            self._commit_conn(conn)
            return row is not None and str(row[0]) == owner

        return self._run_op(_op)

    def release(self, name: str, *, owner: str) -> bool:
        def _op(conn: Any) -> bool:
            cur = conn.execute(
                f"DELETE FROM {self._t_locks} WHERE name = %s AND owner = %s",
                (name, owner),
            )
            self._commit_conn(conn)
            return int(getattr(cur, "rowcount", 0) or 0) > 0

        return self._run_op(_op)

    def renew(self, name: str, *, owner: str, ttl_s: float = 30.0) -> bool:
        now = float(self._clock())
        exp = now + max(0.1, float(ttl_s))

        def _op(conn: Any) -> bool:
            cur = conn.execute(
                f"UPDATE {self._t_locks} SET expires_at = %s WHERE name = %s AND owner = %s AND expires_at > %s",
                (exp, name, owner, now),
            )
            self._commit_conn(conn)
            return int(getattr(cur, "rowcount", 0) or 0) == 1

        return self._run_op(_op)

    def incr_window(self, bucket_key: str, amount: int = 1, *, window_s: float = 60.0) -> int:
        now = float(self._clock())
        cutoff = now - max(1.0, float(window_s))

        def _op(conn: Any) -> int:
            conn.execute(
                f"DELETE FROM {self._t_cnt} WHERE bucket_key = %s AND ts <= %s",
                (bucket_key, cutoff),
            )
            if int(amount) != 0:
                conn.execute(
                    f"INSERT INTO {self._t_cnt} (bucket_key, ts, amount) VALUES (%s, %s, %s)",
                    (bucket_key, now, int(amount)),
                )
            row = conn.execute(
                f"SELECT COALESCE(SUM(amount), 0) FROM {self._t_cnt} WHERE bucket_key = %s AND ts > %s",
                (bucket_key, cutoff),
            ).fetchone()
            self._commit_conn(conn)
            return int(row[0] if row is not None else 0)

        return self._run_op(_op)

    def get_window(self, bucket_key: str, *, window_s: float = 60.0) -> int:
        now = float(self._clock())
        cutoff = now - max(1.0, float(window_s))

        def _op(conn: Any) -> int:
            row = conn.execute(
                f"SELECT COALESCE(SUM(amount), 0) FROM {self._t_cnt} WHERE bucket_key = %s AND ts > %s",
                (bucket_key, cutoff),
            ).fetchone()
            self._rollback_conn(conn)
            return int(row[0] if row is not None else 0)

        return self._run_op(_op)

    def head_seq(self, channel: str) -> int:
        def _op(conn: Any) -> int:
            row = conn.execute(
                f"SELECT COALESCE(MAX(seq), 0) FROM {self._t_ps} WHERE channel = %s",
                (channel,),
            ).fetchone()
            self._rollback_conn(conn)
            return int(row[0]) if row is not None else 0

        return self._run_op(_op)

    def publish(self, channel: str, payload: str) -> int:
        now = float(self._clock())

        def _op(conn: Any) -> int:
            cur = conn.execute(
                f"INSERT INTO {self._t_ps} (channel, payload, ts) VALUES (%s, %s, %s) RETURNING seq",
                (channel, str(payload), now),
            )
            row = cur.fetchone() if hasattr(cur, "fetchone") else None
            seq = int(row[0]) if row is not None else 0
            if seq > _PUBSUB_MAX_PER_CHANNEL and seq % 100 == 0:
                conn.execute(
                    f"DELETE FROM {self._t_ps} WHERE channel = %s AND seq <= %s",
                    (channel, seq - _PUBSUB_MAX_PER_CHANNEL),
                )
            self._commit_conn(conn)
            return seq

        return self._run_op(_op)

    def replay_since(self, channel: str, after_seq: int, *, limit: int = 200) -> list[tuple[int, str]]:
        def _op(conn: Any) -> list[tuple[int, str]]:
            rows = conn.execute(
                f"SELECT seq, payload FROM {self._t_ps} WHERE channel = %s AND seq > %s ORDER BY seq ASC LIMIT %s",
                (channel, max(0, int(after_seq)), max(1, int(limit))),
            ).fetchall()
            self._rollback_conn(conn)
            return [(int(r[0]), str(r[1])) for r in rows]

        return self._run_op(_op)

    def enqueue(
        self,
        queue: str,
        payload: bytes,
        *,
        priority: int = 0,
        delay_s: float = 0.0,
        dedupe_key: str | None = None,
    ) -> str:
        now = float(self._clock())
        visible_at = now + max(0.0, float(delay_s))
        clean_dedupe = str(dedupe_key).strip() if dedupe_key else None
        job_id = f"job_{uuid.uuid4().hex[:16]}"

        def _op(conn: Any) -> str:
            if clean_dedupe:
                row = conn.execute(
                    f"INSERT INTO {self._t_q} (job_id, queue, payload, priority, attempts, lease_owner, visible_at, created_at, dedupe_key) "
                    "VALUES (%s, %s, %s, %s, 0, NULL, %s, %s, %s) "
                    "ON CONFLICT (queue, dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING "
                    "RETURNING job_id",
                    (job_id, queue, bytes(payload), int(priority), visible_at, now, clean_dedupe),
                ).fetchone()
                if row is None:
                    existing = conn.execute(
                        f"SELECT job_id FROM {self._t_q} WHERE queue = %s AND dedupe_key = %s LIMIT 1",
                        (queue, clean_dedupe),
                    ).fetchone()
                    self._commit_conn(conn)
                    if existing is not None:
                        return str(existing[0])
                    raise RuntimeError("failed to resolve Postgres dedupe job_id")
                self._commit_conn(conn)
                return str(row[0])
            conn.execute(
                f"INSERT INTO {self._t_q} (job_id, queue, payload, priority, attempts, lease_owner, visible_at, created_at, dedupe_key) "
                "VALUES (%s, %s, %s, %s, 0, NULL, %s, %s, %s)",
                (job_id, queue, bytes(payload), int(priority), visible_at, now, clean_dedupe),
            )
            self._commit_conn(conn)
            return job_id

        return self._run_op(_op)

    def lease_next(
        self,
        queue: str,
        *,
        consumer: str,
        visibility_timeout_s: float = 30.0,
    ) -> QueuedJob | None:
        now = float(self._clock())
        next_visible = now + max(0.1, float(visibility_timeout_s))

        def _op(conn: Any) -> QueuedJob | None:
            row = conn.execute(
                f"SELECT job_id, queue, payload, priority, attempts, lease_owner, visible_at, created_at, dedupe_key "
                f"FROM {self._t_q} WHERE queue = %s AND visible_at <= %s "
                "ORDER BY priority DESC, created_at ASC LIMIT 1 FOR UPDATE SKIP LOCKED",
                (queue, now),
            ).fetchone()
            if row is None:
                self._rollback_conn(conn)
                return None
            jid = str(row[0])
            new_attempts = int(row[4]) + 1
            conn.execute(
                f"UPDATE {self._t_q} SET lease_owner = %s, visible_at = %s, attempts = %s WHERE job_id = %s",
                (consumer, next_visible, new_attempts, jid),
            )
            self._commit_conn(conn)
            return QueuedJob(
                job_id=jid,
                queue=str(row[1]),
                payload=bytes(row[2]),
                priority=int(row[3]),
                attempts=new_attempts,
                lease_owner=consumer,
                visible_at=next_visible,
                created_at=float(row[7]),
                dedupe_key=str(row[8]) if row[8] is not None else None,
            )

        return self._run_op(_op)

    def ack(self, queue: str, job_id: str, *, consumer: str) -> bool:
        def _op(conn: Any) -> bool:
            cur = conn.execute(
                f"DELETE FROM {self._t_q} WHERE queue = %s AND job_id = %s AND lease_owner = %s",
                (queue, job_id, consumer),
            )
            self._commit_conn(conn)
            return int(getattr(cur, "rowcount", 0) or 0) == 1

        return self._run_op(_op)

    def nack(
        self,
        queue: str,
        job_id: str,
        *,
        consumer: str,
        delay_s: float = 0.0,
    ) -> bool:
        now = float(self._clock())
        visible_at = now + max(0.0, float(delay_s))

        def _op(conn: Any) -> bool:
            cur = conn.execute(
                f"UPDATE {self._t_q} SET lease_owner = NULL, visible_at = %s WHERE queue = %s AND job_id = %s AND lease_owner = %s",
                (visible_at, queue, job_id, consumer),
            )
            self._commit_conn(conn)
            return int(getattr(cur, "rowcount", 0) or 0) == 1

        return self._run_op(_op)

    def queue_depth(self, queue: str) -> dict[str, int]:
        now = float(self._clock())

        def _op(conn: Any) -> dict[str, int]:
            row = conn.execute(
                f"SELECT COUNT(*), COALESCE(SUM(CASE WHEN visible_at <= %s THEN 1 ELSE 0 END), 0), "
                f"COALESCE(SUM(CASE WHEN lease_owner IS NOT NULL AND visible_at > %s THEN 1 ELSE 0 END), 0) "
                f"FROM {self._t_q} WHERE queue = %s",
                (now, now, queue),
            ).fetchone()
            self._rollback_conn(conn)
            if row is None:
                return {"ready": 0, "leased": 0, "total": 0}
            return {"ready": int(row[1]), "leased": int(row[2]), "total": int(row[0])}

        return self._run_op(_op)


_ADAPTER_LOCK = threading.Lock()
_DEFAULT_ADAPTER: Any = None


def get_state_backend_adapter() -> LocalSQLiteStateAdapter | RedisStateAdapter | PostgresStateAdapter:
    """Return the configured process state/coordination adapter (WAL SQLite by default)."""
    global _DEFAULT_ADAPTER
    backend = os.environ.get("OPENPROGRAM_STATE_BACKEND", "sqlite").strip().lower() or "sqlite"
    with _ADAPTER_LOCK:
        if _DEFAULT_ADAPTER is not None:
            return _DEFAULT_ADAPTER
        if backend == "sqlite":
            from openprogram.state.paths import get_state_dir

            _DEFAULT_ADAPTER = LocalSQLiteStateAdapter(get_state_dir() / "state_adapter.db")
            return _DEFAULT_ADAPTER
        if backend == "redis":
            _DEFAULT_ADAPTER = RedisStateAdapter()
            return _DEFAULT_ADAPTER
        if backend == "postgres":
            _DEFAULT_ADAPTER = PostgresStateAdapter()
            return _DEFAULT_ADAPTER
        raise RuntimeError(f"unsupported OPENPROGRAM_STATE_BACKEND: {backend!r}")


def reset_state_backend_adapter() -> None:
    global _DEFAULT_ADAPTER
    with _ADAPTER_LOCK:
        inst = _DEFAULT_ADAPTER
        _DEFAULT_ADAPTER = None
    if inst is not None and hasattr(inst, "close"):
        inst.close()


def adapter_diagnostics() -> dict[str, Any]:
    """Return compact metadata safe for config/readiness JSON snapshots."""
    backend = os.environ.get("OPENPROGRAM_STATE_BACKEND", "sqlite").strip().lower() or "sqlite"
    return {"backend": backend, "json": json.dumps({"backend": backend})}


__all__ = [
    "DistributedLockAdapter",
    "DistributedQueueAdapter",
    "KVStateAdapter",
    "LocalSQLiteStateAdapter",
    "PostgresStateAdapter",
    "PubSubReplayAdapter",
    "QueuedJob",
    "RateLimitCountersAdapter",
    "RedisStateAdapter",
    "adapter_diagnostics",
    "distributed_coordination_enabled",
    "get_state_backend_adapter",
    "reset_state_backend_adapter",
]
