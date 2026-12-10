"""Multi-tenant BYOK upstream provider deployment pools and failover policies."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse
import uuid

from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)

_log = logging.getLogger(__name__)

_SQL_SQLITE_V1 = """
CREATE TABLE IF NOT EXISTS tenant_provider_deployments (
    deployment_id TEXT PRIMARY KEY,
    scope_type TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    secret_scope_type TEXT NOT NULL,
    secret_scope_id TEXT NOT NULL,
    secret_name TEXT NOT NULL,
    base_url TEXT NOT NULL DEFAULT '',
    region TEXT NOT NULL DEFAULT '',
    model_alias TEXT NOT NULL DEFAULT '',
    headers_json TEXT NOT NULL DEFAULT '{}',
    weight INTEGER NOT NULL DEFAULT 100,
    rpm_limit INTEGER,
    tpm_limit INTEGER,
    billing_mode TEXT NOT NULL DEFAULT 'byok',
    markup_bps INTEGER NOT NULL DEFAULT 0,
    priority INTEGER NOT NULL DEFAULT 100,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tpd_scope_provider
    ON tenant_provider_deployments(scope_type, scope_id, provider);
CREATE INDEX IF NOT EXISTS idx_tpd_provider_enabled
    ON tenant_provider_deployments(provider, enabled);
CREATE TABLE IF NOT EXISTS tenant_provider_policies (
    scope_type TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    byok_only INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (scope_type, scope_id, provider)
);
"""

_SQL_POSTGRES_V1 = _SQL_SQLITE_V1.replace(" REAL NOT NULL", " DOUBLE PRECISION NOT NULL")

_POOL_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create tenant_provider_deployments and tenant_provider_policies tables",
        sql_sqlite=_SQL_SQLITE_V1,
        sql_postgres=_SQL_POSTGRES_V1,
    ),
)

_VALID_SCOPES = frozenset({"org", "workspace"})
_VALID_BILLING_MODES = frozenset({"byok", "platform"})
_SAFE_SCOPE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SAFE_PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_SAFE_DEPLOYMENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_SAFE_SECRET_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,127}$")


def _validate_scope(scope_type: str, scope_id: str) -> tuple[str, str]:
    st = str(scope_type or "").strip().lower()
    if st not in _VALID_SCOPES:
        raise ValueError(f"scope_type must be 'org' or 'workspace', got {scope_type!r}")
    sid = str(scope_id or "").strip()
    if not _SAFE_SCOPE_ID_RE.fullmatch(sid):
        raise ValueError(f"invalid scope_id: {scope_id!r}")
    return st, sid


def _validate_provider(provider: str, *, allow_wildcard: bool = False) -> str:
    prov = str(provider or "").strip().lower()
    if allow_wildcard and prov == "*":
        return "*"
    if not _SAFE_PROVIDER_RE.fullmatch(prov):
        raise ValueError(f"invalid provider name: {provider!r}")
    return prov


def _int_bound(val: Any, name: str, *, minimum: int, maximum: int) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be an integer")
    if val < minimum or val > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return int(val)


def _optional_pos_int(val: Any, name: str) -> int | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or val < 1 or val > 100_000_000:
        raise ValueError(f"{name} must be None or a positive integer")
    return int(val)


def _validate_base_url(base_url: str | None) -> str:
    url = str(base_url or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"base_url must be empty or a valid http(s) URL, got {base_url!r}")
    return url


def _validate_headers(headers: dict[str, Any] | None) -> dict[str, str]:
    if headers is None:
        return {}
    if not isinstance(headers, dict):
        raise ValueError("headers must be an object mapping header names to string values")
    cleaned: dict[str, str] = {}
    for k, v in headers.items():
        ks = str(k or "").strip()
        if not ks or "\n" in ks or "\r" in ks:
            raise ValueError(f"invalid header name: {k!r}")
        if not isinstance(v, (str, int, float)) or isinstance(v, bool):
            raise ValueError(f"header {ks!r} value must be a scalar string")
        vs = str(v)
        if "\n" in vs or "\r" in vs:
            raise ValueError(f"invalid header value for {ks!r}")
        cleaned[ks] = vs
    return cleaned


@dataclass(frozen=True)
class ProviderDeployment:
    """Metadata for a single tenant-scoped upstream provider deployment (never holds secrets)."""

    deployment_id: str
    scope_type: str
    scope_id: str
    provider: str
    label: str
    secret_scope_type: str
    secret_scope_id: str
    secret_name: str
    base_url: str
    region: str
    model_alias: str
    headers: dict[str, str]
    weight: int
    rpm_limit: int | None
    tpm_limit: int | None
    billing_mode: str
    markup_bps: int
    priority: int
    enabled: bool
    created_at: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TenantProviderPolicy:
    """Tenant policy governing fallback behavior for an upstream provider or '*'."""

    scope_type: str
    scope_id: str
    provider: str
    byok_only: bool
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class TenantProviderPoolStore:
    """RelationalStore-backed repository for tenant BYOK upstream deployments and policies."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.dialect = configured_relational_dialect() if store is None else store.dialect
        resolved = db_path or self._default_path()
        self.db_path = resolved
        if store is not None:
            self._store = store
        else:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            self._store = open_relational_store("tenant_provider_pools", resolved)
        self._store.apply_migrations("tenant_provider_pools", _POOL_MIGRATIONS)

    @staticmethod
    def _default_path() -> Path:
        return get_state_dir() / "identity" / "provider_pools.sqlite"

    def close(self) -> None:
        with self._lock:
            self._store.close()

    @staticmethod
    def _row_to_deployment(row: Any) -> ProviderDeployment:
        raw_headers = row["headers_json"] or "{}"
        try:
            parsed_headers = json.loads(str(raw_headers))
            headers = {str(k): str(v) for k, v in parsed_headers.items()} if isinstance(parsed_headers, dict) else {}
        except ValueError:
            headers = {}
        rpm_raw = row["rpm_limit"]
        tpm_raw = row["tpm_limit"]
        return ProviderDeployment(
            deployment_id=str(row["deployment_id"]),
            scope_type=str(row["scope_type"]),
            scope_id=str(row["scope_id"]),
            provider=str(row["provider"]),
            label=str(row["label"] or ""),
            secret_scope_type=str(row["secret_scope_type"]),
            secret_scope_id=str(row["secret_scope_id"]),
            secret_name=str(row["secret_name"]),
            base_url=str(row["base_url"] or ""),
            region=str(row["region"] or ""),
            model_alias=str(row["model_alias"] or ""),
            headers=headers,
            weight=int(row["weight"]),
            rpm_limit=int(rpm_raw) if rpm_raw is not None else None,
            tpm_limit=int(tpm_raw) if tpm_raw is not None else None,
            billing_mode=str(row["billing_mode"] or "byok"),
            markup_bps=int(row["markup_bps"] or 0),
            priority=int(row["priority"] or 100),
            enabled=bool(int(row["enabled"])),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    @staticmethod
    def _row_to_policy(row: Any) -> TenantProviderPolicy:
        return TenantProviderPolicy(
            scope_type=str(row["scope_type"]),
            scope_id=str(row["scope_id"]),
            provider=str(row["provider"]),
            byok_only=bool(int(row["byok_only"])),
            updated_at=float(row["updated_at"]),
        )

    def upsert_deployment(
        self,
        *,
        scope_type: str,
        scope_id: str,
        provider: str,
        secret_name: str,
        deployment_id: str | None = None,
        secret_scope_type: str | None = None,
        secret_scope_id: str | None = None,
        label: str = "",
        base_url: str = "",
        region: str = "",
        model_alias: str = "",
        headers: dict[str, str] | None = None,
        weight: int = 100,
        rpm_limit: int | None = None,
        tpm_limit: int | None = None,
        billing_mode: str = "byok",
        markup_bps: int = 0,
        priority: int = 100,
        enabled: bool = True,
    ) -> ProviderDeployment:
        st, sid = _validate_scope(scope_type, scope_id)
        prov = _validate_provider(provider)
        sst = str(secret_scope_type if secret_scope_type is not None else st).strip().lower()
        ssid = str(secret_scope_id if secret_scope_id is not None else sid).strip()
        if sst != st or ssid != sid:
            raise ValueError("secret_scope_type and secret_scope_id must match the deployment scope")
        sname = str(secret_name or "").strip()
        if not _SAFE_SECRET_NAME_RE.fullmatch(sname):
            raise ValueError(f"invalid secret_name: {secret_name!r}")
        if deployment_id is not None:
            dep_id = str(deployment_id).strip()
            if not _SAFE_DEPLOYMENT_ID_RE.fullmatch(dep_id):
                raise ValueError(f"invalid deployment_id: {deployment_id!r}")
        else:
            dep_id = f"tpd_{uuid.uuid4().hex[:16]}"
        clean_url = _validate_base_url(base_url)
        clean_headers = _validate_headers(headers)
        clean_weight = _int_bound(weight, "weight", minimum=1, maximum=10000)
        clean_priority = _int_bound(priority, "priority", minimum=0, maximum=10000)
        clean_markup = _int_bound(markup_bps, "markup_bps", minimum=0, maximum=100000)
        clean_rpm = _optional_pos_int(rpm_limit, "rpm_limit")
        clean_tpm = _optional_pos_int(tpm_limit, "tpm_limit")
        bmode = str(billing_mode or "byok").strip().lower()
        if bmode not in _VALID_BILLING_MODES:
            raise ValueError(f"billing_mode must be 'byok' or 'platform', got {billing_mode!r}")
        now = time.time()
        headers_json = json.dumps(clean_headers, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        clean_label = str(label or "").strip()[:120]
        clean_region = str(region or "").strip()[:64]
        clean_alias = str(model_alias or "").strip()[:128]
        enabled_int = 1 if bool(enabled) else 0

        with self._lock:
            with self._store.transaction():
                existing = self._store.fetchone(
                    "SELECT created_at, scope_type, scope_id FROM tenant_provider_deployments WHERE deployment_id = ?",
                    (dep_id,),
                )
                if existing is not None and (str(existing["scope_type"]) != st or str(existing["scope_id"]) != sid):
                    raise ValueError(f"deployment_id {dep_id!r} already exists in another scope")
                created_at = float(existing["created_at"]) if existing is not None else now
                self._store.execute(
                    """
                    INSERT INTO tenant_provider_deployments (
                        deployment_id, scope_type, scope_id, provider, label,
                        secret_scope_type, secret_scope_id, secret_name,
                        base_url, region, model_alias, headers_json,
                        weight, rpm_limit, tpm_limit, billing_mode, markup_bps,
                        priority, enabled, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(deployment_id) DO UPDATE SET
                        provider = excluded.provider,
                        label = excluded.label,
                        secret_scope_type = excluded.secret_scope_type,
                        secret_scope_id = excluded.secret_scope_id,
                        secret_name = excluded.secret_name,
                        base_url = excluded.base_url,
                        region = excluded.region,
                        model_alias = excluded.model_alias,
                        headers_json = excluded.headers_json,
                        weight = excluded.weight,
                        rpm_limit = excluded.rpm_limit,
                        tpm_limit = excluded.tpm_limit,
                        billing_mode = excluded.billing_mode,
                        markup_bps = excluded.markup_bps,
                        priority = excluded.priority,
                        enabled = excluded.enabled,
                        updated_at = excluded.updated_at
                    """,
                    (
                        dep_id,
                        st,
                        sid,
                        prov,
                        clean_label,
                        sst,
                        ssid,
                        sname,
                        clean_url,
                        clean_region,
                        clean_alias,
                        headers_json,
                        clean_weight,
                        clean_rpm,
                        clean_tpm,
                        bmode,
                        clean_markup,
                        clean_priority,
                        enabled_int,
                        created_at,
                        now,
                    ),
                )
        return ProviderDeployment(
            deployment_id=dep_id,
            scope_type=st,
            scope_id=sid,
            provider=prov,
            label=clean_label,
            secret_scope_type=sst,
            secret_scope_id=ssid,
            secret_name=sname,
            base_url=clean_url,
            region=clean_region,
            model_alias=clean_alias,
            headers=clean_headers,
            weight=clean_weight,
            rpm_limit=clean_rpm,
            tpm_limit=clean_tpm,
            billing_mode=bmode,
            markup_bps=clean_markup,
            priority=clean_priority,
            enabled=bool(enabled_int),
            created_at=created_at,
            updated_at=now,
        )

    def get_deployment(self, deployment_id: str) -> ProviderDeployment | None:
        dep_id = str(deployment_id or "").strip()
        if not dep_id:
            return None
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM tenant_provider_deployments WHERE deployment_id = ?",
                (dep_id,),
            )
            return self._row_to_deployment(row) if row is not None else None

    def list_deployments(
        self,
        *,
        scope_type: str | None = None,
        scope_id: str | None = None,
        provider: str | None = None,
        enabled_only: bool = False,
    ) -> list[ProviderDeployment]:
        clauses: list[str] = []
        params: list[Any] = []
        if scope_type is not None:
            st = str(scope_type).strip().lower()
            if st not in _VALID_SCOPES:
                raise ValueError(f"unsupported scope_type: {scope_type!r}")
            clauses.append("scope_type = ?")
            params.append(st)
        if scope_id is not None:
            clauses.append("scope_id = ?")
            params.append(str(scope_id).strip())
        if provider is not None:
            clauses.append("provider = ?")
            params.append(_validate_provider(provider))
        if enabled_only:
            clauses.append("enabled = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM tenant_provider_deployments {where} "
                "ORDER BY scope_type DESC, priority ASC, weight DESC, deployment_id ASC",
                tuple(params),
            )
            return [self._row_to_deployment(r) for r in rows]

    def update_deployment(self, deployment_id: str, **fields: Any) -> ProviderDeployment | None:
        current = self.get_deployment(deployment_id)
        if current is None:
            return None
        return self.upsert_deployment(
            deployment_id=current.deployment_id,
            scope_type=current.scope_type,
            scope_id=current.scope_id,
            provider=fields.get("provider", current.provider),
            secret_name=fields.get("secret_name", current.secret_name),
            secret_scope_type=current.secret_scope_type,
            secret_scope_id=current.secret_scope_id,
            label=fields.get("label", current.label),
            base_url=fields.get("base_url", current.base_url),
            region=fields.get("region", current.region),
            model_alias=fields.get("model_alias", current.model_alias),
            headers=fields.get("headers", current.headers),
            weight=fields.get("weight", current.weight),
            rpm_limit=fields["rpm_limit"] if "rpm_limit" in fields else current.rpm_limit,
            tpm_limit=fields["tpm_limit"] if "tpm_limit" in fields else current.tpm_limit,
            billing_mode=fields.get("billing_mode", current.billing_mode),
            markup_bps=fields.get("markup_bps", current.markup_bps),
            priority=fields.get("priority", current.priority),
            enabled=fields.get("enabled", current.enabled),
        )

    def delete_deployment(self, deployment_id: str) -> bool:
        dep_id = str(deployment_id or "").strip()
        if not dep_id:
            return False
        with self._lock:
            with self._store.transaction():
                cur = self._store.execute(
                    "DELETE FROM tenant_provider_deployments WHERE deployment_id = ?",
                    (dep_id,),
                )
                return int(cur.rowcount or 0) > 0

    def set_policy(
        self,
        scope_type: str,
        scope_id: str,
        provider: str = "*",
        *,
        byok_only: bool,
    ) -> TenantProviderPolicy:
        st, sid = _validate_scope(scope_type, scope_id)
        prov = _validate_provider(provider, allow_wildcard=True)
        now = time.time()
        val = 1 if bool(byok_only) else 0
        with self._lock:
            with self._store.transaction():
                self._store.execute(
                    """
                    INSERT INTO tenant_provider_policies (scope_type, scope_id, provider, byok_only, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(scope_type, scope_id, provider) DO UPDATE SET
                        byok_only = excluded.byok_only,
                        updated_at = excluded.updated_at
                    """,
                    (st, sid, prov, val, now),
                )
        return TenantProviderPolicy(
            scope_type=st,
            scope_id=sid,
            provider=prov,
            byok_only=bool(val),
            updated_at=now,
        )

    def get_policy(
        self,
        scope_type: str,
        scope_id: str,
        provider: str = "*",
    ) -> TenantProviderPolicy | None:
        st, sid = _validate_scope(scope_type, scope_id)
        prov = _validate_provider(provider, allow_wildcard=True)
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM tenant_provider_policies WHERE scope_type = ? AND scope_id = ? AND provider = ?",
                (st, sid, prov),
            )
            return self._row_to_policy(row) if row is not None else None

    def list_policies(
        self,
        *,
        scope_type: str | None = None,
        scope_id: str | None = None,
    ) -> list[TenantProviderPolicy]:
        clauses: list[str] = []
        params: list[Any] = []
        if scope_type is not None:
            st = str(scope_type).strip().lower()
            if st not in _VALID_SCOPES:
                raise ValueError(f"unsupported scope_type: {scope_type!r}")
            clauses.append("scope_type = ?")
            params.append(st)
        if scope_id is not None:
            clauses.append("scope_id = ?")
            params.append(str(scope_id).strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM tenant_provider_policies {where} ORDER BY scope_type, scope_id, provider",
                tuple(params),
            )
            return [self._row_to_policy(r) for r in rows]

    def resolve_effective_pool(
        self,
        provider: str,
        *,
        org_id: str | None = None,
        workspace_id: str | None = None,
    ) -> tuple[list[ProviderDeployment], bool]:
        """Return ordered ``(deployments, byok_only)`` for ``provider`` across workspace then org."""
        prov = _validate_provider(provider)
        candidates: list[tuple[int, ProviderDeployment]] = []
        scopes: list[tuple[int, str, str]] = []
        ws = str(workspace_id or "").strip()
        org = str(org_id or "").strip()
        if ws and _SAFE_SCOPE_ID_RE.fullmatch(ws):
            scopes.append((0, "workspace", ws))
        if org and _SAFE_SCOPE_ID_RE.fullmatch(org):
            scopes.append((1, "org", org))
        if not scopes:
            return [], False

        byok_only = False
        with self._lock:
            for rank, st, sid in scopes:
                rows = self._store.fetchall(
                    "SELECT * FROM tenant_provider_deployments "
                    "WHERE scope_type = ? AND scope_id = ? AND provider = ? AND enabled = 1",
                    (st, sid, prov),
                )
                for row in rows:
                    candidates.append((rank, self._row_to_deployment(row)))
                pol_rows = self._store.fetchall(
                    "SELECT byok_only FROM tenant_provider_policies "
                    "WHERE scope_type = ? AND scope_id = ? AND provider IN (?, '*')",
                    (st, sid, prov),
                )
                for pr in pol_rows:
                    if int(pr["byok_only"]):
                        byok_only = True

        candidates.sort(key=lambda item: (item[0], item[1].priority, -item[1].weight, item[1].deployment_id))
        return [item[1] for item in candidates], byok_only


_POOL_LOCK = threading.Lock()
_DEFAULT_POOL_STORE: TenantProviderPoolStore | None = None


def get_tenant_provider_pool_store() -> TenantProviderPoolStore:
    global _DEFAULT_POOL_STORE
    with _POOL_LOCK:
        if _DEFAULT_POOL_STORE is None:
            _DEFAULT_POOL_STORE = TenantProviderPoolStore()
        return _DEFAULT_POOL_STORE


def reset_tenant_provider_pool_store() -> None:
    global _DEFAULT_POOL_STORE
    with _POOL_LOCK:
        st = _DEFAULT_POOL_STORE
        _DEFAULT_POOL_STORE = None
    if st is not None:
        st.close()


__all__ = [
    "ProviderDeployment",
    "TenantProviderPolicy",
    "TenantProviderPoolStore",
    "get_tenant_provider_pool_store",
    "reset_tenant_provider_pool_store",
]
