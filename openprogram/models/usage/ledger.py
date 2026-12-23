"""UsageLedger — append-only SQLite store of UsageEvents.

One global file (``~/.openprogram/usage.db``, profile-aware) with immutable
``usage_events`` and request receipts. Indexed by time, by model+time, by
session, by kind+time. WAL mode so the Agent method subprocesses can append
concurrently with the main worker.

Job admissions, budgets and reservations are run state. The runtime hands the
ledger their tables through :func:`use_run_tables`. A step that changes both
kinds of row commits the event here first and the reservation after, so a stop
in between leaves exposure held and an event to recognise it by, never spend
without a record of it.

Append is idempotent on ``event_id`` (INSERT OR IGNORE) so a retried write
never double-counts. ``query()`` does the grouping/time-bucketing in SQL.

The class is the default backend behind a thin interface (append/query);
a future JSONL or remote backend can implement the same two methods.
"""
from __future__ import annotations

import atexit
import json
import logging
import math
import os
import sqlite3
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from .event import UsageEvent

_log = logging.getLogger(__name__)

_COLUMNS = [
    "event_id", "ts", "session_id", "parent_session_id", "agent_id",
    "call_kind", "call_label", "origin_pid", "provider", "api", "model_id",
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
    "total_tokens", "cost_total", "cost_input", "cost_output",
    "cost_cache_read", "cost_cache_write", "cost_source", "token_source",
    "schema_version", "job_id", "budget_scope_id", "reservation_id",
    "request_id", "goal_id", "goal_revision", "goal_session_id", "execution_id", "tokens_known",
    "first_token_ms", "first_text_ms", "prefix_hash", "break_at", "break_cause", "expected",
    "credential_id", "principal_id", "tenant_id", "org_id", "workspace_id", "billing_mode",
    "base_cost_total",
]

_BOOTSTRAP_BUSY_TIMEOUT_MS = 2_000
_BOOTSTRAP_RETRIES = 8

_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_events (
    event_id        TEXT PRIMARY KEY,
    ts              REAL NOT NULL,
    session_id      TEXT,
    parent_session_id TEXT,
    agent_id        TEXT,
    call_kind       TEXT NOT NULL,
    call_label      TEXT,
    origin_pid      INTEGER,
    provider        TEXT NOT NULL,
    api             TEXT,
    model_id        TEXT NOT NULL,
    input_tokens    INTEGER NOT NULL DEFAULT 0,
    output_tokens   INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens    INTEGER NOT NULL DEFAULT 0,
    cost_total      REAL NOT NULL DEFAULT 0,
    cost_input      REAL,
    cost_output     REAL,
    cost_cache_read REAL,
    cost_cache_write REAL,
    cost_source     TEXT,
    token_source    TEXT,
    schema_version  INTEGER NOT NULL DEFAULT 1
    ,job_id         TEXT
    ,budget_scope_id TEXT
    ,reservation_id  TEXT
    ,request_id TEXT
    ,goal_id TEXT
    ,goal_revision INTEGER
    ,goal_session_id TEXT
    ,execution_id TEXT
    ,tokens_known INTEGER NOT NULL DEFAULT 1
    ,first_token_ms INTEGER
    ,first_text_ms INTEGER
    ,prefix_hash TEXT
    ,break_at INTEGER
    ,break_cause TEXT
    ,expected TEXT
    ,credential_id TEXT
    ,principal_id TEXT
    ,tenant_id TEXT
    ,org_id TEXT
    ,workspace_id TEXT
    ,billing_mode TEXT DEFAULT 'platform'
    ,base_cost_total REAL
);
CREATE INDEX IF NOT EXISTS ix_usage_ts       ON usage_events(ts);
CREATE INDEX IF NOT EXISTS ix_usage_model_ts ON usage_events(model_id, ts);
CREATE INDEX IF NOT EXISTS ix_usage_session  ON usage_events(session_id);
CREATE INDEX IF NOT EXISTS ix_usage_kind_ts  ON usage_events(call_kind, ts);
CREATE INDEX IF NOT EXISTS ix_usage_job     ON usage_events(job_id);
CREATE INDEX IF NOT EXISTS ix_usage_goal ON usage_events(goal_session_id, goal_id);
CREATE INDEX IF NOT EXISTS ix_usage_execution ON usage_events(execution_id);
CREATE UNIQUE INDEX IF NOT EXISTS ix_usage_request ON usage_events(request_id) WHERE request_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_usage_reservation ON usage_events(reservation_id);
CREATE INDEX IF NOT EXISTS ix_usage_budget_scope ON usage_events(budget_scope_id);
CREATE INDEX IF NOT EXISTS ix_usage_principal ON usage_events(principal_id);
CREATE INDEX IF NOT EXISTS ix_usage_workspace ON usage_events(workspace_id);
CREATE INDEX IF NOT EXISTS ix_usage_org ON usage_events(org_id);
CREATE INDEX IF NOT EXISTS ix_usage_billing_mode ON usage_events(billing_mode);

