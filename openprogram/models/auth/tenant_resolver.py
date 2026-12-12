"""Tenant BYOK credential pool resolution, smooth weighted balancing & RPM/TPM tracking."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
import threading
import time
from typing import Any, Callable

from openprogram.models.auth.store import canonical_provider
from openprogram.models.auth.types import AuthConfigError, Credential, CredentialData
from openprogram.state.backend_adapter import (
    distributed_coordination_enabled,
    get_state_backend_adapter,
)
from openprogram.state.secrets import vault as _secret_vault
from openprogram.state.secrets.envelope import EnvelopeDecryptionError
from openprogram.state.paths import get_state_dir
from openprogram.state.provider_pools import ProviderDeployment
from openprogram.state.relational import configured_relational_dialect
from openprogram.state.secrets.vault import get_secret_vault

_log = logging.getLogger(__name__)
_WINDOW_SECONDS = 60.0


class TenantByokPolicyError(AuthConfigError):
    """Raised when ``byok_only=True`` prevents fallback to platform credentials."""


@dataclass(frozen=True)
class TenantResolvedCredential:
    """Resolved tenant deployment, ephemeral Credential, and billing metadata."""

    deployment: ProviderDeployment
    credential: Credential
    billing_mode: str
    markup_bps: int
    base_url: str
    headers: dict[str, str]


class DeploymentRateTracker:
    """Thread-safe 60s rolling RPM/TPM tracker and cooldown state per deployment."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._reqs: dict[str, deque[float]] = {}
        self._tokens: dict[str, deque[tuple[float, int]]] = {}
        self._cooldowns_ms: dict[str, int] = {}

    def _prune_locked(self, dep_id: str, now: float) -> None:
        cutoff = now - _WINDOW_SECONDS
        rq = self._reqs.get(dep_id)
        if rq is not None:
            while rq and rq[0] <= cutoff:
                rq.popleft()
            if not rq:
                self._reqs.pop(dep_id, None)
        tq = self._tokens.get(dep_id)
        if tq is not None:
            while tq and tq[0][0] <= cutoff:
                tq.popleft()
            if not tq:
                self._tokens.pop(dep_id, None)
        cd = self._cooldowns_ms.get(dep_id)
        if cd is not None and cd <= int(now * 1000):
            self._cooldowns_ms.pop(dep_id, None)

    def _distributed_counts(self, dep_id: str) -> tuple[int, int] | None:
        if not distributed_coordination_enabled():
            return None
        try:
            adapter = get_state_backend_adapter()
            rpm = int(adapter.get_window(f"tpd:rpm:{dep_id}", window_s=_WINDOW_SECONDS))
            tpm = int(adapter.get_window(f"tpd:tpm:{dep_id}", window_s=_WINDOW_SECONDS))
            return rpm, tpm
        except Exception:
            return None

    def _distributed_cooldown_until(self, dep_id: str, now_ms: int) -> int | None:
        if not distributed_coordination_enabled():
            return None
        try:
            raw = get_state_backend_adapter().get("tenant_pool_cooldown", dep_id)
            if not raw:
                return None
            until_ms = int(raw.decode("ascii"))
            return until_ms if until_ms > now_ms else None
        except Exception:
            return None

    def _window_usage(self, dep_id: str, now: float) -> tuple[int, int]:
        with self._lock:
            self._prune_locked(dep_id, now)
            local_rpm = len(self._reqs.get(dep_id) or ())
            local_tpm = sum(tok for _, tok in (self._tokens.get(dep_id) or ()))
        dist = self._distributed_counts(dep_id)
        if dist is not None:
            return max(local_rpm, dist[0]), max(local_tpm, dist[1])
        return local_rpm, local_tpm

    def in_cooldown(self, dep_id: str) -> bool:
        now_ms = int(float(self._clock()) * 1000)
        with self._lock:
            cd = self._cooldowns_ms.get(dep_id)
            if cd is not None and cd <= now_ms:
                self._cooldowns_ms.pop(dep_id, None)
                cd = None
        if cd is not None and cd > now_ms:
            return True
        dist_cd = self._distributed_cooldown_until(dep_id, now_ms)
        if dist_cd is not None:
            with self._lock:
                self._cooldowns_ms[dep_id] = max(self._cooldowns_ms.get(dep_id, 0), dist_cd)
            return True
        return False

    def record_cooldown(self, dep_id: str, until_ms: int) -> None:
        target = int(until_ms)
        now_ms = int(float(self._clock()) * 1000)
        with self._lock:
            prev = self._cooldowns_ms.get(dep_id, 0)
            self._cooldowns_ms[dep_id] = max(prev, target)
        if distributed_coordination_enabled() and target > now_ms:
            try:
                get_state_backend_adapter().set(
                    "tenant_pool_cooldown",
                    dep_id,
                    str(target).encode("ascii"),
                    ttl_s=max(1.0, float(target - now_ms) / 1000.0),
                )
            except Exception:
                _log.debug("failed to publish distributed cooldown for %s", dep_id, exc_info=True)

    def clear_cooldown(self, dep_id: str) -> None:
        with self._lock:
            self._cooldowns_ms.pop(dep_id, None)
        if distributed_coordination_enabled():
            try:
                get_state_backend_adapter().delete("tenant_pool_cooldown", dep_id)
            except Exception:
                _log.debug("failed to clear distributed cooldown for %s", dep_id, exc_info=True)

    def record_request(self, dep_id: str) -> None:
        now = float(self._clock())
        with self._lock:
            self._prune_locked(dep_id, now)
            q = self._reqs.setdefault(dep_id, deque())
            q.append(now)
        if distributed_coordination_enabled():
            try:
                get_state_backend_adapter().incr_window(f"tpd:rpm:{dep_id}", 1, window_s=_WINDOW_SECONDS)
            except Exception:
                _log.debug("failed to increment distributed RPM counter for %s", dep_id, exc_info=True)

    def record_tokens(self, dep_id: str, tokens: int) -> None:
        amt = int(tokens or 0)
        if amt <= 0:
            return
        now = float(self._clock())
        with self._lock:
            self._prune_locked(dep_id, now)
            q = self._tokens.setdefault(dep_id, deque())
            q.append((now, amt))
        if distributed_coordination_enabled():
            try:
                get_state_backend_adapter().incr_window(f"tpd:tpm:{dep_id}", amt, window_s=_WINDOW_SECONDS)
            except Exception:
                _log.debug("failed to increment distributed TPM counter for %s", dep_id, exc_info=True)

    def _compute_headroom(self, dep: ProviderDeployment, rpm_used: int, tpm_used: int, *, est_tokens: int) -> float | None:
        ratios: list[float] = [1.0]
        if dep.rpm_limit is not None:
            if rpm_used >= dep.rpm_limit:
                return None
            ratios.append(max(0.05, float(dep.rpm_limit - rpm_used) / float(dep.rpm_limit)))
        if dep.tpm_limit is not None:
            est = max(0, int(est_tokens or 0))
            if (est > 0 and tpm_used + est > dep.tpm_limit) or (est <= 0 and tpm_used >= dep.tpm_limit):
                return None
            ratios.append(max(0.05, float(dep.tpm_limit - tpm_used) / float(dep.tpm_limit)))
        return min(ratios)

    def headroom_ratio(self, dep: ProviderDeployment, *, est_tokens: int = 0) -> float | None:
        """Return ``[0.0, 1.0]`` headroom ratio or ``None`` if deployment is ineligible now."""
        if self.in_cooldown(dep.deployment_id):
            return None
        now = float(self._clock())
        rpm_used, tpm_used = self._window_usage(dep.deployment_id, now)
        return self._compute_headroom(dep, rpm_used, tpm_used, est_tokens=est_tokens)

    def try_reserve(self, dep: ProviderDeployment, *, est_tokens: int = 0) -> float | None:
        """Atomically verify local headroom (and distributed window when enabled) and record a request slot."""
        if self.in_cooldown(dep.deployment_id):
            return None
        now = float(self._clock())
        dist = self._distributed_counts(dep.deployment_id)
        with self._lock:
            self._prune_locked(dep.deployment_id, now)
            cd = self._cooldowns_ms.get(dep.deployment_id)
            if cd is not None and cd > int(now * 1000):
                return None
            local_rpm = len(self._reqs.get(dep.deployment_id) or ())
            local_tpm = sum(tok for _, tok in (self._tokens.get(dep.deployment_id) or ()))
            rpm_used = max(local_rpm, dist[0]) if dist is not None else local_rpm
            tpm_used = max(local_tpm, dist[1]) if dist is not None else local_tpm
            ratio = self._compute_headroom(dep, rpm_used, tpm_used, est_tokens=est_tokens)
            if ratio is None:
                return None
            self._reqs.setdefault(dep.deployment_id, deque()).append(now)
        if distributed_coordination_enabled():
            try:
                get_state_backend_adapter().incr_window(f"tpd:rpm:{dep.deployment_id}", 1, window_s=_WINDOW_SECONDS)
            except Exception:
                _log.debug("failed to increment distributed RPM counter for %s", dep.deployment_id, exc_info=True)
        return ratio

    def can_accept(self, dep: ProviderDeployment, *, est_tokens: int = 0) -> bool:
        return self.headroom_ratio(dep, est_tokens=est_tokens) is not None

    def snapshot(self, dep_id: str) -> dict[str, Any]:
        now = float(self._clock())
        now_ms = int(now * 1000)
        rpm_used, tpm_used = self._window_usage(dep_id, now)
        in_cd = self.in_cooldown(dep_id)
        with self._lock:
            cd = self._cooldowns_ms.get(dep_id)
            return {
                "in_cooldown": in_cd,
                "cooldown_until_ms": cd if (in_cd and cd and cd > now_ms) else 0,
                "rpm_used": rpm_used,
                "tpm_used": tpm_used,
            }

    def reset(self) -> None:
        with self._lock:
            self._reqs.clear()
            self._tokens.clear()
            self._cooldowns_ms.clear()


