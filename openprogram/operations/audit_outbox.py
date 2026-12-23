"""Durable RelationalStore-backed SIEM audit delivery outbox with retry backoff."""
from __future__ import annotations

import json
import logging
from pathlib import Path
import re
import threading
import time
import types
from typing import Any
import uuid

from openprogram.runtime.events.webhooks import WebhookDispatcher, get_webhook_store
from openprogram.state import work
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import SchemaMigration, open_relational_store

_log = logging.getLogger(__name__)
_OUTBOX_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

_OUTBOX_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create durable audit_siem_outbox table",
        sql_sqlite=(
            "CREATE TABLE IF NOT EXISTS audit_siem_outbox ("
            "outbox_id TEXT PRIMARY KEY, "
            "event_id TEXT NOT NULL, "
            "event_type TEXT NOT NULL, "
            "event_ts REAL NOT NULL, "
            "payload_json TEXT NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'pending', "
            "attempts INTEGER NOT NULL DEFAULT 0, "
            "next_attempt_at REAL NOT NULL DEFAULT 0, "
            "leased_until REAL NOT NULL DEFAULT 0, "
            "leased_by TEXT, "
            "last_error TEXT, "
            "created_at REAL NOT NULL, "
            "updated_at REAL NOT NULL);"
            "CREATE INDEX IF NOT EXISTS idx_audit_outbox_due "
            "ON audit_siem_outbox(status, next_attempt_at ASC, created_at ASC);"
        ),
        sql_postgres=(
            "CREATE TABLE IF NOT EXISTS audit_siem_outbox ("
            "outbox_id TEXT PRIMARY KEY, "
            "event_id TEXT NOT NULL, "
            "event_type TEXT NOT NULL, "
            "event_ts DOUBLE PRECISION NOT NULL, "
            "payload_json TEXT NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'pending', "
            "attempts INTEGER NOT NULL DEFAULT 0, "
            "next_attempt_at DOUBLE PRECISION NOT NULL DEFAULT 0, "
            "leased_until DOUBLE PRECISION NOT NULL DEFAULT 0, "
            "leased_by TEXT, "
            "last_error TEXT, "
            "created_at DOUBLE PRECISION NOT NULL, "
            "updated_at DOUBLE PRECISION NOT NULL);"
            "CREATE INDEX IF NOT EXISTS idx_audit_outbox_due "
            "ON audit_siem_outbox(status, next_attempt_at ASC, created_at ASC);"
        ),
    ),
)