-- Every event summed into its UTC hour, by the columns panels group and
-- filter by. Events are never changed once written, so the trigger keeps it
-- exact in every process that writes; query() reads whole hours from here
-- and only the partial hours at a window's edges from usage_events.
CREATE TABLE IF NOT EXISTS usage_hourly (
    hour INTEGER NOT NULL,
    model_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    call_kind TEXT NOT NULL,
    call_label TEXT,
    credential_id TEXT,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cache_read_tokens INTEGER NOT NULL,
    cache_write_tokens INTEGER NOT NULL,
    total_tokens INTEGER NOT NULL,
    cost_total REAL NOT NULL,
    unknown_cost_events INTEGER NOT NULL,
    events INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_usage_hourly ON usage_hourly(
    hour, model_id, provider, call_kind, IFNULL(call_label, char(0)), IFNULL(credential_id, char(0)));
CREATE TRIGGER IF NOT EXISTS usage_hourly_add AFTER INSERT ON usage_events BEGIN
    INSERT INTO usage_hourly VALUES (
        CAST(NEW.ts / 3600 AS INTEGER), NEW.model_id, NEW.provider, NEW.call_kind,
        NEW.call_label, NEW.credential_id,
        COALESCE(NEW.input_tokens, 0), COALESCE(NEW.output_tokens, 0),
        COALESCE(NEW.cache_read_tokens, 0), COALESCE(NEW.cache_write_tokens, 0),
        MAX(COALESCE(NEW.total_tokens, 0), COALESCE(NEW.input_tokens, 0) + COALESCE(NEW.output_tokens, 0)
            + COALESCE(NEW.cache_read_tokens, 0) + COALESCE(NEW.cache_write_tokens, 0)),
        COALESCE(NEW.cost_total, 0),
        CASE WHEN COALESCE(NEW.cost_source, 'unknown') = 'unknown' THEN 1 ELSE 0 END, 1)
    ON CONFLICT (hour, model_id, provider, call_kind, IFNULL(call_label, char(0)), IFNULL(credential_id, char(0)))
    DO UPDATE SET
        input_tokens = input_tokens + excluded.input_tokens,
        output_tokens = output_tokens + excluded.output_tokens,
        cache_read_tokens = cache_read_tokens + excluded.cache_read_tokens,
        cache_write_tokens = cache_write_tokens + excluded.cache_write_tokens,
        total_tokens = total_tokens + excluded.total_tokens,
        cost_total = cost_total + excluded.cost_total,
        unknown_cost_events = unknown_cost_events + excluded.unknown_cost_events,
        events = events + 1;
END;
-- Names the derived tables that have been filled from usage_events.
CREATE TABLE IF NOT EXISTS usage_derived (name TEXT PRIMARY KEY);

-- The last answered request on each prompt-cache lane (session, kind of
-- call, label, agent, branch), as models/usage/prefix_fingerprint.py
-- fingerprints it: the next request on the lane is compared with it, across
-- Worker restarts. ``family`` is the lane without its branch.
CREATE TABLE IF NOT EXISTS prefix_baselines (
    lane TEXT PRIMARY KEY,
    family TEXT,
    session_id TEXT,
    ts REAL NOT NULL,
    fingerprint_json TEXT NOT NULL,
    cache_read INTEGER,
    expected TEXT
);
CREATE INDEX IF NOT EXISTS ix_prefix_baselines_session ON prefix_baselines(session_id);
-- The units of a lane's request, written in parts so that a reply writes the
-- part it changed. ``prefix_baselines.fingerprint_json`` keeps the rest.
CREATE TABLE IF NOT EXISTS prefix_baseline_units (
    lane TEXT NOT NULL,
    part INTEGER NOT NULL,
    units_json TEXT NOT NULL,
    PRIMARY KEY (lane, part)
);

CREATE TABLE IF NOT EXISTS usage_requests (
    request_id TEXT PRIMARY KEY,
    goal_session_id TEXT NOT NULL,
    goal_id TEXT NOT NULL,
    goal_revision INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('prepared','started','settled','released')),
    metadata_json TEXT NOT NULL,
    receipt_json TEXT,
    observed_json TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_requests_goal ON usage_requests(goal_session_id, goal_id);

-- One row per model switch the failover chain made: ``from`` failed before
-- any content streamed and ``to`` was tried next. The routing overview
-- reads these to say why a session's reply came from another model.
CREATE TABLE IF NOT EXISTS route_events (
    event_id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    session_id TEXT,
    parent_session_id TEXT,
    from_provider TEXT NOT NULL,
    from_model TEXT NOT NULL,
    to_provider TEXT NOT NULL,
    to_model TEXT NOT NULL,
    reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_route_events_ts ON route_events(ts);

-- One row per request OpenProgram sent a provider on its own behalf (a
-- connectivity test, a credential check, a failed model list): never
-- usage, so no total reads it. See models/usage/probe_log.py.
CREATE TABLE IF NOT EXISTS probe_events (
    event_id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    provider TEXT NOT NULL,
    kind TEXT NOT NULL,
    method TEXT NOT NULL,
    url TEXT NOT NULL,
    status INTEGER,
    elapsed_ms INTEGER NOT NULL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS ix_probe_events_ts ON probe_events(ts);

-- The latest value of each quota limit a provider reported, per provider,
-- key (credential id; '' for a key with no stored credential) and limit.
-- Written by models/usage/quota.py from response headers, the Codex
-- WebSocket frame and the read-only quota endpoints. Never usage.
CREATE TABLE IF NOT EXISTS quota_snapshots (
    provider TEXT NOT NULL,
    account TEXT NOT NULL,
    limit_key TEXT NOT NULL,
    label TEXT NOT NULL,
    unit TEXT NOT NULL,
    used REAL, lim REAL, remaining REAL, used_fraction REAL,
    window_minutes INTEGER, resets_at REAL,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    PRIMARY KEY (provider, account, limit_key)
);
-- At most one row per limit per QUOTA_SAMPLE_EVERY_S, kept QUOTA_SAMPLES_KEPT_S:
-- the balance history and a limit's line on a usage chart.
CREATE TABLE IF NOT EXISTS quota_samples (
    provider TEXT NOT NULL,
    account TEXT NOT NULL,
    limit_key TEXT NOT NULL,
    ts REAL NOT NULL,
    remaining REAL,
    used_fraction REAL
);
CREATE INDEX IF NOT EXISTS ix_quota_samples ON quota_samples(provider, account, limit_key, ts);
-- The last read of each key's quota endpoint, whatever it answered, so every
-- process (Worker, CLI) follows one read policy: when it was read, the
-- failure of that read (NULL when it answered with values), the HTTP status,
-- a 429 hold, and when a failed call last asked for a read.
CREATE TABLE IF NOT EXISTS quota_reads (
    provider TEXT NOT NULL,
    account TEXT NOT NULL,
    read_at REAL,
    status INTEGER,
    error TEXT,
    held_until REAL,
    failure_read_at REAL,
    PRIMARY KEY (provider, account)
);
"""

# group_by token → SQL expression. ``day``/``hour`` are time buckets.
_GROUP_EXPR = {
    "model_id": "model_id",
    "provider": "provider",
    "call_kind": "call_kind",
    "call_label": "call_label",
    "session_id": "session_id",
    "agent_id": "agent_id",
    "credential_id": "credential_id",
    "principal_id": "principal_id",
    "tenant_id": "tenant_id",
    "org_id": "org_id",
    "workspace_id": "workspace_id",
    "billing_mode": "billing_mode",
    "cost_source": "cost_source",
    "day": "CAST(ts / 86400 AS INTEGER)",
    "hour": "CAST(ts / 3600 AS INTEGER)",
}

# The same tokens over ``usage_hourly``, for the ones it holds.
_HOURLY_GROUP_EXPR = {
    "model_id": "model_id",
    "provider": "provider",
    "call_kind": "call_kind",
    "call_label": "call_label",
    "credential_id": "credential_id",
    "day": "hour / 24",
    "hour": "hour",
}

# One event's sums, as usage_events rows add up: a row written before the
# recorder counted cached tokens in its total (DeepSeek: cache reads above the
# "total") reads as the sum of its parts, the larger of the two.
_TOTAL_TOKENS_EXPR = (
    "CASE WHEN COALESCE(total_tokens, 0) >= ("
    "COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0) "
    "+ COALESCE(cache_read_tokens, 0) + COALESCE(cache_write_tokens, 0)) "
    "THEN COALESCE(total_tokens, 0) ELSE ("
    "COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0) "
    "+ COALESCE(cache_read_tokens, 0) + COALESCE(cache_write_tokens, 0)) END"
)
_EVENT_SUMS = (
    "SUM(input_tokens) AS input_tokens, "
    "SUM(output_tokens) AS output_tokens, "
    "SUM(cache_read_tokens) AS cache_read_tokens, "
    "SUM(cache_write_tokens) AS cache_write_tokens, "
    f"SUM({_TOTAL_TOKENS_EXPR}) AS total_tokens, "
    "SUM(cost_total) AS cost_total, "
    "SUM(CASE WHEN COALESCE(cost_source, 'unknown') = 'unknown' THEN 1 ELSE 0 END) AS unknown_cost_events, "
    "COUNT(*) AS events"
)
_HOURLY_SUMS = (
    "SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens, "
    "SUM(cache_read_tokens) AS cache_read_tokens, SUM(cache_write_tokens) AS cache_write_tokens, "
    "SUM(total_tokens) AS total_tokens, SUM(cost_total) AS cost_total, "
    "SUM(unknown_cost_events) AS unknown_cost_events, SUM(events) AS events"
)
_HOURLY_FILL = (
    "CAST(ts / 3600 AS INTEGER), model_id, provider, call_kind, call_label, credential_id, "
    "COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0), "
    "COALESCE(SUM(cache_read_tokens), 0), COALESCE(SUM(cache_write_tokens), 0), "
    f"SUM({_TOTAL_TOKENS_EXPR}), "
    "COALESCE(SUM(cost_total), 0), "
    "SUM(CASE WHEN COALESCE(cost_source, 'unknown') = 'unknown' THEN 1 ELSE 0 END), COUNT(*)"
)
_POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_events (
    event_id        TEXT PRIMARY KEY,
    ts              DOUBLE PRECISION NOT NULL,
    session_id      TEXT,
    parent_session_id TEXT,
    agent_id        TEXT,
    call_kind       TEXT NOT NULL,
    call_label      TEXT,
    origin_pid      BIGINT,
    provider        TEXT NOT NULL,
    api             TEXT,
    model_id        TEXT NOT NULL,
    input_tokens    BIGINT NOT NULL DEFAULT 0,
    output_tokens   BIGINT NOT NULL DEFAULT 0,
    cache_read_tokens  BIGINT NOT NULL DEFAULT 0,
    cache_write_tokens BIGINT NOT NULL DEFAULT 0,
    total_tokens    BIGINT NOT NULL DEFAULT 0,
    cost_total      DOUBLE PRECISION NOT NULL DEFAULT 0,
    cost_input      DOUBLE PRECISION,
    cost_output     DOUBLE PRECISION,
    cost_cache_read DOUBLE PRECISION,
    cost_cache_write DOUBLE PRECISION,
    cost_source     TEXT,
    token_source    TEXT,
    schema_version  INTEGER NOT NULL DEFAULT 1,
    job_id          TEXT,
    budget_scope_id TEXT,
    reservation_id  TEXT,
    request_id      TEXT,
    goal_id         TEXT,
    goal_revision   BIGINT,
    goal_session_id TEXT,
    execution_id    TEXT,
    tokens_known    INTEGER NOT NULL DEFAULT 1,
    first_token_ms  BIGINT,
    first_text_ms   BIGINT,
    prefix_hash     TEXT,
    break_at        BIGINT,
    break_cause     TEXT,
    expected        TEXT,
    credential_id   TEXT,
    principal_id    TEXT,
    tenant_id       TEXT,
    org_id          TEXT,
    workspace_id    TEXT,
    billing_mode    TEXT DEFAULT 'platform',
    base_cost_total DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS ix_usage_ts ON usage_events(ts);
CREATE INDEX IF NOT EXISTS ix_usage_model_ts ON usage_events(model_id, ts);
CREATE INDEX IF NOT EXISTS ix_usage_session ON usage_events(session_id);
CREATE INDEX IF NOT EXISTS ix_usage_kind_ts ON usage_events(call_kind, ts);
CREATE INDEX IF NOT EXISTS ix_usage_job ON usage_events(job_id);
CREATE INDEX IF NOT EXISTS ix_usage_goal ON usage_events(goal_session_id, goal_id);
CREATE INDEX IF NOT EXISTS ix_usage_execution ON usage_events(execution_id);
CREATE UNIQUE INDEX IF NOT EXISTS ix_usage_request ON usage_events(request_id) WHERE request_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_usage_reservation ON usage_events(reservation_id);
CREATE INDEX IF NOT EXISTS ix_usage_budget_scope ON usage_events(budget_scope_id);
CREATE INDEX IF NOT EXISTS ix_usage_principal ON usage_events(principal_id);
CREATE INDEX IF NOT EXISTS ix_usage_workspace ON usage_events(workspace_id);
CREATE INDEX IF NOT EXISTS ix_usage_org ON usage_events(org_id);
CREATE INDEX IF NOT EXISTS ix_usage_billing_mode ON usage_events(billing_mode);
CREATE TABLE IF NOT EXISTS usage_hourly (
    hour BIGINT NOT NULL,
    model_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    call_kind TEXT NOT NULL,
    call_label TEXT,
    credential_id TEXT,
    input_tokens BIGINT NOT NULL,
    output_tokens BIGINT NOT NULL,
    cache_read_tokens BIGINT NOT NULL,
    cache_write_tokens BIGINT NOT NULL,
    total_tokens BIGINT NOT NULL,
    cost_total DOUBLE PRECISION NOT NULL,
    unknown_cost_events BIGINT NOT NULL,
    events BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_derived (name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS prefix_baselines (
    lane TEXT PRIMARY KEY,
    family TEXT,
    session_id TEXT,
    ts DOUBLE PRECISION NOT NULL,
    fingerprint_json TEXT NOT NULL,
    cache_read BIGINT,
    expected TEXT
);
CREATE INDEX IF NOT EXISTS ix_prefix_baselines_session ON prefix_baselines(session_id);
CREATE TABLE IF NOT EXISTS prefix_baseline_units (
    lane TEXT NOT NULL,
    part INTEGER NOT NULL,
    units_json TEXT NOT NULL,
    PRIMARY KEY (lane, part)
);
CREATE TABLE IF NOT EXISTS usage_requests (
    request_id TEXT PRIMARY KEY,
    goal_session_id TEXT NOT NULL,
    goal_id TEXT NOT NULL,
    goal_revision INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('prepared','started','settled','released')),
    metadata_json TEXT NOT NULL,
    receipt_json TEXT,
    observed_json TEXT,
    created_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_requests_goal ON usage_requests(goal_session_id, goal_id);
CREATE TABLE IF NOT EXISTS route_events (
    event_id TEXT PRIMARY KEY,
    ts DOUBLE PRECISION NOT NULL,
    session_id TEXT,
    parent_session_id TEXT,
    from_provider TEXT NOT NULL,
    from_model TEXT NOT NULL,
    to_provider TEXT NOT NULL,
    to_model TEXT NOT NULL,
    reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_route_events_ts ON route_events(ts);
CREATE TABLE IF NOT EXISTS probe_events (
    event_id TEXT PRIMARY KEY,
    ts DOUBLE PRECISION NOT NULL,
    provider TEXT NOT NULL,
    kind TEXT NOT NULL,
    method TEXT NOT NULL,
    url TEXT NOT NULL,
    status INTEGER,
    elapsed_ms INTEGER NOT NULL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS ix_probe_events_ts ON probe_events(ts);
CREATE TABLE IF NOT EXISTS quota_snapshots (
    provider TEXT NOT NULL,
    account TEXT NOT NULL,
    limit_key TEXT NOT NULL,
    label TEXT NOT NULL,
    unit TEXT NOT NULL,
    used DOUBLE PRECISION, lim DOUBLE PRECISION, remaining DOUBLE PRECISION, used_fraction DOUBLE PRECISION,
    window_minutes INTEGER, resets_at DOUBLE PRECISION,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    fetched_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (provider, account, limit_key)
);
CREATE TABLE IF NOT EXISTS quota_samples (
    provider TEXT NOT NULL,
    account TEXT NOT NULL,
    limit_key TEXT NOT NULL,
    ts DOUBLE PRECISION NOT NULL,
    remaining DOUBLE PRECISION,
    used_fraction DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS ix_quota_samples ON quota_samples(provider, account, limit_key, ts);
CREATE TABLE IF NOT EXISTS quota_reads (
    provider TEXT NOT NULL,
    account TEXT NOT NULL,
    read_at DOUBLE PRECISION,
    status INTEGER,
    error TEXT,
    held_until DOUBLE PRECISION,
    failure_read_at DOUBLE PRECISION,
    PRIMARY KEY (provider, account)
);
"""
_METRICS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
            "total_tokens", "cost_total", "unknown_cost_events", "events")


MOVED_TABLES = ("budget_scopes", "job_admissions", "job_finalizations", "usage_reservations")

_run_tables_for_path: Optional[Callable[[Path], Any]] = None


def use_run_tables(resolve: Callable[[Path], Any]) -> None:
    """The runtime names the run tables that belong beside a usage file."""
    global _run_tables_for_path
    _run_tables_for_path = resolve


def _is_sqlite_busy(error: sqlite3.Error) -> bool:
    """Return whether SQLite reported a retryable lock contention."""
    code = getattr(error, "sqlite_errorcode", None)
    if isinstance(code, int) and code & 0xFF in {
        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
    }:
        return True
    message = str(error).lower()
    return "database is locked" in message or "database table is locked" in message


@dataclass
class AggregateRow:
    """One grouped aggregate. ``keys`` maps each requested group_by field to
    its value; the rest are summed metrics."""
    keys: dict
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    total_tokens: int
    cost_total: float
    events: int
    cost_known: bool
    unknown_cost_events: int


# How long probe_events rows are kept.
PROBE_EVENTS_KEPT_S = 30 * 24 * 3600
# One quota sample per limit at most this often; samples older than the
# second figure are dropped as new ones come.
QUOTA_SAMPLE_EVERY_S = 15 * 60
QUOTA_SAMPLES_KEPT_S = 90 * 24 * 3600
_QUOTA_FIELDS = (
    "provider", "account", "limit_key", "label", "unit", "used", "lim", "remaining",
    "used_fraction", "window_minutes", "resets_at", "source", "status", "fetched_at",
)
_QUOTA_READ_FIELDS = ("read_at", "status", "error", "held_until", "failure_read_at")


#: What a helper Job used changed: Activity's agent roster reads its usage
#: again (``host/_platform/changes.py``). Keyed by the sessions of the call.
ROSTER_TOPIC = "roster"
#: A provider call or a failover switch was recorded: the routing overview
#: (Settings → Model Services) reads again.
ROUTING_TOPIC = "routing"


def _usage_changed(events: Iterable[UsageEvent]) -> None:
    events = list(events)
    if not events:
        return
    sessions = {sid for event in events if event.job_id
                for sid in (event.session_id, event.parent_session_id) if sid}
    try:
        from openprogram.host._platform import changes
        changes.signal(ROUTING_TOPIC)
        if sessions:
            changes.signal(ROSTER_TOPIC, *sorted(sessions))
    except Exception:  # noqa: BLE001 - readers read again on their next change
        _log.debug("usage change not signalled for %d sessions", len(sessions), exc_info=True)


class UsageLedger:
    def __init__(self, db_path: Optional[Path] = None) -> None:
        self._explicit_path = db_path
        self._lock = threading.RLock()
        self._conn: Any = None
        self._conn_pid: Optional[int] = None
        self._rel: Any = None
        self._after_commit: list[Callable[[], Any]] = []
        self._run_tables: Any = None
        # The reader answers for accounting while the run tables are held, so
        # its lock is never held while waiting for any other.
        self._reader_lock = threading.Lock()
        self._reader: Any = None
        self._reader_pid: Optional[int] = None

    def _is_postgres(self) -> bool:
        from openprogram.state.relational import configured_relational_dialect

        return self._explicit_path is None and configured_relational_dialect() == "postgres"

    # connection (per-process; reopened after fork)

    def _path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        from openprogram.state.paths import get_usage_db_path
        return get_usage_db_path()

    def _connect(self) -> Any:
        # A connection can't cross a fork; reopen if the pid changed so a
        # Agent method subprocess gets its own handle to the shared db.
        if self._is_postgres():
            if self._rel is not None and self._conn_pid == os.getpid():
                return self._rel
            from openprogram.state.relational import open_relational_store

            rel = open_relational_store("usage_ledger", self._path())
            rel.executescript(_POSTGRES_SCHEMA)
            self._rel = rel
            self._conn = rel
            self._conn_pid = os.getpid()
            return rel
        if self._conn is not None and self._conn_pid == os.getpid():
            return self._conn
        path = self._path()
        path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(_BOOTSTRAP_RETRIES):
            conn = sqlite3.connect(
                str(path), timeout=_BOOTSTRAP_BUSY_TIMEOUT_MS / 1000,
                check_same_thread=False,
            )
            try:
                # Set this before WAL/schema work.  journal_mode=WAL and
                # BEGIN IMMEDIATE both acquire locks during bootstrap.
                conn.execute(
                    f"PRAGMA busy_timeout={_BOOTSTRAP_BUSY_TIMEOUT_MS}"
                )
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                self._migrate_usage_columns(conn)
                conn.executescript(_SCHEMA)
                self._fill_hourly(conn)
            except sqlite3.Error as exc:
                try:
                    conn.rollback()
                finally:
                    conn.close()
                if not _is_sqlite_busy(exc) or attempt + 1 >= _BOOTSTRAP_RETRIES:
                    raise
                time.sleep(min(0.25, 0.01 * (2**attempt)))
                continue
            except Exception:
                conn.rollback()
                conn.close()
                raise
            conn.row_factory = sqlite3.Row
            self._conn = conn
            self._conn_pid = os.getpid()
            return conn
        raise RuntimeError("SQLite bootstrap retries exhausted")

    @staticmethod
    def _migrate_usage_columns(conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = {
                str(row[1]) for row in conn.execute("PRAGMA table_info(usage_events)")
            }
            columns = {name: "TEXT" for name in (
                "job_id", "budget_scope_id", "reservation_id", "request_id", "goal_id",
                "goal_session_id", "execution_id", "prefix_hash", "break_cause", "expected",
                "credential_id", "principal_id", "tenant_id", "org_id", "workspace_id")}
            columns.update(
                goal_revision="INTEGER",
                tokens_known="INTEGER NOT NULL DEFAULT 1",
                first_token_ms="INTEGER",
                first_text_ms="INTEGER",
                break_at="INTEGER",
                billing_mode="TEXT DEFAULT 'platform'",
                base_cost_total="REAL",
            )
            for name, definition in columns.items():
                if existing and name not in existing:
                    conn.execute(f"ALTER TABLE usage_events ADD COLUMN {name} {definition}")
            request_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(usage_requests)")}
            if request_columns and "observed_json" not in request_columns:
                conn.execute("ALTER TABLE usage_requests ADD COLUMN observed_json TEXT")
            baseline_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(prefix_baselines)")}
            if baseline_columns and "family" not in baseline_columns:
                conn.execute("ALTER TABLE prefix_baselines ADD COLUMN family TEXT")
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    @staticmethod
    def _fill_hourly(conn: sqlite3.Connection) -> None:
        """Sum the events written before ``usage_hourly`` existed into it, once.

        Under the write lock, so no event lands between the rebuild and the
        trigger that keeps it from then on."""
        if conn.execute("SELECT 1 FROM usage_derived WHERE name = 'usage_hourly'").fetchone():
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not conn.execute("SELECT 1 FROM usage_derived WHERE name = 'usage_hourly'").fetchone():
                conn.execute("DELETE FROM usage_hourly")
                conn.execute(f"INSERT INTO usage_hourly SELECT {_HOURLY_FILL} FROM usage_events "
                             "GROUP BY 1, 2, 3, 4, 5, 6")
                conn.execute("INSERT INTO usage_derived (name) VALUES ('usage_hourly')")
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def connection(self) -> sqlite3.Connection:
        """Return the process-local connection for governance transactions."""
        with self._lock:
            return self._connect()

    @contextmanager
    def read(self):
        """Serialize a read without letting sqlite's context manager commit."""
        with self._lock:
            yield self._connect()

    @contextmanager
    def immediate(self):
        """Serialize one short cross-process accounting transaction.

        Work given to :meth:`after_commit` runs once the transaction is durable.
        """
        with self._lock:
            conn = self._connect()
            if self._rel is not None and conn is self._rel:
                self._after_commit = []
                try:
                    with self._rel.transaction():
                        yield conn
                except Exception:
                    self._after_commit = []
                    raise
                else:
                    work, self._after_commit = self._after_commit, []
                    for step in work:
                        step()
                return
            conn.execute("BEGIN IMMEDIATE")
            self._after_commit = []
            try:
                yield conn
            except Exception:
                conn.rollback()
                self._after_commit = []
                raise
            else:
                conn.commit()
                work, self._after_commit = self._after_commit, []
                for step in work:
                    step()

    def after_commit(self, step: Callable[[], Any]) -> None:
        """Run ``step`` after the open :meth:`immediate` transaction commits."""
        self._after_commit.append(step)

    def run_tables(self) -> Any:
        """The run tables beside this usage file."""
        if self._run_tables is None:
            if _run_tables_for_path is None:
                raise RuntimeError("no run tables are registered for the usage ledger")
            self._run_tables = _run_tables_for_path(self._path())
        return self._run_tables

    @staticmethod
    def ensure_job_session(tables, job_id: str) -> None:
        """Bring a Job's session into memory; its budget scope says which it is."""
        scope = tables.first("budget_scopes", job_id=job_id)
        if scope is not None:
            tables.tables.ensure_session(scope["session_id"])

    def open_accounting_reader(self) -> None:
        """Make sure the file exists before anything reads it under the run tables."""
        with self._lock:
            self._connect()

    def _accounting_rows(self, sql: str, parameters: tuple) -> list[Any]:
        if self._is_postgres():
            with self._lock:
                rel = self._connect()
            return rel.fetchall(sql, parameters)
        with self._reader_lock:
            if self._reader is None or self._reader_pid != os.getpid():
                self._reader = sqlite3.connect(
                    str(self._path()), timeout=_BOOTSTRAP_BUSY_TIMEOUT_MS / 1000,
                    check_same_thread=False,
                )
                self._reader.row_factory = sqlite3.Row
                self._reader_pid = os.getpid()
            return self._reader.execute(sql, parameters).fetchall()

    def scope_usage_events(self, scope_ids: Iterable[str]) -> list[sqlite3.Row]:
        """Tokens and cost of every event charged to these budget scopes."""
        ids = tuple(scope_ids)
        if not ids:
            return []
        marks = ", ".join("?" for _ in ids)
        return self._accounting_rows(
            "SELECT reservation_id, total_tokens, cost_total, cost_source FROM usage_events "
            f"WHERE budget_scope_id IN ({marks})", ids,
        )

    def reservation_events(self, reservation_ids: Iterable[str]) -> list[sqlite3.Row]:
        """Events already recorded against these reservations."""
        ids = tuple(reservation_ids)
        if not ids:
            return []
        marks = ", ".join("?" for _ in ids)
        return self._accounting_rows(
            "SELECT event_id, reservation_id, job_id, budget_scope_id, tokens_known, cost_source FROM usage_events "
            f"WHERE reservation_id IN ({marks})", ids,
        )

    def stored_run_table_rows(self) -> Optional[dict[str, list[dict]]]:
        """Run-table rows still in this file, by table; None once they are gone."""
        with self._lock:
            conn = self._connect()
            if self._rel is not None and conn is self._rel:
                present = {
                    t for t in MOVED_TABLES
                    if (r := conn.fetchone("SELECT to_regclass(?)", (t,))) is not None and r[0] is not None
                }
            else:
                marks = ", ".join("?" for _ in MOVED_TABLES)
                present = {str(row[0]) for row in conn.execute(
                    f"SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ({marks})",
                    MOVED_TABLES,
                )}
            if not present:
                return None
            return {
                table: [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]
                for table in MOVED_TABLES if table in present
            }

    def drop_stored_run_tables(self) -> None:
        with self._lock:
            conn = self._connect()
            if self._rel is not None and conn is self._rel:
                with self._rel.transaction():
                    for table in MOVED_TABLES:
                        conn.execute(f"DROP TABLE IF EXISTS {table}")
                return
            conn.execute("BEGIN IMMEDIATE")
            try:
                for table in MOVED_TABLES:
                    conn.execute(f"DROP TABLE IF EXISTS {table}")
            except Exception:
                conn.rollback()
                raise
            conn.commit()

    # write

    def append(self, event: UsageEvent) -> None:
        with self._lock:
            conn = self._connect()
            self.append_in_transaction(conn, event)
            conn.commit()

    @staticmethod
    def append_in_transaction(conn: sqlite3.Connection, event: UsageEvent) -> None:
        row = [getattr(event, c) for c in _COLUMNS]
        placeholders = ",".join("?" * len(_COLUMNS))
        sql = (f"INSERT OR IGNORE INTO usage_events ({','.join(_COLUMNS)}) "
               f"VALUES ({placeholders})")
        conn.execute(sql, row)
        _usage_changed((event,))

    def append_reservation_event(self, conn, event: UsageEvent) -> None:
        """Only a matching durable receipt may discharge a reservation.

        General metering ignores duplicates. A collision on either event_id or
        request_id must never authorize a second release of reserved capacity.
        """
        self.append_in_transaction(conn, event)
        rows = conn.execute(
            "SELECT event_id, request_id, job_id, budget_scope_id, tokens_known, total_tokens, "
            "cost_source, cost_total FROM usage_events WHERE reservation_id = ?",
            (event.reservation_id,),
        ).fetchall()
        if len(rows) != 1 or any(
            value != getattr(event, key) for key, value in dict(rows[0]).items()
        ):
            raise RuntimeError("Usage receipt conflicts with an existing request")

    @staticmethod
    def permits_reservation(tables, admission) -> bool:
        """Stop fences apply to all descendants, including borrowed claims."""
        if not admission or admission["state"] not in ("queued", "live"):
            return False
        seen = set()
        while admission is not None:
            if (
                admission["job_id"] in seen
                or admission["terminal_blocked"]
                or admission["state"] == "stopping"
                or (admission["state"] == "queued" and admission["reason_code"])
                or (admission["reason_code"] or "").startswith(("cancel.", "timeout.", "quota.", "budget."))
            ):
                return False
            borrowed = admission["borrowed_parent_job_id"] is not None
            if admission["state"] == "queued":
                if borrowed:
                    if admission["owner_instance_id"] is None:
                        return False
                elif admission["lease_generation"] or not admission["dispatch_ready"]:
                    return False
            seen.add(admission["job_id"])
            # A caller outside the Job scheduler has no admission. Follow
            # actual budget ancestry fixed at admission, not its caller ID.
            scope = tables.get("budget_scopes", admission["budget_scope_id"])
            if scope is None or (scope.get("wall_deadline") is not None and scope["wall_deadline"] <= time.time()):
                return False
            parent = tables.get("budget_scopes", scope["parent_scope_id"])
            if parent is None:
                return False
            if parent["scope_kind"] == "session":
                return True
            tables.tables.ensure_session(parent["session_id"])
            prior = admission
            admission = tables.first("job_admissions", job_id=parent["job_id"])
            if borrowed and (
                not admission or admission["state"] != "live"
                or admission["owner_instance_id"] != prior["owner_instance_id"]
                or admission["lease_generation"] != prior["lease_generation"]
            ):
                return False
        return False

    @classmethod
    def check_reservation_startable(cls, tables, reservation_id: str, *, provider: bool = True) -> None:
        """Validate the entire allocation and its original claim under one lock."""
        primary = reservation_id + ":token" if provider else reservation_id
        ids = [primary, reservation_id + ":cost"] if provider else [primary]
        with tables.tables.lock:
            rows = tables.rows("usage_reservations", reservation_id=ids)
            if not any(row["reservation_id"] == primary for row in rows):
                raise KeyError(reservation_id)
            now = time.time()
            if any(row["state"] != "reserved" for row in rows):
                raise RuntimeError("Reservation is no longer available for dispatch")
            if any(row["expires_at"] is not None and row["expires_at"] <= now for row in rows):
                raise RuntimeError("Provider reservation expired before dispatch")
            job_id = rows[0]["job_id"]
            cls.ensure_job_session(tables, job_id)
            admission = tables.first("job_admissions", job_id=job_id)
            if not cls.permits_reservation(tables, admission) or any(
                row.get(key) != admission[key]
                for row in rows
                for key in ("job_id", "budget_scope_id", "lease_generation")
            ):
                raise RuntimeError("Reservation does not belong to an active Job claim")

    @classmethod
    def mark_reservation_started(cls, tables, reservation_id: str) -> None:
        cls.check_reservation_startable(tables, reservation_id)
        tables.update(
            "usage_reservations", {"state": "started", "request_started_at": time.time()},
            reservation_id=[reservation_id + ":token", reservation_id + ":cost"], state="reserved",
        )

    def start_provider_reservation(self, conn, reservation_id: str) -> None:
        """Refuse now; mark the reservation started once the caller's transaction commits.

        Stopping between the two leaves a reservation that expires and is
        released: no provider has been called yet.
        """
        del conn
        run_tables = self.run_tables()
        self.check_reservation_startable(run_tables.handle, reservation_id)

        def mark_started() -> None:
            with run_tables.transaction() as tables:
                self.mark_reservation_started(tables, reservation_id)

        self.after_commit(mark_started)

    def attribute_provider_event(self, reservation_id: str, event: UsageEvent) -> UsageEvent:
        rows = self.run_tables().handle.rows(
            "usage_reservations", reservation_id=[reservation_id + ":token", reservation_id + ":cost"],
        )
        if not rows:
            raise KeyError(reservation_id)
        if any(row["state"] == "released" for row in rows):
            raise RuntimeError("cannot settle a released provider reservation")
        return event.model_copy(update={"job_id": rows[0]["job_id"], "budget_scope_id": rows[0]["budget_scope_id"],
                                        "reservation_id": reservation_id + ":token"})

    def settle_provider_reservation(self, conn, reservation_id: str, event: UsageEvent):
        """Record the event in this transaction and settle the reservation after it commits."""
        attributed = self.attribute_provider_event(reservation_id, event)
        self.append_reservation_event(conn, attributed)
        # A known cost with missing tokens cannot release token exposure, and
        # known tokens cannot make an unknown price free.
        known = [
            reservation_id + ":" + kind
            for kind, is_known in (("token", event.tokens_known), ("cost", event.cost_source != "unknown"))
            if is_known
        ]
        run_tables = self.run_tables()

        def settle() -> None:
            with run_tables.transaction() as tables:
                self.mark_reservations_settled(tables, known, attributed.event_id)

        self.after_commit(settle)
        return attributed

    @staticmethod
    def mark_reservations_settled(tables, reservation_ids: list[str], event_id: str) -> int:
        return tables.update(
            "usage_reservations", {"state": "settled", "settled_event_id": event_id},
            reservation_id=reservation_ids, state=("reserved", "started"),
        )

    def flush_request(self, conn, row):
        event = UsageEvent.model_validate_json(row["receipt_json"])
        metadata = json.loads(row["metadata_json"])
        reservation = metadata.get("job_reservation_id")
        if reservation:
            if metadata.get("job_id"):
                self.ensure_job_session(self.run_tables().handle, metadata["job_id"])
            event = self.settle_provider_reservation(conn, reservation, event)
        else:
            self.append_in_transaction(conn, event)
        conn.execute("UPDATE usage_requests SET state = 'settled' WHERE request_id = ?", (row["request_id"],))
        return event

    def append_many(self, events: Iterable[UsageEvent]) -> None:
        events = list(events)
        rows = [[getattr(e, c) for c in _COLUMNS] for e in events]
        if not rows:
            return
        placeholders = ",".join("?" * len(_COLUMNS))
        sql = (f"INSERT OR IGNORE INTO usage_events ({','.join(_COLUMNS)}) "
               f"VALUES ({placeholders})")
        with self._lock:
            conn = self._connect()
            conn.executemany(sql, rows)
            conn.commit()
        _usage_changed(events)

    # read

    def calls(self, *, call_kinds: Iterable[str], since: Optional[float] = None,
              execution_ids: Optional[Iterable[str]] = None) -> list[dict]:
        """Every call of ``call_kinds`` whose tokens are known, oldest first:
        when, which conversation and execution, which model, and its tokens.
        ``since`` keeps the calls from then on; ``execution_ids`` those made
        in one of these executions."""
        kinds = tuple(call_kinds)
        if not kinds:
            return []
        where = [f"tokens_known = 1 AND call_kind IN ({', '.join('?' for _ in kinds)})"]
        params: list = list(kinds)
        if since is not None:
            where.append("ts >= ?")
            params.append(since)
        if execution_ids is not None:
            ids = tuple(execution_ids)
            if not ids:
                return []
            where.append(f"execution_id IN ({', '.join('?' for _ in ids)})")
            params.extend(ids)
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT ts, session_id, parent_session_id, execution_id, call_kind, provider, "
                "api, model_id, input_tokens, output_tokens, cache_read_tokens, "
                "cache_write_tokens FROM usage_events "
                f"WHERE {' AND '.join(where)} ORDER BY ts",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def goal_usage(self, session_id: str, goal_id: str) -> dict:
        """One snapshot of known subtotals and unresolved request counts."""
        with self.immediate() as conn:
            for pending in conn.execute("""SELECT request_id, receipt_json, metadata_json FROM usage_requests
                    WHERE goal_session_id = ? AND goal_id = ? AND state = 'started' AND receipt_json IS NOT NULL""",
                    (session_id, goal_id)).fetchall():
                self.flush_request(conn, pending)
            row_sql = (
                """
                SELECT COALESCE(SUM(COALESCE(e.total_tokens, (r.observed_json::jsonb ->> 'total_tokens')::BIGINT, 0)), 0) AS tokens,
                       COALESCE(SUM(COALESCE(e.cost_total, (r.observed_json::jsonb ->> 'cost_total')::DOUBLE PRECISION, 0)), 0) AS cost,
                       COALESCE(SUM(CASE WHEN e.event_id IS NULL OR e.tokens_known = 0 THEN 1 ELSE 0 END), 0) AS unknown_tokens,
                       COALESCE(SUM(CASE WHEN e.event_id IS NULL OR e.cost_source = 'unknown' THEN 1 ELSE 0 END), 0) AS unknown_cost,
                       COUNT(*) AS requests
                FROM usage_requests r LEFT JOIN usage_events e ON e.request_id = r.request_id
                WHERE r.goal_session_id = ? AND r.goal_id = ? AND r.state IN ('started','settled')
                """
                if self._is_postgres()
                else """
                SELECT COALESCE(SUM(COALESCE(e.total_tokens, json_extract(r.observed_json, '$.total_tokens'), 0)), 0) AS tokens,
                       COALESCE(SUM(COALESCE(e.cost_total, json_extract(r.observed_json, '$.cost_total'), 0)), 0) AS cost,
                       COALESCE(SUM(CASE WHEN e.event_id IS NULL OR e.tokens_known = 0 THEN 1 ELSE 0 END), 0) AS unknown_tokens,
                       COALESCE(SUM(CASE WHEN e.event_id IS NULL OR e.cost_source = 'unknown' THEN 1 ELSE 0 END), 0) AS unknown_cost,
                       COUNT(*) AS requests
                FROM usage_requests r LEFT JOIN usage_events e ON e.request_id = r.request_id
                WHERE r.goal_session_id = ? AND r.goal_id = ? AND r.state IN ('started','settled')
                """
            )
            row = conn.execute(row_sql, (session_id, goal_id)).fetchone()
        return {"total_tokens": row["tokens"], "cost_usd": row["cost"],
                "tokens_known": row["unknown_tokens"] == 0, "cost_known": row["unknown_cost"] == 0,
                "unknown_token_requests": row["unknown_tokens"], "unknown_cost_requests": row["unknown_cost"],
                "requests": row["requests"]}

    def query(
        self,
        *,
        since: Optional[float] = None,
        until: Optional[float] = None,
        group_by: Optional[list[str]] = None,
        filters: Optional[dict] = None,
        execution_ids: Optional[Iterable[str]] = None,
    ) -> list[AggregateRow]:
        """Aggregate events. ``group_by`` is a list of field names from
        ``_GROUP_EXPR`` (``day``/``hour`` are time buckets). ``filters`` maps
        an equality column to a value; ``execution_ids`` keeps the events of
        those executions (none at all for an empty set). Unknown group_by
        tokens are ignored.

        When every group and filter is one ``usage_hourly`` holds, the whole
        hours of the window come from it and only the partial hours at its
        two edges are summed from the events, so a month reads ~720 hours of
        rows instead of every call."""
        group_by = [g for g in (group_by or []) if g in _GROUP_EXPR]
        filters = {col: val for col, val in (filters or {}).items() if col in _COLUMNS}
        hourly = (not self._is_postgres() and execution_ids is None
                  and all(g in _HOURLY_GROUP_EXPR for g in group_by)
                  and all(col in _HOURLY_GROUP_EXPR for col in filters))
        parts: list[tuple[str, list]] = []
        if hourly:
            first = None if since is None else math.ceil(since / 3600)
            last = None if until is None else math.floor(until / 3600)
            if first is not None and last is not None and first >= last:
                parts.append(self._events_sql(group_by, filters, since, until, None))
            else:
                parts.append(self._hourly_sql(group_by, filters, first, last))
                if first is not None:
                    parts.append(self._events_sql(group_by, filters, since, first * 3600.0, None))
                if last is not None:
                    parts.append(self._events_sql(group_by, filters, last * 3600.0, until, None))
        else:
            parts.append(self._events_sql(group_by, filters, since, until, execution_ids))

        with self._lock:
            conn = self._connect()
            if self._rel is not None and conn is self._rel:
                with self._rel.transaction():
                    results = [conn.execute(sql, params).fetchall() for sql, params in parts]
            else:
                # One snapshot across the parts, so an event written meanwhile
                # counts in all of them or none.
                opened = not conn.in_transaction and len(parts) > 1
                if opened:
                    conn.execute("BEGIN")
                try:
                    results = [conn.execute(sql, params).fetchall() for sql, params in parts]
                finally:
                    if opened:
                        conn.commit()

        sums: dict[tuple, list] = {}
        if not group_by:
            sums[()] = [0] * len(_METRICS)
        for rows in results:
            for r in rows:
                if not group_by and not r["events"]:
                    continue
                key = tuple(r[f"g{i}"] for i in range(len(group_by)))
                into = sums.setdefault(key, [0] * len(_METRICS))
                for i, metric in enumerate(_METRICS):
                    into[i] += r[metric] or 0

        out: list[AggregateRow] = []
        for key in sorted(sums, key=lambda k: tuple((v is None, v) for v in k)):
            m = dict(zip(_METRICS, sums[key]))
            out.append(AggregateRow(
                keys=dict(zip(group_by, key)),
                input_tokens=int(m["input_tokens"]),
                output_tokens=int(m["output_tokens"]),
                cache_read_tokens=int(m["cache_read_tokens"]),
                cache_write_tokens=int(m["cache_write_tokens"]),
                total_tokens=int(m["total_tokens"]),
                cost_total=float(m["cost_total"]),
                events=int(m["events"]),
                cost_known=int(m["unknown_cost_events"]) == 0,
                unknown_cost_events=int(m["unknown_cost_events"]),
            ))
        return out

    @staticmethod
    def _grouping(group_by: list[str], exprs: dict[str, str]) -> tuple[str, str]:
        select = "".join(f"{exprs[g]} AS g{i}, " for i, g in enumerate(group_by))
        clause = (" GROUP BY " + ", ".join(f"g{i}" for i in range(len(group_by)))) if group_by else ""
        return select, clause

    @classmethod
    def _events_sql(cls, group_by, filters, since, until, execution_ids) -> tuple[str, list]:
        where, params = [], []
        if execution_ids is not None:
            ids = tuple(execution_ids)
            where.append(f"execution_id IN ({', '.join('?' for _ in ids)})" if ids else "1 = 0")
            params.extend(ids)
        if since is not None:
            where.append("ts >= ?")
            params.append(since)
        if until is not None:
            where.append("ts < ?")
            params.append(until)
        for col, val in filters.items():
            where.append(f"{col} = ?")
            params.append(val)
        select, clause = cls._grouping(group_by, _GROUP_EXPR)
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        return f"SELECT {select}{_EVENT_SUMS} FROM usage_events{where_sql}{clause}", params

    @classmethod
    def _hourly_sql(cls, group_by, filters, first, last) -> tuple[str, list]:
        where, params = [], []
        if first is not None:
            where.append("hour >= ?")
            params.append(first)
        if last is not None:
            where.append("hour < ?")
            params.append(last)
        for col, val in filters.items():
            where.append(f"{col} = ?")
            params.append(val)
        select, clause = cls._grouping(group_by, _HOURLY_GROUP_EXPR)
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        return f"SELECT {select}{_HOURLY_SUMS} FROM usage_hourly{where_sql}{clause}", params

    def query_events(
        self,
        *,
        since: Optional[float] = None,
        until: Optional[float] = None,
        workspace_id: Optional[str] = None,
        principal_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """Return ordered raw usage event rows for export or audit reconciliation."""
        where: list[str] = []
        params: list[Any] = []
        if since is not None:
            where.append("ts >= ?")
            params.append(float(since))
        if until is not None:
            where.append("ts < ?")
            params.append(float(until))
        if workspace_id is not None:
            where.append("workspace_id = ?")
            params.append(workspace_id)
        if principal_id is not None:
            where.append("principal_id = ?")
            params.append(principal_id)
        if tenant_id is not None:
            where.append("tenant_id = ?")
            params.append(tenant_id)
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        params.append(max(1, min(int(limit), 50_000)))
        sql = f"SELECT {', '.join(_COLUMNS)} FROM usage_events{where_sql} ORDER BY ts DESC LIMIT ?"
        with self._lock:
            conn = self._connect()
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [{col: r[col] for col in _COLUMNS} for r in rows]

    def append_route_event(
        self,
        *,
        from_provider: str,
        from_model: str,
        to_provider: str,
        to_model: str,
        reason: str,
        session_id: Optional[str] = None,
        parent_session_id: Optional[str] = None,
        ts: Optional[float] = None,
    ) -> None:
        """Record one failover switch (see the ``route_events`` table)."""
        import uuid
        with self._lock:
            conn = self._connect()
            conn.execute(
                "INSERT INTO route_events (event_id, ts, session_id, parent_session_id, "
                "from_provider, from_model, to_provider, to_model, reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (uuid.uuid4().hex, time.time() if ts is None else ts, session_id,
                 parent_session_id, from_provider, from_model, to_provider, to_model, reason),
            )
            conn.commit()
        from openprogram.host._platform import changes
        changes.signal(ROUTING_TOPIC)

    def route_events(self, *, since: float, limit: int = 50) -> list[dict]:
        """Failover switches since ``since``, newest first."""
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT ts, session_id, parent_session_id, from_provider, from_model, "
                "to_provider, to_model, reason FROM route_events WHERE ts >= ? "
                "ORDER BY ts DESC LIMIT ?",
                (since, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def append_probe_event(
        self,
        *,
        provider: str,
        kind: str,
        method: str,
        url: str,
        status: Optional[int],
        elapsed_ms: int,
        error: Optional[str],
        ts: Optional[float] = None,
    ) -> None:
        """Record one request sent on OpenProgram's own behalf (see ``probe_events``).
        Rows older than :data:`PROBE_EVENTS_KEPT_S` go as new ones come."""
        import uuid
        now = time.time() if ts is None else ts
        with self._lock:
            tx = self._rel.transaction() if self._rel is not None else nullcontext()
            with tx:
                conn = self._connect()
                conn.execute("DELETE FROM probe_events WHERE ts < ?", (now - PROBE_EVENTS_KEPT_S,))
                conn.execute(
                    "INSERT INTO probe_events (event_id, ts, provider, kind, method, url, "
                    "status, elapsed_ms, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (uuid.uuid4().hex, now, provider, kind, method, url, status, elapsed_ms, error),
                )
                conn.commit()

    def probe_events(
        self, *, since: float, provider: Optional[str] = None, limit: int = 50
    ) -> list[dict]:
        """Requests sent on OpenProgram's own behalf since ``since``, newest first."""
        where, args = "ts >= ?", [since]
        if provider is not None:
            where += " AND provider = ?"
            args.append(provider)
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT ts, provider, kind, method, url, status, elapsed_ms, error "
                f"FROM probe_events WHERE {where} ORDER BY ts DESC LIMIT ?",
                (*args, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def put_quota_rows(self, rows: list[dict]) -> None:
        """Replace the stored value of each quota limit in ``rows`` and sample it.

        Each row carries the ``quota_snapshots`` columns. A limit gets a
        ``quota_samples`` row when its last one is older than
        :data:`QUOTA_SAMPLE_EVERY_S`.
        """
        if not rows:
            return
        columns = ", ".join(_QUOTA_FIELDS)
        marks = ", ".join("?" for _ in _QUOTA_FIELDS)
        upsert_cols = ", ".join(
            f"{c} = excluded.{c}"
            for c in _QUOTA_FIELDS
            if c not in {"provider", "account", "limit_key"}
        )
        with self._lock:
            tx = self._rel.transaction() if self._rel is not None else nullcontext()
            with tx:
                conn = self._connect()
                now = max(float(row["fetched_at"]) for row in rows)
                conn.execute("DELETE FROM quota_samples WHERE ts < ?", (now - QUOTA_SAMPLES_KEPT_S,))
                for row in rows:
                    conn.execute(
                        f"INSERT INTO quota_snapshots ({columns}) VALUES ({marks}) "
                        f"ON CONFLICT (provider, account, limit_key) DO UPDATE SET {upsert_cols}",
                        tuple(row.get(name) for name in _QUOTA_FIELDS),
                    )
                    last = conn.execute(
                        "SELECT MAX(ts) FROM quota_samples WHERE provider = ? AND account = ? AND limit_key = ?",
                        (row["provider"], row["account"], row["limit_key"]),
                    ).fetchone()[0]
                    if last is None or float(row["fetched_at"]) - float(last) >= QUOTA_SAMPLE_EVERY_S:
                        conn.execute(
                            "INSERT INTO quota_samples (provider, account, limit_key, ts, remaining, used_fraction) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (row["provider"], row["account"], row["limit_key"], row["fetched_at"],
                             row.get("remaining"), row.get("used_fraction")),
                        )
                conn.commit()

    def drop_quota_rows(self, provider: str, account: str, limit_keys: Iterable[str]) -> None:
        """Forget stored limits a newer report of the same source no longer carries."""
        keys = tuple(limit_keys)
        if not keys:
            return
        with self._lock:
            conn = self._connect()
            conn.execute(
                f"DELETE FROM quota_snapshots WHERE provider = ? AND account = ? "
                f"AND limit_key IN ({', '.join('?' for _ in keys)})",
                (provider, account, *keys),
            )
            conn.commit()

    def quota_rows(self, provider: Optional[str] = None) -> list[dict]:
        """The stored quota limits, of one provider or all."""
        where, args = ("WHERE provider = ?", (provider,)) if provider else ("", ())
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                f"SELECT {', '.join(_QUOTA_FIELDS)} FROM quota_snapshots {where} "
                "ORDER BY provider, account, limit_key",
                args,
            ).fetchall()
        return [dict(r) for r in rows]

    def put_quota_read(self, provider: str, account: str, **fields: Any) -> None:
        """Merge ``fields`` (``quota_reads`` columns) into one key's read record."""
        names = [name for name in _QUOTA_READ_FIELDS if name in fields]
        if not names:
            return
        with self._lock:
            tx = self._rel.transaction() if self._rel is not None else nullcontext()
            with tx:
                conn = self._connect()
                conn.execute(
                    "INSERT OR IGNORE INTO quota_reads (provider, account) VALUES (?, ?)", (provider, account),
                )
                conn.execute(
                    f"UPDATE quota_reads SET {', '.join(f'{n} = ?' for n in names)} "
                    "WHERE provider = ? AND account = ?",
                    (*(fields[n] for n in names), provider, account),
                )
                conn.commit()

    def quota_reads(self, provider: str, account: Optional[str] = None) -> list[dict]:
        """The read records of a provider's keys (or of one key)."""
        where, args = "provider = ?", [provider]
        if account is not None:
            where += " AND account = ?"
            args.append(account)
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                f"SELECT provider, account, {', '.join(_QUOTA_READ_FIELDS)} FROM quota_reads "
                f"WHERE {where} ORDER BY account",
                tuple(args),
            ).fetchall()
        return [dict(r) for r in rows]

    def quota_samples(
        self, *, provider: str, since: float, account: Optional[str] = None,
    ) -> list[dict]:
        """A provider's quota samples since ``since``, oldest first."""
        where, args = "provider = ? AND ts >= ?", [provider, since]
        if account is not None:
            where += " AND account = ?"
            args.append(account)
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT provider, account, limit_key, ts, remaining, used_fraction "
                f"FROM quota_samples WHERE {where} ORDER BY ts",
                tuple(args),
            ).fetchall()
        return [dict(r) for r in rows]

    def provider_days(self, *, since: float, until: Optional[float] = None) -> list[dict]:
        """Spend and tokens per provider and UTC day since ``since``.

        Tokens are summed from their parts (input, output, cache read, cache
        write), not from ``total_tokens``: rows written before the recorder
        counted cached tokens in the total left them out of it.
        """
        where, args = "ts >= ?", [since]
        if until is not None:
            where += " AND ts < ?"
            args.append(until)
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT provider, CAST(ts / 86400 AS INTEGER) AS day, COUNT(*) AS calls, "
                "SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens, "
                "SUM(cache_read_tokens) AS cache_read_tokens, "
                "SUM(cache_write_tokens) AS cache_write_tokens, SUM(cost_total) AS cost, "
                "SUM(CASE WHEN COALESCE(cost_source, 'unknown') = 'unknown' THEN 1 ELSE 0 END) "
                "AS unpriced_calls "
                f"FROM usage_events WHERE {where} GROUP BY provider, day ORDER BY provider, day",
                tuple(args),
            ).fetchall()
        return [dict(r) for r in rows]

    def credential_costs(self, *, since: float) -> dict[str, dict[str, float]]:
        """Billed cost per provider and credential since ``since``: ``{provider: {credential_id: usd}}``.

        Calls recorded before credentials were stamped on them carry no id
        and are left out.
        """
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT provider, credential_id, SUM(cost_total) AS cost FROM usage_events "
                "WHERE ts >= ? AND credential_id IS NOT NULL AND credential_id != '' "
                "GROUP BY provider, credential_id",
                (since,),
            ).fetchall()
        out: dict[str, dict[str, float]] = {}
        for row in rows:
            out.setdefault(row["provider"], {})[row["credential_id"]] = float(row["cost"] or 0.0)
        return out

    def provider_models(self, *, since: float) -> list[dict]:
        """Calls per provider and model since ``since``, most used first."""
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT provider, model_id, COUNT(*) AS calls, MAX(ts) AS last_ts "
                "FROM usage_events WHERE ts >= ? GROUP BY provider, model_id "
                "ORDER BY calls DESC, last_ts DESC",
                (since,),
            ).fetchall()
        return [dict(r) for r in rows]

    def session_activity(self, *, since: float) -> list[dict]:
        """Provider calls since ``since`` per session and model: how many,
        and when the latest one was recorded. Newest activity first."""
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT session_id, parent_session_id, provider, model_id, "
                "COUNT(*) AS events, MAX(ts) AS last_ts FROM usage_events "
                "WHERE ts >= ? GROUP BY session_id, parent_session_id, provider, model_id "
                "ORDER BY last_ts DESC",
                (since,),
            ).fetchall()
        return [dict(r) for r in rows]

    def session_costs(self, session_id: str) -> list[dict]:
        """Every priced provider call of a conversation: when, the execution
        and Job it was charged to, and its cost in dollars."""
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT ts, execution_id, job_id, cost_total AS cost FROM usage_events "
                "WHERE session_id = ? AND cost_total IS NOT NULL",
                (session_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def job_usage(self, job_id: str) -> AggregateRow:
        return self.query(filters={"job_id": job_id})[0]

    def job_resource_usage(self, job_id: str) -> dict:
        """Return native receipts separately from any external work on the Job."""
        with self._lock:
            rows = self._connect().execute(
                """SELECT total_tokens, cost_total, cost_source
                   FROM usage_events WHERE job_id = ?""",
                (job_id,),
            ).fetchall()
        # Budget scopes are global and remain readable when the session's
        # finished Jobs have left memory. Never take this lock under SQLite.
        scope = None
        if self._run_tables is not None or _run_tables_for_path is not None:
            scope = self.run_tables().handle.first("budget_scopes", job_id=job_id)
        return {
            "external_usage_unavailable": bool(scope and scope.get("external_usage_unavailable")),
            "total_tokens": sum(int(row["total_tokens"] or 0) for row in rows),
            "cost_values": [row["cost_total"] or 0 for row in rows],
            "events": len(rows),
            "unknown_cost_events": sum(
                (row["cost_source"] or "unknown") == "unknown" for row in rows
            ),
        }

    def resource_counts(self, session_id: str, job_id: str) -> dict:
        run_tables = self.run_tables()
        tables = run_tables.handle
        run_tables.ensure_session(session_id)
        self.ensure_job_session(tables, job_id)
        with run_tables.lock:
            admissions = tables.rows("job_admissions", session_id=session_id)
            row = tables.first("job_admissions", job_id=job_id)
            queue_position = None
            if row is not None and row["state"] == "queued":
                seat = row["admitted_seq"]
                queue_position = tables.count(
                    "job_admissions", state="queued", where=lambda item: item["admitted_seq"] <= seat,
                )
            reservations = tables.rows("usage_reservations", job_id=job_id, state=("reserved", "started"))
        return {
            "resource_state": (
                row["queue_state"] if row is not None and row["state"] == "queued"
                else row["state"] if row is not None else "untracked"
            ),
            "resume_command_id": row["resume_command_id"] if row is not None else None,
            "session_live": {
                "used": sum(item["state"] in ("live", "stopping") for item in admissions), "limit": None,
            },
            "session_queued": {
                "used": sum(item["state"] in ("preparing", "queued") for item in admissions), "limit": None,
            },
            "session_jobs": {"used": len(admissions), "limit": None},
            "queue_position": queue_position,
            "reserved_tokens": sum(int(item["reserved_tokens"] or 0) for item in reservations),
            "reserved_cost_microusd": sum(int(item["reserved_cost_microusd"] or 0) for item in reservations),
        }

    def cache_health_summary(
        self,
        *,
        since: float | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Summarize prompt prefix-cache efficiency and observed break causes."""
        clauses: list[str] = []
        params: list[Any] = []
        if since is not None:
            clauses.append("ts >= ?")
            params.append(float(since))
        if workspace_id is not None:
            clauses.append("(workspace_id = ? OR tenant_id = ?)")
            params.extend((workspace_id, workspace_id))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        break_causes: dict[str, int] = {}
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                f"""
                SELECT COUNT(*) AS reqs,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                       COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens
                  FROM usage_events {where}
                """,
                tuple(params),
            ).fetchone()
            break_clause = f"{where} AND break_cause IS NOT NULL AND break_cause != ''" if where else "WHERE break_cause IS NOT NULL AND break_cause != ''"
            cause_rows = conn.execute(
                f"""
                SELECT break_cause AS cause, COUNT(*) AS cnt
                  FROM usage_events {break_clause}
                 GROUP BY break_cause
                """,
                tuple(params),
            ).fetchall()
            break_causes = {str(r["cause"]): int(r["cnt"]) for r in cause_rows}

        reqs = int(row["reqs"] or 0) if row is not None else 0
        inp = int(row["input_tokens"] or 0) if row is not None else 0
        c_read = int(row["cache_read_tokens"] or 0) if row is not None else 0
        c_write = int(row["cache_write_tokens"] or 0) if row is not None else 0
        denom = max(1, inp + c_read + c_write)
        return {
            "total_requests": reqs,
            "input_tokens": inp,
            "cache_read_tokens": c_read,
            "cache_write_tokens": c_write,
            "cache_hit_ratio": round(c_read / denom, 4),
            "break_causes": break_causes,
        }

    def reconcile_workspace_invoice(
        self,
        workspace_id: str,
        *,
        period_start: float | None = None,
        period_end: float | None = None,
    ) -> dict[str, Any]:
        """Compute itemized billing reconciliation for ``workspace_id`` and flag unknown costs."""
        ws = str(workspace_id or "").strip()
        if not ws:
            raise ValueError("workspace_id is required")
        clauses = ["(workspace_id = ? OR tenant_id = ?)"]
        params: list[Any] = [ws, ws]
        if period_start is not None:
            clauses.append("ts >= ?")
            params.append(float(period_start))
        if period_end is not None:
            clauses.append("ts <= ?")
            params.append(float(period_end))
        where = f"WHERE {' AND '.join(clauses)}"
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                f"""
                SELECT COALESCE(provider, 'unknown') AS provider,
                       COALESCE(model_id, 'unknown') AS model_id,
                       COALESCE(call_kind, 'unknown') AS call_kind,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                       COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       COALESCE(SUM(cost_total), 0.0) AS cost_usd,
                       COALESCE(SUM(CASE WHEN COALESCE(cost_source, 'unknown') = 'unknown' THEN 1 ELSE 0 END), 0) AS unknown_cost_events,
                       COUNT(*) AS events
                  FROM usage_events {where}
                 GROUP BY provider, model_id, call_kind
                 ORDER BY cost_usd DESC, events DESC
                """,
                tuple(params),
            ).fetchall()
        line_items = [
            {
                "provider": str(r["provider"]),
                "model_id": str(r["model_id"]),
                "call_kind": str(r["call_kind"]),
                "input_tokens": int(r["input_tokens"] or 0),
                "output_tokens": int(r["output_tokens"] or 0),
                "cache_read_tokens": int(r["cache_read_tokens"] or 0),
                "cache_write_tokens": int(r["cache_write_tokens"] or 0),
                "total_tokens": int(r["total_tokens"] or 0),
                "cost_usd": round(float(r["cost_usd"] or 0.0), 8),
                "unknown_cost_events": int(r["unknown_cost_events"] or 0),
                "events": int(r["events"] or 0),
            }
            for r in rows
        ]
        total_cost = round(sum(item["cost_usd"] for item in line_items), 8)
        total_events = sum(item["events"] for item in line_items)
        unknown_events = sum(item["unknown_cost_events"] for item in line_items)
        return {
            "workspace_id": ws,
            "period_start": period_start,
            "period_end": period_end,
            "currency": "USD",
            "total_cost_usd": total_cost,
            "total_events": total_events,
            "unknown_cost_events": unknown_events,
            "reconciled": unknown_events == 0,
            "line_items": line_items,
        }

    def chargeback_report(
        self,
        *,
        group_by: str = "workspace",
        since: float | None = None,
        until: float | None = None,
        org_id: str | None = None,
        workspace_id: str | None = None,
        limit: int = 500,
    ) -> dict[str, Any]:
        """Aggregate spend split across platform, BYOK passthrough, and markup revenue."""
        group_exprs = {
            "org": "COALESCE(NULLIF(org_id, ''), '')",
            "workspace": "COALESCE(NULLIF(workspace_id, ''), COALESCE(NULLIF(tenant_id, ''), 'default'))",
            "cost_source": "COALESCE(NULLIF(cost_source, ''), 'unknown')",
            "billing_mode": (
                "COALESCE(NULLIF(billing_mode, ''), "
                "CASE WHEN (credential_id LIKE 'byok:%' OR credential_id LIKE 'pool:byok:%') "
                "THEN 'byok' ELSE 'platform' END)"
            ),
            "provider": "COALESCE(NULLIF(provider, ''), 'unknown')",
            "model": "COALESCE(NULLIF(model_id, ''), 'unknown')",
        }
        gb = str(group_by or "workspace").strip().lower()
        if gb not in group_exprs:
            raise ValueError(f"unsupported group_by {group_by!r}; expected one of {sorted(group_exprs)}")
        eff_limit = max(1, min(5000, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if since is not None:
            clauses.append("ts >= ?")
            params.append(float(since))
        if until is not None:
            clauses.append("ts <= ?")
            params.append(float(until))
        if org_id is not None and str(org_id).strip():
            oid = str(org_id).strip()
            child_ws_ids: list[str] = []
            try:
                from openprogram.state import org_hierarchy
                from openprogram.state.paths import get_state_dir
                from openprogram.state.relational import configured_relational_dialect

                db_exists = (
                    org_hierarchy._DEFAULT_HIERARCHY is not None
                    or configured_relational_dialect() == "postgres"
                    or (get_state_dir() / "identity" / "org_hierarchy.db").exists()
                )
                if db_exists:
                    child_ws_ids = [
                        w.workspace_id
                        for w in org_hierarchy.get_org_hierarchy_store().list_workspaces(org_id=oid)
                        if w.workspace_id
                    ]
            except Exception:
                child_ws_ids = []
            if child_ws_ids:
                ph = ",".join("?" for _ in child_ws_ids)
                clauses.append(f"(org_id = ? OR ((org_id IS NULL OR org_id = '') AND workspace_id IN ({ph})))")
                params.append(oid)
                params.extend(child_ws_ids)
            else:
                clauses.append("org_id = ?")
                params.append(oid)
        if workspace_id is not None and str(workspace_id).strip():
            ws = str(workspace_id).strip()
            clauses.append("(workspace_id = ? OR ((workspace_id IS NULL OR workspace_id = '') AND tenant_id = ?))")
            params.extend((ws, ws))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        mode_expr = group_exprs["billing_mode"]
        base_expr = (
            "CASE WHEN COALESCE(base_cost_total, cost_total, 0.0) < COALESCE(cost_total, 0.0) "
            "THEN COALESCE(base_cost_total, cost_total, 0.0) ELSE COALESCE(cost_total, 0.0) END"
        )
        markup_expr = (
            "CASE WHEN COALESCE(cost_total, 0.0) > COALESCE(base_cost_total, cost_total, 0.0) "
            "THEN COALESCE(cost_total, 0.0) - COALESCE(base_cost_total, cost_total, 0.0) ELSE 0.0 END"
        )
        key_expr = group_exprs[gb]
        sql = f"""
            SELECT {key_expr} AS grp_key,
                   COALESCE(SUM(CASE WHEN ({mode_expr}) = 'byok' THEN 0.0 ELSE {base_expr} END), 0.0) AS platform_cost_usd,
                   COALESCE(SUM(CASE WHEN ({mode_expr}) = 'byok' THEN {base_expr} ELSE 0.0 END), 0.0) AS byok_passthrough_usd,
                   COALESCE(SUM({markup_expr}), 0.0) AS markup_revenue_usd,
                   COALESCE(SUM(cost_total), 0.0) AS total_cost_usd,
                   COALESCE(SUM(input_tokens), 0) AS input_tokens,
                   COALESCE(SUM(output_tokens), 0) AS output_tokens,
                   COALESCE(SUM(total_tokens), 0) AS total_tokens,
                   COALESCE(SUM(CASE WHEN COALESCE(cost_source, 'unknown') = 'unknown' THEN 1 ELSE 0 END), 0) AS unknown_cost_events,
                   COUNT(*) AS events
              FROM usage_events {where}
             GROUP BY grp_key
             ORDER BY total_cost_usd DESC, events DESC
             LIMIT ?
        """
        params.append(eff_limit + 1)
        with self._lock:
            rows = self._connect().execute(sql, tuple(params)).fetchall()

        truncated = len(rows) > eff_limit
        rows = rows[:eff_limit]
        items = [
            {
                "key": str(r["grp_key"] or ""),
                "platform_cost_usd": round(float(r["platform_cost_usd"] or 0.0), 8),
                "byok_passthrough_usd": round(float(r["byok_passthrough_usd"] or 0.0), 8),
                "markup_revenue_usd": round(float(r["markup_revenue_usd"] or 0.0), 8),
                "total_cost_usd": round(float(r["total_cost_usd"] or 0.0), 8),
                "input_tokens": int(r["input_tokens"] or 0),
                "output_tokens": int(r["output_tokens"] or 0),
                "total_tokens": int(r["total_tokens"] or 0),
                "unknown_cost_events": int(r["unknown_cost_events"] or 0),
                "events": int(r["events"] or 0),
            }
            for r in rows
        ]
        return {
            "group_by": gb,
            "since": since,
            "until": until,
            "currency": "USD",
            "limit": eff_limit,
            "truncated": truncated,
            "platform_cost_usd": round(sum(i["platform_cost_usd"] for i in items), 8),
            "byok_passthrough_usd": round(sum(i["byok_passthrough_usd"] for i in items), 8),
            "markup_revenue_usd": round(sum(i["markup_revenue_usd"] for i in items), 8),
            "total_cost_usd": round(sum(i["total_cost_usd"] for i in items), 8),
            "total_tokens": sum(i["total_tokens"] for i in items),
            "total_events": sum(i["events"] for i in items),
            "unknown_cost_events": sum(i["unknown_cost_events"] for i in items),
            "rows": items,
        }

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
                self._conn_pid = None
            self._run_tables = None
        with self._reader_lock:
            if self._reader is not None:
                self._reader.close()
                self._reader = None
                self._reader_pid = None


# Process-wide default ledger. Lazily connects on first append/query.
default_ledger = UsageLedger()
atexit.register(default_ledger.close)


__all__ = ["UsageLedger", "AggregateRow", "default_ledger"]
