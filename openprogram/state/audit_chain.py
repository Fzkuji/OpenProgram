"""Tamper-evident hash-chained and HMAC-signed WAL SQLite audit log."""
from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
import hashlib
import hmac
import io
import json
import math
from pathlib import Path
import threading
import time
from typing import Any
import uuid

from openprogram.state.envelope import resolve_master_key
from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store

_AUDIT_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create audit_chain and audit_retention_locks tables",
        sql_sqlite=(
            "CREATE TABLE IF NOT EXISTS audit_chain ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "event_id TEXT NOT NULL UNIQUE, "
            "ts REAL NOT NULL, "
            "category TEXT NOT NULL, "
            "action TEXT NOT NULL, "
            "actor_principal TEXT, "
            "workspace_id TEXT, "
            "resource TEXT, "
            "outcome TEXT NOT NULL, "
            "metadata_json TEXT NOT NULL DEFAULT '{}', "
            "prev_hash TEXT NOT NULL, "
            "entry_hash TEXT NOT NULL, "
            "hmac_sig TEXT NOT NULL);"
            "CREATE INDEX IF NOT EXISTS idx_audit_chain_ts ON audit_chain(ts DESC);"
            "CREATE INDEX IF NOT EXISTS idx_audit_chain_cat ON audit_chain(category, ts DESC);"
            "CREATE INDEX IF NOT EXISTS idx_audit_chain_ws ON audit_chain(workspace_id, ts DESC);"
            "CREATE TABLE IF NOT EXISTS audit_retention_locks ("
            "workspace_id TEXT PRIMARY KEY, "
            "retain_until REAL NOT NULL, "
            "legal_hold INTEGER NOT NULL DEFAULT 0, "
            "reason TEXT NOT NULL DEFAULT '', "
            "set_by TEXT, "
            "created_at REAL NOT NULL, "
            "updated_at REAL NOT NULL);"
        ),
    ),
)


@dataclass(frozen=True)
class AuditChainEntry:
    seq: int
    event_id: str
    ts: float
    category: str
    action: str
    actor_principal: str | None
    workspace_id: str | None
    resource: str | None
    outcome: str
    metadata: dict[str, Any]
    prev_hash: str
    entry_hash: str
    hmac_sig: str


@dataclass(frozen=True)
class AuditVerifyResult:
    valid: bool
    checked: int
    broken_seq: int | None = None
    reason: str | None = None


_GENESIS_HASH = "0" * 64


