"""SQLite FTS5 index of the messages of every conversation, for search.

* Each ``SessionStore`` root has one ``search_index.sqlite`` (WAL mode, external-content
  FTS5 tables that SQLite triggers keep). It is derived from the logs and can be deleted.
* It is written by whoever brings it up to date (``index_refresh``): the Utility host for
  a Worker, the process itself when there is none. A conversation is due when the cheap
  file fingerprint its rows were written from differs. Only changed messages are written.
* CJK text is split into characters, so substrings of Chinese, Japanese and Korean text hit
  the FTS5 B-tree directly. A query no token matches is looked for inside words of user and
  assistant text through a trigram index; tool output is found by whole tokens and their
  beginnings only. Shorter queries and regexes without literals scan user and assistant
  text, for a bounded time.
* A query reads on a read-only connection of its own, never waits for a conversation being
  indexed, and stops when its caller no longer wants the answer. Without an index file, or
  with one of another version, it finds nothing; ``unindexed`` says what is missing.
"""
from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Callable, Collection, Iterable, Iterator, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from ..session_store import SessionStore

_log = logging.getLogger(__name__)

_SCHEMA_VERSION = "2"
# The trigram tokenizer came with SQLite 3.34; without it substrings are scanned for.
_HAS_TRIGRAM = sqlite3.sqlite_version_info >= (3, 34)
_TRIGRAM_LENGTH = 3
# How long a query may read text that no index narrows down; what it found by then is the answer.
_SCAN_SECONDS = 3.0
# How long a read waits for the file while SQLite recovers or converts it.
_READ_WAIT_SECONDS = 0.2
# How long a writer waits for another process that writes the file.
_WRITE_WAIT_SECONDS = 15.0
# SQLite virtual machine steps between two looks at whether a query was cancelled.
_PROGRESS_STEPS = 5000
_INDEX_FILENAME = "search_index.sqlite"
_TOOL_ROLE = "tool"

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


_DROP_SQL = """
DROP TABLE IF EXISTS conversation_trigrams;
DROP TABLE IF EXISTS messages_fts;
DROP TABLE IF EXISTS messages_meta;
DROP TABLE IF EXISTS indexed_sessions;
DROP TABLE IF EXISTS index_meta;
"""
# What a row was written from (``_digest``); rows of version 1 have none and
# are written again the next time their session is indexed.
_ADD_DIGEST_SQL = "ALTER TABLE messages_meta ADD COLUMN digest TEXT NOT NULL DEFAULT '';"
_TABLES_SQL = """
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
    digest TEXT NOT NULL DEFAULT '',
    UNIQUE(session_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages_meta(session_id);
CREATE INDEX IF NOT EXISTS idx_messages_digest ON messages_meta(session_id, message_id, digest);
CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages_meta(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages_meta(timestamp DESC) WHERE role <> 'tool';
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
# Substrings of what people and assistants wrote. Tool output is left out: it
# is over nine tenths of the text and would triple the file. Rows are only
# inserted and deleted, never updated, so there is no update trigger.
_TRIGRAM_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS conversation_trigrams USING fts5(
    content,
    content='messages_meta',
    content_rowid='rowid',
    tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS conversation_trigrams_ai AFTER INSERT ON messages_meta WHEN new.role <> 'tool' BEGIN
    INSERT INTO conversation_trigrams(rowid, content) VALUES (new.rowid, new.content);
END;
CREATE TRIGGER IF NOT EXISTS conversation_trigrams_ad AFTER DELETE ON messages_meta WHEN old.role <> 'tool' BEGIN
    INSERT INTO conversation_trigrams(conversation_trigrams, rowid, content) VALUES ('delete', old.rowid, old.content);
END;
"""
_FILL_TRIGRAMS_SQL = """
INSERT INTO conversation_trigrams(rowid, content) SELECT rowid, content FROM messages_meta WHERE role <> 'tool';
"""


_OBJECTS_OF_1 = frozenset({
    "index_meta", "indexed_sessions", "messages_meta", "messages_fts",
    "messages_meta_ai", "messages_meta_ad", "messages_meta_au",
})
_OBJECTS = _OBJECTS_OF_1 | (frozenset({
    "conversation_trigrams", "conversation_trigrams_ai", "conversation_trigrams_ad",
}) if _HAS_TRIGRAM else frozenset())


