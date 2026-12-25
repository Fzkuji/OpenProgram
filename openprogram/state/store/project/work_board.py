"""Persistent project-level work board with dependency DAG and atomic lease claims."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
import logging
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Collection

from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store

_WORK_BOARD_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create work_items, work_item_deps, work_item_events, team_members, team_messages tables",
        sql_sqlite=(
            "CREATE TABLE IF NOT EXISTS work_items ("
            "item_id TEXT PRIMARY KEY, "
            "title TEXT NOT NULL, "
            "description TEXT NOT NULL DEFAULT '', "
            "status TEXT NOT NULL DEFAULT 'open', "
            "priority INTEGER NOT NULL DEFAULT 0, "
            "owner_id TEXT, "
            "parent_id TEXT, "
            "required_skills_json TEXT NOT NULL DEFAULT '[]', "
            "metadata_json TEXT NOT NULL DEFAULT '{}', "
            "output_json TEXT, "
            "lease_expires_at REAL, "
            "created_at REAL NOT NULL, "
            "updated_at REAL NOT NULL);"
            "CREATE TABLE IF NOT EXISTS work_item_deps ("
            "item_id TEXT NOT NULL REFERENCES work_items(item_id) ON DELETE CASCADE, "
            "depends_on_id TEXT NOT NULL REFERENCES work_items(item_id) ON DELETE CASCADE, "
            "PRIMARY KEY (item_id, depends_on_id));"
            "CREATE TABLE IF NOT EXISTS work_item_events ("
            "event_id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "item_id TEXT NOT NULL REFERENCES work_items(item_id) ON DELETE CASCADE, "
            "kind TEXT NOT NULL, "
            "actor_id TEXT, "
            "note TEXT NOT NULL DEFAULT '', "
            "created_at REAL NOT NULL);"
            "CREATE TABLE IF NOT EXISTS team_members ("
            "team_id TEXT NOT NULL, "
            "member_id TEXT NOT NULL, "
            "role TEXT NOT NULL DEFAULT 'agent', "
            "skills_json TEXT NOT NULL DEFAULT '[]', "
            "max_concurrent INTEGER NOT NULL DEFAULT 1, "
            "updated_at REAL NOT NULL, "
            "PRIMARY KEY (team_id, member_id));"
            "CREATE TABLE IF NOT EXISTS team_messages ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "team_id TEXT NOT NULL, "
            "sender_id TEXT NOT NULL, "
            "recipient_id TEXT, "
            "body TEXT NOT NULL, "
            "kind TEXT NOT NULL DEFAULT 'note', "
            "item_id TEXT, "
            "created_at REAL NOT NULL);"
            "CREATE INDEX IF NOT EXISTS idx_team_messages_team_seq ON team_messages (team_id, seq);"
            "CREATE INDEX IF NOT EXISTS idx_work_items_status_prio ON work_items (status, priority DESC, created_at ASC);"
        ),
    ),
    SchemaMigration(
        version=2,
        description="who works on an item, the order of the items, and the board's settings",
        sql_sqlite=(
            "ALTER TABLE work_items ADD COLUMN session_id TEXT;"
            "ALTER TABLE work_items ADD COLUMN execution_id TEXT;"
            "ALTER TABLE work_items ADD COLUMN position REAL;"
            "UPDATE work_items SET position = created_at;"
            "CREATE INDEX IF NOT EXISTS idx_work_items_session ON work_items (session_id);"
            "CREATE INDEX IF NOT EXISTS idx_work_items_execution ON work_items (execution_id);"
            "CREATE TABLE IF NOT EXISTS board_settings (name TEXT PRIMARY KEY, value_json TEXT NOT NULL);"
        ),
        sql_postgres=(
            "ALTER TABLE work_items ADD COLUMN IF NOT EXISTS session_id TEXT;"
            "ALTER TABLE work_items ADD COLUMN IF NOT EXISTS execution_id TEXT;"
            "ALTER TABLE work_items ADD COLUMN IF NOT EXISTS position DOUBLE PRECISION;"
            "UPDATE work_items SET position = created_at;"
            "CREATE INDEX IF NOT EXISTS idx_work_items_session ON work_items (session_id);"
            "CREATE INDEX IF NOT EXISTS idx_work_items_execution ON work_items (execution_id);"
            "CREATE TABLE IF NOT EXISTS board_settings (name TEXT PRIMARY KEY, value_json TEXT NOT NULL);"
        ),
    ),
)

#: The items in the order the board shows and starts them.
_ORDER = "ORDER BY priority DESC, position ASC, created_at ASC"


_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,127}$")


def validate_project_id(project_id: str | None) -> str:
    """Validate and normalize a filesystem-safe ``project_id``."""
    pid = (project_id or "default").strip() or "default"
    if ".." in pid or not _PROJECT_ID_RE.fullmatch(pid):
        raise ValueError(f"invalid project_id: {project_id!r}")
    return pid


VALID_STATUSES = frozenset({
    "open",
    "claimed",
    "in_progress",
    "blocked",
    "review",
    "done",
    "cancelled",
})

_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "open": frozenset({"claimed", "in_progress", "blocked", "review", "cancelled", "done"}),
    "claimed": frozenset({"open", "in_progress", "blocked", "review", "done", "cancelled"}),
    "in_progress": frozenset({"open", "blocked", "review", "done", "cancelled"}),
    "blocked": frozenset({"open", "in_progress", "review", "done", "cancelled"}),
    "review": frozenset({"in_progress", "done", "open", "cancelled"}),
    "done": frozenset({"open", "review", "cancelled"}),
    "cancelled": frozenset({"open", "review", "blocked"}),
}


@dataclass(frozen=True)
class WorkItem:
    item_id: str
    title: str
    description: str
    status: str
    priority: int
    owner_id: str | None
    parent_id: str | None
    required_skills: tuple[str, ...]
    depends_on: tuple[str, ...]
    metadata: dict[str, Any] = field(default_factory=dict)
    output: Any = None
    lease_expires_at: float | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    #: The conversation and the execution that work on it, or did last.
    session_id: str | None = None
    execution_id: str | None = None


@dataclass(frozen=True)
class WorkItemEvent:
    event_id: int
    item_id: str
    kind: str
    actor_id: str | None
    note: str
    created_at: float


@dataclass(frozen=True)
class WorkBoardSummary:
    total: int
    ready: int
    by_status: dict[str, int]


class ProjectWorkBoard:
    """Thread-safe WAL SQLite / PostgreSQL work board supporting dependencies, leases, and handoffs."""

    def __init__(self, db_path: str | Path, *, store: RelationalStore | None = None) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._store = store or open_relational_store("work_board", self.db_path)
        with self._lock:
            self._store.execute("PRAGMA foreign_keys=ON")
            self._store.apply_migrations("work_board", _WORK_BOARD_MIGRATIONS)

    def close(self) -> None:
        with self._lock:
            self._store.close()

    def __enter__(self) -> "ProjectWorkBoard":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _record_event(self, item_id: str, kind: str, actor_id: str | None, note: str, ts: float) -> None:
        self._store.execute(
            "INSERT INTO work_item_events (item_id, kind, actor_id, note, created_at) VALUES (?, ?, ?, ?, ?)",
            (item_id, kind, actor_id, note, ts),
        )

    def _row_to_item(self, row: Any, deps: tuple[str, ...] | None = None) -> WorkItem:
        if deps is None:
            deps = tuple(
                r[0]
                for r in self._store.fetchall(
                    "SELECT depends_on_id FROM work_item_deps WHERE item_id = ? ORDER BY depends_on_id",
                    (row["item_id"],),
                )
            )
        skills = tuple(json.loads(row["required_skills_json"] or "[]"))
        meta = json.loads(row["metadata_json"] or "{}")
        out = json.loads(row["output_json"]) if row["output_json"] is not None else None
        return WorkItem(
            item_id=str(row["item_id"]),
            title=str(row["title"]),
            description=str(row["description"]),
            status=str(row["status"]),
            priority=int(row["priority"]),
            owner_id=row["owner_id"],
            parent_id=row["parent_id"],
            required_skills=skills,
            depends_on=deps,
            metadata=meta if isinstance(meta, dict) else {},
            output=out,
            lease_expires_at=row["lease_expires_at"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            session_id=row["session_id"],
            execution_id=row["execution_id"],
        )

    def _all_dependencies(self) -> dict[str, tuple[str, ...]]:
        found: dict[str, list[str]] = {}
        for row in self._store.fetchall(
            "SELECT item_id, depends_on_id FROM work_item_deps ORDER BY item_id, depends_on_id"
        ):
            found.setdefault(str(row[0]), []).append(str(row[1]))
        return {item_id: tuple(ids) for item_id, ids in found.items()}

    def create_item(
        self,
        title: str,
        *,
        description: str = "",
        priority: int = 0,
        required_skills: Collection[str] = (),
        metadata: dict[str, Any] | None = None,
        parent_id: str | None = None,
        item_id: str | None = None,
        depends_on: Collection[str] = (),
    ) -> WorkItem:
        if not title or not title.strip():
            raise ValueError("work item title must be non-empty")
        wid = item_id or f"wi_{uuid.uuid4().hex[:12]}"
        now = time.time()
        skills_list = sorted({str(s) for s in required_skills if s})
        dep_ids: list[str] = []
        for dep in depends_on:
            dep_str = str(dep).strip()
            if dep_str and dep_str not in dep_ids:
                dep_ids.append(dep_str)
        with self._lock:
            with self._store.transaction():
                self._store.execute(
                    """
                    INSERT INTO work_items (
                        item_id, title, description, status, priority, owner_id, parent_id,
                        required_skills_json, metadata_json, created_at, updated_at, position
                    ) VALUES (?, ?, ?, 'open', ?, NULL, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        wid,
                        title.strip(),
                        description,
                        int(priority),
                        parent_id,
                        json.dumps(skills_list),
                        json.dumps(metadata or {}, ensure_ascii=False, default=str),
                        now,
                        now,
                        now,
                    ),
                )
                self._record_event(wid, "created", None, title.strip(), now)
                for dep_id in dep_ids:
                    self._insert_dependency_locked(wid, dep_id, now=now)
                row = self._store.fetchone("SELECT * FROM work_items WHERE item_id = ?", (wid,))
            assert row is not None
            return self._row_to_item(row)

    def get_item(self, item_id: str) -> WorkItem | None:
        with self._lock:
            row = self._store.fetchone("SELECT * FROM work_items WHERE item_id = ?", (item_id,))
            return self._row_to_item(row) if row is not None else None

    def list_items(self, *, status: str | None = None) -> list[WorkItem]:
        with self._lock:
            if status is not None:
                rows = self._store.fetchall(
                    f"SELECT * FROM work_items WHERE status = ? {_ORDER}",
                    (status,),
                )
            else:
                rows = self._store.fetchall(f"SELECT * FROM work_items {_ORDER}")
            deps = self._all_dependencies() if rows else {}
            return [self._row_to_item(r, deps.get(str(r["item_id"]), ())) for r in rows]

    def _insert_dependency_locked(self, item_id: str, depends_on_id: str, *, now: float) -> None:
        if item_id == depends_on_id:
            raise ValueError("dependency cycle detected: self-dependency")
        for req in (item_id, depends_on_id):
            if self._store.fetchone("SELECT 1 FROM work_items WHERE item_id = ?", (req,)) is None:
                raise KeyError(f"unknown work item: {req}")
        # Detect cycles: check if item_id is already reachable from depends_on_id.
        seen: set[str] = set()
        queue = deque([depends_on_id])
        while queue:
            cur = queue.popleft()
            if cur == item_id:
                raise ValueError(f"dependency cycle detected involving {item_id} and {depends_on_id}")
            if cur in seen:
                continue
            seen.add(cur)
            for row in self._store.fetchall(
                "SELECT depends_on_id FROM work_item_deps WHERE item_id = ?", (cur,),
            ):
                queue.append(str(row[0]))
        self._store.execute(
            "INSERT OR IGNORE INTO work_item_deps (item_id, depends_on_id) VALUES (?, ?)",
            (item_id, depends_on_id),
        )
        self._record_event(item_id, "dependency_added", None, depends_on_id, now)

    def add_dependency(self, item_id: str, depends_on_id: str) -> None:
        now = time.time()
        with self._lock:
            with self._store.transaction():
                self._insert_dependency_locked(item_id, depends_on_id, now=now)

    def _dependencies_satisfied(self, item_id: str) -> bool:
        pending = self._store.fetchone(
            """
            SELECT 1 FROM work_item_deps d
            JOIN work_items parent ON parent.item_id = d.depends_on_id
            WHERE d.item_id = ? AND parent.status NOT IN ('done', 'cancelled')
            LIMIT 1
            """,
            (item_id,),
        )
        return pending is None

    def list_ready_items(
        self,
        *,
        skills: Collection[str] | None = None,
        limit: int = 50,
    ) -> list[WorkItem]:
        allowed_skills = {str(s) for s in skills} if skills is not None else None
        out: list[WorkItem] = []
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM work_items WHERE status = 'open' {_ORDER}"
            )
            for row in rows:
                item = self._row_to_item(row)
                if item.metadata.get("split") or not self._dependencies_satisfied(item.item_id):
                    continue  # the parts of a split item are worked on, not the item
                if allowed_skills is not None and not set(item.required_skills).issubset(allowed_skills):
                    continue
                out.append(item)
                if len(out) >= max(1, int(limit)):
                    break
        return out

    def claim(
        self,
        item_id: str,
        owner_id: str,
        *,
        lease_seconds: float = 300.0,
    ) -> WorkItem | None:
        now = time.time()
        lease_until = now + max(1.0, float(lease_seconds))
        with self._lock:
            with self._store.transaction():
                item = self.get_item(item_id)
                if item is None or item.status != "open" or item.metadata.get("split"):
                    return None
                if not self._dependencies_satisfied(item_id):
                    return None
                cur = self._store.execute(
                    """
                    UPDATE work_items
                    SET status = 'claimed', owner_id = ?, lease_expires_at = ?, updated_at = ?
                    WHERE item_id = ? AND status = 'open'
                    """,
                    (owner_id, lease_until, now, item_id),
                )
                if cur.rowcount != 1:
                    return None
                self._record_event(item_id, "claimed", owner_id, f"lease={lease_seconds}s", now)
                return self.get_item(item_id)

    def heartbeat(
        self,
        item_id: str,
        owner_id: str,
        *,
        lease_seconds: float = 300.0,
    ) -> bool:
        now = time.time()
        lease_until = now + max(1.0, float(lease_seconds))
        with self._lock:
            cur = self._store.execute(
                """
                UPDATE work_items
                SET lease_expires_at = ?, updated_at = ?
                WHERE item_id = ? AND owner_id = ? AND status IN ('claimed', 'in_progress')
                """,
                (lease_until, now, item_id, owner_id),
            )
            return cur.rowcount == 1

    def reclaim_expired_leases(self, *, now: float | None = None) -> list[str]:
        cutoff = time.time() if now is None else float(now)
        reclaimed: list[str] = []
        with self._lock:
            with self._store.transaction():
                rows = self._store.fetchall(
                    """
                    SELECT item_id, owner_id FROM work_items
                    WHERE status IN ('claimed', 'in_progress')
                      AND lease_expires_at IS NOT NULL
                      AND lease_expires_at <= ?
                    """,
                    (cutoff,),
                )
                for row in rows:
                    iid = str(row["item_id"])
                    cur = self._store.execute(
                        """
                        UPDATE work_items
                        SET status = 'open', owner_id = NULL, lease_expires_at = NULL, updated_at = ?
                        WHERE item_id = ?
                          AND status IN ('claimed', 'in_progress')
                          AND lease_expires_at IS NOT NULL
                          AND lease_expires_at <= ?
                        """,
                        (cutoff, iid, cutoff),
                    )
                    if cur.rowcount == 1:
                        self._record_event(iid, "lease_reclaimed", row["owner_id"], "expired", cutoff)
                        reclaimed.append(iid)
            return reclaimed

    def handoff(
        self,
        item_id: str,
        from_owner_id: str,
        to_owner_id: str,
        *,
        lease_seconds: float = 300.0,
        note: str = "",
    ) -> WorkItem:
        from_owner = str(from_owner_id).strip()
        to_owner = str(to_owner_id).strip()
        if not from_owner:
            raise ValueError("from_owner_id must not be empty")
        if not to_owner:
            raise ValueError("to_owner_id must not be empty")
        now = time.time()
        lease_exp = now + max(1.0, float(lease_seconds))
        with self._lock:
            with self._store.transaction():
                current = self.get_item(item_id)
                if current is None:
                    raise KeyError(f"unknown work item: {item_id}")
                if current.status not in {"claimed", "in_progress"}:
                    raise ValueError(f"cannot handoff work item {item_id} in status {current.status!r}")
                if current.owner_id != from_owner:
                    raise ValueError(
                        f"work item {item_id} is owned by {current.owner_id!r}, not {from_owner!r}"
                    )
                cur = self._store.execute(
                    """
                    UPDATE work_items
                    SET status = 'claimed', owner_id = ?, lease_expires_at = ?, updated_at = ?
                    WHERE item_id = ? AND owner_id = ? AND status IN ('claimed', 'in_progress')
                    """,
                    (to_owner, lease_exp, now, item_id, from_owner),
                )
                if cur.rowcount != 1:
                    raise RuntimeError(f"concurrent modification while handing off {item_id}")
                self._record_event(
                    item_id,
                    "handoff",
                    to_owner,
                    note or f"{from_owner}->{to_owner}",
                    now,
                )
                updated = self.get_item(item_id)
                assert updated is not None
                return updated

    def transition(
        self,
        item_id: str,
        status: str,
        *,
        owner_id: str | None = None,
        expected_owner_id: str | None = None,
        note: str = "",
        output: Any = None,
        lease_seconds: float | None = None,
    ) -> WorkItem:
        if status not in VALID_STATUSES:
            raise ValueError(f"invalid status: {status!r}")
        now = time.time()
        with self._lock:
            with self._store.transaction():
                current = self.get_item(item_id)
                if current is None:
                    raise KeyError(f"unknown work item: {item_id}")
                if status != current.status and status not in _ALLOWED_TRANSITIONS.get(current.status, frozenset()):
                    raise ValueError(f"cannot transition work item {item_id} from {current.status!r} to {status!r}")
                if expected_owner_id is not None and current.owner_id != expected_owner_id:
                    raise ValueError(
                        f"work item {item_id} is owned by {current.owner_id!r}, expected {expected_owner_id!r}"
                    )
                normalized_owner = str(owner_id).strip() if owner_id is not None else None
                if (
                    current.status in {"claimed", "in_progress"}
                    and current.owner_id is not None
                    and normalized_owner is not None
                    and normalized_owner != current.owner_id
                    and status != "open"
                ):
                    raise ValueError(
                        f"work item {item_id} is owned by {current.owner_id!r}, cannot act as {normalized_owner!r}"
                    )
                if (
                    current.status == "open"
                    and status in {"claimed", "in_progress", "review", "done"}
                    and not self._dependencies_satisfied(item_id)
                ):
                    raise ValueError(f"work item {item_id} has unsatisfied dependencies")

                if status == "open":
                    next_owner: str | None = None
                else:
                    next_owner = normalized_owner if normalized_owner is not None else current.owner_id

                if status in {"claimed", "in_progress"}:
                    if not next_owner:
                        raise ValueError(f"status {status!r} requires a non-empty owner_id")
                    if lease_seconds is not None:
                        lease_exp: float | None = now + max(1.0, float(lease_seconds))
                    elif current.lease_expires_at is not None:
                        lease_exp = current.lease_expires_at
                    else:
                        lease_exp = now + 300.0
                else:
                    lease_exp = None

                if output is not None:
                    out_json = json.dumps(output, ensure_ascii=False, default=str)
                elif status == "open":
                    out_json = None
                else:
                    out_row = self._store.fetchone(
                        "SELECT output_json FROM work_items WHERE item_id = ?", (item_id,),
                    )
                    out_json = out_row[0] if out_row is not None else None
                self._store.execute(
                    """
                    UPDATE work_items
                    SET status = ?, owner_id = ?, lease_expires_at = ?, output_json = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (status, next_owner, lease_exp, out_json, now, item_id),
                )
                self._record_event(item_id, f"status:{status}", normalized_owner or current.owner_id, note, now)
                updated = self.get_item(item_id)
                assert updated is not None
                return updated

    # ── the project board: editing, order, runs, settings ────────────────

    def edit_item(
        self,
        item_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
        depends_on: Collection[str] | None = None,
        metadata: dict[str, Any] | None = None,
        note: str = "edited",
    ) -> WorkItem:
        """Change what is given. ``depends_on`` replaces the list; a ``metadata`` value of ``None`` removes its key."""
        now = time.time()
        with self._lock:
            with self._store.transaction():
                current = self.get_item(item_id)
                if current is None:
                    raise KeyError(f"unknown work item: {item_id}")
                if title is not None and not title.strip():
                    raise ValueError("work item title must be non-empty")
                merged = {**current.metadata, **(metadata or {})}
                self._store.execute(
                    "UPDATE work_items SET title = ?, description = ?, metadata_json = ?, updated_at = ? WHERE item_id = ?",
                    (
                        title.strip() if title is not None else current.title,
                        description if description is not None else current.description,
                        json.dumps({k: v for k, v in merged.items() if v is not None}, ensure_ascii=False, default=str),
                        now,
                        item_id,
                    ),
                )
                if depends_on is not None:
                    wanted = list(dict.fromkeys(str(dep).strip() for dep in depends_on if str(dep).strip()))
                    self._store.execute("DELETE FROM work_item_deps WHERE item_id = ?", (item_id,))
                    for dep in wanted:
                        self._insert_dependency_locked(item_id, dep, now=now)
                if title is not None or description is not None or depends_on is not None:
                    self._record_event(item_id, "edited", None, note, now)
                updated = self.get_item(item_id)
                assert updated is not None
                return updated

    def place_item(self, item_id: str, before_id: str | None) -> None:
        """Put an item directly before another one, or last. It takes the priority of the place."""
        with self._lock:
            with self._store.transaction():
                rows = self._store.fetchall(f"SELECT item_id, priority FROM work_items {_ORDER}")
                priorities = {str(r["item_id"]): int(r["priority"]) for r in rows}
                if item_id not in priorities:
                    raise KeyError(f"unknown work item: {item_id}")
                if before_id is not None and before_id not in priorities:
                    raise KeyError(f"unknown work item: {before_id}")
                order = [known for known in priorities if known != item_id]
                at = order.index(before_id) if before_id and before_id != item_id else len(order)
                if before_id == item_id:
                    return
                neighbour = before_id or (order[-1] if order else item_id)
                order.insert(at, item_id)
                priorities[item_id] = priorities[neighbour]
                for index, known in enumerate(order):
                    self._store.execute(
                        "UPDATE work_items SET position = ?, priority = ? WHERE item_id = ?",
                        (float(index), priorities[known], known),
                    )

    def delete_item(self, item_id: str) -> bool:
        """Remove an item for good, with its dependencies and events."""
        with self._lock:
            with self._store.transaction():
                self._store.execute(
                    "DELETE FROM work_item_deps WHERE item_id = ? OR depends_on_id = ?", (item_id, item_id))
                self._store.execute("DELETE FROM work_item_events WHERE item_id = ?", (item_id,))
                self._store.execute("UPDATE work_items SET parent_id = NULL WHERE parent_id = ?", (item_id,))
                return self._store.execute("DELETE FROM work_items WHERE item_id = ?", (item_id,)).rowcount == 1

    def begin_run(self, item_id: str, *, from_statuses: Collection[str], owner_id: str, limit: int | None) -> WorkItem | None:
        """Atomically take an item for a run, unless ``limit`` items are being worked on; None when it was not taken.

        A run has no lease: the state of its execution says when it ended.
        """
        now = time.time()
        marks = ", ".join("?" for _ in from_statuses)
        room = "" if limit is None else (
            " AND (SELECT COUNT(*) FROM work_items WHERE status IN ('claimed', 'in_progress')) < ?")
        with self._lock:
            with self._store.transaction():
                if not self._dependencies_satisfied(item_id):
                    return None
                cur = self._store.execute(
                    f"""
                    UPDATE work_items
                    SET status = 'in_progress', owner_id = ?, lease_expires_at = NULL, execution_id = NULL, updated_at = ?
                    WHERE item_id = ? AND status IN ({marks}){room}
                    """,
                    (owner_id, now, item_id, *from_statuses, *(() if limit is None else (int(limit),))),
                )
                if cur.rowcount != 1:
                    return None
                self._record_event(item_id, "started", owner_id, "", now)
                return self.get_item(item_id)

    def set_run(self, item_id: str, *, session_id: str | None, execution_id: str | None) -> None:
        """Record which conversation and execution work on the item."""
        with self._lock:
            self._store.execute(
                "UPDATE work_items SET session_id = ?, execution_id = ?, updated_at = ? WHERE item_id = ?",
                (session_id, execution_id, time.time(), item_id),
            )

    def items_of_run(self, session_id: str, execution_id: str) -> list[WorkItem]:
        """The items this conversation or this execution works on."""
        with self._lock:
            rows = self._store.fetchall(
                "SELECT * FROM work_items WHERE execution_id = ? OR session_id = ?", (execution_id, session_id))
            return [self._row_to_item(r) for r in rows]

    def settings(self) -> dict[str, Any]:
        with self._lock:
            rows = self._store.fetchall("SELECT name, value_json FROM board_settings")
            return {str(r["name"]): json.loads(r["value_json"]) for r in rows}

    def save_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        """Set the given settings; a value of ``None`` removes one."""
        with self._lock:
            with self._store.transaction():
                for name, value in values.items():
                    self._store.execute("DELETE FROM board_settings WHERE name = ?", (name,))
                    if value is not None:
                        self._store.execute(
                            "INSERT INTO board_settings (name, value_json) VALUES (?, ?)",
                            (name, json.dumps(value, ensure_ascii=False, default=str)),
                        )
            return self.settings()

    def events_for(self, item_id: str) -> list[WorkItemEvent]:
        with self._lock:
            rows = self._store.fetchall(
                "SELECT * FROM work_item_events WHERE item_id = ? ORDER BY event_id ASC",
                (item_id,),
            )
            return [
                WorkItemEvent(
                    event_id=int(r["event_id"]),
                    item_id=str(r["item_id"]),
                    kind=str(r["kind"]),
                    actor_id=r["actor_id"],
                    note=str(r["note"]),
                    created_at=float(r["created_at"]),
                )
                for r in rows
            ]

    def summary(self) -> WorkBoardSummary:
        with self._lock:
            rows = self._store.fetchall(
                "SELECT status, COUNT(*) AS cnt FROM work_items GROUP BY status"
            )
            counts = {str(r["status"]): int(r["cnt"]) for r in rows}
            total = sum(counts.values())
            ready = len(self.list_ready_items(limit=10_000))
            return WorkBoardSummary(total=total, ready=ready, by_status=counts)

    def upsert_team_member(
        self,
        team_id: str,
        *,
        member_id: str,
        role: str,
        skills: Collection[str] = (),
        max_concurrent: int = 1,
    ) -> None:
        now = time.time()
        skills_list = sorted({str(s) for s in skills if s})
        with self._lock:
            self._store.execute(
                """
                INSERT INTO team_members (team_id, member_id, role, skills_json, max_concurrent, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(team_id, member_id) DO UPDATE SET
                    role = excluded.role,
                    skills_json = excluded.skills_json,
                    max_concurrent = excluded.max_concurrent,
                    updated_at = excluded.updated_at
                """,
                (
                    team_id,
                    member_id,
                    role,
                    json.dumps(skills_list),
                    max(1, int(max_concurrent)),
                    now,
                ),
            )

    def delete_team_member(self, team_id: str, member_id: str) -> bool:
        with self._lock:
            cur = self._store.execute(
                "DELETE FROM team_members WHERE team_id = ? AND member_id = ?",
                (team_id, member_id),
            )
            return cur.rowcount > 0

    def list_team_members(self, team_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._store.fetchall(
                "SELECT member_id, role, skills_json, max_concurrent FROM team_members WHERE team_id = ? ORDER BY member_id ASC",
                (team_id,),
            )
            out: list[dict[str, Any]] = []
            for r in rows:
                try:
                    skills = tuple(str(s) for s in json.loads(r["skills_json"] or "[]"))
                except (TypeError, ValueError):
                    skills = ()
                out.append({
                    "member_id": str(r["member_id"]),
                    "role": str(r["role"]),
                    "skills": skills,
                    "max_concurrent": max(1, int(r["max_concurrent"])),
                })
            return out

    def append_team_message(
        self,
        team_id: str,
        *,
        sender_id: str,
        recipient_id: str | None,
        body: str,
        kind: str = "note",
        item_id: str | None = None,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if created_at is None else float(created_at)
        with self._lock:
            cur = self._store.execute(
                """
                INSERT INTO team_messages (team_id, sender_id, recipient_id, body, kind, item_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                RETURNING seq
                """,
                (team_id, sender_id, recipient_id, body, kind, item_id, ts),
            )
            seq_row = cur.fetchone()
            seq = int(seq_row["seq"]) if seq_row is not None else int(cur.lastrowid or 0)
        return {
            "seq": seq,
            "team_id": team_id,
            "sender_id": sender_id,
            "recipient_id": recipient_id,
            "body": body,
            "kind": kind,
            "item_id": item_id,
            "created_at": ts,
        }

    def list_team_messages(
        self,
        team_id: str,
        *,
        recipient_id: str | None = None,
        after_seq: int = 0,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        params: list[Any] = [team_id, max(0, int(after_seq))]
        rec_clause = ""
        if recipient_id is not None:
            rec_clause = " AND (recipient_id IS NULL OR recipient_id = ?)"
            params.append(recipient_id)
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._store.fetchall(
                f"""
                SELECT seq, sender_id, recipient_id, body, kind, item_id, created_at
                FROM team_messages
                WHERE team_id = ? AND seq > ?{rec_clause}
                ORDER BY seq ASC
                LIMIT ?
                """,
                tuple(params),
            )
            return [
                {
                    "seq": int(r["seq"]),
                    "sender_id": str(r["sender_id"]),
                    "recipient_id": r["recipient_id"],
                    "body": str(r["body"]),
                    "kind": str(r["kind"]),
                    "item_id": r["item_id"],
                    "created_at": float(r["created_at"]),
                }
                for r in rows
            ]

    def list_recent_team_messages(
        self,
        team_id: str,
        *,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Return the newest ``limit`` team messages in ascending sequence order."""
        with self._lock:
            rows = self._store.fetchall(
                """
                SELECT seq, sender_id, recipient_id, body, kind, item_id, created_at
                FROM (
                    SELECT seq, sender_id, recipient_id, body, kind, item_id, created_at
                    FROM team_messages
                    WHERE team_id = ?
                    ORDER BY seq DESC
                    LIMIT ?
                ) AS recent_team_msgs
                ORDER BY seq ASC
                """,
                (team_id, max(1, int(limit))),
            )
            return [
                {
                    "seq": int(r["seq"]),
                    "sender_id": str(r["sender_id"]),
                    "recipient_id": r["recipient_id"],
                    "body": str(r["body"]),
                    "kind": str(r["kind"]),
                    "item_id": r["item_id"],
                    "created_at": float(r["created_at"]),
                }
                for r in rows
            ]

    def count_team_messages(self, team_id: str) -> int:
        with self._lock:
            row = self._store.fetchone(
                "SELECT COUNT(*) AS n FROM team_messages WHERE team_id = ?",
                (team_id,),
            )
            return int(row["n"] if row is not None else 0)


_BOARDS_LOCK = threading.Lock()
_PROJECT_BOARDS: dict[tuple[str, str], ProjectWorkBoard] = {}


def work_board_file(project_id: str, *, state_dir: Path | str | None = None) -> Path:
    """Where the board of a project is stored; reading the path creates nothing."""
    from openprogram.state.paths import get_state_dir
    from openprogram.state.store.project.layout import project_dir

    resolved_state = Path(state_dir if state_dir is not None else get_state_dir()).resolve()
    return project_dir(validate_project_id(project_id), resolved_state) / "work_board.sqlite"


def work_board_for_project(
    project_id: str | None = None,
    *,
    state_dir: Path | str | None = None,
) -> ProjectWorkBoard:
    """Return a cached thread-safe :class:`ProjectWorkBoard` for ``project_id``."""
    from openprogram.state.paths import get_state_dir
    from openprogram.state.store.project.layout import project_dir

    pid = validate_project_id(project_id)
    resolved_state = Path(state_dir if state_dir is not None else get_state_dir()).resolve()
    key = (str(resolved_state), pid)
    with _BOARDS_LOCK:
        board = _PROJECT_BOARDS.get(key)
        if board is not None:
            return board
        db_path = project_dir(pid, resolved_state) / "work_board.sqlite"
        board = ProjectWorkBoard(db_path)
        _PROJECT_BOARDS[key] = board
        return board


_log = logging.getLogger(__name__)


def close_work_boards() -> None:
    """Close and clear cached project work boards (mainly for tests and shutdown)."""
    with _BOARDS_LOCK:
        boards = list(_PROJECT_BOARDS.values())
        _PROJECT_BOARDS.clear()
    for board in boards:
        try:
            board.close()
        except Exception:
            _log.debug("failed closing cached work board", exc_info=True)


__all__ = [
    "ProjectWorkBoard",
    "VALID_STATUSES",
    "WorkBoardSummary",
    "WorkItem",
    "WorkItemEvent",
    "close_work_boards",
    "validate_project_id",
    "work_board_file",
    "work_board_for_project",
]
