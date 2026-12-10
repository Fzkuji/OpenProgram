"""Dynamic gateway routing policy store & shadow canary comparison metrics."""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
import hashlib
import json
import logging
import math
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Mapping

from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)

_log = logging.getLogger(__name__)

_ROUTING_POLICY_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create gateway_routing_policies table",
        sql_sqlite="""
            CREATE TABLE IF NOT EXISTS gateway_routing_policies (
                workspace_id TEXT PRIMARY KEY,
                fallback_chains_json TEXT NOT NULL,
                hedged_models_json TEXT NOT NULL,
                shadow_mirrors_json TEXT NOT NULL,
                soft_budget_ratio REAL NOT NULL DEFAULT 0.80,
                downgrade_model_map_json TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                updated_at REAL NOT NULL
            );
        """,
    ),
)

_KV_NS = "gateway_routing_policy"
_KV_VER_KEY = "version"
_MAX_MAP_ENTRIES = 64
_MAX_SHADOW_EVENTS = 500


def _validate_fallback_chains(raw: Any) -> dict[str, list[str]]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("fallback_chains must be a JSON object")
    if len(raw) > _MAX_MAP_ENTRIES:
        raise ValueError(f"fallback_chains exceeds max entries ({_MAX_MAP_ENTRIES})")
    out: dict[str, list[str]] = {}
    for k, v in raw.items():
        ks = str(k or "").strip()
        if not ks or len(ks) > 128:
            raise ValueError("fallback_chains keys must be non-empty strings (<=128 chars)")
        if not isinstance(v, (list, tuple)) or len(v) > 8:
            raise ValueError(f"fallback chain for {ks!r} must be a list of at most 8 models")
        chain: list[str] = []
        seen: set[str] = {ks}
        for item in v:
            ms = str(item or "").strip() if isinstance(item, str) else ""
            if not ms or len(ms) > 128 or ms in seen:
                raise ValueError(f"invalid or self-referential fallback target in {ks!r}")
            seen.add(ms)
            chain.append(ms)
        if chain:
            out[ks] = chain
    return out


def _validate_hedged_models(raw: Any) -> dict[str, dict[str, Any]]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("hedged_models must be a JSON object")
    if len(raw) > _MAX_MAP_ENTRIES:
        raise ValueError(f"hedged_models exceeds max entries ({_MAX_MAP_ENTRIES})")
    out: dict[str, dict[str, Any]] = {}
    for k, v in raw.items():
        ks = str(k or "").strip()
        if not ks or len(ks) > 128 or not isinstance(v, Mapping):
            raise ValueError("hedged_models entries must map model -> object")
        raw_backups = v.get("backups")
        if not isinstance(raw_backups, (list, tuple)) or not raw_backups or len(raw_backups) > 3:
            raise ValueError(f"hedged_models[{ks!r}].backups must list 1..3 models")
        backups: list[str] = []
        for item in raw_backups:
            ms = str(item or "").strip() if isinstance(item, str) else ""
            if not ms or ms == ks or len(ms) > 128 or ms in backups:
                raise ValueError(f"invalid hedged backup model in {ks!r}")
            backups.append(ms)
        raw_delay = v.get("hedge_delay_s", 1.5)
        if isinstance(raw_delay, bool) or not isinstance(raw_delay, (int, float)):
            raise ValueError("hedge_delay_s must be a finite number")
        delay = float(raw_delay)
        if not math.isfinite(delay) or delay < 0.001 or delay > 30.0:
            raise ValueError("hedge_delay_s must be within [0.001, 30.0]")
        out[ks] = {"backups": backups, "hedge_delay_s": delay}
    return out


def _validate_shadow_mirrors(raw: Any) -> dict[str, dict[str, Any]]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("shadow_mirrors must be a JSON object")
    if len(raw) > _MAX_MAP_ENTRIES:
        raise ValueError(f"shadow_mirrors exceeds max entries ({_MAX_MAP_ENTRIES})")
    out: dict[str, dict[str, Any]] = {}
    for k, v in raw.items():
        ks = str(k or "").strip()
        if not ks or len(ks) > 128 or not isinstance(v, Mapping):
            raise ValueError("shadow_mirrors entries must map model -> object")
        target = str(v.get("target_model") or "").strip() if isinstance(v.get("target_model"), str) else ""
        if not target or target == ks or len(target) > 128:
            raise ValueError(f"shadow_mirrors[{ks!r}].target_model must differ from primary model")
        raw_rate = v.get("sample_rate", 0.0)
        if isinstance(raw_rate, bool) or not isinstance(raw_rate, (int, float)):
            raise ValueError("sample_rate must be a finite number in [0.0, 1.0]")
        rate = float(raw_rate)
        if not math.isfinite(rate) or rate < 0.0 or rate > 1.0:
            raise ValueError("sample_rate must be within [0.0, 1.0]")
        out[ks] = {"target_model": target, "sample_rate": rate}
    return out


