"""Shared key-value storage, distributed lock, rate-limit counter, and pub/sub replay adapters."""
from __future__ import annotations

from dataclasses import dataclass
import logging
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Callable, Protocol, TypeVar, runtime_checkable
import uuid

from openprogram.state import work

_log = logging.getLogger(__name__)
_T = TypeVar("_T")


def distributed_coordination_enabled() -> bool:
    """Return whether multi-worker distributed coordination (locks, pubsub, KV) is active."""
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
    """Sliding-window & atomic token-bucket/concurrency limiters for multi-worker clusters."""

    def incr_window(self, bucket_key: str, amount: int = 1, *, window_s: float = 60.0) -> int: ...

    def get_window(self, bucket_key: str, *, window_s: float = 60.0) -> int: ...

    def acquire_rate_slot(
        self, bucket_key: str, *, max_concurrent: int, owner: str, ttl_s: float = 60.0
    ) -> tuple[bool, int]: ...

    def release_rate_slot(self, bucket_key: str, *, owner: str) -> int: ...

    def check_token_bucket(
        self, bucket_key: str, *, cost: float = 1.0, capacity: float = 60.0, refill_per_s: float = 1.0
    ) -> tuple[bool, float, float]: ...

    def window_retry_after(self, bucket_key: str, *, window_s: float = 60.0) -> float: ...

    def reserve_budget_slot(
        self, bucket_key: str, *, amount: int, limit: int, window_s: float = 60.0
    ) -> tuple[bool, int, float]: ...

    def settle_budget_slot(
        self, bucket_key: str, *, reserved: int, actual: int, window_s: float = 60.0
    ) -> int: ...


@runtime_checkable
class PubSubReplayAdapter(Protocol):
    """Ordered channel event log supporting cursor replay."""

    def publish(self, channel: str, payload: str) -> int: ...

    def replay_since(self, channel: str, after_seq: int, *, limit: int = 200) -> list[tuple[int, str]]: ...


@runtime_checkable
class DistributedQueueAdapter(Protocol):
    """Visibility-timeout work queue with priority, dedupe, lease extension, ack, and nack."""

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

    def extend_lease(
        self,
        queue: str,
        job_id: str,
        *,
        consumer: str,
        visibility_timeout_s: float = 30.0,
    ) -> bool:
        """Keep a job leased for this long from now; ``False`` once ``consumer`` no longer holds it."""
        ...

    def queue_depth(self, queue: str) -> dict[str, int]: ...


_PUBSUB_MAX_PER_CHANNEL = 5000