def _statements(script: str) -> Iterator[str]:
    """The statements of ``script``: ``executescript`` would commit the open transaction."""
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            yield statement
            statement = ""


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


Cancelled = Callable[[], bool]
SessionFilter = Callable[[str], Optional[dict[str, Any]]]


def session_filter(
    store: "SessionStore",
    *,
    agent_id: Optional[str] = None,
    session_ids: Optional[Collection[str]] = None,
    include_archived: bool = True,
) -> SessionFilter:
    """``accept(session_id)``: the session's registry row, or None when a search leaves it out.

    A deleted session has no row, so its messages are never found, also while the index
    still holds them.
    """
    allowed = None if session_ids is None else frozenset(session_ids)
    known: dict[str, Optional[dict[str, Any]]] = {}

    def accept(session_id: str) -> Optional[dict[str, Any]]:
        if session_id not in known:
            row = None
            if allowed is None or session_id in allowed:
                row = store.listed_session(session_id)
                if row is not None and (
                        (agent_id is not None and row.get("agent_id") != agent_id)
                        or (not include_archived and row.get("archived"))):
                    row = None
            known[session_id] = row
        return known[session_id]

    return accept


def _digest(role: str, timestamp: float, text: str) -> str:
    """What an indexed row was written from, to tell whether its message changed."""
    head = f"{role}\0{timestamp!r}\0".encode("utf-8", "replace")
    return hashlib.blake2b(head + text.encode("utf-8", "replace"), digest_size=16).hexdigest()


def session_fingerprint(store: "SessionStore", session_id: str) -> str:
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


def is_corruption(err: BaseException) -> bool:
    """Whether the index file is damaged. A busy, full or unreadable disk says
    nothing about the file and never lets it be deleted."""
    code = getattr(err, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)
    msg = str(err).lower()
    return any(tok in msg for tok in (
        "malformed", "not a database", "corrupt", "file is encrypted",
        "database disk image",
    ))


def _file_id(path: Path) -> Optional[tuple[int, int]]:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_dev, info.st_ino


class SearchIndexUnavailable(RuntimeError):
    """The index file cannot be opened for writing now."""


