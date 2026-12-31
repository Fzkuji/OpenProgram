"""Tamper-evident hash-chained and HMAC-signed WAL SQLite audit log."""
from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
import hashlib
import hmac
import io
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable
import uuid

_log = logging.getLogger(__name__)
_AUDIT_HOOK_LOCK = threading.Lock()
_AUDIT_ENTRY_HOOKS: list[Callable[["AuditChainEntry"], None]] = []


def register_audit_entry_hook(hook: Callable[["AuditChainEntry"], None]) -> None:
    """Register an idempotent process-wide callback notified after every appended audit entry."""
    with _AUDIT_HOOK_LOCK:
        if all(existing is not hook for existing in _AUDIT_ENTRY_HOOKS):
            _AUDIT_ENTRY_HOOKS.append(hook)


from openprogram.state.secrets.envelope import resolve_keyring, resolve_master_key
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
    SchemaMigration(
        version=2,
        description="add key_id column to audit_chain for multi-key verification",
        sql_sqlite="ALTER TABLE audit_chain ADD COLUMN key_id TEXT NOT NULL DEFAULT '';",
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
    key_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "event_id": self.event_id,
            "ts": self.ts,
            "category": self.category,
            "action": self.action,
            "actor_principal": self.actor_principal,
            "workspace_id": self.workspace_id,
            "resource": self.resource,
            "outcome": self.outcome,
            "metadata": dict(self.metadata),
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "hmac_sig": self.hmac_sig,
            "key_id": self.key_id,
        }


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
    """Append-only WAL SQLite audit chain with cryptographic tamper detection."""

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

    def _resolve_key_state_dir(self) -> Path:
        if self._state_dir_override is not None:
            return self._state_dir_override
        import os

        if os.environ.get("OPENPROGRAM_DATA_DIR"):
            from openprogram.state.paths import get_state_dir

            return get_state_dir()
        return self.path.parent.parent if self.path.parent.name == "audit" else self.path.parent

    def _signing_key_with_id(self) -> tuple[str, bytes]:
        if self._explicit_key is not None:
            return "", self._explicit_key
        return resolve_master_key(self._resolve_key_state_dir())

    def _signing_key(self) -> bytes:
        _, key = self._signing_key_with_id()
        return key

    def _verification_keyring(self) -> tuple[str, dict[str, bytes]]:
        if self._explicit_key is not None:
            return "", {"": self._explicit_key}
        return resolve_keyring(self._resolve_key_state_dir())

    def close(self) -> None:
        with self._lock:
            self._store.close()

    @staticmethod
    def _row_key_id(row: Any) -> str:
        try:
            return str(row["key_id"] or "")
        except (KeyError, IndexError, TypeError):
            return ""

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
            key_id=AuditChainStore._row_key_id(row),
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
        from openprogram.state.secrets.removal import PIIRedactionPolicy, redact_pii_and_secrets

        event_id = f"aud_{uuid.uuid4().hex[:16]}"
        stamp = round(time.time() if ts is None else float(ts), 6)
        raw_meta = dict(metadata or {})
        clean_meta = (
            redact_pii_and_secrets(raw_meta, policy=PIIRedactionPolicy(redact_ipv4=False))
            if redact_pii
            else raw_meta
        )
        meta_json = json.dumps(clean_meta, ensure_ascii=False, sort_keys=True, default=str)
        sig_kid, sig_key = self._signing_key_with_id()
        with self._lock:
            with self._store.transaction():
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
                hmac_payload = (
                    f"{sig_kid}:{entry_hash}".encode("ascii")
                    if sig_kid
                    else entry_hash.encode("ascii")
                )
                hmac_sig = hmac.new(sig_key, hmac_payload, hashlib.sha256).hexdigest()
                cur = self._store.execute(
                    """
                    INSERT INTO audit_chain (
                        event_id, ts, category, action, actor_principal, workspace_id,
                        resource, outcome, metadata_json, prev_hash, entry_hash, hmac_sig, key_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        sig_kid,
                    ),
                )
                seq_row = cur.fetchone()
                seq = int(seq_row["seq"]) if seq_row is not None else int(cur.lastrowid or 0)
        entry = AuditChainEntry(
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
            key_id=sig_kid,
        )
        with _AUDIT_HOOK_LOCK:
            hooks = list(_AUDIT_ENTRY_HOOKS)
        for hook in hooks:
            try:
                hook(entry)
            except Exception:
                _log.debug("audit entry hook failed", exc_info=True)
        return entry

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
        active_kid, keyring = self._verification_keyring()
        with self._lock:
            rows = self._store.fetchall("SELECT * FROM audit_chain ORDER BY seq ASC")
        expected_prev = _GENESIS_HASH
        checked = 0
        seen_v2 = False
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
            got_sig = str(row["hmac_sig"])
            row_kid = self._row_key_id(row)
            if self._explicit_key is not None:
                if seen_v2 and not row_kid:
                    return AuditVerifyResult(valid=False, checked=checked, broken_seq=seq, reason="key_id_downgrade")
                if row_kid:
                    seen_v2 = True
                payload_sig = (
                    f"{row_kid}:{recomputed}".encode("ascii")
                    if row_kid
                    else recomputed.encode("ascii")
                )
                expected_sig = hmac.new(self._explicit_key, payload_sig, hashlib.sha256).hexdigest()
                if not hmac.compare_digest(expected_sig, got_sig):
                    return AuditVerifyResult(valid=False, checked=checked, broken_seq=seq, reason="hmac_sig_mismatch")
            else:
                if row_kid:
                    seen_v2 = True
                    key_bytes = keyring.get(row_kid)
                    if key_bytes is None:
                        return AuditVerifyResult(valid=False, checked=checked, broken_seq=seq, reason="unknown_key_id")
                    expected_sig = hmac.new(
                        key_bytes,
                        f"{row_kid}:{recomputed}".encode("ascii"),
                        hashlib.sha256,
                    ).hexdigest()
                    if not hmac.compare_digest(expected_sig, got_sig):
                        return AuditVerifyResult(valid=False, checked=checked, broken_seq=seq, reason="hmac_sig_mismatch")
                else:
                    if seen_v2:
                        return AuditVerifyResult(valid=False, checked=checked, broken_seq=seq, reason="key_id_downgrade")
                    # v1 legacy rows without recorded key_id (only valid before any v2 key_id row).
                    matched = False
                    if active_kid and active_kid in keyring:
                        cand_sig = hmac.new(keyring[active_kid], recomputed.encode("ascii"), hashlib.sha256).hexdigest()
                        matched = hmac.compare_digest(cand_sig, got_sig)
                    if not matched:
                        for kid, kb in keyring.items():
                            if kid == active_kid:
                                continue
                            cand_sig = hmac.new(kb, recomputed.encode("ascii"), hashlib.sha256).hexdigest()
                            if hmac.compare_digest(cand_sig, got_sig):
                                matched = True
                                break
                    if not matched:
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
    "register_audit_entry_hook",
    "reset_audit_chain_store",
]