def _validate_downgrade_map(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("downgrade_model_map must be a JSON object")
    if len(raw) > _MAX_MAP_ENTRIES:
        raise ValueError(f"downgrade_model_map exceeds max entries ({_MAX_MAP_ENTRIES})")
    out: dict[str, str] = {}
    for k, v in raw.items():
        ks = str(k or "").strip()
        vs = str(v or "").strip() if isinstance(v, str) else ""
        if not ks or not vs or len(ks) > 128 or len(vs) > 128 or vs == ks:
            raise ValueError("downgrade_model_map must map primary_model -> different target_model")
        out[ks] = vs
    return out


@dataclass(frozen=True)
class GatewayRoutingPolicy:
    """Persisted per-workspace gateway routing, hedging, fallback & shadow policy."""

    workspace_id: str
    fallback_chains: dict[str, list[str]]
    hedged_models: dict[str, dict[str, Any]]
    shadow_mirrors: dict[str, dict[str, Any]]
    soft_budget_ratio: float
    downgrade_model_map: dict[str, str]
    version: int
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class GatewayRoutingPolicyStore:
    """RelationalStore-backed dynamic gateway routing policy store & shadow telemetry recorder."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._policies: dict[str, GatewayRoutingPolicy] = {}
        self._loaded = False
        self._local_version: str = ""
        self._version_checked_at: float = 0.0
        self._shadow_events: dict[str, deque[dict[str, Any]]] = {}
        self.dialect = configured_relational_dialect() if store is None else store.dialect
        if store is not None:
            self._store = store
            self.db_path = db_path or self._default_path()
            self._store.apply_migrations("gateway_routing_policies", _ROUTING_POLICY_MIGRATIONS)
            self._reload_locked()
            return
        resolved = db_path or self._default_path()
        self.db_path = resolved
        resolved.parent.mkdir(parents=True, exist_ok=True)
        self._store = open_relational_store("gateway_routing_policies", resolved)
        self._store.apply_migrations("gateway_routing_policies", _ROUTING_POLICY_MIGRATIONS)
        self._reload_locked()

    @staticmethod
    def _default_path() -> Path:
        from openprogram.state.paths import get_state_dir

        return get_state_dir() / "audit" / "gateway_routing_policies.sqlite"

    def close(self) -> None:
        with self._lock:
            self._store.close()
            self._policies.clear()
            self._shadow_events.clear()
            self._loaded = False

    def _read_remote_version(self) -> str | None:
        try:
            from openprogram.state.backend_adapter import get_state_backend_adapter

            raw = get_state_backend_adapter().get(_KV_NS, _KV_VER_KEY)
            if isinstance(raw, (bytes, bytearray)) and raw:
                return raw.decode("utf-8", errors="ignore")
        except Exception:
            _log.debug("gateway routing KV read skipped", exc_info=True)
        return None

    def _bump_remote_version(self) -> None:
        ver = f"{time.time():.6f}:{len(self._policies)}"
        self._local_version = ver
        self._version_checked_at = time.monotonic()
        try:
            from openprogram.state.backend_adapter import get_state_backend_adapter

            get_state_backend_adapter().set(_KV_NS, _KV_VER_KEY, ver.encode("utf-8"))
        except Exception:
            _log.debug("gateway routing KV write skipped", exc_info=True)

    def _reload_locked(self) -> None:
        remote = self._read_remote_version()
        rows = self._store.fetchall("SELECT * FROM gateway_routing_policies ORDER BY workspace_id ASC")
        loaded: dict[str, GatewayRoutingPolicy] = {}
        for r in rows:
            ws = str(r["workspace_id"])
            try:
                fb = json.loads(str(r["fallback_chains_json"] or "{}"))
            except ValueError:
                fb = {}
            try:
                hg = json.loads(str(r["hedged_models_json"] or "{}"))
            except ValueError:
                hg = {}
            try:
                sh = json.loads(str(r["shadow_mirrors_json"] or "{}"))
            except ValueError:
                sh = {}
            try:
                dg = json.loads(str(r["downgrade_model_map_json"] or "{}"))
            except ValueError:
                dg = {}
            loaded[ws] = GatewayRoutingPolicy(
                workspace_id=ws,
                fallback_chains=fb if isinstance(fb, dict) else {},
                hedged_models=hg if isinstance(hg, dict) else {},
                shadow_mirrors=sh if isinstance(sh, dict) else {},
                soft_budget_ratio=float(r["soft_budget_ratio"] if r["soft_budget_ratio"] is not None else 0.80),
                downgrade_model_map=dg if isinstance(dg, dict) else {},
                version=int(r["version"] or 1),
                updated_at=float(r["updated_at"] or 0.0),
            )
        self._policies = loaded
        self._loaded = True
        if remote:
            self._local_version = remote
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

    def upsert_policy(
        self,
        workspace_id: str,
        *,
        fallback_chains: Mapping[str, Any] | None = None,
        hedged_models: Mapping[str, Any] | None = None,
        shadow_mirrors: Mapping[str, Any] | None = None,
        soft_budget_ratio: float = 0.80,
        downgrade_model_map: Mapping[str, Any] | None = None,
    ) -> GatewayRoutingPolicy:
        ws = str(workspace_id or "").strip() or "default"
        if len(ws) > 128:
            raise ValueError("workspace_id exceeds 128 chars")
        fb = _validate_fallback_chains(fallback_chains)
        hg = _validate_hedged_models(hedged_models)
        sh = _validate_shadow_mirrors(shadow_mirrors)
        dg = _validate_downgrade_map(downgrade_model_map)
        if isinstance(soft_budget_ratio, bool) or not isinstance(soft_budget_ratio, (int, float)):
            raise ValueError("soft_budget_ratio must be a number")
        sr = float(soft_budget_ratio)
        if not math.isfinite(sr) or sr < 0.05 or sr > 0.99:
            raise ValueError("soft_budget_ratio must be within [0.05, 0.99]")
        now = time.time()

        with self._lock:
            with self._store.transaction():
                self._store.execute(
                    """
                    INSERT INTO gateway_routing_policies (
                        workspace_id, fallback_chains_json, hedged_models_json,
                        shadow_mirrors_json, soft_budget_ratio, downgrade_model_map_json,
                        version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(workspace_id) DO UPDATE SET
                        fallback_chains_json = excluded.fallback_chains_json,
                        hedged_models_json = excluded.hedged_models_json,
                        shadow_mirrors_json = excluded.shadow_mirrors_json,
                        soft_budget_ratio = excluded.soft_budget_ratio,
                        downgrade_model_map_json = excluded.downgrade_model_map_json,
                        version = gateway_routing_policies.version + 1,
                        updated_at = excluded.updated_at
                    """,
                    (
                        ws,
                        json.dumps(fb, ensure_ascii=False),
                        json.dumps(hg, ensure_ascii=False),
                        json.dumps(sh, ensure_ascii=False),
                        sr,
                        json.dumps(dg, ensure_ascii=False),
                        now,
                    ),
                )
                row = self._store.fetchone(
                    "SELECT version FROM gateway_routing_policies WHERE workspace_id = ?",
                    (ws,),
                )
            next_ver = int(row["version"] or 1) if row is not None else 1
            pol = GatewayRoutingPolicy(
                workspace_id=ws,
                fallback_chains=fb,
                hedged_models=hg,
                shadow_mirrors=sh,
                soft_budget_ratio=sr,
                downgrade_model_map=dg,
                version=next_ver,
                updated_at=now,
            )
            self._policies[ws] = pol
            self._loaded = True
            self._bump_remote_version()
            return pol

    def get_policy(self, workspace_id: str) -> GatewayRoutingPolicy | None:
        ws = str(workspace_id or "").strip() or "default"
        with self._lock:
            self._ensure_fresh_locked()
            return self._policies.get(ws)

    def delete_policy(self, workspace_id: str) -> bool:
        ws = str(workspace_id or "").strip() or "default"
        with self._lock:
            with self._store.transaction():
                cur = self._store.execute("DELETE FROM gateway_routing_policies WHERE workspace_id = ?", (ws,))
                deleted = cur.rowcount > 0
            self._policies.pop(ws, None)
            if deleted:
                self._bump_remote_version()
            return deleted

    def resolve_effective_route(
        self,
        workspace_id: str,
        model: str,
        *,
        budget_decision: Mapping[str, Any] | None = None,
        allow_shadow: bool = True,
        sticky_key: str | None = None,
    ) -> dict[str, Any]:
        ws = str(workspace_id or "").strip() or "default"
        req_model = str(model or "").strip()
        with self._lock:
            self._ensure_fresh_locked()
            global_pol = self._policies.get("*")
            ws_pol = self._policies.get(ws) if ws != "*" else None

        fb_map: dict[str, list[str]] = {}
        hg_map: dict[str, dict[str, Any]] = {}
        sh_map: dict[str, dict[str, Any]] = {}
        dg_map: dict[str, str] = {}
        for pol in (global_pol, ws_pol):
            if pol is None:
                continue
            fb_map.update(pol.fallback_chains)
            hg_map.update(pol.hedged_models)
            sh_map.update(pol.shadow_mirrors)
            dg_map.update(pol.downgrade_model_map)

        b_dec = budget_decision if isinstance(budget_decision, Mapping) else {}
        b_action = str(b_dec.get("action") or "allow")
        eff_model = req_model
        downgraded_reason: str | None = None
        if b_action == "downgrade" and isinstance(b_dec.get("target_model"), str) and b_dec["target_model"]:
            eff_model = str(b_dec["target_model"])
            downgraded_reason = "breaker_downgrade"
        elif b_action in {"warn", "downgrade"} and req_model in dg_map:
            eff_model = dg_map[req_model]
            downgraded_reason = "policy_soft_budget_downgrade"

        shadow_target: str | None = None
        shadow_cfg = sh_map.get(eff_model) or sh_map.get(req_model)
        if allow_shadow and isinstance(shadow_cfg, Mapping):
            rate = float(shadow_cfg.get("sample_rate") or 0.0)
            cand_target = str(shadow_cfg.get("target_model") or "").strip()
            if cand_target and cand_target != eff_model and rate > 0.0:
                if rate >= 1.0:
                    shadow_target = cand_target
                elif sticky_key:
                    digest = hashlib.sha256(f"{ws}:{req_model}:{sticky_key}".encode("utf-8")).digest()
                    pct = int.from_bytes(digest[:4], "big") / float(0xFFFFFFFF)
                    if pct < rate:
                        shadow_target = cand_target
                elif (secrets.randbelow(10_000) / 10_000.0) < rate:
                    shadow_target = cand_target

        return {
            "workspace_id": ws,
            "requested_model": req_model,
            "effective_model": eff_model,
            "downgraded": eff_model != req_model,
            "downgrade_reason": downgraded_reason,
            "fallback_chain": list(fb_map.get(eff_model) or fb_map.get(req_model) or ()),
            "hedge_spec": dict(hg_map[eff_model]) if eff_model in hg_map else (
                dict(hg_map[req_model]) if req_model in hg_map else None
            ),
            "shadow_target": shadow_target,
        }

    def record_shadow_result(
        self,
        *,
        workspace_id: str,
        primary_model: str,
        shadow_model: str,
        ok: bool,
        latency_ms: float,
        diff_ratio: float | None = None,
        error: str | None = None,
    ) -> None:
        ws = str(workspace_id or "").strip() or "default"
        entry = {
            "ts": time.time(),
            "workspace_id": ws,
            "primary_model": str(primary_model),
            "shadow_model": str(shadow_model),
            "ok": bool(ok),
            "latency_ms": round(max(0.0, float(latency_ms)), 2),
            "diff_ratio": round(float(diff_ratio), 4) if isinstance(diff_ratio, (int, float)) else None,
            "error": str(error)[:240] if error else None,
        }
        with self._lock:
            buf = self._shadow_events.get(ws)
            if buf is None:
                if len(self._shadow_events) >= 256:
                    oldest_ws = next(iter(self._shadow_events))
                    self._shadow_events.pop(oldest_ws, None)
                buf = deque(maxlen=_MAX_SHADOW_EVENTS)
                self._shadow_events[ws] = buf
            buf.append(entry)

    def shadow_summary(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if workspace_id is not None:
                events = list(self._shadow_events.get(workspace_id, ()))
            else:
                events = [ev for buf in self._shadow_events.values() for ev in buf]
        total = len(events)
        successes = sum(1 for e in events if e.get("ok"))
        diffs = [float(e["diff_ratio"]) for e in events if isinstance(e.get("diff_ratio"), (int, float))]
        lats = [float(e["latency_ms"]) for e in events if isinstance(e.get("latency_ms"), (int, float))]
        return {
            "workspace_id": workspace_id,
            "total": total,
            "success_count": successes,
            "error_count": total - successes,
            "avg_diff_ratio": round(sum(diffs) / len(diffs), 4) if diffs else None,
            "avg_latency_ms": round(sum(lats) / len(lats), 2) if lats else None,
            "recent": events[-20:],
        }


_ROUTING_POL_LOCK = threading.Lock()
_DEFAULT_ROUTING_POL_STORE: GatewayRoutingPolicyStore | None = None


def get_gateway_routing_policy_store() -> GatewayRoutingPolicyStore:
    global _DEFAULT_ROUTING_POL_STORE
    with _ROUTING_POL_LOCK:
        if _DEFAULT_ROUTING_POL_STORE is None:
            _DEFAULT_ROUTING_POL_STORE = GatewayRoutingPolicyStore()
        return _DEFAULT_ROUTING_POL_STORE


def reset_gateway_routing_policy_store() -> None:
    global _DEFAULT_ROUTING_POL_STORE
    with _ROUTING_POL_LOCK:
        st = _DEFAULT_ROUTING_POL_STORE
        _DEFAULT_ROUTING_POL_STORE = None
    if st is not None:
        st.close()


__all__ = [
    "GatewayRoutingPolicy",
    "GatewayRoutingPolicyStore",
    "get_gateway_routing_policy_store",
    "reset_gateway_routing_policy_store",
]
