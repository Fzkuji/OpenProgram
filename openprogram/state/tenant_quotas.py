"""Persistent dynamic tenant quota store (RPM, burst, concurrency, TPM & USD spend caps)."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import logging
import math
from pathlib import Path
import threading
import time
from typing import Any

from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)

_log = logging.getLogger(__name__)

_QUOTA_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create tenant_quotas table",
        sql_sqlite="""
            CREATE TABLE IF NOT EXISTS tenant_quotas (
                tenant_id TEXT PRIMARY KEY,
                org_id TEXT,
                rpm INTEGER NOT NULL DEFAULT 120,
                burst INTEGER NOT NULL DEFAULT 30,
                max_concurrent INTEGER NOT NULL DEFAULT 16,
                tpm INTEGER NOT NULL DEFAULT 0,
                spend_cap_usd REAL,
                soft_budget_ratio REAL NOT NULL DEFAULT 0.80,
                window_seconds REAL NOT NULL DEFAULT 3600.0,
                updated_at REAL NOT NULL,
                updated_by TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_tenant_quotas_org
                ON tenant_quotas(org_id, tenant_id);
        """,
    ),
)

_KV_NS = "tenant_quotas"
_KV_VER_KEY = "version"


def _int_bound(val: Any, name: str, *, minimum: int, maximum: int = 10_000_000) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be an integer")
    if val < minimum or val > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return int(val)


def _float_bound(val: Any, name: str, *, minimum: float, maximum: float) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be a number")
    num = float(val)
    if not math.isfinite(num) or num < minimum or num > maximum:
        raise ValueError(f"{name} must be finite between {minimum} and {maximum}")
    return num


@dataclass(frozen=True)
class TenantQuotaRecord:
    """One persisted dynamic rate-limit and spend quota override for a tenant/workspace."""

    tenant_id: str
    org_id: str | None
    rpm: int
    burst: int
    max_concurrent: int
    tpm: int
    spend_cap_usd: float | None
    soft_budget_ratio: float
    window_seconds: float
    updated_at: float
    updated_by: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class TenantQuotaStore:
    """RelationalStore-backed dynamic tenant quota store with KV cache invalidation."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._cache: dict[str, TenantQuotaRecord] = {}
        self._loaded = False
        self._local_version: str = ""
        self._version_checked_at: float = 0.0
        self.dialect = configured_relational_dialect() if store is None else store.dialect
        if store is not None:
            self._store = store
            self.db_path = db_path or self._default_path()
            self._store.apply_migrations("tenant_quotas", _QUOTA_MIGRATIONS)
            self._reload_locked()
            return
        resolved = db_path or self._default_path()
        self.db_path = resolved
        resolved.parent.mkdir(parents=True, exist_ok=True)
        self._store = open_relational_store("tenant_quotas", resolved)
        self._store.apply_migrations("tenant_quotas", _QUOTA_MIGRATIONS)
        self._reload_locked()

    @staticmethod
    def _default_path() -> Path:
        from openprogram.state.paths import get_state_dir

        return get_state_dir() / "identity" / "tenant_quotas.sqlite"

    def close(self) -> None:
        with self._lock:
            self._store.close()
            self._cache.clear()
            self._loaded = False

    def _read_remote_version(self) -> str | None:
        try:
            from openprogram.state.backend_adapter import get_state_backend_adapter

            raw = get_state_backend_adapter().get(_KV_NS, _KV_VER_KEY)
            if isinstance(raw, (bytes, bytearray)) and raw:
                return raw.decode("utf-8", errors="ignore")
        except Exception:
            _log.debug("tenant_quotas KV version read skipped", exc_info=True)
        return None

    def _bump_remote_version(self) -> str:
        ver = f"{time.time():.6f}:{len(self._cache)}"
        self._local_version = ver
        self._version_checked_at = time.monotonic()
        try:
            from openprogram.state.backend_adapter import get_state_backend_adapter

            get_state_backend_adapter().set(_KV_NS, _KV_VER_KEY, ver.encode("utf-8"))
        except Exception:
            _log.debug("tenant_quotas KV version write skipped", exc_info=True)
        return ver

    def invalidate_cache(self) -> None:
        with self._lock:
            self._loaded = False
            self._version_checked_at = 0.0

    def _reload_locked(self) -> None:
        remote = self._read_remote_version()
        rows = self._store.fetchall("SELECT * FROM tenant_quotas ORDER BY tenant_id ASC")
        loaded: dict[str, TenantQuotaRecord] = {}
        max_upd = 0.0
        for r in rows:
            tid = str(r["tenant_id"])
            upd = float(r["updated_at"] or 0.0)
            if upd > max_upd:
                max_upd = upd
            loaded[tid] = TenantQuotaRecord(
                tenant_id=tid,
                org_id=str(r["org_id"]) if r["org_id"] else None,
                rpm=int(r["rpm"] or 120),
                burst=int(r["burst"] or 30),
                max_concurrent=int(r["max_concurrent"] or 16),
                tpm=int(r["tpm"] or 0),
                spend_cap_usd=float(r["spend_cap_usd"]) if r["spend_cap_usd"] is not None else None,
                soft_budget_ratio=float(r["soft_budget_ratio"] if r["soft_budget_ratio"] is not None else 0.80),
                window_seconds=float(r["window_seconds"] if r["window_seconds"] is not None else 3600.0),
                updated_at=upd,
                updated_by=str(r["updated_by"]) if r["updated_by"] else None,
            )
        self._cache = loaded
        self._loaded = True
        if remote:
            self._local_version = remote
        elif not self._local_version:
            self._local_version = f"db:{len(loaded)}:{max_upd:.6f}"
        self._version_checked_at = time.monotonic()

    def _ensure_fresh_locked(self) -> None:
        now_m = time.monotonic()
        if not self._loaded:
            self._reload_locked()
            return
        if (now_m - self._version_checked_at) >= 1.0:
            self._version_checked_at = now_m
            remote = self._read_remote_version()
            if remote is not None and remote != self._local_version:
                self._reload_locked()

    def current_version(self) -> str:
        with self._lock:
            self._ensure_fresh_locked()
            return self._local_version

    def upsert_quota(
        self,
        tenant_id: str,
        *,
        org_id: str | None = None,
        rpm: int = 120,
        burst: int = 30,
        max_concurrent: int = 16,
        tpm: int = 0,
        spend_cap_usd: float | None = None,
        soft_budget_ratio: float = 0.80,
        window_seconds: float = 3600.0,
        updated_by: str | None = None,
    ) -> TenantQuotaRecord:
        tid = str(tenant_id or "").strip()
        if not tid or len(tid) > 128:
            raise ValueError("tenant_id must be a non-empty string (<=128 chars)")
        cleaned_org = str(org_id).strip() if isinstance(org_id, str) and org_id.strip() else None
        val_rpm = _int_bound(rpm, "rpm", minimum=1)
        val_burst = _int_bound(burst, "burst", minimum=1)
        val_conc = _int_bound(max_concurrent, "max_concurrent", minimum=1)
        val_tpm = _int_bound(tpm, "tpm", minimum=0, maximum=1_000_000_000)
        val_cap = (
            _float_bound(spend_cap_usd, "spend_cap_usd", minimum=0.0, maximum=1_000_000_000.0)
            if spend_cap_usd is not None
            else None
        )
        val_soft = _float_bound(soft_budget_ratio, "soft_budget_ratio", minimum=0.05, maximum=0.99)
        val_win = _float_bound(window_seconds, "window_seconds", minimum=1.0, maximum=31_536_000.0)
        now = time.time()
        actor_clean = str(updated_by).strip()[:128] if isinstance(updated_by, str) and updated_by.strip() else None

        with self._lock:
            with self._store.transaction():
                self._store.execute(
                    """
                    INSERT INTO tenant_quotas (
                        tenant_id, org_id, rpm, burst, max_concurrent, tpm,
                        spend_cap_usd, soft_budget_ratio, window_seconds, updated_at, updated_by
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id) DO UPDATE SET
                        org_id = excluded.org_id,
                        rpm = excluded.rpm,
                        burst = excluded.burst,
                        max_concurrent = excluded.max_concurrent,
                        tpm = excluded.tpm,
                        spend_cap_usd = excluded.spend_cap_usd,
                        soft_budget_ratio = excluded.soft_budget_ratio,
                        window_seconds = excluded.window_seconds,
                        updated_at = excluded.updated_at,
                        updated_by = excluded.updated_by
                    """,
                    (
                        tid,
                        cleaned_org,
                        val_rpm,
                        val_burst,
                        val_conc,
                        val_tpm,
                        val_cap,
                        val_soft,
                        val_win,
                        now,
                        actor_clean,
                    ),
                )
            rec = TenantQuotaRecord(
                tenant_id=tid,
                org_id=cleaned_org,
                rpm=val_rpm,
                burst=val_burst,
                max_concurrent=val_conc,
                tpm=val_tpm,
                spend_cap_usd=val_cap,
                soft_budget_ratio=val_soft,
                window_seconds=val_win,
                updated_at=now,
                updated_by=actor_clean,
            )
            self._cache[tid] = rec
            self._loaded = True
            self._bump_remote_version()
            return rec

    def get_quota(self, tenant_id: str | None) -> TenantQuotaRecord | None:
        tid = str(tenant_id or "").strip()
        if not tid:
            return None
        with self._lock:
            self._ensure_fresh_locked()
            return self._cache.get(tid)

    def list_quotas(
        self,
        *,
        tenant_id: str | None = None,
        org_id: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            self._ensure_fresh_locked()
            items = list(self._cache.values())
        if tenant_id:
            items = [q for q in items if q.tenant_id == tenant_id]
        if org_id:
            items = [q for q in items if q.org_id == org_id]
        return [q.to_dict() for q in items]

    def delete_quota(self, tenant_id: str) -> bool:
        tid = str(tenant_id or "").strip()
        if not tid:
            return False
        with self._lock:
            with self._store.transaction():
                cur = self._store.execute("DELETE FROM tenant_quotas WHERE tenant_id = ?", (tid,))
                deleted = cur.rowcount > 0
            self._cache.pop(tid, None)
            if deleted:
                self._bump_remote_version()
            return deleted


_QUOTA_LOCK = threading.Lock()
_DEFAULT_QUOTA_STORE: TenantQuotaStore | None = None


def get_tenant_quota_store() -> TenantQuotaStore:
    global _DEFAULT_QUOTA_STORE
    with _QUOTA_LOCK:
        if _DEFAULT_QUOTA_STORE is None:
            _DEFAULT_QUOTA_STORE = TenantQuotaStore()
        return _DEFAULT_QUOTA_STORE


def reset_tenant_quota_store() -> None:
    global _DEFAULT_QUOTA_STORE
    with _QUOTA_LOCK:
        st = _DEFAULT_QUOTA_STORE
        _DEFAULT_QUOTA_STORE = None
    if st is not None:
        st.close()


__all__ = [
    "TenantQuotaRecord",
    "TenantQuotaStore",
    "get_tenant_quota_store",
    "reset_tenant_quota_store",
]