class SessionSearchIndex:
    """Thread-safe incremental FTS5 / Postgres tsvector search index for one ``SessionStore``."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._conn: Optional[Any] = None
        self._ephemeral_conn: Optional[sqlite3.Connection] = None
        self._rel: Optional[Any] = None
        #: Which file ``_conn`` has open: one deleted meanwhile still takes writes.
        self._opened_file: Optional[tuple[int, int]] = None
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
                [SchemaMigration(version=1, description="postgres session search index", sql_sqlite=pg_ddl, sql_postgres=pg_ddl),
                 SchemaMigration(version=2, description="digest of each indexed message",
                                 sql_sqlite=_ADD_DIGEST_SQL, sql_postgres=_ADD_DIGEST_SQL)],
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
        self._opened_file = _file_id(self.db_path)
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
        for attempt in range(2):
            conn: Optional[sqlite3.Connection] = None
            try:
                conn = sqlite3.connect(
                    str(self.db_path),
                    timeout=_WRITE_WAIT_SECONDS,
                    check_same_thread=False,
                )
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA temp_store=MEMORY")
                self._ensure_schema(conn)
                return conn, False
            except sqlite3.DatabaseError as exc:
                if conn is not None:
                    with contextlib.suppress(sqlite3.Error):
                        conn.close()
                if attempt == 0 and is_corruption(exc):
                    self._unlink_db_files()
                    # On Windows another process may keep the damaged file open.
                    if not self.db_path.exists():
                        continue
                _log.warning("search index %s cannot be opened (%s); using temporary in-memory fallback",
                             self.db_path, exc)
                return self._open_memory_fallback(), True
        return self._open_memory_fallback(), True

    def _unlink_db_files(self) -> None:
        try:
            self.db_path.unlink(missing_ok=True)
        except OSError:
            return  # The file still owns its WAL and shared memory.
        for suffix in ("-wal", "-shm"):
            with contextlib.suppress(OSError):
                Path(f"{self.db_path}{suffix}").unlink(missing_ok=True)

    @staticmethod
    def _schema_version(conn: sqlite3.Connection) -> Optional[str]:
        """The version of the tables, "" when one of them or a trigger is missing, None without any."""
        objects = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        if not objects & _OBJECTS:
            return None
        row = None
        if "index_meta" in objects:
            row = conn.execute("SELECT value FROM index_meta WHERE key='schema_version'").fetchone()
        version = "" if row is None else row[0]
        needed = _OBJECTS if version != "1" else _OBJECTS_OF_1
        return version if needed <= objects else ""

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        # Only a file that needs it is written: one that is ready opens while
        # another process writes.
        if self._schema_version(conn) == _SCHEMA_VERSION:
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Read again: another process may have made the tables, and filled
            # them, while this one waited for the lock.
            found = self._schema_version(conn)
            if found != _SCHEMA_VERSION:
                # What version 1 lacked is added in place, because reading every log
                # again takes minutes. Of incomplete tables nothing is kept: the
                # fingerprints would vouch for rows that are gone.
                reset = found not in (None, "1")
                for script in (
                    _DROP_SQL if reset else _ADD_DIGEST_SQL if found == "1" else "",
                    _TABLES_SQL,
                    _TRIGRAM_SQL if _HAS_TRIGRAM else "",
                    _FILL_TRIGRAMS_SQL if _HAS_TRIGRAM and found == "1" else "",
                    f"INSERT OR REPLACE INTO index_meta(key, value) VALUES ('schema_version', '{_SCHEMA_VERSION}');",
                ):
                    for statement in _statements(script):
                        conn.execute(statement)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    def close(self) -> None:
        with self._lock:
            self._close_connections()

    def _close_connections(self) -> None:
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

    def prepare(self) -> None:
        """Create the index, or convert an earlier version's."""
        with self._lock:
            self._connect()

    def open_file(self) -> None:
        """Open the index file for writing, a new one when it is gone.

        Raises ``SearchIndexUnavailable`` when it cannot be opened now: rows kept in memory
        instead are no use to the process that asks."""
        with self._lock:
            if self._conn is not None and self._rel is None and _file_id(self.db_path) != self._opened_file:
                self._close_connections()  # Deleted, or replaced, while it was open.
            self._connect()
            if self._conn is None:
                self._close_connections()
                raise SearchIndexUnavailable(f"{self.db_path} cannot be opened")

    def discard(self) -> None:
        """Delete a damaged index file; the next open makes a new one."""
        with self._lock:
            if self._rel is None:
                self._close_connections()
                self._unlink_db_files()

    def delete_sessions(self, session_ids: Collection[str]) -> None:
        if session_ids:
            with self._lock:
                self._delete_sessions_locked(self._connect(), list(session_ids))

    def _reindex_one(
        self,
        store: "SessionStore",
        session_id: str,
        *,
        visible_extractor: Callable[["SessionStore", str], list[dict[str, Any]]],
    ) -> None:
        """Write the session's rows again where they differ from its messages."""
        fp = session_fingerprint(store, session_id)
        if not fp:
            self.delete_sessions([session_id])
            return

        # Read through without bloating SessionStore's LRU RAM cache.
        with store.passing_through(session_id):
            rows = visible_extractor(store, session_id)

        records: dict[str, tuple[str, float, str, str]] = {}
        for i, r in enumerate(rows):
            if i and (i & 31) == 0:
                time.sleep(0)
            mid = str(r.get("id") or "")
            txt = r.get("_search_text") or ""
            if not mid or not txt or mid in records:
                continue
            role, ts = str(r.get("role") or ""), _time_of(r.get("timestamp"))
            records[mid] = (role, ts, txt, _digest(role, ts, txt))

        now = time.time()
        with self._lock:
            conn = self._connect()
            with self._tx(conn):
                # Only what changed is written: a long run changes a few rows
                # of thousands between two searches. A message a merge, a
                # rewind or a check-in hid is no longer among ``records``.
                stored = {row[0]: row[1] for row in conn.execute(
                    "SELECT message_id, digest FROM messages_meta WHERE session_id = ?", (session_id,)).fetchall()}
                outdated = [mid for mid, digest in stored.items()
                            if mid not in records or records[mid][3] != digest]
                for mid in outdated:
                    conn.execute(
                        "DELETE FROM messages_meta WHERE session_id = ? AND message_id = ?", (session_id, mid))
                fresh = [(session_id, mid, role, ts, txt, tokenize_for_fts(txt), digest)
                         for mid, (role, ts, txt, digest) in records.items() if stored.get(mid) != digest]
                if fresh:
                    conn.executemany(
                        """
                        INSERT INTO messages_meta(
                            session_id, message_id, role, timestamp, content, tokens, digest
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        fresh,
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

    def fingerprints(self) -> dict[str, str]:
        """What the rows of each indexed session were written from; none when the index
        cannot be read."""
        try:
            with self._reading() as conn:
                return {} if conn is None else {
                    row[0]: row[1]
                    for row in conn.execute("SELECT session_id, fingerprint FROM indexed_sessions").fetchall()}
        except sqlite3.Error:
            _log.debug("search index cannot be read", exc_info=True)
            return {}

    def unindexed(self, listed: Iterable[dict[str, Any]]) -> list[str]:
        """Those of the ``listed`` sessions whose messages cannot be found yet, in their order."""
        indexed = self.fingerprints()
        return [str(row["id"]) for row in listed if row.get("id") and row["id"] not in indexed]

    def query_index(
        self,
        store: "SessionStore",
        query: str,
        *,
        session_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        session_ids: Optional[Collection[str]] = None,
        include_archived: bool = True,
        limit: int = 50,
        cancelled: Optional[Cancelled] = None,
    ) -> list[dict[str, Any]]:
        """The newest ``limit`` matching messages, shaped like SessionStore messages."""
        if limit <= 0:
            return []
        accept = session_filter(
            store, agent_id=agent_id, session_ids=session_ids, include_archived=include_archived)
        return self._query(query, accept, session_id=session_id, limit=limit, cancelled=cancelled)

    def query_sessions(
        self, query: str, accept: SessionFilter, *, cancelled: Optional[Cancelled] = None,
    ) -> list[dict[str, Any]]:
        """One hit for every matching session ``accept`` lets through, newest hit first.

        A session is represented by its newest matching user or assistant
        message; by tool output only when nothing else in it matches.
        """
        return self._query(query, accept, per_session=True, cancelled=cancelled)

    @contextlib.contextmanager
    def _reading(self, stop: Optional[Cancelled] = None):
        """A connection for one read, or None when there is no index to read.

        ``stop`` returning true interrupts the statement. The file is read on a read-only
        connection of its own, so a search waits neither for a session being indexed nor
        for another search, and never creates or converts the file. An in-memory index and
        Postgres have the one connection, under the lock.
        """
        if self._shares_connection():
            with self._lock:
                yield self._connect()
            return
        conn = self._open_to_read()
        try:
            if conn is not None and stop is not None:
                conn.set_progress_handler(stop, _PROGRESS_STEPS)
            yield conn
        finally:
            if conn is not None:
                conn.close()

    def _shares_connection(self) -> bool:
        from openprogram.state.relational import configured_relational_dialect

        return self._ephemeral_conn is not None or configured_relational_dialect() == "postgres"

    def _open_to_read(self) -> Optional[sqlite3.Connection]:
        conn = None
        try:
            conn = sqlite3.connect(f"{self.db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=_READ_WAIT_SECONDS)
            if self._schema_version(conn) == _SCHEMA_VERSION:
                return conn
        except sqlite3.Error:
            pass  # No file, or a damaged one: the next refresh makes it.
        if conn is not None:
            conn.close()
        return None

    def _query(
        self,
        query: str,
        accept: SessionFilter,
        *,
        session_id: Optional[str] = None,
        limit: Optional[int] = None,
        per_session: bool = False,
        cancelled: Optional[Cancelled] = None,
    ) -> list[dict[str, Any]]:
        q = (query or "").strip()
        if not q:
            return []
        matcher = compile_matcher(q)
        is_regex = build_fts_query(q)[1]
        deadline = float("inf")

        def stop() -> bool:
            return time.monotonic() > deadline or (cancelled is not None and cancelled())

        hits: list[dict[str, Any]] = []
        with self._reading(stop) as conn:
            if conn is None:
                return []
            # The second source finds what token matching cannot: punctuation,
            # regexes without literals and mid-word substrings ("banji" in "doubanjiang").
            for source in (self._token_candidates, self._substring_candidates):
                if is_regex or source == self._substring_candidates:
                    # Many candidates may have to be read to find few matches.
                    deadline = time.monotonic() + _SCAN_SECONDS
                try:
                    rows = source(conn, q, session_id=session_id, per_session=per_session)
                    for hit in self._verified_hits(conn, rows, matcher, accept, per_session=per_session, stop=stop):
                        hits.append(hit)
                        if limit is not None and len(hits) >= limit:
                            break
                except Exception:
                    _log.debug("search index query failed", exc_info=True)
                if hits or (cancelled is not None and cancelled()):
                    break
        hits.sort(key=lambda node: (-_time_of(node.get("timestamp")), node["session_id"], node["id"]))
        return hits

    @staticmethod
    def _verified_hits(
        conn: Any,
        rows: Iterable[Any],
        matcher: re.Pattern[str],
        accept: SessionFilter,
        *,
        per_session: bool,
        stop: Cancelled,
    ) -> Iterator[dict[str, Any]]:
        """The candidates whose text really matches; only their text is read."""
        found: set[str] = set()
        for rowid, sid, mid, role, ts in rows:
            if per_session and sid in found:
                continue
            sess = accept(sid)
            if sess is None:
                continue
            if stop():
                return
            stored = conn.execute("SELECT content FROM messages_meta WHERE rowid = ?", (rowid,)).fetchone()
            if stored is None or not matcher.search(stored[0]):
                continue
            found.add(sid)
            yield {
                "id": mid,
                "session_id": sid,
                "role": role,
                "content": stored[0],
                "timestamp": ts,
                "session_title": sess.get("title") or "",
                "session_source": sess.get("source") or "",
                "session_agent_id": sess.get("agent_id") or "",
            }

    def _token_candidates(
        self, conn: Any, q: str, *, session_id: Optional[str], per_session: bool,
    ) -> Iterable[Any]:
        """Rows whose tokens match the query, or the literals of a regex."""
        fts_expr, is_regex = build_fts_query(q)
        substrings: list[str] = []
        if is_regex:
            fts_expr, substrings = extract_regex_fts_literals(q)
        elif fts_expr is not None:
            # The text matches only where the words stand next to each other.
            fts_expr = _fts_quote(tokenize_for_fts(q)) + "*"
        if fts_expr is None:
            return ()
        where = " AND m.session_id = ?" if session_id else ""
        args = (session_id,) if session_id else ()
        order = _candidate_order(per_session)
        if self._rel is None:
            return conn.execute(
                "SELECT m.rowid, m.session_id, m.message_id, m.role, m.timestamp "
                "FROM messages_fts f JOIN messages_meta m ON m.rowid = f.rowid "
                f"WHERE messages_fts MATCH ?{where} {order}",
                (fts_expr, *args),
            )
        if is_regex and not substrings:
            return ()
        source = " ".join(substrings) if is_regex else q
        return conn.execute(
            "SELECT m.rowid, m.session_id, m.message_id, m.role, m.timestamp FROM messages_meta m "
            f"WHERE to_tsvector('simple', m.tokens) @@ plainto_tsquery('simple', ?){where} {order}",
            (tokenize_for_fts(source) or source, *args),
        )

    def _substring_candidates(
        self, conn: Any, q: str, *, session_id: Optional[str], per_session: bool,
    ) -> Iterable[Any]:
        """User and assistant rows that contain the query, or the literals of a regex, anywhere."""
        is_regex = build_fts_query(q)[1]
        needles = extract_regex_fts_literals(q)[1] if is_regex else [q]
        indexed = [needle for needle in needles if len(needle) >= _TRIGRAM_LENGTH]
        columns = "SELECT m.rowid, m.session_id, m.message_id, m.role, m.timestamp FROM "
        if indexed and _HAS_TRIGRAM and self._rel is None:
            table = "conversation_trigrams t JOIN messages_meta m ON m.rowid = t.rowid "
            where = ["conversation_trigrams MATCH ?"]
            args = [" ".join(map(_fts_quote, indexed))]
        else:
            table = "messages_meta m "
            contains = ("POSITION(? IN lower(m.content)) > 0" if self._rel is not None
                        else "instr(lower(m.content), ?) > 0")
            where = ["m.role <> 'tool'", *[contains] * len(needles)]
            args = [needle.lower() for needle in needles]
        if session_id:
            where.append("m.session_id = ?")
            args.append(session_id)
        return conn.execute(
            f"{columns}{table}WHERE {' AND '.join(where)} {_candidate_order(per_session)}", tuple(args))


def _candidate_order(per_session: bool) -> str:
    """Newest first, messages of one time in a fixed order, so that pages do not
    overlap; when one row stands for a session, tool output after everything else."""
    tool_last = "(m.role = 'tool'), " if per_session else ""
    return f"ORDER BY {tool_last}m.timestamp DESC, m.session_id, m.message_id"
