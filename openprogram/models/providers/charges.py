"""What a model call really cost the owner.

The usage ledger keeps every call at the API list price, so that models can
be compared. A plan charges nothing for a call, whatever that price is.
Every spending limit (delegation, Goal, Job, board, always-on, research, one
turn, the spend breaker) and every cost shown beside one asks
:func:`charged_usd`, so none of them counts money that was not spent.
"""
from __future__ import annotations

from typing import Any, Optional

#: Providers billed by a plan, not per token: their spend reads as included.
SUBSCRIPTION_PROVIDERS = frozenset({
    "openai-codex", "xai-subscription", "opencode-go", "kimi-coding", "github-copilot",
    "gemini-subscription", "google-gemini-cli", "alibaba-token-plan-cn",
})

#: Plan names that bill by plan, not per token, in a provider id.
_PLAN_MARKERS = ("coding-plan", "token-plan", "-coding")


def is_subscription(provider_id: str) -> bool:
    """A provider billed by a plan: its calls are included, not charged per token."""
    return provider_id in SUBSCRIPTION_PROVIDERS or any(m in provider_id for m in _PLAN_MARKERS)


def charged_usd(provider: Optional[str], cost: Any, source: Optional[str] = "model_catalog") -> Optional[float]:
    """Dollars one recorded call was charged: 0 under a plan, ``None`` when
    its price is unknown. A limit leaves an unknown charge out and never
    refuses a call for it; a page shows it as unknown."""
    if is_subscription(provider or ""):
        return 0.0
    if (source or "unknown") == "unknown":
        return None
    return float(cost or 0.0)


def charged_price(model: Any) -> Any:
    """The rates a call of ``model`` is charged at, or ``None`` when no
    spending limit applies to it: a plan covers it or its price is unknown."""
    price = getattr(model, "cost", None)
    if is_subscription(getattr(model, "provider", "") or "") or price is None or not price.is_known():
        return None
    return price


__all__ = ["SUBSCRIPTION_PROVIDERS", "charged_price", "charged_usd", "is_subscription"]
