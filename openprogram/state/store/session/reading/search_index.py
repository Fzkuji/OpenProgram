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
_QUANT_BRACE_RE = re.compile(r"\{(\d+)(?:,(\d*))?\}[?+]?")
_META_ESCAPE_CHARS = frozenset("dDwWsSbBAZ1234567890nrtfvaxuUNpP")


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


def _skip_char_class(pattern: str, start: int) -> int:
    """Return index just past ``[...]`` starting at ``pattern[start] == '['``."""
    n = len(pattern)
    i = start + 1
    if i < n and pattern[i] == "^":
        i += 1
    if i < n and pattern[i] == "]":
        i += 1
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "]":
            return i + 1
        i += 1
    return n


def _find_group_end(pattern: str, start: int) -> int:
    """Return index of matching ``)`` for ``pattern[start] == '('``, or ``-1``."""
    n = len(pattern)
    depth = 0
    i = start
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            i = _skip_char_class(pattern, i)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_top_level_alternation(pattern: str) -> list[str]:
    """Split ``pattern`` on top-level ``|`` outside ``[...]`` and ``(...)``."""
    branches: list[str] = []
    n = len(pattern)
    depth = 0
    last = 0
    i = 0
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            i = _skip_char_class(pattern, i)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif ch == "|" and depth == 0:
            branches.append(pattern[last:i])
            last = i + 1
        i += 1
    if branches:
        branches.append(pattern[last:])
    return branches


def _consume_following_quantifier(pattern: str, pos: int) -> tuple[bool, int]:
    """Inspect quantifier at ``pattern[pos:]``; return ``(makes_optional, next_pos)``."""
    n = len(pattern)
    if pos >= n:
        return False, pos
    ch = pattern[pos]
    if ch in ("?", "*"):
        nxt = pos + 1
        if nxt < n and pattern[nxt] in ("?", "+"):
            nxt += 1
        return True, nxt
    if ch == "+":
        nxt = pos + 1
        if nxt < n and pattern[nxt] in ("?", "+"):
            nxt += 1
        return False, nxt
    if ch == "{":
        m = _QUANT_BRACE_RE.match(pattern, pos)
        if m:
            return int(m.group(1)) == 0, m.end()
    return False, pos


