"""The conversation index: a SQLite database derived from the session logs.

Each conversation's append-only log (``files/session_log.py``) is the truth.
This database mirrors what lists and pages need from the logs, so a read is
an indexed range query instead of a fold of a whole log. It is rebuildable:
deleting the file loses nothing, and a damaged file is moved aside and built
again from the logs (``open_index``).

Design: ``docs/reference/design/runtime/operations/worker-processes.html``,
"The log and its index". Modelled on Codex's state database (rollout files
are the truth, a rebuildable SQLite database mirrors their metadata, with a
backfill watermark) and TDLib's message database (one indexed range query by
(dialog, message id), batched commits).

Tables:

* ``conversations``: one row per conversation, with the fields the sidebar
  list reads and its sort keys (``updated_at``, ``id``) for keyset pages.
* ``records``: one row per log record that touches a node, keyed by
  ``(conversation_id, seq)``; ``seq`` is the record's position in the
  conversation's index, assigned in the order the writer sees records. It
  names the log file and byte range the record occupies, so a page reads only
  its own lines.
* ``log_watermarks``: per log file, the byte size indexed so far, its
  modification time, file id and the 32 bytes before the indexed size (the
  same tail check the fold checkpoints use), so a catch-up reads only what was
  appended and a rewritten file is indexed again from the start.

Only the standard library is imported here: the Worker imports this module
on its start path (``tests/contracts/core/test_startup_boundary.py``).
"""
from __future__ import annotations

import logging
import os
import queue
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

_log = logging.getLogger(__name__)

INDEX_FILENAME = "conversation-index.sqlite"
SCHEMA_VERSION = 1
#: A batch is committed after this many writes ...
BATCH_WRITES = 256
#: ... or this long after its first write, whichever comes first.
BATCH_SECONDS = 0.005
PREVIEW_CHARS = 200
TAIL_BYTES = 32

#: Statements that bring a database from version ``n - 1`` to ``n``.
MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        """
        CREATE TABLE conversations (
            id TEXT PRIMARY KEY,
            project_id TEXT,
            title TEXT NOT NULL DEFAULT '',
            preview TEXT NOT NULL DEFAULT '',
            agent_id TEXT,
            source TEXT,
            origin TEXT,
            channel TEXT,
            account_id TEXT,
            peer_id TEXT,
            peer_display TEXT,
            harness TEXT,
            model_override TEXT,
            created_at REAL NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0,
            sort_at REAL NOT NULL DEFAULT 0,
            sort_since REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'idle',
            grp TEXT NOT NULL DEFAULT '',
            pinned INTEGER NOT NULL DEFAULT 0,
            archived INTEGER NOT NULL DEFAULT 0,
            unread INTEGER NOT NULL DEFAULT 0,
            head_id TEXT,
            last_seq INTEGER NOT NULL DEFAULT 0,
            node_count INTEGER NOT NULL DEFAULT 0,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0
        )
        """,
        "CREATE INDEX conversations_by_activity ON conversations (archived, updated_at DESC, id DESC)",
        "CREATE INDEX conversations_by_project ON conversations (project_id, updated_at DESC, id DESC)",
        """
        CREATE TABLE records (
            conversation_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            log TEXT NOT NULL,
            offset INTEGER NOT NULL,
            length INTEGER NOT NULL,
            ts INTEGER NOT NULL,
            kind TEXT NOT NULL,
            node_id TEXT,
            role TEXT,
            predecessor TEXT,
            caller TEXT,
            text_chars INTEGER NOT NULL DEFAULT 0,
            preview TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (conversation_id, seq)
        ) WITHOUT ROWID
        """,
        "CREATE INDEX records_by_node ON records (conversation_id, node_id, seq)",
        """
        CREATE TABLE log_watermarks (
            conversation_id TEXT NOT NULL,
            log TEXT NOT NULL,
            path TEXT NOT NULL,
            indexed_size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            file_id INTEGER NOT NULL,
            tail TEXT NOT NULL,
            PRIMARY KEY (conversation_id, log)
        ) WITHOUT ROWID
        """,
    ),
}

#: Meta fields copied to ``conversations`` columns as they are.
_META_COLUMNS = {
    "title": "title", "agent_id": "agent_id", "source": "source", "channel": "channel",
    "account_id": "account_id", "peer_id": "peer_id", "peer_display": "peer_display",
    "harness": "harness", "model_override": "model_override", "project_id": "project_id",
    "head_id": "head_id", "status": "status", "group": "grp",
}
_META_TIMES = ("created_at", "updated_at", "sort_at", "sort_since")
_META_FLAGS = ("pinned", "archived", "unread")
_NODE_RECORDS = {"node.put", "node.patch", "node.stream", "node.delete"}


class IndexDamaged(Exception):
    """The database file cannot be used and was moved aside."""


# Opening


def _schema_version(connection: sqlite3.Connection) -> int:
    return int(connection.execute("PRAGMA user_version").fetchone()[0])


