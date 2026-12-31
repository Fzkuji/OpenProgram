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
import logging

from openprogram.models.providers.charges import charged_price, charged_usd

_log = logging.getLogger(__name__)
_USAGE_CONTEXT_GETTER: Any = None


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
        self._seen_keys: deque[str] = deque(maxlen=4096)
        self._seen_key_set: set[str] = set()

    def hydrate_from_usage_ledger(
        self,
        *,
        window_seconds: float | None = None,
        force: bool = False,
    ) -> int:
        """Seed rolling-window spend from persisted ``usage.db`` rows via ``usage_port``.

        Opt-in (via ``hydrate_from_ledger=True`` / ``OPENPROGRAM_SPEND_HYDRATE_FROM_LEDGER=1``
        or direct invocation). Skipped when a shared counter adapter is active.
        Deduplicates by ``event_id`` so restarts never double-count.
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
                event_ts = now_mono - age
                self._events.append((event_ts, amount, tid, sid))
                added += 1
            if added:
                self._events = deque(sorted(self._events, key=lambda item: item[0]))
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

    def record_spend(
        self,
        cost_usd: float,
        *,
        tenant_id: str | None = None,
        session_id: str | None = None,
        dedupe_key: str | None = None,
    ) -> None:
        amount = _finite_number(cost_usd)
        if amount is None or amount <= 0.0:
            return
        now = self._clock()
        adapter = self._counter_adapter
        with self._lock:
            if dedupe_key:
                if dedupe_key in self._seen_key_set:
                    return
                if len(self._seen_keys) == self._seen_keys.maxlen:
                    evicted = self._seen_keys.popleft()
                    self._seen_key_set.discard(evicted)
                self._seen_keys.append(dedupe_key)
                self._seen_key_set.add(dedupe_key)
            win_s = self._effective_caps()[3]
            self._prune_locked(now, win_s)
            self._events.append((now, amount, tenant_id, session_id))

        if adapter is not None:
            milli = max(1, int(round(amount * 100_000)))
            adapter.incr_window("spend:global", milli, window_s=win_s)
            if tenant_id:
                adapter.incr_window(f"spend:tenant:{tenant_id}", milli, window_s=win_s)
            if session_id:
                adapter.incr_window(f"spend:session:{session_id}", milli, window_s=win_s)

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
    ) -> None:
        self._maybe_hydrate_from_ledger()
        now = self._clock()
        with self._lock:
            g_cap, t_cap, s_cap, win_s = self._effective_caps()
            if g_cap is None and t_cap is None and s_cap is None:
                return
            self._prune_locked(now, win_s)
            try:
                total_g, total_t, total_s = self._window_spend_locked(win_s, tenant_id, session_id)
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
            if t_cap is not None and tenant_id and total_t >= t_cap:
                raise BudgetExhaustedError(
                    "budget.tenant_spend_cap_exceeded",
                    f"tenant {tenant_id!r} spend ${total_t:.4f} reached cap ${t_cap:.4f}",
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
        model: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate soft-budget thresholds returning ``allow``, ``warn``, ``downgrade``, or ``block``."""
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

        ratios: list[float] = []
        if g_cap is not None:
            ratios.append(float("inf") if g_cap <= 0 else (total_g / g_cap))
        if t_cap is not None and tenant_id:
            ratios.append(float("inf") if t_cap <= 0 else (total_t / t_cap))
        if s_cap is not None and session_id:
            ratios.append(float("inf") if s_cap <= 0 else (total_s / s_cap))
        raw_max_ratio = max(ratios) if ratios else 0.0
        max_ratio = float("inf") if not math.isfinite(raw_max_ratio) else round(raw_max_ratio, 4)
        rem_pairs: list[tuple[float, float]] = []
        if g_cap is not None:
            rem_pairs.append((g_cap, max(0.0, g_cap - total_g)))
        if t_cap is not None and tenant_id:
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
        if ratios and max_ratio >= self._soft_budget_ratio:
            candidate_model = None
            if model:
                candidate_model = self._downgrade_model_map.get(model)
                if candidate_model is None and "/" in model:
                    candidate_model = self._downgrade_model_map.get(model.split("/", 1)[1])
            if candidate_model:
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
            return {
                "window_seconds": win_s,
                "global_spend_usd": round(total_g, 6),
                "global_cap_usd": g_cap,
                "tenant_spend_usd": round(total_t, 6),
                "tenant_cap_usd": t_cap,
                "session_spend_usd": round(total_s, 6),
                "session_cap_usd": s_cap,
            }


