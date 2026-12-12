"""AES-GCM encrypted hierarchical runtime SecretVault (org -> workspace -> project)."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import threading
import time
from typing import Any

from openprogram.state.secrets.envelope import (
    EnvelopeDecryptionError,
    decrypt_bytes,
    encrypt_bytes,
    resolve_keyring,
)
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store

_SECRET_VAULT_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create vault_secrets table and index",
        sql_sqlite=(
            "CREATE TABLE IF NOT EXISTS vault_secrets ("
            "scope_type TEXT NOT NULL, "
            "scope_id TEXT NOT NULL, "
            "name TEXT NOT NULL, "
            "env_name TEXT NOT NULL, "
            "cipher_json TEXT NOT NULL, "
            "description TEXT NOT NULL DEFAULT '', "
            "created_at REAL NOT NULL, "
            "updated_at REAL NOT NULL, "
            "PRIMARY KEY (scope_type, scope_id, name));"
            "CREATE INDEX IF NOT EXISTS idx_vault_scope ON vault_secrets(scope_type, scope_id);"
        ),
    ),
)

_VALID_SCOPES = frozenset({"org", "workspace", "project"})
_SAFE_SCOPE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SAFE_SECRET_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,127}$")
_SAFE_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


@dataclass(frozen=True)
class SecretMetadata:
    """Public metadata for a stored secret (never carries plaintext)."""

    scope_type: str
    scope_id: str
    name: str
    env_name: str
    description: str
    created_at: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope_type": self.scope_type,
            "scope_id": self.scope_id,
            "name": self.name,
            "env_name": self.env_name,
            "description": self.description,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _validate_scope(scope_type: str, scope_id: str) -> tuple[str, str]:
    st = str(scope_type or "").strip().lower()
    if st not in _VALID_SCOPES:
        raise ValueError(f"unsupported scope_type {scope_type!r}; expected one of {sorted(_VALID_SCOPES)}")
    sid = str(scope_id or "").strip()
    if not _SAFE_SCOPE_ID_RE.fullmatch(sid):
        raise ValueError(f"invalid scope_id: {scope_id!r}")
    return st, sid


def _validate_secret_name(name: str, env_name: str | None) -> tuple[str, str]:
    nm = str(name or "").strip()
    if not _SAFE_SECRET_NAME_RE.fullmatch(nm):
        raise ValueError(f"invalid secret name: {name!r}")
    ev = str(env_name if env_name is not None else nm).strip().upper().replace(".", "_").replace("-", "_")
    if not _SAFE_ENV_NAME_RE.fullmatch(ev):
        raise ValueError(f"invalid env_name: {env_name!r}")
    return nm, ev


class SecretVaultStore:
    """WAL SQLite / PostgreSQL vault storing AES-256-GCM encrypted secrets scoped by org/workspace/project."""

    def __init__(
        self,
        path: Path | str,
        *,
        state_dir: Path | None = None,
        store: RelationalStore | None = None,
    ) -> None:
        self.path = Path(path)
        self._state_dir = Path(state_dir) if state_dir is not None else get_state_dir()
        self._lock = threading.Lock()
        self._store = store or open_relational_store("secret_vault", self.path)
        self._store.apply_migrations("secret_vault", _SECRET_VAULT_MIGRATIONS)

    def close(self) -> None:
        with self._lock:
            self._store.close()

    @staticmethod
    def _row_to_meta(row: Any) -> SecretMetadata:
        return SecretMetadata(
            scope_type=str(row["scope_type"]),
            scope_id=str(row["scope_id"]),
            name=str(row["name"]),
            env_name=str(row["env_name"]),
            description=str(row["description"] or ""),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def set_secret(
        self,
        scope_type: str,
        scope_id: str,
        name: str,
        value: str,
        *,
        env_name: str | None = None,
        description: str = "",
    ) -> SecretMetadata:
        st, sid = _validate_scope(scope_type, scope_id)
        nm, ev = _validate_secret_name(name, env_name)
        if not isinstance(value, str) or not value:
            raise ValueError("secret value must be a non-empty string")
        env = encrypt_bytes(
            value.encode("utf-8"),
            state_dir=self._state_dir,
            aad=f"vault:{st}:{sid}:{nm}".encode("utf-8"),
        )
        cipher_json = json.dumps(env, ensure_ascii=False, separators=(",", ":"))
        now = time.time()
        desc = str(description or "")
        with self._lock:
            with self._store.transaction():
                existing = self._store.fetchone(
                    "SELECT created_at FROM vault_secrets WHERE scope_type = ? AND scope_id = ? AND name = ?",
                    (st, sid, nm),
                )
                created_at = float(existing["created_at"]) if existing is not None else now
                self._store.execute(
                    """
                    INSERT INTO vault_secrets (scope_type, scope_id, name, env_name, cipher_json, description, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(scope_type, scope_id, name) DO UPDATE SET
                        env_name = excluded.env_name,
                        cipher_json = excluded.cipher_json,
                        description = excluded.description,
                        updated_at = excluded.updated_at
                    """,
                    (st, sid, nm, ev, cipher_json, desc, created_at, now),
                )
        return SecretMetadata(
            scope_type=st,
            scope_id=sid,
            name=nm,
            env_name=ev,
            description=desc,
            created_at=created_at,
            updated_at=now,
        )

    def list_secrets(
        self,
        *,
        scope_type: str | None = None,
        scope_id: str | None = None,
    ) -> list[SecretMetadata]:
        clauses: list[str] = []
        params: list[Any] = []
        if scope_type is not None:
            st = str(scope_type).strip().lower()
            if st not in _VALID_SCOPES:
                raise ValueError(f"unsupported scope_type {scope_type!r}")
            clauses.append("scope_type = ?")
            params.append(st)
        if scope_id is not None:
            clauses.append("scope_id = ?")
            params.append(str(scope_id).strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT scope_type, scope_id, name, env_name, description, created_at, updated_at "
                f"FROM vault_secrets {where} ORDER BY scope_type, scope_id, name",
                tuple(params),
            )
            return [self._row_to_meta(r) for r in rows]

    def delete_secret(self, scope_type: str, scope_id: str, name: str) -> bool:
        st, sid = _validate_scope(scope_type, scope_id)
        nm = str(name or "").strip()
        with self._lock:
            cur = self._store.execute(
                "DELETE FROM vault_secrets WHERE scope_type = ? AND scope_id = ? AND name = ?",
                (st, sid, nm),
            )
            return int(cur.rowcount or 0) > 0

    def get_secret_value(self, scope_type: str, scope_id: str, name: str) -> str | None:
        st, sid = _validate_scope(scope_type, scope_id)
        nm = str(name or "").strip()
        with self._lock:
            row = self._store.fetchone(
                "SELECT cipher_json FROM vault_secrets WHERE scope_type = ? AND scope_id = ? AND name = ?",
                (st, sid, nm),
            )
        if row is None:
            return None
        try:
            env = json.loads(str(row["cipher_json"]))
        except ValueError as exc:
            raise EnvelopeDecryptionError(f"corrupted secret envelope for {st}:{sid}:{nm}") from exc
        raw = decrypt_bytes(env, state_dir=self._state_dir, aad=f"vault:{st}:{sid}:{nm}".encode("utf-8"))
        return raw.decode("utf-8")

    def resolve_env(
        self,
        *,
        org_id: str | None = None,
        workspace_id: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, str]:
        """Resolve merged env vars in precedence order: org -> workspace -> project."""
        merged: dict[str, str] = {}
        tiers: list[tuple[str, str]] = []
        if org_id and str(org_id).strip():
            tiers.append(("org", str(org_id).strip()))
        if workspace_id and str(workspace_id).strip():
            tiers.append(("workspace", str(workspace_id).strip()))
        if project_id and str(project_id).strip():
            tiers.append(("project", str(project_id).strip()))
        for st, sid in tiers:
            with self._lock:
                rows = self._store.fetchall(
                    "SELECT name, env_name, cipher_json FROM vault_secrets WHERE scope_type = ? AND scope_id = ?",
                    (st, sid),
                )
            for row in rows:
                nm = str(row["name"])
                ev = str(row["env_name"])
                try:
                    env = json.loads(str(row["cipher_json"]))
                except ValueError as exc:
                    raise EnvelopeDecryptionError(f"corrupted secret envelope for {st}:{sid}:{nm}") from exc
                merged[ev] = decrypt_bytes(
                    env,
                    state_dir=self._state_dir,
                    aad=f"vault:{st}:{sid}:{nm}".encode("utf-8"),
                ).decode("utf-8")
        return merged

    def purge_workspace(self, workspace_id: str) -> int:
        ws = str(workspace_id or "").strip()
        if not ws:
            return 0
        with self._lock:
            cur = self._store.execute(
                "DELETE FROM vault_secrets WHERE scope_type = 'workspace' AND scope_id = ?",
                (ws,),
            )
            return int(cur.rowcount or 0)

    def reencrypt_all(self, *, target_kid: str | None = None) -> dict[str, Any]:
        """Re-encrypt all stored vault secrets under the active master key ID."""
        now = time.time()
        total = 0
        reencrypted = 0
        skipped = 0
        with self._lock:
            active_kid, resolved_keys = resolve_keyring(self._state_dir)
            if target_kid is not None and str(target_kid) != active_kid:
                raise ValueError(f"target_kid {target_kid!r} does not match active key {active_kid!r}")
            active_key = resolved_keys[active_kid]
            with self._store.transaction():
                rows = self._store.fetchall(
                    "SELECT scope_type, scope_id, name, cipher_json FROM vault_secrets ORDER BY scope_type, scope_id, name"
                )
                for row in rows:
                    total += 1
                    st = str(row["scope_type"])
                    sid = str(row["scope_id"])
                    nm = str(row["name"])
                    try:
                        env = json.loads(str(row["cipher_json"]))
                    except ValueError as exc:
                        raise EnvelopeDecryptionError(f"corrupted secret envelope for {st}:{sid}:{nm}") from exc
                    aad = f"vault:{st}:{sid}:{nm}".encode("utf-8")
                    plaintext = decrypt_bytes(
                        env,
                        state_dir=self._state_dir,
                        keyring=resolved_keys,
                        aad=aad,
                    )
                    if isinstance(env, dict) and str(env.get("kid") or "") == active_kid:
                        skipped += 1
                        continue
                    new_env = encrypt_bytes(plaintext, master_key=active_key, aad=aad)
                    new_cipher = json.dumps(new_env, ensure_ascii=False, separators=(",", ":"))
                    self._store.execute(
                        "UPDATE vault_secrets SET cipher_json = ?, updated_at = ? "
                        "WHERE scope_type = ? AND scope_id = ? AND name = ?",
                        (new_cipher, now, st, sid, nm),
                    )
                    reencrypted += 1
        return {
            "total": total,
            "reencrypted": reencrypted,
            "skipped": skipped,
            "active_kid": active_kid,
        }


_VAULT_LOCK = threading.Lock()
_DEFAULT_VAULT: SecretVaultStore | None = None


def get_secret_vault() -> SecretVaultStore:
    global _DEFAULT_VAULT
    with _VAULT_LOCK:
        if _DEFAULT_VAULT is None:
            sd = get_state_dir()
            _DEFAULT_VAULT = SecretVaultStore(sd / "secrets" / "secrets.db", state_dir=sd)
        return _DEFAULT_VAULT


def reset_secret_vault() -> None:
    global _DEFAULT_VAULT
    with _VAULT_LOCK:
        vault = _DEFAULT_VAULT
        _DEFAULT_VAULT = None
    if vault is not None:
        vault.close()


__all__ = [
    "SecretMetadata",
    "SecretVaultStore",
    "get_secret_vault",
    "reset_secret_vault",
]