def migrate(connection: sqlite3.Connection) -> int:
    """Bring the schema to ``SCHEMA_VERSION``; the version it now has."""
    version = _schema_version(connection)
    if version > SCHEMA_VERSION:
        raise IndexDamaged(f"schema version {version} is newer than {SCHEMA_VERSION}")
    for target in range(version + 1, SCHEMA_VERSION + 1):
        with connection:
            for statement in MIGRATIONS[target]:
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version = {target}")
    return _schema_version(connection)


def _configure(connection: sqlite3.Connection) -> None:
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = NORMAL")
    connection.execute("PRAGMA busy_timeout = 5000")


def move_aside(path: Path) -> Optional[Path]:
    """Rename a damaged database and its WAL files; the new name, or None when absent."""
    if not path.exists():
        return None
    # Move to a fresh quarantine name. Two repairs in the same second
    # must preserve both damaged databases and their respective sidecars.
    target = path.with_name(f"{path.name}.damaged-{time.time_ns()}-{os.urandom(16).hex()}")
    for suffix in ("", "-wal", "-shm"):
        source = Path(f"{path}{suffix}")
        if source.exists():
            source.rename(Path(f"{target}{suffix}"))
    _log.warning("conversation index %s is damaged; moved to %s and rebuilt from the logs", path, target)
    return target