_TRACKER_LOCK = threading.Lock()
_DEFAULT_TRACKER: DeploymentRateTracker | None = None
_WRR_LOCK = threading.Lock()
_WRR_STATE: dict[tuple[str, ...], dict[str, int]] = {}


def get_deployment_rate_tracker() -> DeploymentRateTracker:
    global _DEFAULT_TRACKER
    with _TRACKER_LOCK:
        if _DEFAULT_TRACKER is None:
            _DEFAULT_TRACKER = DeploymentRateTracker()
        return _DEFAULT_TRACKER


def reset_tenant_resolver_state() -> None:
    global _DEFAULT_TRACKER
    with _TRACKER_LOCK:
        if _DEFAULT_TRACKER is not None:
            _DEFAULT_TRACKER.reset()
        _DEFAULT_TRACKER = None
    with _WRR_LOCK:
        _WRR_STATE.clear()


def _resolve_parent_org(workspace_id: str | None) -> str | None:
    ws = str(workspace_id or "").strip()
    if not ws:
        return None
    from openprogram.state import org_hierarchy

    db_exists = (
        org_hierarchy._DEFAULT_HIERARCHY is not None
        or configured_relational_dialect() == "postgres"
        or (get_state_dir() / "identity" / "org_hierarchy.db").exists()
    )
    if not db_exists:
        return None
    try:
        ws_rec = org_hierarchy.get_org_hierarchy_store().get_workspace(ws)
        return ws_rec.org_id if ws_rec is not None else None
    except Exception as exc:
        raise TenantByokPolicyError(
            f"org hierarchy lookup unavailable while resolving tenant pool: {exc}",
            provider_id="",
        ) from exc