class LocalSQLiteStateAdapter:
    """WAL SQLite adapter implementing KV, lease locks, sliding counters, and replay."""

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
                CREATE TABLE IF NOT EXISTS adapter_rate_slots (
                    bucket_key TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    PRIMARY KEY (bucket_key, owner)
                );
                CREATE TABLE IF NOT EXISTS adapter_token_buckets (
                    bucket_key TEXT PRIMARY KEY,
                    tokens REAL NOT NULL,
                    last_refill REAL NOT NULL
                );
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

    def window_retry_after(self, bucket_key: str, *, window_s: float = 60.0) -> float:
        now = float(self._clock())
        win = max(1.0, float(window_s))
        min_slot = int(math.floor(now - win))
        row = self._read_query(
            lambda conn: conn.execute(
                "SELECT MIN(slot) AS oldest FROM adapter_counter_buckets WHERE bucket_key = ? AND slot > ?",
                (bucket_key, min_slot),
            ).fetchone()
        )
        oldest = row["oldest"] if row is not None else None
        if oldest is None:
            return 1.0
        return max(1.0, (float(oldest) + win) - now)

    def reserve_budget_slot(
        self, bucket_key: str, *, amount: int, limit: int, window_s: float = 60.0
    ) -> tuple[bool, int, float]:
        now = float(self._clock())
        win = max(1.0, float(window_s))
        slot = int(math.floor(now))
        min_slot = int(math.floor(now - win))
        amt = max(0, int(amount))
        lim = max(0, int(limit))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "DELETE FROM adapter_counter_buckets WHERE bucket_key = ? AND slot <= ?",
                    (bucket_key, min_slot),
                )
                row = self._conn.execute(
                    "SELECT COALESCE(SUM(count), 0) AS total, MIN(slot) AS oldest FROM adapter_counter_buckets "
                    "WHERE bucket_key = ? AND slot > ?",
                    (bucket_key, min_slot),
                ).fetchone()
                cur_total = int(row["total"] if row is not None else 0)
                if lim > 0 and (cur_total + amt) > lim:
                    oldest = row["oldest"] if row is not None else None
                    self._conn.execute("COMMIT")
                    retry_s = max(1.0, (float(oldest) + win) - now) if oldest is not None else win
                    return False, max(0, lim - cur_total), retry_s
                if amt > 0:
                    self._conn.execute(
                        """
                        INSERT INTO adapter_counter_buckets (bucket_key, slot, count)
                        VALUES (?, ?, ?)
                        ON CONFLICT(bucket_key, slot) DO UPDATE SET count = count + excluded.count
                        """,
                        (bucket_key, slot, amt),
                    )
                self._conn.execute("COMMIT")
                new_total = cur_total + amt
                return True, max(0, lim - new_total) if lim > 0 else 0, 0.0
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def settle_budget_slot(
        self, bucket_key: str, *, reserved: int, actual: int, window_s: float = 60.0
    ) -> int:
        delta = int(actual) - max(0, int(reserved))
        if delta == 0:
            return self.get_window(bucket_key, window_s=window_s)
        if delta > 0:
            return self.incr_window(bucket_key, delta, window_s=window_s)
        now = float(self._clock())
        win = max(1.0, float(window_s))
        min_slot = int(math.floor(now - win))
        to_refund = -delta
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "DELETE FROM adapter_counter_buckets WHERE bucket_key = ? AND slot <= ?",
                    (bucket_key, min_slot),
                )
                rows = self._conn.execute(
                    "SELECT slot, count FROM adapter_counter_buckets "
                    "WHERE bucket_key = ? AND slot > ? AND count > 0 ORDER BY slot DESC",
                    (bucket_key, min_slot),
                ).fetchall()
                for row in rows:
                    if to_refund <= 0:
                        break
                    slot_id = int(row["slot"])
                    cnt = int(row["count"])
                    if cnt <= to_refund:
                        self._conn.execute(
                            "DELETE FROM adapter_counter_buckets WHERE bucket_key = ? AND slot = ?",
                            (bucket_key, slot_id),
                        )
                        to_refund -= cnt
                    else:
                        self._conn.execute(
                            "UPDATE adapter_counter_buckets SET count = ? WHERE bucket_key = ? AND slot = ?",
                            (cnt - to_refund, bucket_key, slot_id),
                        )
                        to_refund = 0
                tot_row = self._conn.execute(
                    "SELECT COALESCE(SUM(MAX(0, count)), 0) AS total FROM adapter_counter_buckets "
                    "WHERE bucket_key = ? AND slot > ?",
                    (bucket_key, min_slot),
                ).fetchone()
                self._conn.execute("COMMIT")
                return max(0, int(tot_row["total"] if tot_row is not None else 0))
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def acquire_rate_slot(
        self, bucket_key: str, *, max_concurrent: int, owner: str, ttl_s: float = 60.0
    ) -> tuple[bool, int]:
        now = float(self._clock())
        exp = now + max(1.0, float(ttl_s))
        cap = max(1, int(max_concurrent))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "DELETE FROM adapter_rate_slots WHERE bucket_key = ? AND expires_at <= ?",
                    (bucket_key, now),
                )
                row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM adapter_rate_slots WHERE bucket_key = ? AND owner != ?",
                    (bucket_key, owner),
                ).fetchone()
                others = int(row["cnt"] if row is not None else 0)
                if others >= cap:
                    self._conn.execute("COMMIT")
                    return False, others
                self._conn.execute(
                    "INSERT INTO adapter_rate_slots (bucket_key, owner, expires_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(bucket_key, owner) DO UPDATE SET expires_at = excluded.expires_at",
                    (bucket_key, owner, exp),
                )
                self._conn.execute("COMMIT")
                return True, others + 1
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def release_rate_slot(self, bucket_key: str, *, owner: str) -> int:
        now = float(self._clock())
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "DELETE FROM adapter_rate_slots WHERE bucket_key = ? AND (owner = ? OR expires_at <= ?)",
                    (bucket_key, owner, now),
                )
                row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM adapter_rate_slots WHERE bucket_key = ?",
                    (bucket_key,),
                ).fetchone()
                self._conn.execute("COMMIT")
                return int(row["cnt"] if row is not None else 0)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def check_token_bucket(
        self, bucket_key: str, *, cost: float = 1.0, capacity: float = 60.0, refill_per_s: float = 1.0
    ) -> tuple[bool, float, float]:
        now = float(self._clock())
        cap = max(1.0, float(capacity))
        rate = max(0.0, float(refill_per_s))
        need = max(0.0, float(cost))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT tokens, last_refill FROM adapter_token_buckets WHERE bucket_key = ?",
                    (bucket_key,),
                ).fetchone()
                if row is None:
                    toks = cap
                    last_r = now
                else:
                    elapsed = max(0.0, now - float(row["last_refill"]))
                    toks = min(cap, float(row["tokens"]) + elapsed * rate)
                    last_r = now
                if toks >= need:
                    toks -= need
                    self._conn.execute(
                        "INSERT INTO adapter_token_buckets (bucket_key, tokens, last_refill) VALUES (?, ?, ?) "
                        "ON CONFLICT(bucket_key) DO UPDATE SET tokens = excluded.tokens, last_refill = excluded.last_refill",
                        (bucket_key, toks, last_r),
                    )
                    self._conn.execute("COMMIT")
                    return True, toks, 0.0
                self._conn.execute(
                    "INSERT INTO adapter_token_buckets (bucket_key, tokens, last_refill) VALUES (?, ?, ?) "
                    "ON CONFLICT(bucket_key) DO UPDATE SET tokens = excluded.tokens, last_refill = excluded.last_refill",
                    (bucket_key, toks, last_r),
                )
                self._conn.execute("COMMIT")
                retry_s = (need - toks) / rate if rate > 0 else 60.0
                return False, toks, max(0.05, retry_s)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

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
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        work.added(queue)
        return job_id

    def next_due(self, queue: str) -> float | None:
        """When the next job of ``queue`` may be taken, by this adapter's clock; ``None`` without one."""
        row = self._read_query(
            lambda conn: conn.execute(
                "SELECT MIN(visible_at) AS due FROM adapter_queue WHERE queue = ?", (queue,)).fetchone())
        return float(row["due"]) if row is not None and row["due"] is not None else None

    def lease_next(
        self,
        queue: str,
        *,
        consumer: str,
        visibility_timeout_s: float = 30.0,
    ) -> QueuedJob | None:
        now = float(self._clock())
        next_visible = now + max(0.1, float(visibility_timeout_s))
        due = self.next_due(queue)
        if due is None or due > now:
            return None  # Read beside the writers: looking into an empty queue takes no write lock.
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
        return self._reschedule_leased(queue, job_id, consumer, lease_owner=None, delay_s=max(0.0, float(delay_s)))

    def extend_lease(
        self,
        queue: str,
        job_id: str,
        *,
        consumer: str,
        visibility_timeout_s: float = 30.0,
    ) -> bool:
        return self._reschedule_leased(
            queue, job_id, consumer, lease_owner=consumer, delay_s=max(0.1, float(visibility_timeout_s)))

    def _reschedule_leased(
        self, queue: str, job_id: str, consumer: str, *, lease_owner: str | None, delay_s: float,
    ) -> bool:
        """Set the next owner and visibility of a job ``consumer`` still holds."""
        now = float(self._clock())
        visible_at = now + delay_s
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE adapter_queue
                   SET lease_owner = ?, visible_at = ?
                 WHERE queue = ? AND job_id = ? AND lease_owner = ?
                """,
                (lease_owner, visible_at, queue, job_id, consumer),
            )
        moved = int(cur.rowcount or 0) == 1
        if moved and lease_owner is None:
            work.added(queue)
        return moved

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


_ADAPTER_LOCK = threading.Lock()
_DEFAULT_ADAPTER: LocalSQLiteStateAdapter | None = None


def get_state_backend_adapter() -> LocalSQLiteStateAdapter:
    """Return the process state/coordination adapter."""
    global _DEFAULT_ADAPTER
    with _ADAPTER_LOCK:
        if _DEFAULT_ADAPTER is None:
            from openprogram.state.paths import get_state_dir

            _DEFAULT_ADAPTER = LocalSQLiteStateAdapter(get_state_dir() / "state_adapter.db")
        return _DEFAULT_ADAPTER


def reset_state_backend_adapter() -> None:
    global _DEFAULT_ADAPTER
    with _ADAPTER_LOCK:
        inst = _DEFAULT_ADAPTER
        _DEFAULT_ADAPTER = None
    if inst is not None:
        inst.close()


__all__ = [
    "DistributedLockAdapter",
    "DistributedQueueAdapter",
    "KVStateAdapter",
    "LocalSQLiteStateAdapter",
    "PubSubReplayAdapter",
    "QueuedJob",
    "RateLimitCountersAdapter",
    "distributed_coordination_enabled",
    "get_state_backend_adapter",
    "reset_state_backend_adapter",
]
