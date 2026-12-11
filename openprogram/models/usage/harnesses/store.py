"""The index of third-party harnesses' calls and sessions: ``<state>/harnesses.db``.

Kept apart from ``usage.db`` so a third-party harness's cost never reaches
OpenProgram's own budgets. A call's key is global across files, so a line
copied into a resumed or forked session counts once: copies keep the
largest value of each token kind and the earliest time, and the model the
latest read names (an Antigravity step's model is written after the step).
"""
from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional

from openprogram.state.relational import SchemaMigration, open_relational_store
from openprogram.state.store.appended_lines import FileMark

RETAIN_S = 92 * 86400

_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create harnesses usage tracking tables",
        sql_sqlite="""
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY, agent TEXT NOT NULL, size INTEGER, mtime_ns INTEGER,
    offset INTEGER, guard TEXT, state TEXT);
CREATE TABLE IF NOT EXISTS calls (
    agent TEXT NOT NULL, key TEXT NOT NULL, session TEXT, ts REAL NOT NULL,
    model TEXT NOT NULL, speed TEXT NOT NULL DEFAULT '', client TEXT,
    input INTEGER NOT NULL DEFAULT 0, cache_read INTEGER NOT NULL DEFAULT 0,
    cache_write INTEGER NOT NULL DEFAULT 0, cache_write_1h INTEGER NOT NULL DEFAULT 0,
    output INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (agent, key));
CREATE INDEX IF NOT EXISTS calls_ts ON calls(ts);
CREATE INDEX IF NOT EXISTS calls_session ON calls(agent, session);
CREATE TABLE IF NOT EXISTS sessions (
    agent TEXT NOT NULL, id TEXT NOT NULL, name TEXT, first_prompt TEXT,
    cwd TEXT, branch TEXT, client TEXT, path TEXT,
    PRIMARY KEY (agent, id));
CREATE TABLE IF NOT EXISTS quota (
    agent TEXT PRIMARY KEY, observed_at REAL NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS store_meta (key TEXT PRIMARY KEY, value TEXT);
""",
        sql_postgres="""
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY, agent TEXT NOT NULL, size BIGINT, mtime_ns BIGINT,
    "offset" BIGINT, guard TEXT, state TEXT);
CREATE TABLE IF NOT EXISTS calls (
    agent TEXT NOT NULL, key TEXT NOT NULL, session TEXT, ts DOUBLE PRECISION NOT NULL,
    model TEXT NOT NULL, speed TEXT NOT NULL DEFAULT '', client TEXT,
    input BIGINT NOT NULL DEFAULT 0, cache_read BIGINT NOT NULL DEFAULT 0,
    cache_write BIGINT NOT NULL DEFAULT 0, cache_write_1h BIGINT NOT NULL DEFAULT 0,
    output BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (agent, key));
CREATE INDEX IF NOT EXISTS calls_ts ON calls(ts);
CREATE INDEX IF NOT EXISTS calls_session ON calls(agent, session);
CREATE TABLE IF NOT EXISTS sessions (
    agent TEXT NOT NULL, id TEXT NOT NULL, name TEXT, first_prompt TEXT,
    cwd TEXT, branch TEXT, client TEXT, path TEXT,
    PRIMARY KEY (agent, id));
CREATE TABLE IF NOT EXISTS quota (
    agent TEXT PRIMARY KEY, observed_at DOUBLE PRECISION NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS store_meta (key TEXT PRIMARY KEY, value TEXT);
""",
    ),
)

SCHEMA_VERSION = "1"


@dataclass
class Call:
    key: str
    session: Optional[str]
    ts: float
    model: str
    speed: str = ""
    client: Optional[str] = None
    input: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cache_write_1h: int = 0
    output: int = 0