def resolve_tenant_pool(
    provider: str,
    *,
    org_id: str | None = None,
    workspace_id: str | None = None,
) -> tuple[list[ProviderDeployment], bool]:
    """Resolve active tenant deployments and ``byok_only`` policy without forcing unused DB creation."""
    from openprogram.state import provider_pools

    db_exists = (
        provider_pools._DEFAULT_POOL_STORE is not None
        or configured_relational_dialect() == "postgres"
        or (get_state_dir() / "identity" / "provider_pools.sqlite").exists()
    )
    if not db_exists:
        return [], False
    eff_org = org_id or _resolve_parent_org(workspace_id)
    if not (eff_org or workspace_id):
        return [], False
    canon = canonical_provider(provider)
    try:
        return provider_pools.get_tenant_provider_pool_store().resolve_effective_pool(
            canon,
            org_id=eff_org,
            workspace_id=workspace_id,
        )
    except ValueError:
        return [], False


def _pick_smooth_wrr(
    tier_key: tuple[str, ...],
    eligible: list[tuple[ProviderDeployment, float]],
) -> ProviderDeployment:
    eff_weights: dict[str, int] = {
        dep.deployment_id: max(1, round(dep.weight * ratio)) for dep, ratio in eligible
    }
    total_w = sum(eff_weights.values())
    with _WRR_LOCK:
        if tier_key not in _WRR_STATE and len(_WRR_STATE) >= 2048:
            oldest_key = next(iter(_WRR_STATE))
            _WRR_STATE.pop(oldest_key, None)
        state = _WRR_STATE.setdefault(tier_key, {})
        active_ids = set(eff_weights.keys())
        for stale in list(state.keys()):
            if stale not in active_ids:
                state.pop(stale, None)
        for dep, _ in eligible:
            did = dep.deployment_id
            state[did] = state.get(did, 0) + eff_weights[did]
        winner, _ = max(
            eligible,
            key=lambda item: (state[item[0].deployment_id], item[0].weight, item[0].deployment_id),
        )
        state[winner.deployment_id] -= total_w
        return winner