def _compute_entry_hash(
    *,
    event_id: str,
    ts: float,
    category: str,
    action: str,
    actor_principal: str | None,
    workspace_id: str | None,
    resource: str | None,
    outcome: str,
    metadata_json: str,
    prev_hash: str,
) -> str:
    payload = json.dumps(
        [
            event_id,
            round(float(ts), 6),
            category,
            action,
            actor_principal or "",
            workspace_id or "",
            resource or "",
            outcome,
            metadata_json,
            prev_hash,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class AuditChainStore:
    """Append-only WAL SQLite / PostgreSQL audit chain with cryptographic tamper detection."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        hmac_key: bytes | None = None,
        state_dir: Path | str | None = None,
        store: RelationalStore | None = None,
    ) -> None:
        self.path = Path(db_path)
        self._lock = threading.Lock()
        self._explicit_key = hmac_key
        self._state_dir_override = Path(state_dir) if state_dir is not None else None
        self._store = store or open_relational_store("audit_chain", self.path)
        self._store.apply_migrations("audit_chain", _AUDIT_MIGRATIONS)

    def _signing_key(self) -> bytes:
        if self._explicit_key is not None:
            return self._explicit_key
        if self._state_dir_override is not None:
            _, key = resolve_master_key(self._state_dir_override)
            return key
        import os

        if os.environ.get("OPENPROGRAM_DATA_DIR"):
            from openprogram.state.paths import get_state_dir

            _, key = resolve_master_key(get_state_dir())
            return key
        target = self.path.parent.parent if self.path.parent.name == "audit" else self.path.parent
        _, key = resolve_master_key(target)
        return key

    def close(self) -> None:
        with self._lock:
            self._store.close()

    @staticmethod
    def _row_to_entry(row: Any) -> AuditChainEntry:
        try:
            meta = json.loads(row["metadata_json"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        return AuditChainEntry(
            seq=int(row["seq"]),
            event_id=str(row["event_id"]),
            ts=float(row["ts"]),
            category=str(row["category"]),
            action=str(row["action"]),
            actor_principal=row["actor_principal"],
            workspace_id=row["workspace_id"],
            resource=row["resource"],
            outcome=str(row["outcome"]),
            metadata=meta if isinstance(meta, dict) else {},
            prev_hash=str(row["prev_hash"]),
            entry_hash=str(row["entry_hash"]),
            hmac_sig=str(row["hmac_sig"]),
        )

    def append(
        self,
        *,
        category: str,
        action: str,
        outcome: str = "success",
        actor_principal: str | None = None,
        workspace_id: str | None = None,
        resource: str | None = None,
        metadata: dict[str, Any] | None = None,
        ts: float | None = None,
        redact_pii: bool = True,
    ) -> AuditChainEntry:
        from openprogram.state.secret_removal import PIIRedactionPolicy, redact_pii_and_secrets

        event_id = f"aud_{uuid.uuid4().hex[:16]}"
        stamp = round(time.time() if ts is None else float(ts), 6)
        raw_meta = dict(metadata or {})
        clean_meta = (
            redact_pii_and_secrets(raw_meta, policy=PIIRedactionPolicy(redact_ipv4=False))
            if redact_pii
            else raw_meta
        )
        meta_json = json.dumps(clean_meta, ensure_ascii=False, sort_keys=True, default=str)
        sig_key = self._signing_key()
        with self._lock:
            with self._store.transaction():
                if self._store.dialect == "postgres":
                    self._store.execute("SELECT pg_advisory_xact_lock(hashtext('openprogram_audit_chain'))")
                last = self._store.fetchone(
                    "SELECT entry_hash FROM audit_chain ORDER BY seq DESC LIMIT 1"
                )
                prev_hash = str(last["entry_hash"]) if last is not None else _GENESIS_HASH
                entry_hash = _compute_entry_hash(
                    event_id=event_id,
                    ts=stamp,
                    category=category,
                    action=action,
                    actor_principal=actor_principal,
                    workspace_id=workspace_id,
                    resource=resource,
                    outcome=outcome,
                    metadata_json=meta_json,
                    prev_hash=prev_hash,
                )
                hmac_sig = hmac.new(sig_key, entry_hash.encode("ascii"), hashlib.sha256).hexdigest()
                cur = self._store.execute(
                    """
                    INSERT INTO audit_chain (
                        event_id, ts, category, action, actor_principal, workspace_id,
                        resource, outcome, metadata_json, prev_hash, entry_hash, hmac_sig
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    RETURNING seq
                    """,
                    (
                        event_id,
                        stamp,
                        str(category),
                        str(action),
                        actor_principal,
                        workspace_id,
                        resource,
                        str(outcome),
                        meta_json,
                        prev_hash,
                        entry_hash,
                        hmac_sig,
                    ),
                )
                seq_row = cur.fetchone()
                seq = int(seq_row["seq"]) if seq_row is not None else int(cur.lastrowid or 0)
        return AuditChainEntry(
            seq=seq,
            event_id=event_id,
            ts=stamp,
            category=str(category),
            action=str(action),
            actor_principal=actor_principal,
            workspace_id=workspace_id,
            resource=resource,
            outcome=str(outcome),
            metadata=clean_meta,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
            hmac_sig=hmac_sig,
        )

    def query(
        self,
        *,
        category: str | None = None,
        workspace_id: str | None = None,
        since: float | None = None,
        until: float | None = None,
        limit: int = 200,
    ) -> list[AuditChainEntry]:
        clauses: list[str] = []
        params: list[Any] = []
        if category is not None:
            clauses.append("category = ?")
            params.append(category)
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(workspace_id)
        if since is not None:
            clauses.append("ts >= ?")
            params.append(float(since))
        if until is not None:
            clauses.append("ts < ?")
            params.append(float(until))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM audit_chain {where} ORDER BY seq DESC LIMIT ?"
        params.append(max(1, min(int(limit), 10_000)))
        with self._lock:
            rows = self._store.fetchall(sql, tuple(params))
            return [self._row_to_entry(r) for r in rows]

    def verify_chain(self) -> AuditVerifyResult:
        sig_key = self._signing_key()
        with self._lock:
            rows = self._store.fetchall("SELECT * FROM audit_chain ORDER BY seq ASC")
        expected_prev = _GENESIS_HASH
        checked = 0
        for row in rows:
            checked += 1
            seq = int(row["seq"])
            if str(row["prev_hash"]) != expected_prev:
                return AuditVerifyResult(valid=False, checked=checked, broken_seq=seq, reason="prev_hash_mismatch")
            recomputed = _compute_entry_hash(
                event_id=str(row["event_id"]),
                ts=float(row["ts"]),
                category=str(row["category"]),
                action=str(row["action"]),
                actor_principal=row["actor_principal"],
                workspace_id=row["workspace_id"],
                resource=row["resource"],
                outcome=str(row["outcome"]),
                metadata_json=str(row["metadata_json"] or "{}"),
                prev_hash=expected_prev,
            )
            if not hmac.compare_digest(recomputed, str(row["entry_hash"])):
                return AuditVerifyResult(valid=False, checked=checked, broken_seq=seq, reason="entry_hash_mismatch")
            expected_sig = hmac.new(sig_key, recomputed.encode("ascii"), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected_sig, str(row["hmac_sig"])):
                return AuditVerifyResult(valid=False, checked=checked, broken_seq=seq, reason="hmac_sig_mismatch")
            expected_prev = recomputed
        return AuditVerifyResult(valid=True, checked=checked)

    def export_jsonl(self, **filters: Any) -> str:
        entries = list(reversed(self.query(**filters)))
        return "\n".join(json.dumps(asdict(e), ensure_ascii=False, default=str) for e in entries)

    def export_csv(self, **filters: Any) -> str:
        entries = list(reversed(self.query(**filters)))
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "seq", "event_id", "ts", "category", "action", "actor_principal",
            "workspace_id", "resource", "outcome", "metadata_json", "entry_hash", "prev_hash", "hmac_sig",
        ])
        for e in entries:
            writer.writerow([
                e.seq, e.event_id, e.ts, e.category, e.action, e.actor_principal or "",
                e.workspace_id or "", e.resource or "", e.outcome,
                json.dumps(e.metadata, ensure_ascii=False, sort_keys=True, default=str),
                e.entry_hash, e.prev_hash, e.hmac_sig,
            ])
        return buf.getvalue()

    # -- WORM retention locks & legal hold -----------------------------------

    @staticmethod
    def _retention_row_to_dict(row: Any | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
            "workspace_id": str(row["workspace_id"]),
            "retain_until": float(row["retain_until"]),
            "legal_hold": bool(int(row["legal_hold"])),
            "reason": str(row["reason"] or ""),
            "set_by": row["set_by"],
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def set_retention_lock(
        self,
        workspace_id: str,
        *,
        retain_until: float,
        legal_hold: bool = False,
        reason: str = "",
        set_by: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Set or extend a WORM retention lock and optional legal hold on a workspace."""
        ws = str(workspace_id or "").strip()
        if not ws:
            raise ValueError("workspace_id is required")
        if isinstance(retain_until, bool) or not isinstance(retain_until, (int, float)):
            raise ValueError("retain_until must be a finite number")
        until = float(retain_until)
        if not math.isfinite(until):
            raise ValueError("retain_until must be a finite number")
        ts = time.time() if now is None else float(now)
        hold_int = 1 if legal_hold else 0
        with self._lock:
            with self._store.transaction():
                existing = self._store.fetchone(
                    "SELECT * FROM audit_retention_locks WHERE workspace_id = ?", (ws,)
                )
                if existing is not None:
                    cur_until = float(existing["retain_until"])
                    cur_hold = bool(int(existing["legal_hold"]))
                    if cur_until > ts and until < cur_until:
                        raise ValueError("cannot shorten active WORM retention lock")
                    if cur_hold and not legal_hold:
                        raise ValueError("cannot clear active legal hold via set_retention_lock")
                    created_at = float(existing["created_at"])
                else:
                    created_at = ts
                self._store.execute(
                    """
                    INSERT INTO audit_retention_locks (
                        workspace_id, retain_until, legal_hold, reason, set_by, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(workspace_id) DO UPDATE SET
                        retain_until = excluded.retain_until,
                        legal_hold = excluded.legal_hold,
                        reason = excluded.reason,
                        set_by = excluded.set_by,
                        updated_at = excluded.updated_at
                    """,
                    (ws, until, hold_int, str(reason or ""), set_by, created_at, ts),
                )
            row = self._store.fetchone(
                "SELECT * FROM audit_retention_locks WHERE workspace_id = ?", (ws,)
            )
        self.append(
            category="compliance",
            action="retention_lock.set",
            outcome="success",
            actor_principal=set_by,
            workspace_id=ws,
            resource=f"retention:{ws}",
            metadata={"retain_until": until, "legal_hold": legal_hold, "reason": str(reason or "")},
            ts=ts,
        )
        return self._retention_row_to_dict(row)  # type: ignore[return-value]

    def release_legal_hold(
        self,
        workspace_id: str,
        *,
        set_by: str,
        reason: str = "",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Release an active legal hold while preserving any configured WORM retain_until date."""
        ws = str(workspace_id or "").strip()
        if not ws:
            raise ValueError("workspace_id is required")
        ts = time.time() if now is None else float(now)
        with self._lock:
            with self._store.transaction():
                row = self._store.fetchone(
                    "SELECT * FROM audit_retention_locks WHERE workspace_id = ?", (ws,)
                )
                if row is None:
                    return None
                self._store.execute(
                    """
                    UPDATE audit_retention_locks
                    SET legal_hold = 0, reason = ?, set_by = ?, updated_at = ?
                    WHERE workspace_id = ?
                    """,
                    (str(reason or row["reason"] or ""), set_by, ts, ws),
                )
                updated = self._store.fetchone(
                    "SELECT * FROM audit_retention_locks WHERE workspace_id = ?", (ws,)
                )
        self.append(
            category="compliance",
            action="legal_hold.released",
            outcome="success",
            actor_principal=set_by,
            workspace_id=ws,
            resource=f"retention:{ws}",
            metadata={"reason": str(reason or "")},
            ts=ts,
        )
        return self._retention_row_to_dict(updated)

    def get_retention_lock(self, workspace_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM audit_retention_locks WHERE workspace_id = ?", (str(workspace_id),)
            )
            return self._retention_row_to_dict(row)

    def list_retention_locks(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._store.fetchall(
                "SELECT * FROM audit_retention_locks ORDER BY workspace_id ASC"
            )
            return [self._retention_row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    def is_purge_blocked(
        self,
        workspace_id: str,
        *,
        now: float | None = None,
    ) -> tuple[bool, str | None]:
        ts = time.time() if now is None else float(now)
        lock = self.get_retention_lock(workspace_id)
        if lock is None:
            return False, None
        if lock["legal_hold"]:
            return True, "legal_hold"
        if lock["retain_until"] > ts:
            return True, "worm_retention_active"
        return False, None


_AUDIT_LOCK = threading.Lock()
_DEFAULT_AUDIT_STORE: AuditChainStore | None = None


def get_audit_chain_store() -> AuditChainStore:
    from openprogram.state.paths import get_state_dir

    global _DEFAULT_AUDIT_STORE
    with _AUDIT_LOCK:
        if _DEFAULT_AUDIT_STORE is None:
            sd = get_state_dir()
            _DEFAULT_AUDIT_STORE = AuditChainStore(sd / "audit" / "audit.db", state_dir=sd)
        return _DEFAULT_AUDIT_STORE


def reset_audit_chain_store() -> None:
    global _DEFAULT_AUDIT_STORE
    with _AUDIT_LOCK:
        st = _DEFAULT_AUDIT_STORE
        _DEFAULT_AUDIT_STORE = None
    if st is not None:
        st.close()


__all__ = [
    "AuditChainEntry",
    "AuditChainStore",
    "AuditVerifyResult",
    "get_audit_chain_store",
    "reset_audit_chain_store",
]
