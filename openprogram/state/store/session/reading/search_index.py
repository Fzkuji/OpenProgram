"""Incremental SQLite FTS5 cross-session message search index.

Modelled after Telegram's local message cache + incremental indexer:

* Each ``SessionStore`` keeps one companion ``search_index.sqlite`` database
  (WAL mode, external-content FTS5 table synced by SQLite triggers).
* Mutations on ``SessionStore`` (``_append``, non-quiet ``_update_node``,
  ``set_head``, ``compare_and_set_head``, ``mark_merged``, ``delete_nodes``,
  ``delete_session``, ``invalidate_cache``) only add the session id to an O(1)
  in-memory dirty/deleted set — zero SQLite latency on the write hot path.
* Queries flush dirty/deleted sessions incrementally, detect foreign-process
  edits via cheap file stat fingerprints, tokenize CJK text into searchable
  character runs so 1-char, 2-char, and N-char Chinese/Japanese/Korean
  substrings hit the FTS5 B-tree directly, and fall back to an in-process
  SQLite scan for arbitrary regex or mid-word Latin substrings.
* On a cold index over thousands of sessions, queries index a bounded budget
  of the newest sessions synchronously and let a background loop backfill the
  remainder cleanly using ``store.passing_through(...)`` so memory stays flat.
"""
from __future__ import annotations

import asyncio
import atexit
import contextlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Callable, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from ..session_store import SessionStore

_log = logging.getLogger(__name__)

_SCHEMA_VERSION = "1"
_INDEX_FILENAME = "search_index.sqlite"
_DEFAULT_SYNC_BUDGET = 40

# CJK Unified Ideographs + Extensions + Kana + Hangul syllables
_CJK_CHAR_RE = re.compile(
    r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af])"
)
_CJK_RUN_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]+"
)
_WORD_OR_CJK_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]+"
    r"|[A-Za-z0-9]+"
)
_REGEX_META_RE = re.compile(r"[.*+?^${}()|\[\]\\]")


def tokenize_for_fts(text: str) -> str:
    """Space-separate CJK codepoints so FTS5 unicode61 indexes every character."""
    if not text:
        return ""
    return " ".join(_CJK_CHAR_RE.sub(r" \1 ", text).split())


