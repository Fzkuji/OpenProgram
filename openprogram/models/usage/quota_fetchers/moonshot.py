"""Moonshot AI / Kimi: account balance from ``GET /v1/users/me/balance``.

International accounts (``moonshotai``) report USD; mainland China accounts
(``moonshotai-cn``) report CNY. Refusals (401) mark nothing on the key so a
key from one region does not lock out its sibling pool.
"""
from __future__ import annotations

from typing import Any, Optional

from ..quota import SOURCE_ENDPOINT, STATUS_EXHAUSTED, STATUS_OK, QuotaLimit
from . import number, v1_base_url

PROVIDERS = ("moonshotai", "moonshotai-cn")
VERIFIED = True
REFUSAL_IS_THE_KEYS = False
ENDPOINT = "GET https://api.moonshot.ai/v1/users/me/balance"
SHAPE_FROM = "Moonshot AI API docs (/v1/users/me/balance)"

_DEFAULTS = {
    "moonshotai": "https://api.moonshot.ai/v1",
    "moonshotai-cn": "https://api.moonshot.cn/v1",
}


def request(cred: Any) -> tuple[str, dict, Optional[str]]:
    base = v1_base_url(getattr(cred, "base_url", None), _DEFAULTS.get(cred.provider, _DEFAULTS["moonshotai"]))
    return f"{base}/users/me/balance", {"Authorization": f"Bearer {cred.token}", "Accept": "application/json"}, base


def parse(payload: Any, now: float, cred: Any = None) -> list[QuotaLimit]:
    data = payload.get("data") if isinstance(payload, dict) else None
    amount = number(data.get("available_balance")) if isinstance(data, dict) else None
    if amount is None:
        return []
    unit = "cny" if getattr(cred, "provider", "") == "moonshotai-cn" else "usd"
    status = STATUS_EXHAUSTED if amount <= 0 else STATUS_OK
    return [
        QuotaLimit(
            limit_key="balance",
            label="Balance",
            unit=unit,
            source=SOURCE_ENDPOINT,
            fetched_at=now,
            remaining=amount,
            status=status,
        )
    ]
