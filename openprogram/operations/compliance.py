"""Signed SOC2 / ISO27001 compliance evidence bundle generation and verification."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from pathlib import Path
import os
import sqlite3
import time
from typing import Any, Mapping

from openprogram.operations.telemetry.trace_store import TraceAnalyticsStore
from openprogram.state.audit_chain import AuditChainStore
from openprogram.state.secrets.envelope import (
    check_rotation_policy,
    resolve_keyring,
    resolve_master_key,
    rotate_master_key,
)
from openprogram.state.org_hierarchy import OrgHierarchyStore
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import configured_relational_dialect, open_relational_store
from openprogram.state.secrets.vault import SecretVaultStore

_log = logging.getLogger(__name__)
VALID_FRAMEWORKS = frozenset({"soc2", "iso27001", "all"})


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode(
        "utf-8"
    )


def _safe_count(db_path: Path, query: str, params: tuple[Any, ...] = ()) -> int:
    if not db_path.is_file():
        return 0
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        row = conn.execute(query, params).fetchone()
        return int(row[0] or 0) if row is not None else 0
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def _safe_relational_count(target: Any, query: str, params: tuple[Any, ...] = ()) -> int:
    try:
        if hasattr(target, "fetchone") and callable(target.fetchone):
            row = target.fetchone(query, params)
        elif hasattr(target, "_store") and hasattr(target._store, "fetchone"):
            row = target._store.fetchone(query, params)
        elif hasattr(target, "_conn") and hasattr(target._conn, "execute"):
            row = target._conn.execute(query, params).fetchone()
        elif hasattr(target, "execute"):
            row = target.execute(query, params).fetchone()
        else:
            return 0
        return int(row[0] or 0) if row is not None else 0
    except Exception as exc:  # noqa: BLE001 - handle sqlite3.Error and psycopg.Error (e.g. UndefinedTable) uniformly
        _log.debug("relational count query failed (%s): %s", type(exc).__name__, exc)
        return 0


def _postgres_table_exists(store: Any, table_name: str) -> bool:
    try:
        row = store.fetchone("SELECT to_regclass(?)", (table_name,))
        return row is not None and row[0] is not None
    except Exception as exc:  # noqa: BLE001
        _log.debug("postgres to_regclass(%s) failed: %s", table_name, exc)
        return False


def _has_master_key(state_dir: Path) -> bool:
    return (
        (state_dir / "master.key").is_file()
        or (state_dir / "master.keyring.json").is_file()
        or bool(os.environ.get("OPENPROGRAM_MASTER_KEY") or os.environ.get("OPENPROGRAM_KMS_BACKEND"))
    )


class ComplianceEvidenceBuilder:
    """Assembles HMAC-signed compliance posture evidence without exposing secret values."""

    def __init__(
        self,
        *,
        state_dir: Path | str | None = None,
        audit_store: AuditChainStore | None = None,
        api_keys_relational: Any | None = None,
        org_store: Any | None = None,
        secret_vault: Any | None = None,
        trace_store: Any | None = None,
    ) -> None:
        self._state_dir = Path(state_dir) if state_dir is not None else Path(get_state_dir())
        self._audit_store = audit_store
        self._api_keys_relational = api_keys_relational
        self._org_store = org_store
        self._secret_vault = secret_vault
        self._trace_store = trace_store

    def _collect_audit_summary(self, *, is_postgres: bool, workspace_id: str | None) -> dict[str, Any]:
        audit_db = self._state_dir / "audit" / "audit.db"
        chain = self._audit_store
        close_after = False
        if chain is None and (is_postgres or audit_db.is_file()):
            chain = AuditChainStore(audit_db, state_dir=self._state_dir)
            close_after = True
        if chain is None:
            return {
                "enabled": False,
                "chain_valid": False,
                "checked_entries": 0,
                "broken_seq": None,
                "retention_locks": [],
            }
        try:
            ver = chain.verify_chain()
            locks = chain.list_retention_locks()
            if workspace_id is not None:
                locks = [lk for lk in locks if lk["workspace_id"] == workspace_id]
            return {
                "enabled": True,
                "chain_valid": bool(ver.valid),
                "checked_entries": int(ver.checked),
                "broken_seq": ver.broken_seq,
                "retention_locks": locks,
            }
        finally:
            if close_after:
                chain.close()

    def build_bundle(
        self,
        *,
        framework: str = "all",
        workspace_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        fw = str(framework or "all").strip().lower()
        if fw not in VALID_FRAMEWORKS:
            raise ValueError(f"unsupported framework: {framework!r}")
        ts = time.time() if now is None else float(now)
        is_postgres = configured_relational_dialect() == "postgres"

        # 1. Tamper-evident audit chain + WORM retention posture
        audit_summary = self._collect_audit_summary(is_postgres=is_postgres, workspace_id=workspace_id)

        # 2. RBAC & API key inventory (zero key hashes or plaintext)
        keys_db = self._state_dir / "api_keys.db"
        key_total_q = (
            "SELECT COUNT(*) FROM api_keys WHERE workspace_id = ?"
            if workspace_id
            else "SELECT COUNT(*) FROM api_keys"
        )
        key_rev_q = (
            "SELECT COUNT(*) FROM api_keys WHERE revoked_at IS NOT NULL AND workspace_id = ?"
            if workspace_id
            else "SELECT COUNT(*) FROM api_keys WHERE revoked_at IS NOT NULL"
        )
        key_params = (workspace_id,) if workspace_id else ()
        if self._api_keys_relational is not None:
            total_keys = _safe_relational_count(self._api_keys_relational, key_total_q, key_params)
            revoked_keys = _safe_relational_count(self._api_keys_relational, key_rev_q, key_params)
        elif is_postgres:
            keys_rel = open_relational_store("rbac_api_keys", keys_db)
            try:
                if _postgres_table_exists(keys_rel, "api_keys"):
                    total_keys = _safe_relational_count(keys_rel, key_total_q, key_params)
                    revoked_keys = _safe_relational_count(keys_rel, key_rev_q, key_params)
                else:
                    total_keys = 0
                    revoked_keys = 0
            finally:
                keys_rel.close()
        else:
            total_keys = _safe_count(keys_db, key_total_q, key_params)
            revoked_keys = _safe_count(keys_db, key_rev_q, key_params)
        active_keys = max(0, total_keys - revoked_keys)

        # 3. Organization / Workspace hierarchy counts
        org_db = self._state_dir / "identity" / "org_hierarchy.db"
        if self._org_store is not None:
            org_counts = {
                "organizations": _safe_relational_count(self._org_store, "SELECT COUNT(*) FROM organizations"),
                "workspaces": _safe_relational_count(self._org_store, "SELECT COUNT(*) FROM workspaces"),
                "projects": _safe_relational_count(self._org_store, "SELECT COUNT(*) FROM projects"),
            }
        elif is_postgres:
            org_store = OrgHierarchyStore(org_db)
            try:
                org_counts = {
                    "organizations": _safe_relational_count(org_store, "SELECT COUNT(*) FROM organizations"),
                    "workspaces": _safe_relational_count(org_store, "SELECT COUNT(*) FROM workspaces"),
                    "projects": _safe_relational_count(org_store, "SELECT COUNT(*) FROM projects"),
                }
            finally:
                org_store.close()
        else:
            org_counts = {
                "organizations": _safe_count(org_db, "SELECT COUNT(*) FROM organizations"),
                "workspaces": _safe_count(org_db, "SELECT COUNT(*) FROM workspaces"),
                "projects": _safe_count(org_db, "SELECT COUNT(*) FROM projects"),
            }

        # 4. Envelope encryption & Secret vault metadata inventory (metadata only)
        secrets_db = self._state_dir / "secrets" / "secrets.db"
        secret_q = (
            "SELECT COUNT(*) FROM vault_secrets WHERE scope_id = ?"
            if workspace_id
            else "SELECT COUNT(*) FROM vault_secrets"
        )
        secret_p = (workspace_id,) if workspace_id else ()
        if self._secret_vault is not None:
            secret_count = _safe_relational_count(self._secret_vault, secret_q, secret_p)
        elif is_postgres:
            vault = SecretVaultStore(secrets_db, state_dir=self._state_dir)
            try:
                secret_count = _safe_relational_count(vault, secret_q, secret_p)
            finally:
                vault.close()
        else:
            secret_count = _safe_count(secrets_db, secret_q, secret_p)
        master_key_present = _has_master_key(self._state_dir)
        kms_rotation = check_rotation_policy(self._state_dir, now=ts) if master_key_present else {
            "status": "uninitialized",
            "rotation_due": False,
            "active_kid": None,
            "active_key_age_days": 0.0,
            "max_key_age_days": 90.0,
            "key_count": 0,
        }

        # 5. Telemetry & Trace analytics posture
        trace_db = self._state_dir / "telemetry" / "trace_analytics.db"
        trace_q = (
            "SELECT COUNT(*) FROM traces WHERE workspace_id = ?"
            if workspace_id
            else "SELECT COUNT(*) FROM traces"
        )
        trace_p = (workspace_id,) if workspace_id else ()
        if self._trace_store is not None:
            trace_count = _safe_relational_count(self._trace_store, trace_q, trace_p)
        elif is_postgres:
            t_store = TraceAnalyticsStore(db_path=trace_db)
            try:
                trace_count = _safe_relational_count(t_store, trace_q, trace_p)
            finally:
                t_store.close()
        else:
            trace_count = _safe_count(trace_db, trace_q, trace_p)

        # 6. Deterministic control evaluation
        controls: list[dict[str, Any]] = []
        if fw in {"soc2", "all"}:
            controls.extend([
                {
                    "framework": "soc2",
                    "control_id": "CC6.1",
                    "title": "Logical Access & Scoped API Key Controls",
                    "status": "pass",
                    "detail": {"active_keys": active_keys, "revoked_keys": revoked_keys, "orgs": org_counts},
                },
                {
                    "framework": "soc2",
                    "control_id": "CC6.6",
                    "title": "Encryption at Rest & Envelope Key Isolation",
                    "status": (
                        "partial"
                        if not master_key_present or kms_rotation.get("rotation_due")
                        else "pass"
                    ),
                    "detail": {
                        "master_key_present": master_key_present,
                        "encrypted_secrets_count": secret_count,
                        "kms_rotation": kms_rotation,
                    },
                },
                {
                    "framework": "soc2",
                    "control_id": "CC7.2",
                    "title": "Tamper-Evident Security Monitoring & Traceability",
                    "status": (
                        "partial"
                        if not audit_summary["enabled"]
                        else ("pass" if audit_summary["chain_valid"] else "fail")
                    ),
                    "detail": {
                        "audit_chain_valid": audit_summary["chain_valid"],
                        "checked_entries": audit_summary["checked_entries"],
                        "recorded_traces": trace_count,
                    },
                },
                {
                    "framework": "soc2",
                    "control_id": "CC8.1",
                    "title": "WORM Retention & Legal Hold Governance",
                    "status": "pass",
                    "detail": {"retention_lock_count": len(audit_summary["retention_locks"])},
                },
            ])
        if fw in {"iso27001", "all"}:
            controls.extend([
                {
                    "framework": "iso27001",
                    "control_id": "A.8.15",
                    "title": "Immutable Event Logging & Chain Verification",
                    "status": (
                        "partial"
                        if not audit_summary["enabled"]
                        else ("pass" if audit_summary["chain_valid"] else "fail")
                    ),
                    "detail": {
                        "audit_chain_valid": audit_summary["chain_valid"],
                        "checked_entries": audit_summary["checked_entries"],
                    },
                },
                {
                    "framework": "iso27001",
                    "control_id": "A.8.24",
                    "title": "Cryptographic Key & Secret Vault Governance",
                    "status": (
                        "partial"
                        if not master_key_present or kms_rotation.get("rotation_due")
                        else "pass"
                    ),
                    "detail": {
                        "master_key_present": master_key_present,
                        "encrypted_secrets_count": secret_count,
                        "kms_rotation": kms_rotation,
                    },
                },
            ])

        evidence = {
            "schema_version": "1.0",
            "framework": fw,
            "storage_dialect": "postgres" if is_postgres else "sqlite",
            "workspace_id": workspace_id,
            "generated_at": ts,
            "audit": audit_summary,
            "access_control": {"active_keys": active_keys, "revoked_keys": revoked_keys, "hierarchy": org_counts},
            "cryptography": {
                "master_key_present": master_key_present,
                "encrypted_secrets_count": secret_count,
                "kms_rotation": kms_rotation,
            },
            "observability": {"recorded_traces": trace_count},
            "controls": controls,
        }
        canonical = _canonical_json(evidence)
        payload_sha256 = hashlib.sha256(canonical).hexdigest()
        key_id, key_bytes = resolve_master_key(self._state_dir)
        sig = hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()
        return {
            "evidence": evidence,
            "signature": {
                "alg": "HMAC-SHA256",
                "key_id": key_id,
                "payload_sha256": payload_sha256,
                "hmac_sha256": sig,
            },
        }


def verify_evidence_bundle(
    bundle: Mapping[str, Any],
    *,
    state_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Verify integrity SHA-256 and HMAC-SHA256 signature of a compliance evidence bundle."""
    if not isinstance(bundle, Mapping):
        return {"valid": False, "reason": "invalid_bundle_type", "payload_sha256": ""}
    evidence = bundle.get("evidence")
    sig_block = bundle.get("signature")
    if not isinstance(evidence, Mapping) or not isinstance(sig_block, Mapping):
        return {"valid": False, "reason": "missing_evidence_or_signature", "payload_sha256": ""}
    if str(sig_block.get("alg") or "") != "HMAC-SHA256":
        return {"valid": False, "reason": "unsupported_algorithm", "payload_sha256": ""}
    canonical = _canonical_json(evidence)
    computed_sha = hashlib.sha256(canonical).hexdigest()
    claimed_sha = str(sig_block.get("payload_sha256") or "")
    if not hmac.compare_digest(computed_sha, claimed_sha):
        return {"valid": False, "reason": "payload_hash_mismatch", "payload_sha256": computed_sha}
    sd = Path(state_dir) if state_dir is not None else Path(get_state_dir())
    claimed_key_id = str(sig_block.get("key_id") or "")
    if not claimed_key_id:
        return {"valid": False, "reason": "key_id_mismatch", "payload_sha256": computed_sha}
    _active_kid, keyring = resolve_keyring(sd)
    key_bytes = keyring.get(claimed_key_id)
    if key_bytes is None:
        return {"valid": False, "reason": "key_id_mismatch", "payload_sha256": computed_sha}
    expected_hmac = hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()
    claimed_hmac = str(sig_block.get("hmac_sha256") or "")
    if not hmac.compare_digest(expected_hmac, claimed_hmac):
        return {"valid": False, "reason": "hmac_signature_mismatch", "payload_sha256": computed_sha}
    return {"valid": True, "reason": None, "payload_sha256": computed_sha}


