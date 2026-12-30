"""Budget enforcement for one provider request.

``stream()`` / ``stream_simple()`` are the single seam every LLM call this
module serves passes through, so reserve/start/settle lives here rather than
in each adapter.

A call is *budgeted* only when a governed job is bound to this context
(``current_job_resource_context()``). Goal requests also have durable receipts
in usage.request; their hard-budget reservation integration is separate from
this governed-Job contract. Other callers retain best-effort recording.

The order matters and is the whole point of the module:

1. estimate a conservative input upper bound and reserve token/cost exposure
   BEFORE credentials are resolved or any socket is opened;
2. clamp ``max_tokens`` to the reserved output cap so the provider cannot
   return more than was paid for;
3. mark the reservation started immediately before provider I/O;
4. settle the real provider-reported usage atomically with appending the
   UsageEvent, releasing only the unused exposure.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping
import math
import os
import threading
import time
from typing import Any
from urllib.parse import urlsplit
import logging

_log = logging.getLogger(__name__)
_USAGE_CONTEXT_GETTER: Any = None
_BUDGET_ALERT_LOCK = threading.Lock()
_BUDGET_ALERT_HOOKS: list[Any] = []
_BUDGET_THRESHOLDS: tuple[float, ...] = (0.50, 0.80, 0.95, 1.00)


def register_budget_alert_hook(fn: Any) -> None:
    """Register a callback invoked on crossed spend-threshold alerts."""
    if not callable(fn):
        raise ValueError("budget alert hook must be callable")
    with _BUDGET_ALERT_LOCK:
        if fn not in _BUDGET_ALERT_HOOKS:
            _BUDGET_ALERT_HOOKS.append(fn)


def clear_budget_alert_hooks() -> None:
    """Clear all registered budget threshold alert hooks (for tests)."""
    with _BUDGET_ALERT_LOCK:
        _BUDGET_ALERT_HOOKS.clear()


def _emit_budget_alerts(alerts: list[dict[str, Any]]) -> None:
    if not alerts:
        return
    with _BUDGET_ALERT_LOCK:
        hooks = list(_BUDGET_ALERT_HOOKS)
    for alert in alerts:
        for hook in hooks:
            try:
                hook(dict(alert))
            except Exception:
                _log.debug("budget alert hook %r failed", hook, exc_info=True)


def register_usage_context_getter(getter: Any) -> None:
    """Register a zero-arg callable returning the active usage context."""
    global _USAGE_CONTEXT_GETTER
    _USAGE_CONTEXT_GETTER = getter


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) else None


class QuotaExceeded(RuntimeError):
    """A budgeted call was refused. ``reason_code`` is the stable taxonomy."""

    def __init__(self, reason_code: str, message: str | None = None) -> None:
        self.reason_code = reason_code
        self.retryable = reason_code in _RETRYABLE_REASONS
        super().__init__(message or reason_code)


class BudgetExhaustedError(QuotaExceeded):
    """Raised when a rolling USD spend circuit breaker cap is reached."""


# Only accounting outages are worth retrying; an exhausted budget is not.
_RETRYABLE_REASONS = frozenset({"quota.accounting_unavailable"})


def _resolve_org_policy_if_present(
    *,
    org_id: str | None = None,
    workspace_id: str | None = None,
    project_id: str | None = None,
) -> Any | None:
    """Resolve cascading Org->Workspace->Project policy without creating an uninitialized store."""
    if not (org_id or workspace_id or project_id):
        return None
    from openprogram.state import org_hierarchy
    from openprogram.state.paths import get_state_dir
    from openprogram.state.relational import configured_relational_dialect

    db_exists = (
        org_hierarchy._DEFAULT_HIERARCHY is not None
        or configured_relational_dialect() == "postgres"
        or (get_state_dir() / "identity" / "org_hierarchy.db").exists()
    )
    if not db_exists:
        return None
    try:
        store = org_hierarchy.get_org_hierarchy_store()
        eff_proj = None
        if project_id:
            proj = store.get_project(str(project_id))
            if proj is not None:
                if workspace_id and proj.workspace_id != workspace_id:
                    raise ValueError(
                        f"project {project_id!r} belongs to workspace {proj.workspace_id!r}, not {workspace_id!r}"
                    )
                eff_proj = str(project_id)
        return store.resolve_policy(
            org_id=org_id,
            workspace_id=workspace_id,
            project_id=eff_proj,
        )
    except Exception as exc:
        raise QuotaExceeded(
            "policy.store_unavailable",
            f"tenant policy store unavailable: {exc}",
        ) from exc


def _resolve_tenant_quota_if_present(tenant_id: str | None) -> Any:
    if not tenant_id:
        return None
    from openprogram.state import tenant_quotas
    from openprogram.state.paths import get_state_dir
    from openprogram.state.relational import configured_relational_dialect

    db_exists = (
        tenant_quotas._DEFAULT_QUOTA_STORE is not None
        or configured_relational_dialect() == "postgres"
        or (get_state_dir() / "identity" / "tenant_quotas.sqlite").exists()
    )
    if not db_exists:
        return None
    try:
        return tenant_quotas.get_tenant_quota_store().get_quota(tenant_id)
    except Exception:
        return None


def _model_matches_allowlist(model_id: str, allowlist: tuple[str, ...]) -> bool:
    candidate = str(model_id or "").strip().lower()
    if not candidate:
        return True
    candidate_short = candidate.rsplit("/", 1)[-1]
    for raw_allowed in allowlist:
        allowed = str(raw_allowed or "").strip().lower()
        if not allowed:
            continue
        if candidate == allowed:
            return True
        if "/" not in allowed and candidate_short == allowed:
            return True
    return False


def _infer_provider_region(
    provider: str | None,
    *,
    base_url: str | None = None,
    model: Any = None,
) -> str | None:
    """Best-effort geographic residency classification from model metadata, endpoint URL, provider, or env."""
    explicit_model = getattr(model, "region", None) if model is not None else None
    if isinstance(explicit_model, str) and explicit_model.strip():
        return explicit_model.strip().lower()
    prov = str(provider or (getattr(model, "provider", None) if model is not None else "") or "").strip().lower()
    host = ""
    raw_url = base_url or (getattr(model, "base_url", None) if model is not None else None) or ""
    if isinstance(raw_url, str) and raw_url.strip():
        try:
            host = (urlsplit(raw_url.strip()).hostname or "").lower()
        except ValueError:
            host = raw_url.strip().lower()
    if host:
        if host.endswith(".cn") or any(tok in host for tok in ("minimaxi.com", "aliyuncs.com", "moonshot.cn", "bigmodel.cn")):
            return "cn"
        if any(tok in host for tok in (".eu.", "eu-west", "eu-central", "eu-north", "europe-")):
            return "eu"
        if any(tok in host for tok in ("ap-southeast", "ap-northeast", "asia-")):
            return "ap"
        if (
            any(tok in host for tok in ("us-east", "us-west", "us-central", "api.openai.com", "api.anthropic.com", "generativelanguage.googleapis.com"))
            or (host == "api.minimaxi.chat")
        ):
            return "us"
    if not host and prov in {"alibaba_token_plan_cn", "minimax_cn", "deepseek", "kimi_coding", "zai"}:
        return "cn"
    env_region = os.environ.get("OPENPROGRAM_PROVIDER_REGION", "").strip().lower()
    if env_region:
        return env_region
    return None


def _enforce_org_residency_policy(
    effective_policy: Any,
    *,
    provider: str | None = None,
    base_url: str | None = None,
    model: Any = None,
) -> None:
    if effective_policy is None:
        return
    allowed_regs = getattr(effective_policy, "allowed_regions", None)
    pinned = getattr(effective_policy, "data_residency_region", None)
    if allowed_regs is None and pinned:
        allowed_regs = (pinned,)
    if allowed_regs is None:
        return
    allowed_norm = tuple(str(r or "").strip().lower() for r in allowed_regs if str(r or "").strip())
    if not allowed_norm:
        raise QuotaExceeded(
            "policy.residency_violation",
            "conflicting data residency policies allow no regions",
        )
    ep_region = _infer_provider_region(provider, base_url=base_url, model=model)
    raw_strict = os.environ.get("OPENPROGRAM_STRICT_DATA_RESIDENCY", "").strip().lower()
    strict = (raw_strict not in {"0", "false", "no", "off"}) if raw_strict else True
    if (ep_region is None and strict) or (ep_region is not None and ep_region not in allowed_norm):
        raise QuotaExceeded(
            "policy.residency_violation",
            f"provider region {ep_region!r} violates allowed data residency {sorted(allowed_norm)}",
        )


def enforce_org_model_policy(
    model_id: str | None,
    *,
    org_id: str | None = None,
    workspace_id: str | None = None,
    project_id: str | None = None,
) -> None:
    """Enforce Org->Workspace->Project ``model_allowlist`` when configured."""
    if not model_id:
        return
    effective = _resolve_org_policy_if_present(
        org_id=org_id,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    if effective is None or effective.model_allowlist is None:
        return
    if not _model_matches_allowlist(model_id, tuple(effective.model_allowlist)):
        raise QuotaExceeded(
            "policy.model_not_allowed",
            f"model {model_id!r} is not allowed by tenant policy",
        )


def _parse_optional_cap(env_var: str) -> float | None:
    raw = os.environ.get(env_var)
    if raw is None or not raw.strip():
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0.0:
        return None
    return val


class SpendCircuitBreaker:
    """Rolling-window USD spend circuit breaker across global, tenant, and session scopes."""

    def __init__(
        self,
        *,
        global_cap_usd: float | None = None,
        tenant_cap_usd: float | None = None,
        session_cap_usd: float | None = None,
        window_seconds: float = 3600.0,
        clock=time.monotonic,
        counter_adapter: Any = None,
        soft_budget_ratio: float = 0.80,
        downgrade_model_map: Mapping[str, str] | None = None,
        hydrate_from_ledger: bool = False,
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._counter_adapter = counter_adapter
        self._window_seconds = max(1.0, float(window_seconds))
        self._global_cap_usd = global_cap_usd
        self._tenant_cap_usd = tenant_cap_usd
        self._session_cap_usd = session_cap_usd
        self._explicit_caps = any(
            cap is not None for cap in (global_cap_usd, tenant_cap_usd, session_cap_usd)
        )
        self._soft_budget_ratio = max(0.05, min(0.99, float(soft_budget_ratio)))
        self._downgrade_model_map: dict[str, str] = {
            str(k): str(v) for k, v in (downgrade_model_map or {}).items() if str(k) and str(v)
        }
        self._hydrate_from_ledger = bool(hydrate_from_ledger)
        self._hydrated_from_ledger = False
        # Tuple: (ts, cost_usd, tenant_id, session_id)
        self._events: deque[tuple[float, float, str | None, str | None]] = deque()
        self._byok_events: deque[tuple[float, float, str | None, str | None]] = deque()
        self._seen_keys: deque[str] = deque(maxlen=4096)
        self._seen_key_set: set[str] = set()
        self._alert_seen: deque[tuple[str, int, float]] = deque(maxlen=2048)
        self._alert_seen_set: set[tuple[str, int, float]] = set()

    def hydrate_from_usage_ledger(
        self,
        *,
        window_seconds: float | None = None,
        force: bool = False,
    ) -> int:
        """Seed rolling-window spend from persisted ``usage.db`` rows via ``usage_port``.

        Opt-in (via ``hydrate_from_ledger=True`` / ``OPENPROGRAM_SPEND_HYDRATE_FROM_LEDGER=1``
        or direct invocation). Skipped when a shared Redis/Postgres counter adapter
        is active. Deduplicates by ``event_id`` so restarts never double-count.
        """
        if self._counter_adapter is not None:
            with self._lock:
                self._hydrated_from_ledger = True
            return 0
        with self._lock:
            if self._hydrated_from_ledger and not force:
                return 0
            win_s = (
                max(1.0, float(window_seconds))
                if window_seconds is not None
                else self._effective_caps()[3]
            )
        wall_now = time.time()
        try:
            from openprogram.models.providers.usage_port import rolling_spend_events

            rows = rolling_spend_events(wall_now - win_s)
        except Exception:
            _log.debug("rolling spend hydration from usage ledger skipped", exc_info=True)
            with self._lock:
                self._hydrated_from_ledger = True
            return 0

        now_mono = self._clock()
        added = 0
        with self._lock:
            if self._hydrated_from_ledger and not force:
                return 0
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                amount = _finite_number(row.get("cost_usd"))
                ts_wall = _finite_number(row.get("ts"))
                if amount is None or amount <= 0.0 or ts_wall is None:
                    continue
                age = max(0.0, wall_now - ts_wall)
                if age >= win_s:
                    continue
                dedupe_key = str(row.get("event_id") or "").strip() or None
                if dedupe_key:
                    if dedupe_key in self._seen_key_set:
                        continue
                    if len(self._seen_keys) == self._seen_keys.maxlen:
                        evicted = self._seen_keys.popleft()
                        self._seen_key_set.discard(evicted)
                    self._seen_keys.append(dedupe_key)
                    self._seen_key_set.add(dedupe_key)
                tenant_val = row.get("tenant_id")
                session_val = row.get("session_id")
                tid = str(tenant_val) if tenant_val else None
                sid = str(session_val) if session_val else None
                bmode = "byok" if str(row.get("billing_mode") or "").strip().lower() == "byok" else "platform"
                event_ts = now_mono - age
                self._events.append((event_ts, amount, tid, sid))
                if bmode == "byok":
                    self._byok_events.append((event_ts, amount, tid, sid))
                added += 1
            if added:
                self._events = deque(sorted(self._events, key=lambda item: item[0]))
                if self._byok_events:
                    self._byok_events = deque(sorted(self._byok_events, key=lambda item: item[0]))
                self._prune_locked(now_mono, win_s)
            self._hydrated_from_ledger = True
        return added

    def _maybe_hydrate_from_ledger(self, window_seconds: float | None = None) -> None:
        if self._hydrate_from_ledger and not self._hydrated_from_ledger and self._counter_adapter is None:
            self.hydrate_from_usage_ledger(window_seconds=window_seconds)

    def configure_soft_budget(
        self,
        *,
        soft_budget_ratio: float = 0.80,
        downgrade_model_map: Mapping[str, str] | None = None,
    ) -> None:
        """Configure warning threshold and optional automatic model-tier downgrade map."""
        with self._lock:
            self._soft_budget_ratio = max(0.05, min(0.99, float(soft_budget_ratio)))
            if downgrade_model_map is not None:
                self._downgrade_model_map = {
                    str(k): str(v) for k, v in downgrade_model_map.items() if str(k) and str(v)
                }

    def _validate_cap(self, value: float | None) -> float | None:
        if value is None:
            return None
        num = _finite_number(value)
        if num is None or num < 0.0:
            return None
        return num

    def set_caps(
        self,
        *,
        global_cap_usd: float | None = None,
        tenant_cap_usd: float | None = None,
        session_cap_usd: float | None = None,
        window_seconds: float | None = None,
    ) -> None:
        with self._lock:
            self._global_cap_usd = self._validate_cap(global_cap_usd)
            self._tenant_cap_usd = self._validate_cap(tenant_cap_usd)
            self._session_cap_usd = self._validate_cap(session_cap_usd)
            if window_seconds is not None:
                win_num = _finite_number(window_seconds)
                if win_num is not None:
                    self._window_seconds = max(1.0, win_num)
            self._explicit_caps = True

    def _effective_caps(self) -> tuple[float | None, float | None, float | None, float]:
        if self._explicit_caps:
            return (
                self._validate_cap(self._global_cap_usd),
                self._validate_cap(self._tenant_cap_usd),
                self._validate_cap(self._session_cap_usd),
                self._window_seconds,
            )
        win_raw = os.environ.get("OPENPROGRAM_SPEND_WINDOW_SECONDS")
        win = self._window_seconds
        if win_raw and win_raw.strip():
            try:
                parsed = float(win_raw)
                if math.isfinite(parsed) and parsed > 0:
                    win = max(1.0, parsed)
            except ValueError:
                pass
        return (
            _parse_optional_cap("OPENPROGRAM_SPEND_CAP_USD"),
            _parse_optional_cap("OPENPROGRAM_TENANT_SPEND_CAP_USD"),
            _parse_optional_cap("OPENPROGRAM_SESSION_SPEND_CAP_USD"),
            win,
        )

    def _prune_locked(self, now: float, window_s: float) -> None:
        cutoff = now - window_s
        while self._events and self._events[0][0] <= cutoff:
            self._events.popleft()
        while self._byok_events and self._byok_events[0][0] <= cutoff:
            self._byok_events.popleft()

    def _record_alert_seen_locked(self, key: tuple[str, int, float]) -> bool:
        if key in self._alert_seen_set:
            return False
        if len(self._alert_seen) == self._alert_seen.maxlen:
            evicted = self._alert_seen.popleft()
            self._alert_seen_set.discard(evicted)
        self._alert_seen.append(key)
        self._alert_seen_set.add(key)
        return True

    def record_spend(
        self,
        cost_usd: float,
        *,
        tenant_id: str | None = None,
        session_id: str | None = None,
        dedupe_key: str | None = None,
        billing_mode: str = "platform",
    ) -> None:
        amount = _finite_number(cost_usd)
        if amount is None or amount <= 0.0:
            return
        bmode = "byok" if str(billing_mode or "").strip().lower() == "byok" else "platform"
        ws_quota = None
        org_pol = None
        if tenant_id:
            try:
                ws_quota = _resolve_tenant_quota_if_present(tenant_id)
            except Exception:
                _log.warning("tenant quota lookup failed during record_spend for %s", tenant_id, exc_info=True)
            try:
                org_pol = _resolve_org_policy_if_present(workspace_id=tenant_id)
            except Exception:
                _log.warning("org policy lookup failed during record_spend for %s", tenant_id, exc_info=True)
        now = self._clock()
        pending_alerts: list[dict[str, Any]] = []
        should_check_alerts = False
        g_cap: float | None = None
        t_cap: float | None = None
        win_s = 86400.0
        adapter = self._counter_adapter
        milli = max(1, int(round(amount * 100_000)))
        with self._lock:
            if dedupe_key:
                if dedupe_key in self._seen_key_set:
                    return
                if len(self._seen_keys) == self._seen_keys.maxlen:
                    evicted = self._seen_keys.popleft()
                    self._seen_key_set.discard(evicted)
                self._seen_keys.append(dedupe_key)
                self._seen_key_set.add(dedupe_key)
            g_cap, t_cap, _, win_s = self._effective_caps()
            if org_pol is not None and org_pol.spend_cap_usd is not None:
                pol_cap = self._validate_cap(org_pol.spend_cap_usd)
                if pol_cap is not None:
                    t_cap = pol_cap if t_cap is None else min(t_cap, pol_cap)
            if ws_quota is not None and getattr(ws_quota, "spend_cap_usd", None) is not None:
                q_cap = self._validate_cap(ws_quota.spend_cap_usd)
                if q_cap is not None:
                    t_cap = q_cap if t_cap is None else min(t_cap, q_cap)
            if ws_quota is not None and getattr(ws_quota, "window_seconds", None) is not None:
                dw = _finite_number(ws_quota.window_seconds)
                if dw is not None and dw > 0.0:
                    win_s = min(win_s, dw) if win_s > 0.0 else dw
            self._prune_locked(now, win_s)
            self._events.append((now, amount, tenant_id, session_id))
            if bmode == "byok":
                self._byok_events.append((now, amount, tenant_id, session_id))
            with _BUDGET_ALERT_LOCK:
                has_hooks = bool(_BUDGET_ALERT_HOOKS)
            should_check_alerts = has_hooks and (g_cap is not None or (t_cap is not None and bool(tenant_id)))

        if adapter is not None:
            adapter.incr_window("spend:global", milli, window_s=win_s)
            if bmode == "byok":
                adapter.incr_window("spend:byok:global", milli, window_s=win_s)
            if tenant_id:
                adapter.incr_window(f"spend:tenant:{tenant_id}", milli, window_s=win_s)
                if bmode == "byok":
                    adapter.incr_window(f"spend:byok:tenant:{tenant_id}", milli, window_s=win_s)
            if session_id:
                adapter.incr_window(f"spend:session:{session_id}", milli, window_s=win_s)
                if bmode == "byok":
                    adapter.incr_window(f"spend:byok:session:{session_id}", milli, window_s=win_s)

        if should_check_alerts:
            if adapter is not None:
                try:
                    total_g = adapter.get_window("spend:global", window_s=win_s) / 100_000.0
                    total_t = (
                        adapter.get_window(f"spend:tenant:{tenant_id}", window_s=win_s) / 100_000.0
                        if tenant_id
                        else 0.0
                    )
                except Exception:
                    total_g, total_t = (0.0, 0.0)
            else:
                with self._lock:
                    total_g = sum(e[1] for e in self._events)
                    total_t = sum(e[1] for e in self._events if e[2] == tenant_id) if tenant_id else 0.0

            bucket = int(now // max(1.0, win_s))
            checks: list[tuple[str, str | None, float, float | None]] = []
            if t_cap is not None and t_cap > 0.0 and tenant_id:
                checks.append(("tenant", tenant_id, total_t, t_cap))
            if g_cap is not None and g_cap > 0.0:
                checks.append(("global", None, total_g, g_cap))
            with self._lock:
                for scope_name, tid, spend_val, cap_val in checks:
                    assert cap_val is not None and cap_val > 0.0
                    ratio = spend_val / cap_val
                    scope_key = f"{scope_name}:{tid or '*'}"
                    for threshold in _BUDGET_THRESHOLDS:
                        if ratio >= threshold and self._record_alert_seen_locked((scope_key, bucket, threshold)):
                            pending_alerts.append(
                                {
                                    "event_type": "budget.threshold_crossed",
                                    "scope": scope_name,
                                    "tenant_id": tid,
                                    "threshold_pct": int(round(threshold * 100)),
                                    "ratio": round(ratio, 4),
                                    "spend_usd": round(spend_val, 6),
                                    "cap_usd": cap_val,
                                    "remaining_usd": round(max(0.0, cap_val - spend_val), 6),
                                    "window_seconds": win_s,
                                    "billing_mode": bmode,
                                }
                            )
        _emit_budget_alerts(pending_alerts)

    def _window_spend_locked(self, win_s: float, tenant_id: str | None, session_id: str | None) -> tuple[float, float, float]:
        if self._counter_adapter is not None:
            total_g = self._counter_adapter.get_window("spend:global", window_s=win_s) / 100_000.0
            total_t = (
                self._counter_adapter.get_window(f"spend:tenant:{tenant_id}", window_s=win_s) / 100_000.0
                if tenant_id
                else 0.0
            )
            total_s = (
                self._counter_adapter.get_window(f"spend:session:{session_id}", window_s=win_s) / 100_000.0
                if session_id
                else 0.0
            )
            return total_g, total_t, total_s
        total_g = sum(e[1] for e in self._events)
        total_t = sum(e[1] for e in self._events if e[2] == tenant_id) if tenant_id else 0.0
        total_s = sum(e[1] for e in self._events if e[3] == session_id) if session_id else 0.0
        return total_g, total_t, total_s

    def check_before_request(
        self,
        *,
        tenant_id: str | None = None,
        session_id: str | None = None,
        org_id: str | None = None,
        project_id: str | None = None,
        model_id: str | None = None,
        provider: str | None = None,
        base_url: str | None = None,
        model: Any = None,
    ) -> None:
        enforce_org_model_policy(
            model_id,
            org_id=org_id,
            workspace_id=tenant_id,
            project_id=project_id,
        )
        effective_policy = _resolve_org_policy_if_present(
            org_id=org_id,
            workspace_id=tenant_id,
            project_id=project_id,
        )
        _enforce_org_residency_policy(
            effective_policy,
            provider=provider,
            base_url=base_url,
            model=model,
        )
        effective_tenant = tenant_id or org_id
        ws_quota = _resolve_tenant_quota_if_present(effective_tenant)
        org_quota = (
            _resolve_tenant_quota_if_present(org_id)
            if (org_id and org_id != effective_tenant)
            else None
        )
        self._maybe_hydrate_from_ledger()
        now = self._clock()
        with self._lock:
            g_cap, t_cap, s_cap, win_s = self._effective_caps()
            if effective_policy is not None and effective_policy.spend_cap_usd is not None:
                pol_cap = self._validate_cap(effective_policy.spend_cap_usd)
                if pol_cap is not None:
                    t_cap = pol_cap if t_cap is None else min(t_cap, pol_cap)
            for dq in (ws_quota, org_quota):
                if dq is not None and getattr(dq, "spend_cap_usd", None) is not None:
                    q_cap = self._validate_cap(dq.spend_cap_usd)
                    if q_cap is not None:
                        t_cap = q_cap if t_cap is None else min(t_cap, q_cap)
                if dq is not None and getattr(dq, "window_seconds", None) is not None:
                    dw = _finite_number(dq.window_seconds)
                    if dw is not None and dw > 0.0:
                        win_s = min(win_s, dw) if win_s > 0.0 else dw
            if g_cap is None and t_cap is None and s_cap is None:
                return
            self._prune_locked(now, win_s)
            try:
                total_g, total_t, total_s = self._window_spend_locked(win_s, effective_tenant, session_id)
            except Exception as exc:
                _log.warning("spend counter adapter lookup failed", exc_info=True)
                raise QuotaExceeded(
                    "quota.accounting_unavailable",
                    f"spend accounting unavailable: {exc}",
                ) from exc
            if g_cap is not None and total_g >= g_cap:
                raise BudgetExhaustedError(
                    "budget.spend_cap_exceeded",
                    f"global spend ${total_g:.4f} reached cap ${g_cap:.4f}",
                )
            if t_cap is not None and effective_tenant and total_t >= t_cap:
                raise BudgetExhaustedError(
                    "budget.tenant_spend_cap_exceeded",
                    f"tenant {effective_tenant!r} spend ${total_t:.4f} reached cap ${t_cap:.4f}",
                )
            if s_cap is not None and session_id and total_s >= s_cap:
                raise BudgetExhaustedError(
                    "budget.session_spend_cap_exceeded",
                    f"session {session_id!r} spend ${total_s:.4f} reached cap ${s_cap:.4f}",
                )

    def evaluate_budget_action(
        self,
        *,
        tenant_id: str | None = None,
        session_id: str | None = None,
        org_id: str | None = None,
        project_id: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate soft-budget thresholds returning ``allow``, ``warn``, ``downgrade``, or ``block``."""
        effective_policy = _resolve_org_policy_if_present(
            org_id=org_id,
            workspace_id=tenant_id,
            project_id=project_id,
        )
        effective_tenant = tenant_id or org_id
        ws_quota = _resolve_tenant_quota_if_present(effective_tenant)
        org_quota = (
            _resolve_tenant_quota_if_present(org_id)
            if (org_id and org_id != effective_tenant)
            else None
        )
        ws_routing_pol = None
        if tenant_id:
            try:
                from openprogram.models.providers.streaming import routing_policy
                from openprogram.state.paths import get_state_dir
                from openprogram.state.relational import configured_relational_dialect

                if (
                    routing_policy._DEFAULT_ROUTING_POLICY_STORE is not None
                    or configured_relational_dialect() == "postgres"
                    or (get_state_dir() / "gateway" / "routing_policies.sqlite").exists()
                ):
                    ws_routing_pol = routing_policy.get_gateway_routing_policy_store().get_policy(tenant_id)
            except Exception:
                ws_routing_pol = None
        self._maybe_hydrate_from_ledger()
        now = self._clock()
        with self._lock:
            g_cap, t_cap, s_cap, win_s = self._effective_caps()
            if effective_policy is not None and effective_policy.spend_cap_usd is not None:
                pol_cap = self._validate_cap(effective_policy.spend_cap_usd)
                if pol_cap is not None:
                    t_cap = pol_cap if t_cap is None else min(t_cap, pol_cap)
            soft_candidates: list[float] = [self._soft_budget_ratio]
            for dq in (ws_quota, org_quota):
                if dq is not None and getattr(dq, "spend_cap_usd", None) is not None:
                    q_cap = self._validate_cap(dq.spend_cap_usd)
                    if q_cap is not None:
                        t_cap = q_cap if t_cap is None else min(t_cap, q_cap)
                if dq is not None and getattr(dq, "window_seconds", None) is not None:
                    dw = _finite_number(dq.window_seconds)
                    if dw is not None and dw > 0.0:
                        win_s = min(win_s, dw) if win_s > 0.0 else dw
                if dq is not None and getattr(dq, "soft_budget_ratio", None) is not None:
                    sr = _finite_number(dq.soft_budget_ratio)
                    if sr is not None:
                        soft_candidates.append(max(0.05, min(0.99, sr)))
            if ws_routing_pol is not None and getattr(ws_routing_pol, "soft_budget_ratio", None) is not None:
                rsr = _finite_number(ws_routing_pol.soft_budget_ratio)
                if rsr is not None:
                    soft_candidates.append(max(0.05, min(0.99, rsr)))
            soft_ratio = min(soft_candidates)
            downgrade_map = dict(self._downgrade_model_map)
            if ws_routing_pol is not None and isinstance(getattr(ws_routing_pol, "downgrade_model_map", None), dict):
                downgrade_map.update(ws_routing_pol.downgrade_model_map)
            self._prune_locked(now, win_s)
            try:
                total_g, total_t, total_s = self._window_spend_locked(win_s, effective_tenant, session_id)
            except Exception as exc:
                _log.warning("spend counter adapter lookup failed", exc_info=True)
                raise QuotaExceeded(
                    "quota.accounting_unavailable",
                    f"spend accounting unavailable: {exc}",
                ) from exc

        ratios: list[float] = []
        if g_cap is not None:
            ratios.append(float("inf") if g_cap <= 0 else (total_g / g_cap))
        if t_cap is not None and effective_tenant:
            ratios.append(float("inf") if t_cap <= 0 else (total_t / t_cap))
        if s_cap is not None and session_id:
            ratios.append(float("inf") if s_cap <= 0 else (total_s / s_cap))
        raw_max_ratio = max(ratios) if ratios else 0.0
        max_ratio = float("inf") if not math.isfinite(raw_max_ratio) else round(raw_max_ratio, 4)
        rem_pairs: list[tuple[float, float]] = []
        if g_cap is not None:
            rem_pairs.append((g_cap, max(0.0, g_cap - total_g)))
        if t_cap is not None and effective_tenant:
            rem_pairs.append((t_cap, max(0.0, t_cap - total_t)))
        if s_cap is not None and session_id:
            rem_pairs.append((s_cap, max(0.0, s_cap - total_s)))
        min_remaining = round(min(r for _, r in rem_pairs), 6) if rem_pairs else None
        tight_cap = min((c for c, _ in rem_pairs), default=None)

        if max_ratio >= 1.0:
            return {
                "action": "block",
                "ratio": None if not math.isfinite(max_ratio) else max_ratio,
                "original_model": model,
                "target_model": model,
                "reason": "hard_budget_exceeded",
                "remaining_usd": min_remaining,
                "cap_usd": tight_cap,
            }
        if ratios and max_ratio >= soft_ratio:
            candidate_model = None
            if model:
                candidate_model = downgrade_map.get(model)
                if candidate_model is None and "/" in model:
                    candidate_model = downgrade_map.get(model.split("/", 1)[1])
            if candidate_model:
                allowed = True
                if (
                    effective_policy is not None
                    and getattr(effective_policy, "model_allowlist", None) is not None
                ):
                    allowed = _model_matches_allowlist(candidate_model, effective_policy.model_allowlist)
                if allowed:
                    return {
                        "action": "downgrade",
                        "ratio": max_ratio,
                        "original_model": model,
                        "target_model": candidate_model,
                        "reason": "soft_budget_downgrade",
                        "remaining_usd": min_remaining,
                        "cap_usd": tight_cap,
                    }
            return {
                "action": "warn",
                "ratio": max_ratio,
                "original_model": model,
                "target_model": model,
                "reason": "soft_budget_warning",
                "remaining_usd": min_remaining,
                "cap_usd": tight_cap,
            }
        return {
            "action": "allow",
            "ratio": max_ratio,
            "original_model": model,
            "target_model": model,
            "reason": "within_budget",
            "remaining_usd": min_remaining,
            "cap_usd": tight_cap,
        }

    def snapshot(
        self,
        *,
        tenant_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        self._maybe_hydrate_from_ledger()
        now = self._clock()
        with self._lock:
            g_cap, t_cap, s_cap, win_s = self._effective_caps()
            self._prune_locked(now, win_s)
            try:
                total_g, total_t, total_s = self._window_spend_locked(win_s, tenant_id, session_id)
            except Exception as exc:
                _log.warning("spend counter adapter lookup failed", exc_info=True)
                raise QuotaExceeded(
                    "quota.accounting_unavailable",
                    f"spend accounting unavailable: {exc}",
                ) from exc
            if self._counter_adapter is not None:
                if tenant_id:
                    byok_key = f"spend:byok:tenant:{tenant_id}"
                elif session_id:
                    byok_key = f"spend:byok:session:{session_id}"
                else:
                    byok_key = "spend:byok:global"
                byok_g = self._counter_adapter.get_window(byok_key, window_s=win_s) / 100_000.0
            else:
                byok_g = sum(
                    e[1]
                    for e in self._byok_events
                    if (not tenant_id or e[2] == tenant_id) and (not session_id or e[3] == session_id)
                )
            base_total = total_t if tenant_id else (total_s if session_id else total_g)
            byok_val = min(base_total, byok_g)
            return {
                "window_seconds": win_s,
                "global_spend_usd": round(total_g, 6),
                "global_cap_usd": g_cap,
                "tenant_spend_usd": round(total_t, 6),
                "tenant_cap_usd": t_cap,
                "session_spend_usd": round(total_s, 6),
                "session_cap_usd": s_cap,
                "byok_spend_usd": round(byok_val, 6),
                "platform_spend_usd": round(max(0.0, base_total - byok_val), 6),
            }


_SPEND_LOCK = threading.Lock()
_SPEND_BREAKER: SpendCircuitBreaker | None = None


def _shared_budget_enabled() -> bool:
    if os.environ.get("OPENPROGRAM_SHARED_LIMITERS", "").strip().lower() in {"1", "true", "yes", "on"}:
        return True
    return os.environ.get("OPENPROGRAM_STATE_BACKEND", "").strip().lower() in {"redis", "postgres"}


def _ledger_hydration_enabled() -> bool:
    return os.environ.get("OPENPROGRAM_SPEND_HYDRATE_FROM_LEDGER", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def get_spend_circuit_breaker() -> SpendCircuitBreaker:
    """Return the process-wide :class:`SpendCircuitBreaker` singleton."""
    global _SPEND_BREAKER
    with _SPEND_LOCK:
        if _SPEND_BREAKER is None:
            adapter = None
            if _shared_budget_enabled():
                from openprogram.state.backend_adapter import get_state_backend_adapter

                adapter = get_state_backend_adapter()
            _SPEND_BREAKER = SpendCircuitBreaker(
                counter_adapter=adapter,
                hydrate_from_ledger=(adapter is None and _ledger_hydration_enabled()),
            )
        return _SPEND_BREAKER


def _resolve_budget_scope(options: Any) -> dict[str, str | None]:
    """Extract session/tenant/workspace/org/project identifiers from options and usage context."""
    session_id = getattr(options, "session_id", None) if options is not None else None
    tenant_id = getattr(options, "tenant_id", None) if options is not None else None
    org_id = getattr(options, "org_id", None) if options is not None else None
    project_id = getattr(options, "project_id", None) if options is not None else None
    workspace_only_id = getattr(options, "workspace_id", None) if options is not None else None
    if tenant_id is None and options is not None:
        tenant_id = workspace_only_id or getattr(options, "principal_id", None)
    if _USAGE_CONTEXT_GETTER is not None:
        u_ctx = _USAGE_CONTEXT_GETTER()
        if u_ctx is not None:
            if session_id is None:
                session_id = getattr(u_ctx, "session_id", None)
            if workspace_only_id is None:
                workspace_only_id = getattr(u_ctx, "workspace_id", None) or getattr(u_ctx, "tenant_id", None)
            if tenant_id is None:
                tenant_id = workspace_only_id or getattr(u_ctx, "principal_id", None)
            if org_id is None:
                org_id = getattr(u_ctx, "org_id", None)
            if project_id is None:
                project_id = getattr(u_ctx, "project_id", None)
    return {
        "session_id": str(session_id) if session_id else None,
        "tenant_id": str(tenant_id) if tenant_id else None,
        "workspace_id": str(workspace_only_id) if workspace_only_id else None,
        "org_id": str(org_id) if org_id else None,
        "project_id": str(project_id) if project_id else None,
    }


def has_active_budget_controls(options: Any = None) -> bool:
    """Fast O(1) check for whether spend caps or tenant budget policies may apply.

    Returns ``False`` immediately when no caps, env spend limits, or tenant/org
    scopes are active so unbudgeted ``stream_simple`` calls pay zero overhead.
    """
    breaker = _SPEND_BREAKER
    if breaker is not None and breaker._explicit_caps:
        if any(
            cap is not None
            for cap in (breaker._global_cap_usd, breaker._tenant_cap_usd, breaker._session_cap_usd)
        ):
            return True
    if any(
        os.environ.get(var, "").strip()
        for var in (
            "OPENPROGRAM_SPEND_CAP_USD",
            "OPENPROGRAM_TENANT_SPEND_CAP_USD",
            "OPENPROGRAM_SESSION_SPEND_CAP_USD",
        )
    ):
        return True
    scope = _resolve_budget_scope(options)
    return bool(scope["workspace_id"] or scope["tenant_id"] or scope["org_id"] or scope["project_id"])


def _resolve_downgrade_model(model: Any, target_spec: str) -> Any | None:
    """Resolve a downgrade ``target_model`` spec (``provider/id`` or bare ``id``) into a ``Model``."""
    spec = str(target_spec or "").strip()
    if not spec:
        return None
    current_prov = str(getattr(model, "provider", "") or "").strip()
    current_id = str(getattr(model, "id", "") or "").strip()
    if "/" in spec:
        target_prov, target_id = spec.split("/", 1)
    else:
        target_prov, target_id = current_prov, spec
    if not target_prov or not target_id:
        return None
    if target_prov == current_prov and target_id == current_id:
        return None
    try:
        from openprogram.models.providers.catalog.models import get_model

        found = get_model(target_prov, target_id)
        if found is not None:
            return found
        from openprogram.models.providers.catalog.enabled_models import use_model_in_process

        if use_model_in_process(target_prov, target_id):
            found = get_model(target_prov, target_id)
            if found is not None:
                return found
    except Exception:
        _log.debug("budget downgrade lookup failed for %s/%s", target_prov, target_id, exc_info=True)
    # Same-provider downgrade fallback for custom/test models not in ENABLED_MODELS.
    if target_prov == current_prov and hasattr(model, "model_copy"):
        return model.model_copy(update={"id": target_id, "name": target_id})
    return None


def evaluate_stream_budget_action(model: Any, options: Any = None) -> dict[str, Any] | None:
    """Evaluate ``SpendCircuitBreaker.evaluate_budget_action()`` for ``stream_simple``.

    Returns ``None`` when no budget threshold is reached (``allow``) or no budget
    controls are active. Raises :class:`BudgetExhaustedError` on ``block``.
    Returns a dict with ``action`` (``"warn"`` or ``"downgrade"``), resolved
    ``model``, ``notice_reason``, ``notice_text``, and raw ``decision`` when a
    soft-budget threshold triggers.
    """
    if not has_active_budget_controls(options):
        return None
    scope = _resolve_budget_scope(options)
    effective_tenant = scope["workspace_id"] or scope["tenant_id"]
    raw_mid = getattr(model, "id", None) if model is not None else None
    prov = str(getattr(model, "provider", "") or "").strip()
    qualified_mid = (
        f"{prov}/{raw_mid}"
        if (raw_mid and prov and "/" not in str(raw_mid))
        else (str(raw_mid) if raw_mid else None)
    )
    breaker = get_spend_circuit_breaker()
    decision = breaker.evaluate_budget_action(
        tenant_id=effective_tenant,
        session_id=scope["session_id"],
        org_id=scope["org_id"],
        project_id=scope["project_id"],
        model=qualified_mid,
    )
    action = decision.get("action")
    if action == "allow":
        return None
    if action == "block":
        resolved_base_url = (
            getattr(getattr(options, "credential", None), "base_url", None)
            or (getattr(model, "base_url", None) if model is not None else None)
            or (getattr(model, "baseUrl", None) if model is not None else None)
        )
        breaker.check_before_request(
            tenant_id=effective_tenant,
            session_id=scope["session_id"],
            org_id=scope["org_id"],
            project_id=scope["project_id"],
            model_id=qualified_mid,
            provider=prov or None,
            base_url=str(resolved_base_url) if resolved_base_url else None,
            model=model,
        )
        cap_usd = decision.get("cap_usd")
        raise BudgetExhaustedError(
            "budget.spend_cap_exceeded",
            f"rolling spend reached hard budget cap (${cap_usd:.4f})"
            if isinstance(cap_usd, (int, float))
            else "rolling spend reached hard budget cap",
        )

    ratio = decision.get("ratio")
    pct_text = f"{ratio * 100:.0f}%" if isinstance(ratio, (int, float)) and math.isfinite(ratio) else ">=100%"
    cap_usd = decision.get("cap_usd")
    cap_text = f" of ${cap_usd:.4f}" if isinstance(cap_usd, (int, float)) else ""
    if action == "downgrade":
        target_spec = str(decision.get("target_model") or "")
        downgraded = _resolve_downgrade_model(model, target_spec)
        if downgraded is not None:
            text = (
                f"Soft budget threshold reached ({pct_text}{cap_text}); "
                f"downgraded {qualified_mid or raw_mid} to {downgraded.provider}/{downgraded.id}"
            )
            _log.warning("%s", text)
            return {
                "action": "downgrade",
                "model": downgraded,
                "notice_reason": "budget_downgrade",
                "notice_text": text,
                "decision": decision,
            }
        _log.warning(
            "Soft budget downgrade target %r could not be resolved; keeping %s with warning",
            target_spec,
            qualified_mid or raw_mid,
        )

    text = f"Soft budget threshold reached ({pct_text}{cap_text}) for {qualified_mid or raw_mid}"
    _log.warning("%s", text)
    return {
        "action": "warn",
        "model": model,
        "notice_reason": "budget_warning",
        "notice_text": text,
        "decision": decision,
    }


def reset_spend_circuit_breaker() -> None:
    """Reset the cached spend circuit breaker (for tests)."""
    global _SPEND_BREAKER
    with _SPEND_LOCK:
        _SPEND_BREAKER = None


def forward_usage_to_spend_breaker(event: Any) -> None:
    """Best-effort hook extracting cost from a UsageEvent/record into the spend breaker."""
    if event is None:
        return
    cost_usd = _finite_number(getattr(event, "cost_total", None))
    if cost_usd is None:
        cost_obj = getattr(event, "cost", None)
        cost_usd = _finite_number(getattr(cost_obj, "total", None))
    if cost_usd is None:
        cost_usd = _finite_number(getattr(event, "cost_usd", None))
    if cost_usd is None or cost_usd <= 0.0:
        return
    tenant_id = getattr(event, "workspace_id", None) or getattr(event, "tenant_id", None) or getattr(event, "principal_id", None)
    session_id = getattr(event, "session_id", None)
    billing_mode = str(getattr(event, "billing_mode", None) or "platform")
    dedupe_key = (
        getattr(event, "event_id", None)
        or getattr(event, "request_id", None)
        or getattr(event, "reservation_id", None)
    )
    get_spend_circuit_breaker().record_spend(
        cost_usd,
        tenant_id=str(tenant_id) if tenant_id else None,
        session_id=str(session_id) if session_id else None,
        dedupe_key=str(dedupe_key) if dedupe_key else None,
        billing_mode=billing_mode,
    )

# No request cap declared means the model may run to its own ceiling. Use a
# high floor so the reservation cannot silently under-count the exposure.
_UNCAPPED_OUTPUT_FLOOR = 4096
# Anthropic's own fallback when a provider declares no budget_map entry.
_DEFAULT_REASONING_BUDGET = 8192
_BYTE_BOUNDED_APIS = frozenset({
    "openai-completions", "mistral-conversations", "openai-responses",
    "azure-openai-responses", "openai-codex", "anthropic-messages",
    "bedrock-converse-stream", "google-generative-ai", "gemini-subscription",
})


def _has_media(message) -> bool:
    return any(getattr(block, "type", None) in {"image", "video", "audio", "document"}
               for block in getattr(message, "content", None) or [])


def _message_json_bytes(message) -> int:
    import json

    payload = message.model_dump(mode="json") if callable(getattr(message, "model_dump", None)) else message
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def estimate_input_upper_bound(context, options, model=None, *, media_within_window: bool = False) -> int:
    """Return a tokenizer-independent byte upper bound for supported adapters.

    Media tokens follow resolution or duration, not bytes, so a request with
    an image, video or audio block is bounded only by the context window.
    ``media_within_window`` accepts that bound, for callers with no token or
    cost ceiling to protect; without it such a request is refused.
    """
    window = getattr(model, "context_window", None)
    if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
        raise QuotaExceeded(
            "quota.accounting_unavailable",
            "provider/model has no safe input token ceiling",
        )
    if getattr(model, "api", None) not in _BYTE_BOUNDED_APIS:
        raise QuotaExceeded(
            "quota.accounting_unavailable",
            "provider adapter has no audited safe input token bound",
        )
    from openprogram.models.providers.shared.message_history import history

    messages = history(getattr(context, "messages", None))
    if messages.where(_has_media)[0]:
        if media_within_window:
            return window
        raise QuotaExceeded(
            "quota.accounting_unavailable",
            "multimodal input has no audited provider token upper bound",
        )
    import json

    context_payload = (
        context.model_dump(mode="json", exclude={"messages"})
        if callable(getattr(context, "model_dump", None))
        else context
    )
    option_payload = (
        options.model_dump(
            mode="json",
            exclude={"api_key", "credential", "signal", "on_payload", "headers", "session_id"},
            exclude_none=True,
        )
        if options is not None and callable(getattr(options, "model_dump", None))
        else {}
    )
    for name, value in list(option_payload.items()):
        if callable(getattr(value, "model_dump", None)):
            option_payload[name] = value.model_dump(mode="json")
    try:
        encoded = json.dumps(
            {"context": context_payload, "options": option_payload},
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        # Each message with the comma after it, and the field that holds them.
        message_bytes = messages.total(_message_json_bytes) + len(messages) + len('"messages":[],')
    except Exception as exc:
        raise QuotaExceeded(
            "quota.accounting_unavailable", "request cannot be safely counted",
        ) from exc
    # Every adapter reachable from this common stream layer uses a byte-backed
    # tokenizer; therefore token count cannot exceed serialized UTF-8 bytes.
    # The fixed per-item allowance covers adapter-added role/request framing.
    wrapper = 1024 + 64 * (
        len(messages)
        + len(getattr(context, "tools", None) or [])
    )
    return min(window, len(encoded) + message_bytes + wrapper)


def reasoning_budget(options, model) -> int:
    """Thinking tokens this request may bill on top of ``max_tokens``.

    Anthropic raises ``max_tokens`` by the thinking budget when the declared
    cap is below it, so a reservation that ignored reasoning would under-count
    the real exposure.
    """
    from openprogram.models.providers.types import is_reasoning_enabled

    reasoning = getattr(options, "reasoning", None) if options else None
    if not is_reasoning_enabled(reasoning):
        return 0
    budgets = getattr(options, "thinking_budgets", None)
    custom = getattr(budgets, reasoning, None) if budgets else None
    if isinstance(custom, int) and not isinstance(custom, bool) and custom > 0:
        return custom
    try:
        from openprogram.models.providers.settings.thinking_spec import get_thinking_spec
        spec = get_thinking_spec(getattr(model, "provider", "") or "")
        budget = (spec.get("budget_map") or {}).get(reasoning)
    except Exception:
        budget = None
    if isinstance(budget, int) and not isinstance(budget, bool) and budget > 0:
        return budget
    return _DEFAULT_REASONING_BUDGET


def requested_output_cap(options, model) -> int:
    """The output ceiling this request could reach before budget clamping.

    Includes reasoning tokens: they are billed as output even though they
    are not part of the declared ``max_tokens``.
    """
    declared = None
    for candidate in (
        getattr(options, "max_tokens", None) if options else None,
        getattr(model, "max_tokens", None),
    ):
        if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate > 0:
            declared = candidate
            break
    if declared is None:
        declared = _UNCAPPED_OUTPUT_FLOOR
    return declared + reasoning_budget(options, model)


def provider_retry_attempts(default_attempts: int) -> int:
    """Return one provider attempt while a governed reservation is active."""
    try:
        from openprogram.models.providers.usage_port import request_context
        context = request_context()
        if context is not None and context.goal_id:
            return 1
        from openprogram.state.facts.execution import current_job_resource_context
        if current_job_resource_context() is not None:
            return 1
    except Exception:
        # No governed context available: use the ungoverned default.
        _log.debug("governed request context unavailable", exc_info=True)
    return default_attempts


class BudgetedRequest:
    """Reserve/start/settle around one provider request.

    ``None`` from :func:`begin` means the call is unbudgeted and must keep
    its existing best-effort recording behaviour.
    """

    def __init__(self, job_id: str, governor: Any, reservation: Any) -> None:
        self._job_id = job_id
        self._governor = governor
        self.reservation = reservation
        self._settled = False

    @classmethod
    def begin(cls, model, context, options, provider=None) -> "BudgetedRequest | None":
        """Reserve exposure for this request, or return None if unbudgeted.

        Raises :class:`QuotaExceeded` before any credential or network work
        when the request cannot be afforded or cannot be accounted for.
        """
        scope = _resolve_budget_scope(options)
        session_id = scope["session_id"]
        tenant_id = scope["tenant_id"]
        workspace_only_id = scope["workspace_id"]
        org_id = scope["org_id"]
        project_id = scope["project_id"]
        if org_id is not None or workspace_only_id is not None or project_id is not None:
            _resolve_org_policy_if_present(
                org_id=str(org_id) if org_id else None,
                workspace_id=str(workspace_only_id) if workspace_only_id else None,
                project_id=str(project_id) if project_id else None,
            )
        raw_mid = getattr(model, "id", None) if model is not None else None
        prov = str(provider or getattr(model, "provider", "") or "").strip()
        qualified_mid = (
            f"{prov}/{raw_mid}"
            if (raw_mid and prov and "/" not in str(raw_mid))
            else raw_mid
        )
        resolved_base_url = (
            getattr(getattr(options, "credential", None), "base_url", None)
            or (getattr(model, "base_url", None) if model is not None else None)
            or (getattr(model, "baseUrl", None) if model is not None else None)
        )
        get_spend_circuit_breaker().check_before_request(
            tenant_id=str(workspace_only_id) if workspace_only_id else (str(tenant_id) if tenant_id else None),
            session_id=str(session_id) if session_id else None,
            org_id=str(org_id) if org_id else None,
            project_id=str(project_id) if project_id else None,
            model_id=qualified_mid,
            provider=prov or None,
            base_url=str(resolved_base_url) if resolved_base_url else None,
            model=model,
        )
        try:
            from openprogram.state.facts.execution import current_job_resource_context
            bound = current_job_resource_context()
        except Exception:
            bound = None
        if bound is None:
            return None
        job_id = bound.job_id
        governor = bound.governor

        from ..catalog.api_registry import has_audited_accounting

        if not has_audited_accounting(provider, getattr(model, "api", None)):
            raise QuotaExceeded(
                "quota.accounting_unavailable",
                "provider implementation has no audited accounting capability",
            )

        if getattr(options, "on_payload", None) is not None:
            raise QuotaExceeded(
                "quota.accounting_unavailable",
                "budgeted requests cannot safely account for on_payload mutation",
            )
        # A job without a token or cost ceiling (screenshots in a computer-use
        # job, say) may reserve its whole context window for media input.
        limits = dict(bound.effective_limits or ())
        uncapped = all(limits.get(name) is None for name in ("max_total_tokens", "max_cost_microusd", "max_cost_usd"))
        input_bound = estimate_input_upper_bound(context, options, model, media_within_window=uncapped)
        reservation_model = model
        if getattr(options, "service_tier", None) not in {None, "default", "standard"}:
            # Catalog rates do not bound alternate service tiers. The shared
            # governor rejects unknown prices only when a cost ceiling exists.
            from ..types import ModelCost
            reservation_model = model.model_copy(update={"cost": ModelCost()})
        try:
            reservation = governor.reserve_provider_request(
                job_id,
                input_token_upper_bound=input_bound,
                requested_max_output_tokens=requested_output_cap(options, model),
                model=reservation_model,
            )
        except Exception as exc:
            # The ledger is the budget authority. If it cannot answer, a
            # budgeted call must fail rather than proceed unmetered.
            raise QuotaExceeded(
                "quota.accounting_unavailable",
                f"resource accounting unavailable: {exc}",
            ) from exc
        if not reservation.allowed:
            raise QuotaExceeded(
                reservation.reason_code or "quota.accounting_unavailable",
            )
        return cls(job_id, governor, reservation)

    def clamp(self, options, model=None):
        """Return options whose output cap cannot exceed the reservation.

        The reservation covers declared output plus reasoning, so the cap
        handed to the provider is the reservation minus the reasoning the
        provider will add back on top of it.
        """
        cap = self.reservation.output_token_cap - reasoning_budget(options, model)
        if cap <= 0:
            raise QuotaExceeded("quota.token_exhausted")
        current = getattr(options, "max_tokens", None)
        if isinstance(current, int) and not isinstance(current, bool) and 0 < current <= cap:
            return options
        return options.model_copy(update={"max_tokens": cap})

    def check_startable(self) -> None:
        """Reject a stale reservation before constructing an eager adapter.

        Keep the atomic check in start() after construction. A constructor
        that refuses the options before I/O can still release its reservation.
        """
        try:
            ledger = self._governor.ledger
            ledger.check_reservation_startable(ledger.run_tables().handle, self.reservation.reservation_id)
        except Exception as exc:
            raise QuotaExceeded(
                "quota.accounting_unavailable",
                f"could not validate resource reservation: {exc}",
            ) from exc

    def start(self) -> None:
        """Mark the reservation started immediately before provider I/O."""
        try:
            self._governor.start_provider_request(self.reservation.reservation_id)
        except Exception as exc:
            raise QuotaExceeded(
                "quota.accounting_unavailable",
                f"could not start resource reservation: {exc}",
            ) from exc

    def settle(self, model, final, options, *, frozen_event=None, prefix=None) -> None:
        """Settle actual usage and append the event in one transaction.

        Idempotent: a provider that emits two terminal events settles once.
        """
        if self._settled:
            return
        from openprogram.models.providers.usage_port import build_message_event, run_usage_hooks
        event = frozen_event or build_message_event(
            model, final,
            session_id=getattr(options, "session_id", None) if options else None,
            prefix=prefix,
        )
        if event is None:
            # Reached the provider but reported no usage. Keep the
            # conservative reservation held rather than releasing exposure
            # we cannot prove went unused.
            return
        try:
            attributed = self._governor.settle_provider_request(
                self.reservation.reservation_id, event,
            )
        except Exception as exc:
            raise QuotaExceeded(
                "quota.accounting_unavailable",
                f"could not settle resource reservation: {exc}",
            ) from exc
        self._settled = True
        if attributed is not None:
            forward_usage_to_spend_breaker(attributed)
            run_usage_hooks(attributed)

    def release(self) -> None:
        """Release exposure for a request that never reached the provider."""
        if self._settled:
            return
        try:
            self._governor.release_provider_request(
                self.reservation.reservation_id,
            )
        except Exception:
            # Expiry-based recovery reclaims a reservation we failed to
            # release here, so this must not mask the original failure.
            _log.warning(
                "provider reservation %s not released; held until expiry",
                self.reservation.reservation_id, exc_info=True)


__all__ = [
    "BudgetExhaustedError",
    "BudgetedRequest",
    "QuotaExceeded",
    "SpendCircuitBreaker",
    "clear_budget_alert_hooks",
    "enforce_org_model_policy",
    "estimate_input_upper_bound",
    "evaluate_stream_budget_action",
    "forward_usage_to_spend_breaker",
    "get_spend_circuit_breaker",
    "has_active_budget_controls",
    "provider_retry_attempts",
    "register_budget_alert_hook",
    "requested_output_cap",
    "reset_spend_circuit_breaker",
]
