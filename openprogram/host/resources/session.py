"""Session-attributed resource uses reported by integrations, not host discovery."""
from __future__ import annotations

from contextlib import contextmanager
import logging
import os
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit, urlunsplit
import uuid

from openprogram.host.processes.store import process_identity


def display_target(value: str) -> str:
    """Resource identity only: do not persist URL credentials or bearer parameters."""
    value = str(value or "")
    if "://" in value:
        try:
            url = urlsplit(value)
            host = url.hostname or ""
            if ":" in host:
                host = f"[{host}]"
            if url.port:
                host += f":{url.port}"
            value = urlunsplit((url.scheme, host, url.path, "", ""))
        except ValueError:
            value = ""
    return value[:1024]


class ResourceUseStore:
    def __init__(self, path: str | Path | None = None, *, relational=None):
        from openprogram.state.relational import (
            SchemaMigration,
            configured_relational_dialect,
            open_relational_store,
        )

        if path is None:
            from openprogram.state.paths import get_state_dir
            path = get_state_dir() / "session-resources.db"
        self.path = Path(path)
        if relational is None and configured_relational_dialect() == "postgres":
            relational = open_relational_store("session_resources", self.path)
        self._rel = relational
        if self._rel is not None:
            self._rel.apply_migrations(
                "session_resources",
                [
                    SchemaMigration(
                        version=1,
                        description="create resource_uses table",
                        sql_sqlite="""
                            CREATE TABLE IF NOT EXISTS resource_uses (
                                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, execution_id TEXT,
                                kind TEXT NOT NULL, title TEXT NOT NULL, target TEXT NOT NULL,
                                started_at REAL NOT NULL, owner_pid INTEGER NOT NULL,
                                owner_identity TEXT NOT NULL
                            );
                            CREATE INDEX IF NOT EXISTS resource_session ON resource_uses(session_id);
                        """,
                        sql_postgres="""
                            CREATE TABLE IF NOT EXISTS resource_uses (
                                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, execution_id TEXT,
                                kind TEXT NOT NULL, title TEXT NOT NULL, target TEXT NOT NULL,
                                started_at DOUBLE PRECISION NOT NULL, owner_pid BIGINT NOT NULL,
                                owner_identity TEXT NOT NULL
                            );
                            CREATE INDEX IF NOT EXISTS resource_session ON resource_uses(session_id);
                        """,
                    )
                ],
            )
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS resource_uses (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, execution_id TEXT,
                kind TEXT NOT NULL, title TEXT NOT NULL, target TEXT NOT NULL,
                started_at REAL NOT NULL, owner_pid INTEGER NOT NULL,
                owner_identity TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS resource_session ON resource_uses(session_id)")
            # Browser Page descriptors share this file; BrowserResourceStore owns their schema.
        if os.name == "posix":
            self.path.chmod(0o600)

    @contextmanager
    def connect(self):
        if self._rel is not None:
            with self._rel.transaction():
                yield self._rel
            return
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA busy_timeout=15000")
            with db:
                yield db
        finally:
            db.close()

    def add(self, session_id, execution_id, kind, title, target):
        identity = process_identity(os.getpid())
        if not identity:
            raise RuntimeError("resource owner identity unavailable")
        record_id = uuid.uuid4().hex
        with self.connect() as db:
            db.execute("INSERT INTO resource_uses VALUES (?,?,?,?,?,?,?,?,?)", (
                record_id, session_id, execution_id, str(kind)[:64], str(title)[:160],
                display_target(target), time.time(), os.getpid(), identity,
            ))
        _changed(session_id, execution_id)
        return record_id

    def remove(self, record_id):
        with self.connect() as db:
            row = db.execute("SELECT session_id, execution_id FROM resource_uses WHERE id=?",
                             (record_id,)).fetchone()
            db.execute("DELETE FROM resource_uses WHERE id=?", (record_id,))
        if row is not None:
            _changed(row["session_id"], row["execution_id"])

    def list(self, session_id, execution_ids=()):
        ids = tuple(execution_ids)
        suffix = " OR execution_id IN (" + ",".join("?" for _ in ids) + ")" if ids else ""
        with self.connect() as db:
            rows = db.execute("SELECT * FROM resource_uses WHERE session_id=?" + suffix +
                              " ORDER BY started_at DESC", (session_id, *ids)).fetchall()
        from openprogram.host._platform.processes import process_started_as

        owners = {}
        result = []
        stale: list[tuple[str, str, str | None]] = []
        for row in rows:
            owner = (row["owner_pid"], row["owner_identity"])
            if owner not in owners:
                owners[owner] = process_started_as(*owner, process_identity)
            if owners[owner] is False:
                stale.append((row["id"], row["session_id"], row["execution_id"]))
                continue
            result.append({key: row[key] for key in (
                "id", "session_id", "execution_id", "kind", "title", "target", "started_at",
            )})
        if stale:
            stale_ids = [item[0] for item in stale]
            placeholders = ",".join("?" for _ in stale_ids)
            with self.connect() as db:
                db.execute(f"DELETE FROM resource_uses WHERE id IN ({placeholders})", stale_ids)
            for sid, eid in {(item[1], item[2]) for item in stale}:
                _changed(sid, eid)
        return result


def _changed(session_id, execution_id) -> None:
    """Tell the windows showing the conversation this use belongs to."""
    try:
        from openprogram.host.resources import conversation_changes
        conversation_changes.changed_for_execution(execution_id, session_id)
    except Exception as exc:  # noqa: BLE001 - the list is read again when next shown
        logging.getLogger(__name__).debug("Resource change not announced: %s", type(exc).__name__)


@contextmanager
def resource_use(kind: str, title: str, target: str = "", *, store=None):
    """Report use of a complete software object or machine with trusted attribution.

    ``kind`` is what the reporter says it is (``desktop``, ``machine``);
    ``target`` is the display identity of what it operates (an application,
    an address), stripped of credentials. Identify the actual application or machine.
    Commands, scripts, processes, files and execution output belong in Activity.
    Leaving the context releases the use record, never the external resource.
    Integrations retain their existing control and teardown responsibilities.
    """
    from openprogram.state.facts.execution import current_session_id
    if not current_session_id():
        yield
        return
    record_id = None
    try:
        from openprogram.host.processes import current_owner
        session_id, execution_id, _ = current_owner()
        store = store or ResourceUseStore()
        record_id = store.add(session_id, execution_id, kind, title, target)
    except Exception as exc:
        # Display tracking must not change the backend's execution contract.
        logging.getLogger(__name__).warning("Resource tracking unavailable: %s", type(exc).__name__)
    try:
        yield
    finally:
        if record_id:
            try:
                store.remove(record_id)
            except Exception as exc:
                logging.getLogger(__name__).warning("Resource release unavailable: %s", type(exc).__name__)