def _fts_quote(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def build_fts_query(query: str) -> tuple[Optional[str], bool]:
    """Return ``(fts_match_expr, is_regex)`` for ``query``.

    Returns ``(None, is_regex)`` when the query requires regex syntax or
    punctuation that FTS5 token matching alone cannot narrow down.
    """
    q = (query or "").strip()
    if not q:
        return None, False
    is_regex = bool(_REGEX_META_RE.search(q))
    if is_regex:
        return None, True

    parts: list[str] = []
    for m in _WORD_OR_CJK_RE.finditer(q):
        tok = m.group(0)
        if _CJK_RUN_RE.fullmatch(tok):
            # Adjacent space-separated CJK characters form an exact phrase match.
            parts.append(_fts_quote(" ".join(tok)))
        elif tok.isalnum():
            parts.append(f"{_fts_quote(tok.lower())}*")

    if not parts:
        return None, False
    return " ".join(parts), False


def compile_matcher(query: str) -> re.Pattern[str]:
    """Compile case-insensitive verifier matching the historical regex behavior."""
    try:
        return re.compile(query, re.IGNORECASE)
    except re.error:
        return re.compile(re.escape(query), re.IGNORECASE)


def _time_of(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _session_fingerprint(store: "SessionStore", session_id: str) -> str:
    """Cheap stat-based fingerprint covering main log, agent logs, and meta.json."""
    try:
        sdir = store._session_dir(session_id)
    except Exception:
        return ""
    if not sdir.is_dir():
        return ""
    parts: list[tuple[str, int, int]] = []
    for candidate in (sdir / "main.jsonl", sdir / "meta.json"):
        try:
            st = candidate.stat()
            parts.append((candidate.name, st.st_mtime_ns, st.st_size))
        except OSError:
            pass
    agents_dir = sdir / "agents"
    if agents_dir.is_dir():
        try:
            entries = sorted(agents_dir.glob("*.jsonl"), key=lambda p: p.name)
        except OSError:
            entries = []
        for entry in entries:
            try:
                st = entry.stat()
                parts.append((f"agents/{entry.name}", st.st_mtime_ns, st.st_size))
            except OSError:
                pass
    if not parts:
        return "empty"
    return "|".join(f"{name}:{mt}:{sz}" for name, mt, sz in parts)


class SessionSearchIndex:
    """Thread-safe incremental FTS5 / Postgres tsvector search index for one ``SessionStore``."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._conn: Optional[Any] = None
        self._rel: Optional[Any] = None
        self._atexit_registered = False

    def _connect(self) -> Any:
        if self._conn is not None:
            return self._conn
        from openprogram.state.relational import (
            SchemaMigration,
            configured_relational_dialect,
            open_relational_store,
        )

        if configured_relational_dialect() == "postgres":
            rel = open_relational_store("session_search", self.db_path)
            pg_ddl = """
                CREATE TABLE IF NOT EXISTS index_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS indexed_sessions (
                    session_id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    indexed_at DOUBLE PRECISION NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages_meta (
                    rowid BIGSERIAL PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    timestamp DOUBLE PRECISION NOT NULL,
                    content TEXT NOT NULL,
                    tokens TEXT NOT NULL,
                    UNIQUE(session_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS idx_messages_session ON messages_meta(session_id);
                CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages_meta(timestamp DESC);
                CREATE INDEX IF NOT EXISTS idx_messages_tokens_gin ON messages_meta USING GIN (to_tsvector('simple', tokens));
            """
            rel.apply_migrations(
                "session_search",
                [SchemaMigration(version=1, description="postgres session search index", sql_sqlite=pg_ddl, sql_postgres=pg_ddl)],
            )
            rel.execute(
                "INSERT INTO index_meta(key, value) VALUES ('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_SCHEMA_VERSION,),
            )
            self._rel = rel
            self._conn = rel
            return rel

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._open_and_init()
        self._conn = conn
        if not self._atexit_registered:
            self._atexit_registered = True
            ref = weakref.ref(self)
            atexit.register(lambda: ref() and ref().close())
        return conn

    def _open_memory_fallback(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:", timeout=5.0, check_same_thread=False)
        conn.execute("PRAGMA temp_store=MEMORY")
        self._ensure_schema(conn)
        return conn

    def _open_and_init(self) -> sqlite3.Connection:
        def _is_corruption(err: BaseException) -> bool:
            msg = str(err).lower()
            return any(tok in msg for tok in (
                "malformed", "not a database", "corrupt", "file is encrypted",
                "database disk image",
            ))

        for attempt in range(2):
            conn: Optional[sqlite3.Connection] = None
            try:
                conn = sqlite3.connect(
                    str(self.db_path),
                    timeout=15.0,
                    check_same_thread=False,
                )
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA busy_timeout=15000")
                conn.execute("PRAGMA temp_store=MEMORY")
                self._ensure_schema(conn)
                return conn
            except sqlite3.OperationalError as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                if _is_corruption(exc) and attempt == 0:
                    self._unlink_db_files()
                    if not self.db_path.exists():
                        continue
                _log.warning("search index %s locked or busy (%s); using in-memory fallback", self.db_path, exc)
                return self._open_memory_fallback()
            except sqlite3.DatabaseError as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                if attempt == 0 and (_is_corruption(exc) or not isinstance(exc, sqlite3.OperationalError)):
                    self._unlink_db_files()
                    # On Windows another process/antivirus may keep the DB locked;
                    # fall back to an in-memory index instead of failing queries.
                    if self.db_path.exists():
                        _log.warning("search index %s locked on rebuild; using in-memory fallback", self.db_path)
                        return self._open_memory_fallback()
                    continue
                _log.warning("search index %s unrecoverable; using in-memory fallback", self.db_path)
                return self._open_memory_fallback()
        return self._open_memory_fallback()

    def _unlink_db_files(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{self.db_path}{suffix}")
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        ver_row = None
        has_meta = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='index_meta'"
        ).fetchone()
        if has_meta:
            ver_row = conn.execute(
                "SELECT value FROM index_meta WHERE key='schema_version'"
            ).fetchone()
        if ver_row is not None and ver_row[0] != _SCHEMA_VERSION:
            conn.executescript(
                """
                DROP TRIGGER IF EXISTS messages_meta_ai;
                DROP TRIGGER IF EXISTS messages_meta_ad;
                DROP TRIGGER IF EXISTS messages_meta_au;
                DROP TABLE IF EXISTS messages_fts;
                DROP TABLE IF EXISTS messages_meta;
                DROP TABLE IF EXISTS indexed_sessions;
                DROP TABLE IF EXISTS index_meta;
                """
            )
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS index_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS indexed_sessions (
                session_id TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                indexed_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages_meta (
                rowid INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                role TEXT NOT NULL,
                timestamp REAL NOT NULL,
                content TEXT NOT NULL,
                tokens TEXT NOT NULL,
                UNIQUE(session_id, message_id)
            );
            CREATE INDEX IF NOT EXISTS idx_messages_session ON messages_meta(session_id);
            CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages_meta(timestamp DESC);
            CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                tokens,
                content='messages_meta',
                content_rowid='rowid',
                tokenize='unicode61 remove_diacritics 2'
            );
            CREATE TRIGGER IF NOT EXISTS messages_meta_ai AFTER INSERT ON messages_meta BEGIN
                INSERT INTO messages_fts(rowid, tokens) VALUES (new.rowid, new.tokens);
            END;
            CREATE TRIGGER IF NOT EXISTS messages_meta_ad AFTER DELETE ON messages_meta BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, tokens) VALUES ('delete', old.rowid, old.tokens);
            END;
            CREATE TRIGGER IF NOT EXISTS messages_meta_au AFTER UPDATE ON messages_meta BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, tokens) VALUES ('delete', old.rowid, old.tokens);
                INSERT INTO messages_fts(rowid, tokens) VALUES (new.rowid, new.tokens);
            END;
            """
        )
        conn.execute(
            "INSERT OR REPLACE INTO index_meta(key, value) VALUES ('schema_version', ?)",
            (_SCHEMA_VERSION,),
        )
        conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    _log.debug("search index close failed", exc_info=True)
                self._conn = None
                self._rel = None

    @contextlib.contextmanager
    def _tx(self, conn: Any):
        if self._rel is not None:
            with self._rel.transaction():
                yield
            return
        with conn:
            yield

    def _delete_sessions_locked(self, conn: Any, session_ids: list[str]) -> None:
        if not session_ids:
            return
        with self._tx(conn):
            for sid in session_ids:
                conn.execute("DELETE FROM messages_meta WHERE session_id = ?", (sid,))
                conn.execute("DELETE FROM indexed_sessions WHERE session_id = ?", (sid,))

    def _reindex_one(
        self,
        store: "SessionStore",
        session_id: str,
        *,
        visible_extractor: Callable[["SessionStore", str], list[dict[str, Any]]],
    ) -> None:
        fp = _session_fingerprint(store, session_id)
        if not fp:
            with self._lock:
                conn = self._connect()
                self._delete_sessions_locked(conn, [session_id])
            return

        # Read through without bloating SessionStore's LRU RAM cache.
        with store.passing_through(session_id):
            rows = visible_extractor(store, session_id)

        records: list[tuple[str, str, str, float, str, str]] = []
        seen_ids: set[str] = set()
        for i, r in enumerate(rows):
            if i and (i & 31) == 0:
                time.sleep(0)
            mid = str(r.get("id") or "")
            if not mid or mid in seen_ids:
                continue
            seen_ids.add(mid)
            txt = r.get("_search_text") or ""
            if not txt:
                continue
            records.append((
                session_id,
                mid,
                str(r.get("role") or ""),
                _time_of(r.get("timestamp")),
                txt,
                tokenize_for_fts(txt),
            ))

        now = time.time()
        with self._lock:
            conn = self._connect()
            with self._tx(conn):
                conn.execute("DELETE FROM messages_meta WHERE session_id = ?", (session_id,))
                if records:
                    conn.executemany(
                        """
                        INSERT INTO messages_meta(
                            session_id, message_id, role, timestamp, content, tokens
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        records,
                    )
                conn.execute(
                    """
                    INSERT INTO indexed_sessions(session_id, fingerprint, indexed_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        fingerprint = excluded.fingerprint,
                        indexed_at = excluded.indexed_at
                    """,
                    (session_id, fp, now),
                )

    def sync_pending(
        self,
        store: "SessionStore",
        *,
        target_session_id: Optional[str],
        visible_extractor: Callable[["SessionStore", str], list[dict[str, Any]]],
        sync_budget: int = _DEFAULT_SYNC_BUDGET,
    ) -> list[str]:
        """Flush pending dirty/deleted queues and detect unindexed/stale sessions.

        Returns the list of remaining unindexed ``session_ids`` (newest first)
        when the number of stale sessions exceeds ``sync_budget``.
        """
        dirty, deleted = store._drain_search_queues(target_session_id)

        with self._lock:
            conn = self._connect()
            if deleted:
                self._delete_sessions_locked(conn, deleted)
            stored_fps = {
                r[0]: r[1]
                for r in conn.execute("SELECT session_id, fingerprint FROM indexed_sessions").fetchall()
            }

        if target_session_id:
            read_meta = getattr(store, "get_session_meta", store.get_session)
            sids = [target_session_id] if read_meta(target_session_id) is not None else []
        else:
            listed = store.list_sessions(limit=10**9, include_archived=True)
            sids = [str(r["id"]) for r in listed if r.get("id")]
            live_set = set(sids)
            stale_deleted = [sid for sid in stored_fps if sid not in live_set]
            if stale_deleted:
                with self._lock:
                    self._delete_sessions_locked(self._connect(), stale_deleted)

        dirty_set = set(dirty)
        to_reindex: list[str] = []
        for sid in sids:
            if sid in dirty_set:
                to_reindex.append(sid)
                continue
            cur_fp = _session_fingerprint(store, sid)
            if stored_fps.get(sid) != cur_fp:
                to_reindex.append(sid)

        if target_session_id:
            immediate = to_reindex
            remaining: list[str] = []
        else:
            immediate = to_reindex[: max(1, sync_budget)]
            remaining = to_reindex[max(1, sync_budget):]

        for sid in immediate:
            try:
                self._reindex_one(store, sid, visible_extractor=visible_extractor)
            except Exception:
                _log.debug("search reindex failed for %s", sid, exc_info=True)
        return remaining

    def backfill_batch(
        self,
        store: "SessionStore",
        *,
        visible_extractor: Callable[["SessionStore", str], list[dict[str, Any]]],
        batch_size: int = 25,
    ) -> int:
        """Index up to ``batch_size`` stale/unindexed sessions. Returns count indexed."""
        remaining = self.sync_pending(
            store,
            target_session_id=None,
            visible_extractor=visible_extractor,
            sync_budget=batch_size,
        )
        # Note: sync_pending indexes up to batch_size and returns what remains;
        # returning 1+ remaining indicator lets callers know whether more work awaits.
        return len(remaining)

    def query_index(
        self,
        store: "SessionStore",
        query: str,
        *,
        session_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query the SQLite index and return hit dicts shaped like SessionStore messages."""
        q = (query or "").strip()
        if not q or limit <= 0:
            return []

        fts_expr, is_regex = build_fts_query(q)
        matcher = compile_matcher(q)
        sess_cache: dict[str, dict[str, Any]] = {}

        def _sess(sid: str) -> dict[str, Any]:
            if sid not in sess_cache:
                sess_cache[sid] = store.get_session(sid) or {}
            return sess_cache[sid]

        def _row_matches(sid: str, content: str) -> Optional[dict[str, Any]]:
            sess = _sess(sid)
            if agent_id is not None and sess.get("agent_id") != agent_id:
                return None
            if not matcher.search(content):
                return None
            return sess

        hits: list[dict[str, Any]] = []
        seen_pairs: set[tuple[str, str]] = set()
        # Fetch headroom to survive agent filtering / punctuation verification.
        sql_cap = max(limit * 8, 250)

        with self._lock:
            conn = self._connect()
            if fts_expr:
                if self._rel is not None:
                    pg_terms = tokenize_for_fts(q) or q
                    sql = (
                        "SELECT session_id, message_id, role, timestamp, content "
                        "FROM messages_meta "
                        "WHERE to_tsvector('simple', tokens) @@ plainto_tsquery('simple', ?) "
                        + ("AND session_id = ? " if session_id else "")
                        + "ORDER BY timestamp DESC LIMIT ?"
                    )
                    params: tuple[Any, ...] = (pg_terms, session_id, sql_cap) if session_id else (pg_terms, sql_cap)
                else:
                    sql = (
                        "SELECT m.session_id, m.message_id, m.role, m.timestamp, m.content "
                        "FROM messages_fts f "
                        "JOIN messages_meta m ON m.rowid = f.rowid "
                        "WHERE messages_fts MATCH ? "
                        + ("AND m.session_id = ? " if session_id else "")
                        + "ORDER BY m.timestamp DESC LIMIT ?"
                    )
                    params = (fts_expr, session_id, sql_cap) if session_id else (fts_expr, sql_cap)
                try:
                    rows = conn.execute(sql, params).fetchall()
                except Exception:
                    rows = []
                for row in rows:
                    sid, mid, role, ts, content = row[0], row[1], row[2], row[3], row[4]
                    sess = _row_matches(sid, content)
                    if sess is None:
                        continue
                    seen_pairs.add((sid, mid))
                    hits.append({
                        "id": mid,
                        "session_id": sid,
                        "role": role,
                        "content": content,
                        "timestamp": ts,
                        "session_title": sess.get("title") or "",
                        "session_source": sess.get("source") or "",
                        "session_agent_id": sess.get("agent_id") or "",
                    })
                    if len(hits) >= limit:
                        return hits

            # Fallback inside DB for regex queries, punctuation-only queries,
            # or mid-word Latin substrings (e.g. "banji" in "doubanjiang") when
            # FTS returned no hits.
            if not hits:
                if is_regex:
                    sql_scan = (
                        "SELECT session_id, message_id, role, timestamp, content "
                        "FROM messages_meta "
                        + ("WHERE session_id = ? " if session_id else "")
                        + "ORDER BY timestamp DESC"
                    )
                    scan_params: tuple[Any, ...] = (session_id,) if session_id else ()
                else:
                    q_low = q.lower()
                    substr_pred = "POSITION(? IN lower(content)) > 0 " if self._rel is not None else "instr(lower(content), ?) > 0 "
                    sql_scan = (
                        "SELECT session_id, message_id, role, timestamp, content "
                        "FROM messages_meta "
                        f"WHERE {substr_pred}"
                        + ("AND session_id = ? " if session_id else "")
                        + "ORDER BY timestamp DESC LIMIT ?"
                    )
                    scan_params = (
                        (q_low, session_id, sql_cap)
                        if session_id
                        else (q_low, sql_cap)
                    )
                try:
                    cur = conn.execute(sql_scan, scan_params).fetchall()
                    for row in cur:
                        sid, mid, role, ts, content = row[0], row[1], row[2], row[3], row[4]
                        if (sid, mid) in seen_pairs:
                            continue
                        sess = _row_matches(sid, content)
                        if sess is None:
                            continue
                        seen_pairs.add((sid, mid))
                        hits.append({
                            "id": mid,
                            "session_id": sid,
                            "role": role,
                            "content": content,
                            "timestamp": ts,
                            "session_title": sess.get("title") or "",
                            "session_source": sess.get("source") or "",
                            "session_agent_id": sess.get("agent_id") or "",
                        })
                        if len(hits) >= limit:
                            break
                except Exception:
                    _log.debug("search index close failed", exc_info=True)

        hits.sort(key=lambda node: _time_of(node.get("timestamp")), reverse=True)
        return hits[:limit]


async def run_search_index_backfill_loop(
    stop_event: asyncio.Event,
    *,
    initial_delay_s: float = 20.0,
    batch_size: int = 5,
    idle_interval_s: float = 300.0,
) -> None:
    """Background loop that backfills older sessions into FTS5 without blocking."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=initial_delay_s)
        return
    except asyncio.TimeoutError:
        pass

    # This layer's own default store: the loop runs beside every turn, so it
    # indexes the process-wide conversations and never reaches up to the runtime
    # for the store a turn's context happens to hold.
    from openprogram.state.store import default_store
    from .search import _visible_searchable_rows

    while not stop_event.is_set():
        remaining = 0
        try:
            store = default_store()
            index = store.get_search_index()
            remaining = await asyncio.to_thread(
                index.backfill_batch,
                store,
                visible_extractor=_visible_searchable_rows,
                batch_size=batch_size,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.debug("search index backfill failed", exc_info=True)
            remaining = 0

        pause = 1.0 if remaining > 0 else idle_interval_s
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=pause)
            break
        except asyncio.TimeoutError:
            pass