_SPEND_LOCK = threading.Lock()
_SPEND_BREAKER: SpendCircuitBreaker | None = None


def _shared_budget_enabled() -> bool:
    return os.environ.get("OPENPROGRAM_SHARED_LIMITERS", "").strip().lower() in {"1", "true", "yes", "on"}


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


def _resolve_budget_scope(options: Any) -> tuple[str | None, str | None]:
    """The ``(session_id, tenant_id)`` a request's spend counts under, from its options and usage context."""
    session_id = getattr(options, "session_id", None)
    tenant_id = getattr(options, "tenant_id", None)
    context = _USAGE_CONTEXT_GETTER() if _USAGE_CONTEXT_GETTER is not None else None
    if context is not None:
        session_id = session_id or context.session_id
        tenant_id = context.workspace_id or context.tenant_id or tenant_id or context.principal_id
    return str(session_id) if session_id else None, str(tenant_id) if tenant_id else None


def has_active_budget_controls() -> bool:
    """Whether a spend cap is set, so a call without one costs nothing to check."""
    breaker = _SPEND_BREAKER
    if breaker is not None and breaker._explicit_caps:
        if any(
            cap is not None
            for cap in (breaker._global_cap_usd, breaker._tenant_cap_usd, breaker._session_cap_usd)
        ):
            return True
    return any(
        os.environ.get(var, "").strip()
        for var in (
            "OPENPROGRAM_SPEND_CAP_USD",
            "OPENPROGRAM_TENANT_SPEND_CAP_USD",
            "OPENPROGRAM_SESSION_SPEND_CAP_USD",
        )
    )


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
    if not has_active_budget_controls():
        return None
    session_id, tenant_id = _resolve_budget_scope(options)
    raw_mid = getattr(model, "id", None) if model is not None else None
    prov = str(getattr(model, "provider", "") or "").strip()
    qualified_mid = (
        f"{prov}/{raw_mid}"
        if (raw_mid and prov and "/" not in str(raw_mid))
        else (str(raw_mid) if raw_mid else None)
    )
    breaker = get_spend_circuit_breaker()
    decision = breaker.evaluate_budget_action(
        tenant_id=tenant_id,
        session_id=session_id,
        model=qualified_mid,
    )
    action = decision.get("action")
    if action == "allow":
        return None
    if action == "block":
        breaker.check_before_request(tenant_id=tenant_id, session_id=session_id)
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
    if cost_usd is None or charged_usd(getattr(event, "provider", None), cost_usd) <= 0.0:
        return
    tenant_id = getattr(event, "workspace_id", None) or getattr(event, "tenant_id", None) or getattr(event, "principal_id", None)
    session_id = getattr(event, "session_id", None)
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
        session_id, tenant_id = _resolve_budget_scope(options)
        get_spend_circuit_breaker().check_before_request(tenant_id=tenant_id, session_id=session_id)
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
        reservation_model = model
        if getattr(options, "service_tier", None) not in {None, "default", "standard"}:
            # Catalog rates do not bound alternate service tiers.
            from ..types import ModelCost
            reservation_model = model.model_copy(update={"cost": ModelCost()})
        # A cost ceiling bounds nothing for a call a plan covers or whose price is unknown.
        ceilings = ("max_total_tokens",) if charged_price(reservation_model) is None else (
            "max_total_tokens", "max_cost_microusd", "max_cost_usd")
        uncapped = all(limits.get(name) is None for name in ceilings)
        input_bound = estimate_input_upper_bound(context, options, model, media_within_window=uncapped)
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
    "estimate_input_upper_bound",
    "evaluate_stream_budget_action",
    "forward_usage_to_spend_breaker",
    "get_spend_circuit_breaker",
    "has_active_budget_controls",
    "provider_retry_attempts",
    "requested_output_cap",
    "reset_spend_circuit_breaker",
]