def open_index(path: Path) -> sqlite3.Connection:
    """The writer connection, schema current. A file that fails its integrity
    check or has a newer schema is moved aside and a new one created; the
    caller then indexes the logs again (``catch_up``)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in (0, 1):
        connection = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        try:
            _configure(connection)
            if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("quick_check failed")
            migrate(connection)
            return connection
        except (sqlite3.DatabaseError, IndexDamaged):
            connection.close()
            if attempt:
                raise
            move_aside(path)
    raise AssertionError("unreachable")


def open_reader(path: Path) -> sqlite3.Connection:
    """A read-only connection; readers never block the writer in WAL mode."""
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, check_same_thread=False)
    connection.execute("PRAGMA busy_timeout = 5000")
    connection.row_factory = sqlite3.Row
    return connection


# Rows derived from records


@dataclass(frozen=True)
class LoggedRecord:
    """One decoded log line and where it sits."""

    conversation_id: str
    log: str
    offset: int
    length: int
    record: dict


def _preview(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    return " ".join(text.split())[:PREVIEW_CHARS]


def _node_fields(record: dict) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str], str]:
    """``(node id, role, predecessor, caller, text)`` a node record names."""
    kind = record.get("type")
    data = record.get("data") or {}
    if kind == "node.put":
        payload = data.get("payload") or {}
        text = payload.get("output") if isinstance(payload.get("output"), str) else ""
        return (payload.get("id"), payload.get("role"), payload.get("predecessor"),
                payload.get("caller"), text)
    if kind == "node.patch":
        if "batch" in data:
            # One physical record owns one byte range, as for node.delete.
            ids = ",".join(str(patch["id"]) for patch in data["batch"])
            return ids or None, None, None, None, ""
        fields = data.get("set") or {}
        text = fields.get("output") if isinstance(fields.get("output"), str) else ""
        return data.get("id"), None, fields.get("predecessor"), fields.get("caller"), text
    if kind == "node.stream":
        text = data.get("output") if isinstance(data.get("output"), str) else str(data.get("output_tail") or "")
        return data.get("id"), None, None, None, text
    ids = data.get("ids") or []
    return (",".join(str(node_id) for node_id in ids) or None), None, None, None, ""


def _meta_changes(record: dict) -> dict[str, Any]:
    """The ``conversations`` columns a ``meta.patch`` sets (unset fields go to their default)."""
    data = record.get("data") or {}
    changes: dict[str, Any] = {}
    for key, value in (data.get("set") or {}).items():
        changes.update(_meta_column(key, value))
    for key in data.get("unset") or ():
        changes.update(_meta_column(key, None))
    return changes


def _meta_column(key: str, value: Any) -> dict[str, Any]:
    if key in _META_COLUMNS:
        column = _META_COLUMNS[key]
        if column in ("title", "grp"):
            return {column: value if isinstance(value, str) else ""}
        if column == "status":
            # A running status never survives a restart (``IndexOperations._shown``).
            return {column: "idle" if value in (None, "running") else str(value)}
        return {column: None if value is None else str(value)}
    if key in _META_TIMES:
        return {key: float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0}
    if key in _META_FLAGS:
        return {key: 1 if value else 0}
    if key == "imported_from":
        return {"origin": (value.get("agent") or None) if isinstance(value, dict) else None}
    return {}


class IndexBatch:
    """The rows one group of log records adds, applied in one transaction."""

    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection
        self._next_seq: dict[str, int] = {}

    def _seq(self, conversation_id: str) -> int:
        current = self._next_seq.get(conversation_id)
        if current is None:
            row = self.connection.execute(
                "SELECT last_seq FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
            current = int(row[0]) if row else 0
        current += 1
        self._next_seq[conversation_id] = current
        return current

    def _ensure_conversation(self, conversation_id: str) -> None:
        self.connection.execute("INSERT OR IGNORE INTO conversations (id) VALUES (?)", (conversation_id,))

    def apply(self, item: LoggedRecord) -> None:
        record = item.record
        kind = record.get("type")
        conversation_id = item.conversation_id
        if kind == "meta.patch":
            self._ensure_conversation(conversation_id)
            changes = _meta_changes(record)
            if changes:
                assignments = ", ".join(f"{column} = ?" for column in changes)
                self.connection.execute(f"UPDATE conversations SET {assignments} WHERE id = ?",
                                        (*changes.values(), conversation_id))
            return
        if kind not in _NODE_RECORDS:
            return
        self._ensure_conversation(conversation_id)
        node_id, role, predecessor, caller, text = _node_fields(record)
        seq = self._seq(conversation_id)
        self.connection.execute(
            "INSERT OR REPLACE INTO records (conversation_id, seq, log, offset, length, ts, kind, node_id, role,"
            " predecessor, caller, text_chars, preview) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (conversation_id, seq, item.log, item.offset, item.length, int(record.get("ts") or 0), kind,
             node_id, role, predecessor, caller, len(text), _preview(text)))
        updates = ["last_seq = ?"]
        values: list[Any] = [seq]
        if kind == "node.put":
            updates.append("node_count = node_count + 1")
            payload = (record.get("data") or {}).get("payload") or {}
            if role == "user" and text and not payload.get("display") == "runtime":
                updates.append("preview = ?")
                values.append(_preview(text))
            usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
            for column, key in (("input_tokens", "input_tokens"), ("output_tokens", "output_tokens")):
                amount = usage.get(key)
                if isinstance(amount, int) and not isinstance(amount, bool):
                    updates.append(f"{column} = {column} + ?")
                    values.append(amount)
        self.connection.execute(f"UPDATE conversations SET {', '.join(updates)} WHERE id = ?",
                                (*values, conversation_id))

    def watermark(self, conversation_id: str, log: str, path: Path, indexed_size: int) -> None:
        """Record how far ``path`` is indexed, with its identity and the bytes before that point."""
        try:
            info = os.stat(path)
            with open(path, "rb") as handle:
                handle.seek(max(0, indexed_size - TAIL_BYTES))
                tail = handle.read(min(indexed_size, TAIL_BYTES)).hex()
        except OSError:
            return
        self.connection.execute(
            "INSERT OR REPLACE INTO log_watermarks (conversation_id, log, path, indexed_size, mtime_ns, file_id, tail)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (conversation_id, log, str(path), indexed_size, info.st_mtime_ns, info.st_ino, tail))

    def forget(self, conversation_id: str) -> None:
        for table, column in (("records", "conversation_id"), ("log_watermarks", "conversation_id"),
                              ("conversations", "id")):
            self.connection.execute(f"DELETE FROM {table} WHERE {column} = ?", (conversation_id,))
        self._next_seq.pop(conversation_id, None)


def apply_records(connection: sqlite3.Connection, items: Iterable[LoggedRecord]) -> int:
    """Apply ``items`` in one transaction; how many were applied."""
    count = 0
    with connection:
        batch = IndexBatch(connection)
        for item in items:
            batch.apply(item)
            count += 1
    return count


# The writer


class IndexWriter:
    """The one writer connection, fed by the process that appends the logs.

    ``submit`` only enqueues. A thread applies what is queued in one
    transaction, committed after ``BATCH_WRITES`` writes or ``BATCH_SECONDS``
    after the first, as TDLib batches its database writes. Readers use their
    own connections (``open_reader``).
    """

    def __init__(self, path: Path, *, batch_writes: int = BATCH_WRITES, batch_seconds: float = BATCH_SECONDS):
        self.path = path
        self.batch_writes = batch_writes
        self.batch_seconds = batch_seconds
        self._queue: "queue.Queue[Optional[LoggedRecord]]" = queue.Queue()
        self._connection = open_index(path)
        self._idle = threading.Condition()
        self._pending = 0
        self._thread = threading.Thread(target=self._run, name="openprogram-conversation-index", daemon=True)
        self._thread.start()

    def submit(self, item: LoggedRecord) -> None:
        with self._idle:
            self._pending += 1
        self._queue.put(item)

    def flush(self, timeout: float = 10.0) -> bool:
        """Wait until everything submitted so far is committed."""
        deadline = time.monotonic() + timeout
        with self._idle:
            while self._pending:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._idle.wait(left)
        return True

    def close(self) -> None:
        self._queue.put(None)
        self._thread.join(10)
        self._connection.close()

    def _run(self) -> None:
        while True:
            first = self._queue.get()
            if first is None:
                return
            items = [first]
            deadline = time.monotonic() + self.batch_seconds
            stop = False
            while len(items) < self.batch_writes:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                try:
                    item = self._queue.get(timeout=left)
                except queue.Empty:
                    break
                if item is None:
                    stop = True
                    break
                items.append(item)
            try:
                apply_records(self._connection, items)
            except sqlite3.Error:
                _log.warning("conversation index batch of %d records not written; catch-up indexes them",
                             len(items), exc_info=True)
            with self._idle:
                self._pending -= len(items)
                self._idle.notify_all()
            if stop:
                return