@dataclass
class Batch:
    """What one file's new lines added, written in one transaction."""

    agent: str
    calls: list[Call] = field(default_factory=list)
    sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    quota: Optional[tuple[float, dict]] = None

    def session(self, session_id: str, **fields: Any) -> None:
        """Merge fields into a session: ``name``, ``branch`` and ``path``
        take the newest value; ``first_prompt``, ``cwd`` and ``client`` the first."""
        if not session_id:
            return
        row = self.sessions.setdefault(session_id, {})
        for key, value in fields.items():
            if value in (None, ""):
                continue
            if key in ("first_prompt", "cwd", "client") and row.get(key):
                continue
            row[key] = value

    def relocate(self, session_id: str, cwd: str) -> None:
        """The session moved to ``cwd`` (Claude Code's ``/cd``): its folder from now on,
        over the one it started in."""
        if session_id and cwd:
            row = self.sessions.setdefault(session_id, {})
            row["cwd"], row["moved"] = cwd, True

    def observe_quota(self, observed_at: float, data: dict) -> None:
        if self.quota is None or observed_at >= self.quota[0]:
            self.quota = (observed_at, data)


class _HarnessConnAdapter:
    """Thin DB-API-like adapter over ``RelationalStore`` supporting ``with conn:`` transactions."""

    def __init__(self, store: Any) -> None:
        self._store = store
        self._tx_cm: Any = None

    @property
    def dialect(self) -> str:
        return str(getattr(self._store, "dialect", "sqlite"))

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> Any:
        return self._store.execute(sql, params)

    def executemany(self, sql: str, seq_of_params: list[tuple[Any, ...]]) -> Any:
        return self._store.executemany(sql, seq_of_params)

    def executescript(self, script: str) -> None:
        self._store.executescript(script)

    def commit(self) -> None:
        self._store.commit()

    def close(self) -> None:
        return None

    def __enter__(self) -> "_HarnessConnAdapter":
        if self._tx_cm is None:
            self._tx_cm = self._store.transaction()
            self._tx_cm.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        cm = self._tx_cm
        self._tx_cm = None
        if cm is not None:
            return bool(cm.__exit__(exc_type, exc_val, exc_tb))
        return False


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._init_lock = threading.Lock()
        self._ready = False
        self._store: Any = None

    def _ensure_store(self) -> Any:
        if not self._ready:
            with self._init_lock:
                if not self._ready:
                    st = open_relational_store("harnesses", self.path)
                    st.apply_migrations("harnesses", _MIGRATIONS)
                    row = st.fetchone("SELECT value FROM store_meta WHERE key = ?", ("schema",))
                    if row is None or str(row["value"]) != SCHEMA_VERSION:
                        # A reader that changed what it counts reads every file again.
                        with st.transaction():
                            st.execute("DELETE FROM files")
                            st.execute("DELETE FROM calls")
                            st.execute("DELETE FROM sessions")
                            st.execute("DELETE FROM quota")
                            st.execute(
                                "INSERT INTO store_meta (key, value) VALUES (?, ?) "
                                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                                ("schema", SCHEMA_VERSION),
                            )
                    self._store = st
                    self._ready = True
        return self._store

    @contextmanager
    def connection(self) -> Iterator[_HarnessConnAdapter]:
        st = self._ensure_store()
        adapter = _HarnessConnAdapter(st)
        yield adapter

    # ── files ────────────────────────────────────────────────────────────

    def marks(self, conn: Any, agent: str) -> dict[str, tuple[FileMark, dict]]:
        out = {}
        rows = conn.execute(
            "SELECT path, size, mtime_ns, \"offset\" AS file_offset, guard, state FROM files WHERE agent=?",
            (agent,),
        )
        for r in rows:
            off_val = r["file_offset"]
            out[r["path"]] = (FileMark(r["size"], r["mtime_ns"], off_val, r["guard"] or ""),
                              json.loads(r["state"] or "{}"))
        return out

    def apply(self, conn: Any, batch: Batch, path: str, mark: FileMark, state: dict) -> None:
        min_fn = "LEAST" if getattr(conn, "dialect", "sqlite") == "postgres" else "min"
        max_fn = "GREATEST" if getattr(conn, "dialect", "sqlite") == "postgres" else "max"
        calls_sql = f"""INSERT INTO calls (agent, key, session, ts, model, speed, client, input,
                   cache_read, cache_write, cache_write_1h, output)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(agent, key) DO UPDATE SET
                   ts = {min_fn}(calls.ts, excluded.ts),
                   model = excluded.model,
                   input = {max_fn}(calls.input, excluded.input),
                   cache_read = {max_fn}(calls.cache_read, excluded.cache_read),
                   cache_write = {max_fn}(calls.cache_write, excluded.cache_write),
                   cache_write_1h = {max_fn}(calls.cache_write_1h, excluded.cache_write_1h),
                   output = {max_fn}(calls.output, excluded.output)"""
        with conn:
            conn.executemany(
                calls_sql,
                [(batch.agent, c.key, c.session, c.ts, c.model, c.speed, c.client, c.input,
                  c.cache_read, c.cache_write, c.cache_write_1h, c.output) for c in batch.calls],
            )
            for sid, f in batch.sessions.items():
                conn.execute(
                    """INSERT INTO sessions (agent, id, name, first_prompt, cwd, branch, client, path)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(agent, id) DO UPDATE SET
                           name = coalesce(excluded.name, sessions.name),
                           first_prompt = coalesce(sessions.first_prompt, excluded.first_prompt),
                           cwd = CASE WHEN ? THEN excluded.cwd ELSE coalesce(sessions.cwd, excluded.cwd) END,
                           branch = coalesce(excluded.branch, sessions.branch),
                           client = coalesce(sessions.client, excluded.client),
                           path = coalesce(excluded.path, sessions.path)""",
                    (batch.agent, sid, f.get("name"), f.get("first_prompt"), f.get("cwd"),
                     f.get("branch"), f.get("client"), f.get("path"), bool(f.get("moved"))),
                )
            if batch.quota is not None:
                observed_at, data = batch.quota
                self._write_quota(conn, batch.agent, observed_at, data)
            conn.execute(
                """INSERT INTO files (path, agent, size, mtime_ns, "offset", guard, state)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(path) DO UPDATE SET
                       agent = excluded.agent,
                       size = excluded.size,
                       mtime_ns = excluded.mtime_ns,
                       "offset" = excluded."offset",
                       guard = excluded.guard,
                       state = excluded.state""",
                (path, batch.agent, mark.size, mark.mtime_ns, mark.offset, mark.guard, json.dumps(state)),
            )

    def record_quota(self, agent: str, observed_at: float, data: dict) -> None:
        """Keep a harness's plan limits as its own program reported them
        live; a rollout file's reading is the other source, and the newer
        of the two stays."""
        with self.connection() as conn, conn:
            self._write_quota(conn, agent, observed_at, data)

    @staticmethod
    def _write_quota(conn: Any, agent: str, observed_at: float, data: dict) -> None:
        conn.execute(
            """INSERT INTO quota VALUES (?,?,?) ON CONFLICT(agent) DO UPDATE SET
                   observed_at = excluded.observed_at, data = excluded.data
               WHERE excluded.observed_at >= quota.observed_at""",
            (agent, observed_at, json.dumps(data)),
        )

    def set_names(self, conn: Any, agent: str, names: dict[str, str]) -> None:
        with conn:
            conn.executemany(
                """INSERT INTO sessions (agent, id, name) VALUES (?,?,?)
                   ON CONFLICT(agent, id) DO UPDATE SET name = excluded.name""",
                [(agent, sid, name) for sid, name in names.items()],
            )

    def prune(self, conn: Any, now: Optional[float] = None) -> None:
        cutoff = (now or time.time()) - RETAIN_S
        with conn:
            conn.execute("DELETE FROM calls WHERE ts < ?", (cutoff,))

    def meta(self, conn: Any, key: str) -> Optional[str]:
        row = conn.execute("SELECT value FROM store_meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, conn: Any, key: str, value: str) -> None:
        with conn:
            conn.execute(
                "INSERT INTO store_meta (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