def select_tenant_deployment(
    provider: str,
    *,
    org_id: str | None = None,
    workspace_id: str | None = None,
    exclude: frozenset[str] = frozenset(),
    est_tokens: int = 0,
    tracker: DeploymentRateTracker | None = None,
) -> TenantResolvedCredential | None:
    """Select the next eligible weighted tenant deployment and decrypt its secret."""
    canon = canonical_provider(provider)
    eff_org = org_id or _resolve_parent_org(workspace_id)
    deployments, byok_only = resolve_tenant_pool(
        canon,
        org_id=eff_org,
        workspace_id=workspace_id,
    )
    if not deployments:
        if byok_only:
            raise TenantByokPolicyError(
                f"tenant BYOK-only policy active for provider {canon!r} and no deployments configured",
                provider_id=canon,
            )
        return None

    rate_tracker = tracker or get_deployment_rate_tracker()
    local_excluded: set[str] = set(exclude)
    vault_exists = (
        _secret_vault._DEFAULT_VAULT is not None
        or configured_relational_dialect() == "postgres"
        or (get_state_dir() / "secrets" / "secrets.db").exists()
    )

    while True:
        eligible: list[tuple[int, int, ProviderDeployment, float]] = []
        for dep in deployments:
            if dep.deployment_id in local_excluded or not dep.enabled:
                continue
            ratio = rate_tracker.headroom_ratio(dep, est_tokens=est_tokens)
            if ratio is None:
                continue
            scope_rank = 0 if dep.scope_type == "workspace" else 1
            eligible.append((scope_rank, dep.priority, dep, ratio))
        if not eligible:
            break

        best_rank, best_prio = min((item[0], item[1]) for item in eligible)
        best_tier = [(item[2], item[3]) for item in eligible if item[0] == best_rank and item[1] == best_prio]
        tier_key = (
            str(eff_org or ""),
            str(workspace_id or ""),
            canon,
            str(best_rank),
            str(best_prio),
        )
        winner = _pick_smooth_wrr(tier_key, best_tier)
        secret: str | None = None
        if winner.deployment_id.startswith("mesh_inf_") or winner.secret_name.startswith("MESH_INF_TOK_"):
            from urllib.parse import unquote, urlsplit
            from openprogram.state import mesh_state as _mesh_state

            mesh_nid = str((winner.headers or {}).get("X-OpenProgram-Mesh-Node") or "").strip()
            owner_nid = str((winner.headers or {}).get("X-OpenProgram-Mesh-Owner") or "").strip() or None
            mst = _mesh_state.resolve_mesh_store_for_owner(owner_nid) if mesh_nid else None
            if not mesh_nid or mst is None:
                local_excluded.add(winner.deployment_id)
                continue
            if mst.is_revoked(mesh_nid):
                local_excluded.add(winner.deployment_id)
                continue
            ident = mst.get_identity()
            dep_url = str(winner.base_url or "").strip()
            dep_parsed = urlsplit(dep_url)
            dep_host = (dep_parsed.hostname or "").strip("[]").lower()
            is_loopback = dep_host in {"127.0.0.1", "localhost", "::1"} or dep_host.endswith(".localhost")
            decoded_path = unquote(dep_parsed.path)
            no_traversal = (
                ".." not in decoded_path.split("/")
                and "\\" not in decoded_path
                and "\x00" not in decoded_path
            )
            if mesh_nid == ident.node_id:
                if not is_loopback or not no_traversal:
                    local_excluded.add(winner.deployment_id)
                    continue
                secret = "mesh-local-inference"
            else:
                peer = mst.get_peer(mesh_nid)
                if (
                    peer is None
                    or peer.status in {"offline", "revoked"}
                    or "inference_host" not in peer.permissions
                    or not peer.outbound_token
                ):
                    local_excluded.add(winner.deployment_id)
                    continue
                candidate_routes = [r for r in (peer.active_route, *peer.routes) if isinstance(r, str) and r.strip()]
                route_ok = no_traversal and any(
                    dep_url.startswith(r.rstrip("/") + "/api/mesh/inference/proxy/") or dep_url == r.rstrip("/")
                    for r in candidate_routes
                )
                p2p_loopback_ok = (
                    is_loopback
                    and no_traversal
                    and dep_parsed.path.startswith(f"/api/mesh/nodes/{mesh_nid}/inference/proxy/")
                )
                if not (route_ok or p2p_loopback_ok):
                    local_excluded.add(winner.deployment_id)
                    continue
                secret = str(peer.outbound_token)
        else:
            if not vault_exists:
                local_excluded.add(winner.deployment_id)
                continue
            try:
                secret = get_secret_vault().get_secret_value(
                    winner.secret_scope_type,
                    winner.secret_scope_id,
                    winner.secret_name,
                )
            except (EnvelopeDecryptionError, ValueError, RuntimeError):
                _log.warning(
                    "tenant deployment %s failed secret resolution; skipping",
                    winner.deployment_id,
                    exc_info=True,
                )
                local_excluded.add(winner.deployment_id)
                continue
        if not secret:
            local_excluded.add(winner.deployment_id)
            continue

        cred = Credential(
            provider_id=canon,
            kind="api_key",
            id=f"pool:{winner.billing_mode}:{winner.deployment_id}",
            label=winner.label or winner.deployment_id,
            payload=CredentialData(
                kind="api_key",
                auth_value=secret,
                base_url=winner.base_url,
                headers=dict(winner.headers),
            ),
            metadata={
                "tenant_pool": True,
                "deployment_id": winner.deployment_id,
                "scope_type": winner.scope_type,
                "scope_id": winner.scope_id,
                "billing_mode": winner.billing_mode,
                "markup_bps": winner.markup_bps,
                "model_alias": winner.model_alias,
            },
        )
        return TenantResolvedCredential(
            deployment=winner,
            credential=cred,
            billing_mode=winner.billing_mode,
            markup_bps=winner.markup_bps,
            base_url=winner.base_url,
            headers=dict(winner.headers),
        )

    if byok_only:
        raise TenantByokPolicyError(
            f"tenant BYOK-only policy active for provider {canon!r}; all tenant deployments exhausted",
            provider_id=canon,
        )
    return None


__all__ = [
    "DeploymentRateTracker",
    "TenantByokPolicyError",
    "TenantResolvedCredential",
    "get_deployment_rate_tracker",
    "reset_tenant_resolver_state",
    "resolve_tenant_pool",
    "select_tenant_deployment",
]