def extract_regex_fts_literals(query: str) -> tuple[Optional[str], list[str]]:
    """Extract FTS5 token pre-filter expression and required lowercase substrings from a regex/punctuation query.

    For filename and symbol queries like ``runner.py``, ``foo()``, or ``def\\s+run_foreground``,
    returns an FTS5 ``MATCH`` expression over alphanumeric literals (length >= 2) and CJK runs so
    SQLite narrows candidates via the FTS5 B-tree before exact regex verification.
    """
    q = (query or "").strip()
    if not q:
        return None, []

    try:
        re.compile(q, re.IGNORECASE)
    except re.error:
        # compile_matcher falls back to re.escape(q): every token in q is literal.
        fts_parts: list[str] = []
        subs: list[str] = []
        for m in _WORD_OR_CJK_RE.finditer(q):
            tok = m.group(0)
            if _CJK_RUN_RE.fullmatch(tok):
                fts_parts.append(_fts_quote(" ".join(tok)))
                subs.append(tok)
            elif tok.isalnum() and len(tok) >= 2:
                low = tok.lower()
                fts_parts.append(f"{_fts_quote(low)}*")
                subs.append(low)
        return (" ".join(fts_parts) if fts_parts else None), list(dict.fromkeys(subs))

    # Skip pre-filtering when negative assertions or verbose flag are present.
    if "(?!" in q or "(?<!" in q or re.search(r"\(\?[aiLmsux]*x", q):
        return None, []

    top_branches = _split_top_level_alternation(q)
    if len(top_branches) > 1:
        branch_exprs: list[str] = []
        for branch in top_branches:
            b_expr, _ = extract_regex_fts_literals(branch)
            if not b_expr:
                return None, []
            branch_exprs.append(f"({b_expr})")
        return " OR ".join(branch_exprs), []

    fts_parts = []
    subs = []
    buf: list[str] = []

    def _flush() -> None:
        if not buf:
            return
        segment = "".join(buf)
        buf.clear()
        for m in _WORD_OR_CJK_RE.finditer(segment):
            tok = m.group(0)
            if _CJK_RUN_RE.fullmatch(tok):
                fts_parts.append(_fts_quote(" ".join(tok)))
                subs.append(tok)
            elif tok.isalnum() and len(tok) >= 2:
                low = tok.lower()
                fts_parts.append(f"{_fts_quote(low)}*")
                subs.append(low)

    i = 0
    n = len(q)
    while i < n:
        ch = q[i]
        if ch == "\\":
            if i + 1 >= n:
                _flush()
                break
            esc = q[i + 1]
            nxt = i + 2
            if esc in _META_ESCAPE_CHARS:
                _flush()
                if esc == "x" and nxt + 2 <= n:
                    nxt += 2
                elif esc == "u" and nxt + 4 <= n:
                    nxt += 4
                elif esc == "U" and nxt + 8 <= n:
                    nxt += 8
                elif esc in ("N", "p", "P") and nxt < n and q[nxt] == "{":
                    brace_end = q.find("}", nxt + 1)
                    nxt = n if brace_end == -1 else brace_end + 1
                _, nxt = _consume_following_quantifier(q, nxt)
                i = nxt
                continue
            is_opt, after_q = _consume_following_quantifier(q, nxt)
            if is_opt:
                _flush()
                i = after_q
                continue
            if esc.isalnum() or _CJK_CHAR_RE.fullmatch(esc):
                buf.append(esc)
                if after_q > nxt:
                    _flush()
            else:
                _flush()
            i = after_q
            continue

        if ch == "[":
            _flush()
            end_cls = _skip_char_class(q, i)
            _, i = _consume_following_quantifier(q, end_cls)
            continue

        if ch == "(":
            _flush()
            end_grp = _find_group_end(q, i)
            if end_grp == -1:
                break
            is_opt, after_grp = _consume_following_quantifier(q, end_grp + 1)
            if not is_opt:
                inner = q[i + 1 : end_grp]
                if inner.startswith("?P<"):
                    gt = inner.find(">")
                    inner = inner[gt + 1 :] if gt != -1 else ""
                elif inner.startswith(("?:", "?=", "?<=")):
                    inner = inner[3:] if inner.startswith("?<=") else inner[2:]
                elif inner.startswith("?"):
                    # Inline flags or conditional groups: skip inner extraction.
                    inner = ""
                if inner:
                    g_expr, g_subs = extract_regex_fts_literals(inner)
                    if g_expr:
                        fts_parts.append(f"({g_expr})" if " OR " in g_expr else g_expr)
                    subs.extend(g_subs)
            i = after_grp
            continue

        if not (ch.isalnum() or _CJK_CHAR_RE.fullmatch(ch)):
            if ch in (".", "^", "$"):
                _flush()
                _, i = _consume_following_quantifier(q, i + 1)
                continue
            _flush()
            i += 1
            continue

        is_opt, after_q = _consume_following_quantifier(q, i + 1)
        if is_opt:
            _flush()
            i = after_q
            continue
        buf.append(ch)
        if after_q > i + 1:
            _flush()
        i = after_q

    _flush()
    dedup_parts = list(dict.fromkeys(fts_parts))
    dedup_subs = list(dict.fromkeys(subs))
    return (" ".join(dedup_parts) if dedup_parts else None), dedup_subs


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
        self._ephemeral_conn: Optional[sqlite3.Connection] = None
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
        conn, is_ephemeral = self._open_and_init_with_status()
        if is_ephemeral:
            # Never permanently cache a transient :memory: fallback in self._conn;
            # leave self._conn as None so subsequent calls retry opening self.db_path.
            # The fallback already in use holds what was indexed since the lock began,
            # so it is kept until the file opens.
            if self._ephemeral_conn is not None:
                conn.close()
                return self._ephemeral_conn
            self._ephemeral_conn = conn
            return conn
        if self._ephemeral_conn is not None:
            with contextlib.suppress(Exception):
                self._ephemeral_conn.close()
            self._ephemeral_conn = None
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
        conn, _is_ephemeral = self._open_and_init_with_status()
        return conn

    def _open_and_init_with_status(self) -> tuple[sqlite3.Connection, bool]:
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
                return conn, False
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
                _log.warning("search index %s locked or busy (%s); using temporary in-memory fallback", self.db_path, exc)
                return self._open_memory_fallback(), True
            except sqlite3.DatabaseError as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                if attempt == 0 and (_is_corruption(exc) or not isinstance(exc, sqlite3.OperationalError)):
                    self._unlink_db_files()
                    # On Windows another process/antivirus may keep the DB locked;
                    # fall back to a temporary in-memory index instead of failing queries.
                    if self.db_path.exists():
                        _log.warning("search index %s locked on rebuild; using temporary in-memory fallback", self.db_path)
                        return self._open_memory_fallback(), True
                    continue
                _log.warning("search index %s unrecoverable; using temporary in-memory fallback", self.db_path)
                return self._open_memory_fallback(), True
        return self._open_memory_fallback(), True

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
            if self._ephemeral_conn is not None:
                with contextlib.suppress(Exception):
                    self._ephemeral_conn.close()
                self._ephemeral_conn = None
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
        regex_fts_expr: Optional[str] = None
        regex_substrings: list[str] = []
        if fts_expr is None and is_regex:
            regex_fts_expr, regex_substrings = extract_regex_fts_literals(q)
        active_fts_expr = fts_expr or regex_fts_expr
        matcher = compile_matcher(q)
        sess_cache: dict[str, Optional[dict[str, Any]]] = {}

        def _sess(sid: str) -> Optional[dict[str, Any]]:
            if sid not in sess_cache:
                meta: Optional[dict[str, Any]] = None
                if hasattr(store, "listed_session"):
                    meta = store.listed_session(sid)
                if meta is None:
                    if hasattr(store, "get_session_meta"):
                        meta = store.get_session_meta(sid)
                    else:
                        meta = store.get_session(sid)
                sess_cache[sid] = meta
            return sess_cache[sid]

        def _row_matches(sid: str, content: str) -> Optional[dict[str, Any]]:
            if not matcher.search(content):
                return None
            sess = _sess(sid)
            if sess is None:
                return None
            if agent_id is not None and sess.get("agent_id") != agent_id:
                return None
            return sess

        hits: list[dict[str, Any]] = []
        seen_pairs: set[tuple[str, str]] = set()
        # Fetch headroom to survive agent filtering / punctuation verification.
        sql_cap = max(limit * 8, 250)

        with self._lock:
            conn = self._connect()
            if active_fts_expr:
                if self._rel is not None:
                    pg_source = " ".join(regex_substrings) if (is_regex and regex_substrings) else q
                    pg_terms = tokenize_for_fts(pg_source) or pg_source
                    if not is_regex or regex_substrings:
                        sql = (
                            "SELECT session_id, message_id, role, timestamp, content "
                            "FROM messages_meta "
                            "WHERE to_tsvector('simple', tokens) @@ plainto_tsquery('simple', ?) "
                            + ("AND session_id = ? " if session_id else "")
                            + "ORDER BY timestamp DESC LIMIT ?"
                        )
                        params: tuple[Any, ...] = (
                            (pg_terms, session_id, sql_cap) if session_id else (pg_terms, sql_cap)
                        )
                    else:
                        sql = ""
                        params = ()
                else:
                    sql = (
                        "SELECT m.session_id, m.message_id, m.role, m.timestamp, m.content "
                        "FROM messages_fts f "
                        "JOIN messages_meta m ON m.rowid = f.rowid "
                        "WHERE messages_fts MATCH ? "
                        + ("AND m.session_id = ? " if session_id else "")
                        + "ORDER BY m.timestamp DESC LIMIT ?"
                    )
                    params = (
                        (active_fts_expr, session_id, sql_cap)
                        if session_id
                        else (active_fts_expr, sql_cap)
                    )
                if sql:
                    try:
                        cur = conn.execute(sql, params)
                        while True:
                            batch = cur.fetchmany(128) if hasattr(cur, "fetchmany") else cur.fetchall()
                            if not batch:
                                break
                            for row in batch:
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
                            if not hasattr(cur, "fetchmany"):
                                break
                    except Exception:
                        _log.debug("search index FTS query failed", exc_info=True)

            # Fallback inside DB for pure regex queries without token literals,
            # punctuation-only queries, or mid-word Latin substrings (e.g. "banji"
            # in "doubanjiang") when FTS returned no hits — pushing required
            # substring predicates into SQLite/Postgres and streaming cursor batches
            # rather than materializing the whole table via .fetchall().
            if not hits:
                where_clauses: list[str] = []
                scan_args: list[Any] = []
                substr_fn = (
                    "POSITION(? IN lower(content)) > 0"
                    if self._rel is not None
                    else "instr(lower(content), ?) > 0"
                )
                if is_regex:
                    for sub in regex_substrings:
                        where_clauses.append(substr_fn)
                        scan_args.append(sub.lower())
                else:
                    where_clauses.append(substr_fn)
                    scan_args.append(q.lower())
                if session_id:
                    where_clauses.append("session_id = ?")
                    scan_args.append(session_id)
                where_sql = ("WHERE " + " AND ".join(where_clauses) + " ") if where_clauses else ""
                use_limit = not is_regex or bool(regex_substrings)
                limit_sql = "LIMIT ?" if use_limit else ""
                if use_limit:
                    scan_args.append(sql_cap)
                sql_scan = (
                    "SELECT session_id, message_id, role, timestamp, content "
                    "FROM messages_meta "
                    + where_sql
                    + "ORDER BY timestamp DESC"
                    + (f" {limit_sql}" if limit_sql else "")
                )
                try:
                    cur = conn.execute(sql_scan, tuple(scan_args))
                    while True:
                        batch = cur.fetchmany(128) if hasattr(cur, "fetchmany") else cur.fetchall()
                        if not batch:
                            break
                        for row in batch:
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
                        if len(hits) >= limit or not hasattr(cur, "fetchmany"):
                            break
                except Exception:
                    _log.debug("search index fallback scan failed", exc_info=True)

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
