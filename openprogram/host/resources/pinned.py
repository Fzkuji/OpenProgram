"""Resources a person added to a conversation by hand.

The other rows of a conversation's resources list are what its calls use
(:mod:`.session`) or the pages its browser holds; they come and go with the
processes that own them. A row here is one the person put there from the
Resources panel: a workbench (a JSON Canvas file) or another project file.
It stays until they remove it, across restarts, and is listed with the rest
(``GET /api/session/{id}/resources``, ``source: "pinned"``).

Rows name a file by its project and its path from the project root. The
path is checked for shape only (relative, no ``..``): opening it still goes
through the file routes and their project checks.
"""
from __future__ import annotations

from contextlib import contextmanager
import logging
import os
from pathlib import Path
import sqlite3
import time
import uuid

KINDS = frozenset({"workbench", "file"})
_MAX_PATH = 1024
_MAX_TITLE = 160
_MAX_ID = 128

_SCHEMA = """CREATE TABLE IF NOT EXISTS pinned_resources (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, kind TEXT NOT NULL,
    title TEXT NOT NULL, target TEXT NOT NULL, project_id TEXT NOT NULL,
    created_at {real} NOT NULL)"""
_INDEX = "CREATE INDEX IF NOT EXISTS pinned_session ON pinned_resources(session_id)"


class InvalidPinnedResource(ValueError):
    """The request names something that cannot be listed."""


def project_path(value: object) -> str:
    """A file path from the project root, or :class:`InvalidPinnedResource`."""
    if not isinstance(value, str):
        raise InvalidPinnedResource("target")
    path = value.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    parts = path.split("/")
    if (not path or len(path) > _MAX_PATH or path.startswith("/") or ":" in parts[0]
            or any(part in {"", ".", ".."} for part in parts) or "\x00" in path):
        raise InvalidPinnedResource("target")
    return path


def validate(kind: object, target: object, project_id: object, title: object = None) -> dict:
    if kind not in KINDS:
        raise InvalidPinnedResource("kind")
    path = project_path(target)
    if kind == "workbench" and not path.lower().endswith(".canvas"):
        raise InvalidPinnedResource("target")
    if not isinstance(project_id, str) or not project_id or len(project_id) > _MAX_ID:
        raise InvalidPinnedResource("project_id")
    name = title if isinstance(title, str) and title.strip() else path.rsplit("/", 1)[-1]
    return {"kind": kind, "target": path, "project_id": project_id, "title": name.strip()[:_MAX_TITLE]}


class PinnedResourceStore:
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
            relational = open_relational_store("pinned_resources", self.path)
        self._rel = relational
        if self._rel is not None:
            self._rel.apply_migrations("pinned_resources", [SchemaMigration(
                version=1,
                description="create pinned_resources table",
                sql_sqlite=_SCHEMA.format(real="REAL") + ";\n" + _INDEX + ";",
                sql_postgres=_SCHEMA.format(real="DOUBLE PRECISION") + ";\n" + _INDEX + ";",
            )])
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute(_SCHEMA.format(real="REAL"))
            db.execute(_INDEX)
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

    def add(self, session_id: str, kind: object, target: object, project_id: object, title: object = None) -> dict:
        """List a file in the conversation; the same file twice is one row."""
        row = validate(kind, target, project_id, title)
        with self.connect() as db:
            existing = db.execute(
                "SELECT * FROM pinned_resources WHERE session_id=? AND project_id=? AND target=?",
                (session_id, row["project_id"], row["target"]),
            ).fetchone()
            if existing is not None:
                return _public(existing)
            record = {"id": uuid.uuid4().hex, "session_id": session_id, **row, "created_at": time.time()}
            db.execute(
                "INSERT INTO pinned_resources (id, session_id, kind, title, target, project_id, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                tuple(record[key] for key in ("id", "session_id", "kind", "title", "target", "project_id", "created_at")),
            )
        _changed(session_id)
        return record

    def remove(self, session_id: str, record_id: str) -> bool:
        with self.connect() as db:
            found = db.execute("SELECT id FROM pinned_resources WHERE id=? AND session_id=?",
                               (record_id, session_id)).fetchone()
            if found is None:
                return False
            db.execute("DELETE FROM pinned_resources WHERE id=? AND session_id=?", (record_id, session_id))
        _changed(session_id)
        return True

    def list(self, session_id: str) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM pinned_resources WHERE session_id=? ORDER BY created_at",
                              (session_id,)).fetchall()
        return [_public(row) for row in rows]


def _public(row) -> dict:
    return {key: row[key] for key in ("id", "session_id", "kind", "title", "target", "project_id", "created_at")}


def _changed(session_id: str) -> None:
    try:
        from openprogram.host.resources import conversation_changes
        conversation_changes.changed(session_id)
    except Exception as exc:  # noqa: BLE001 - the list is read again when next shown
        logging.getLogger(__name__).debug("Pinned resource change not announced: %s", type(exc).__name__)