class AuditSIEMOutboxStore:
    """Crash-safe audit SIEM delivery queue persisting webhook payloads before async dispatch."""

    def __init__(self, db_path: Path | str | None = None, *, max_attempts: int = 8) -> None:
        self.db_path = Path(db_path) if db_path is not None else (get_state_dir() / "audit_siem_outbox.db")
        self._max_attempts = max(1, int(max_attempts))
        self._lock = threading.Lock()
        self._store = open_relational_store("audit_siem_outbox", self.db_path)
        self._store.apply_migrations("audit_siem_outbox", _OUTBOX_MIGRATIONS)

    def enqueue(
        self,
        *,
        event_id: str,
        event_type: str,
        event_ts: float,
        payload: dict[str, Any],
    ) -> str:
        now = time.time()
        oid = f"siem_{uuid.uuid4().hex[:16]}"
        serialized = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":"), default=str)
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO audit_siem_outbox (
                    outbox_id, event_id, event_type, event_ts, payload_json,
                    status, attempts, next_attempt_at, leased_until, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, 0, ?, ?)
                """,
                (oid, str(event_id or oid), str(event_type or "audit.entry"), float(event_ts), serialized, now, now, now),
            )
        work.added(work.AUDIT)
        return oid

    def next_due(self) -> float | None:
        """When the next entry may be sent, or the lease of one being sent runs out."""
        with self._lock:
            row = self._store.fetchone(
                "SELECT MIN(CASE status WHEN 'pending' THEN next_attempt_at ELSE leased_until END) AS due "
                "FROM audit_siem_outbox WHERE status IN ('pending', 'processing')")
        return float(row["due"]) if row is not None and row["due"] is not None else None

    def claim_due(self, *, limit: int = 20, worker_id: str = "local", lease_s: float = 30.0) -> list[dict[str, Any]]:
        now = time.time()
        eff_limit = max(1, min(100, int(limit)))
        lease_until = now + max(1.0, float(lease_s))
        claimed: list[dict[str, Any]] = []
        with self._lock, self._store.transaction():
            if self._store.dialect == "postgres":
                rows = self._store.fetchall(
                    """
                    UPDATE audit_siem_outbox
                    SET status = 'processing',
                        leased_until = ?,
                        leased_by = ?,
                        updated_at = ?
                    WHERE outbox_id IN (
                        SELECT outbox_id FROM audit_siem_outbox
                        WHERE (status = 'pending' AND next_attempt_at <= ?)
                           OR (status = 'processing' AND leased_until <= ?)
                        ORDER BY next_attempt_at ASC, created_at ASC
                        LIMIT ?
                        FOR UPDATE SKIP LOCKED
                    )
                    RETURNING *
                    """,
                    (lease_until, str(worker_id or "local"), now, now, now, eff_limit),
                )
                for row in rows:
                    try:
                        pl = json.loads(str(row["payload_json"] or "{}"))
                    except ValueError:
                        pl = {}
                    claimed.append({
                        "outbox_id": str(row["outbox_id"]),
                        "event_id": str(row["event_id"]),
                        "event_type": str(row["event_type"]),
                        "event_ts": float(row["event_ts"]),
                        "payload": pl if isinstance(pl, dict) else {},
                        "attempts": int(row["attempts"]),
                    })
                return claimed
            rows = self._store.fetchall(
                """
                SELECT * FROM audit_siem_outbox
                WHERE (status = 'pending' AND next_attempt_at <= ?)
                   OR (status = 'processing' AND leased_until <= ?)
                ORDER BY next_attempt_at ASC, created_at ASC
                LIMIT ?
                """,
                (now, now, eff_limit),
            )
            for row in rows:
                oid = str(row["outbox_id"])
                cur = self._store.execute(
                    """
                    UPDATE audit_siem_outbox
                    SET status = 'processing',
                        leased_until = ?,
                        leased_by = ?,
                        updated_at = ?
                    WHERE outbox_id = ?
                      AND ((status = 'pending' AND next_attempt_at <= ?)
                           OR (status = 'processing' AND leased_until <= ?))
                    """,
                    (lease_until, str(worker_id or "local"), now, oid, now, now),
                )
                if int(getattr(cur, "rowcount", 0) or 0) != 1:
                    continue
                try:
                    pl = json.loads(str(row["payload_json"] or "{}"))
                except ValueError:
                    pl = {}
                claimed.append({
                    "outbox_id": oid,
                    "event_id": str(row["event_id"]),
                    "event_type": str(row["event_type"]),
                    "event_ts": float(row["event_ts"]),
                    "payload": pl if isinstance(pl, dict) else {},
                    "attempts": int(row["attempts"]),
                })
        return claimed

    def mark_delivered(self, outbox_id: str) -> None:
        if not _OUTBOX_ID_RE.fullmatch(str(outbox_id or "")):
            return
        now = time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                UPDATE audit_siem_outbox
                SET status = 'delivered', leased_until = 0, leased_by = NULL, updated_at = ?
                WHERE outbox_id = ?
                """,
                (now, outbox_id),
            )

    def mark_retry(self, outbox_id: str, *, error: str) -> None:
        if not _OUTBOX_ID_RE.fullmatch(str(outbox_id or "")):
            return
        now = time.time()
        with self._lock, self._store.transaction():
            row = self._store.fetchone(
                "SELECT attempts FROM audit_siem_outbox WHERE outbox_id = ?",
                (outbox_id,),
            )
            if row is None:
                return
            next_attempts = int(row["attempts"]) + 1
            if next_attempts >= self._max_attempts:
                self._store.execute(
                    """
                    UPDATE audit_siem_outbox
                    SET status = 'dead_lettered',
                        attempts = ?,
                        leased_until = 0,
                        leased_by = NULL,
                        last_error = ?,
                        updated_at = ?
                    WHERE outbox_id = ?
                    """,
                    (next_attempts, str(error or "")[:512], now, outbox_id),
                )
            else:
                backoff = min(300.0, 1.0 * (2 ** min(8, next_attempts - 1)))
                self._store.execute(
                    """
                    UPDATE audit_siem_outbox
                    SET status = 'pending',
                        attempts = ?,
                        next_attempt_at = ?,
                        leased_until = 0,
                        leased_by = NULL,
                        last_error = ?,
                        updated_at = ?
                    WHERE outbox_id = ?
                    """,
                    (next_attempts, now + backoff, str(error or "")[:512], now, outbox_id),
                )

    def drain_to_webhooks(self, *, limit: int = 20, worker_id: str = "local") -> int:
        due = self.claim_due(limit=limit, worker_id=worker_id)
        if not due:
            return 0
        dispatcher = WebhookDispatcher(get_webhook_store())
        delivered = 0
        for item in due:
            oid = item["outbox_id"]
            try:
                evt = types.SimpleNamespace(
                    type=item["event_type"],
                    id=item["event_id"],
                    ts=item["event_ts"],
                    origin="audit",
                    payload=item["payload"],
                )
                dispatcher.enqueue_event(evt)
                self.mark_delivered(oid)
                delivered += 1
            except Exception as exc:
                _log.debug("audit SIEM outbox delivery failed for %s", oid, exc_info=True)
                self.mark_retry(oid, error=f"{type(exc).__name__}: {exc}")
        return delivered


_OUTBOX_LOCK = threading.Lock()
_DEFAULT_OUTBOX: AuditSIEMOutboxStore | None = None


def get_audit_outbox_store() -> AuditSIEMOutboxStore:
    global _DEFAULT_OUTBOX
    with _OUTBOX_LOCK:
        if _DEFAULT_OUTBOX is None:
            _DEFAULT_OUTBOX = AuditSIEMOutboxStore()
        return _DEFAULT_OUTBOX


__all__ = ["AuditSIEMOutboxStore", "get_audit_outbox_store"]