def rotate_and_reencrypt(
    state_dir: Path | str | None = None,
    *,
    new_master_key: bytes | None = None,
    reencrypt_vault: bool = True,
    record_audit: bool = True,
    actor_principal: str | None = None,
) -> dict[str, Any]:
    """Rotate master key, re-encrypt SecretVault entries under the new active kid, and log an audit entry."""
    base = Path(state_dir) if state_dir is not None else Path(get_state_dir())
    old_kid, next_kid = rotate_master_key(base, new_master_key=new_master_key)
    vault_stats: dict[str, Any] | None = None
    audit_recorded = False
    is_postgres = configured_relational_dialect() == "postgres"
    reencrypt_err: Exception | None = None

    if reencrypt_vault:
        secrets_db = base / "secrets" / "secrets.db"
        if secrets_db.is_file() or is_postgres:
            vault = SecretVaultStore(secrets_db, state_dir=base)
            try:
                vault_stats = vault.reencrypt_all(target_kid=next_kid)
            except Exception as exc:
                reencrypt_err = exc
            finally:
                vault.close()

    if record_audit:
        audit_db = base / "audit" / "audit.db"
        if audit_db.is_file() or is_postgres:
            audit = AuditChainStore(audit_db, state_dir=base)
            try:
                meta: dict[str, Any] = {
                    "previous_kid": old_kid,
                    "active_kid": next_kid,
                    "vault_reencrypted": int((vault_stats or {}).get("reencrypted") or 0),
                }
                if reencrypt_err is not None:
                    meta["error"] = f"{type(reencrypt_err).__name__}: {reencrypt_err}"
                audit.append(
                    category="security",
                    action="kms_rotated",
                    outcome="partial_failure" if reencrypt_err is not None else "success",
                    actor_principal=actor_principal,
                    resource=next_kid,
                    metadata=meta,
                )
                audit_recorded = True
            finally:
                audit.close()

    if reencrypt_err is not None:
        raise reencrypt_err

    return {
        "previous_kid": old_kid,
        "active_kid": next_kid,
        "vault": vault_stats,
        "audit_recorded": audit_recorded,
    }


__all__ = [
    "ComplianceEvidenceBuilder",
    "VALID_FRAMEWORKS",
    "rotate_and_reencrypt",
    "verify_evidence_bundle",
]
