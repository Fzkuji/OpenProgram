"""Per-turn USD spend cap enforced via a turn-scoped ``SpendCircuitBreaker``.

A headless ``--print --max-budget-usd`` turn runs either in-process or on the
shared Worker. Using a turn-scoped :class:`SpendCircuitBreaker` instance keeps
the cap strictly isolated to that execution (never mutating the process-wide
spend breaker singleton or interfering with concurrent sessions) while still
enforcing the exact same ``SpendCircuitBreaker`` accounting and
``BudgetExhaustedError`` semantics before every model request.
"""
from __future__ import annotations

import logging
import math
from typing import Any, Sequence

from openprogram.models.providers.charges import is_subscription

_log = logging.getLogger(__name__)


def _execution_tree_ids(execution_id: str | None) -> frozenset[str]:
    if not execution_id:
        return frozenset()
    try:
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.projections.execution_tree import execution_tree

        return execution_tree(execution_id, store=default_store().fresh_view())
    except Exception:  # noqa: BLE001 - fall back to this execution id alone
        _log.debug("budget guard execution tree unread for %s", execution_id, exc_info=True)
        return frozenset({execution_id})


def _ledger_cost_for_execution(execution_id: str | None) -> float:
    """Dollars the calls of ``execution_id``'s tree were charged."""
    ids = _execution_tree_ids(execution_id)
    if not ids:
        return 0.0
    try:
        from openprogram.models.usage.ledger import default_ledger

        return default_ledger.charged(execution_ids=ids).cost_total
    except Exception:  # noqa: BLE001 - fallback to message usage accounting
        _log.debug("budget guard ledger query failed for %s", execution_id, exc_info=True)
        return 0.0


def _message_cost_usd(message: Any, fallback_model: Any = None) -> float:
    """Best-effort dollars one completed ``AssistantMessage`` was charged."""
    usage = getattr(message, "usage", None)
    provider = getattr(message, "provider", None) or getattr(fallback_model, "provider", None)
    if usage is None or is_subscription(str(provider or "")):
        return 0.0
    reported = getattr(usage, "provider_cost_usd", None)
    if isinstance(reported, (int, float)) and not isinstance(reported, bool) and math.isfinite(reported) and reported > 0:
        return float(reported)
    cost_obj = getattr(usage, "cost", None)
    total = getattr(cost_obj, "total", None) if cost_obj is not None else None
    if isinstance(total, (int, float)) and not isinstance(total, bool) and math.isfinite(total) and total > 0:
        return float(total)
    model = fallback_model
    provider = getattr(message, "provider", None)
    model_id = getattr(message, "model", None)
    if provider and model_id:
        try:
            from openprogram.models.providers.catalog.models import get_model

            found = get_model(provider, model_id)
            if found is not None:
                model = found
        except Exception:
            _log.debug("budget guard model lookup failed for %s/%s", provider, model_id, exc_info=True)
    if model is None:
        return 0.0
    try:
        from openprogram.models.usage.recorder import _cost_from_model

        costs, _source = _cost_from_model(model, usage)
        val = float(costs.get("cost_total") or 0.0)
        return val if math.isfinite(val) and val > 0 else 0.0
    except Exception:
        return 0.0


class TurnBudgetGuard:
    """Enforce ``max_budget_usd`` before each model request in one turn."""

    def __init__(
        self,
        *,
        session_id: str,
        max_budget_usd: float,
        execution_id: str | None = None,
        model: Any = None,
        initial_message_count: int = 0,
    ) -> None:
        from openprogram.models.providers.streaming.budget import SpendCircuitBreaker

        if isinstance(max_budget_usd, bool) or not math.isfinite(max_budget_usd) or max_budget_usd <= 0.0:
            raise ValueError("max_budget_usd must be a positive finite number")
        self.session_id = session_id or "turn-budget"
        self.max_budget_usd = float(max_budget_usd)
        self.execution_id = execution_id
        self._model = model
        self._initial_message_count = max(0, int(initial_message_count))
        self._breaker = SpendCircuitBreaker(hydrate_from_ledger=False)
        self._breaker.set_caps(session_cap_usd=self.max_budget_usd)
        self._recorded_usd = 0.0

    def _observed_spend_usd(self, messages: Sequence[Any] | None = None) -> float:
        ledger_usd = _ledger_cost_for_execution(self.execution_id)
        direct_usd = 0.0
        if messages:
            for msg in messages[self._initial_message_count:]:
                if getattr(msg, "role", None) == "assistant":
                    direct_usd += _message_cost_usd(msg, fallback_model=self._model)
        return max(ledger_usd, direct_usd)

    def check_before_request(self, messages: Sequence[Any] | None = None) -> None:
        """Record any newly accrued spend and raise ``BudgetExhaustedError`` if capped."""
        observed = self._observed_spend_usd(messages)
        if observed > self._recorded_usd:
            delta = observed - self._recorded_usd
            self._breaker.record_spend(delta, session_id=self.session_id)
            self._recorded_usd = observed
        self._breaker.check_before_request(session_id=self.session_id)


__all__ = ["TurnBudgetGuard"]
