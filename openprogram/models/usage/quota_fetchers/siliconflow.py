"""SiliconFlow: account balance from ``GET /v1/user/info``.

International accounts (``siliconflow``) report USD; mainland China accounts
(``siliconflow-cn``) report CNY. Reads ``data.totalBalance`` (falling back to
``data.balance``). Refusals (401) mark nothing on the key for multi-region safety.
"""
from __future__ import annotations

from typing import Any, Optional

from ..quota import SOURCE_ENDPOINT, STATUS_EXHAUSTED, STATUS_OK, QuotaLimit
from . import number, v1_base_url

PROVIDERS = ("siliconflow", "siliconflow-cn")
VERIFIED = True
REFUSAL_IS_THE_KEYS = False
ENDPOINT = "GET https://api.siliconflow.com/v1/user/info"
SHAPE_FROM = "SiliconFlow API docs (/v1/user/info)"

_DEFAULTS = {
    "siliconflow": "https://api.siliconflow.com/v1",
    "siliconflow-cn": "https://api.siliconflow.cn/v1",
}


def request(cred: Any) -> tuple[str, dict, Optional[str]]:
    base = v1_base_url(getattr(cred, "base_url", None), _DEFAULTS.get(cred.provider, _DEFAULTS["siliconflow"]))
    return f"{base}/user/info", {"Authorization": f"Bearer {cred.token}", "Accept": "application/json"}, base


def parse(payload: Any, now: float, cred: Any = None) -> list[QuotaLimit]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return []
    amount = number(data.get("totalBalance"))
    if amount is None:
        amount = number(data.get("balance"))
    if amount is None:
        return []
    unit = "cny" if getattr(cred, "provider", "") == "siliconflow-cn" else "usd"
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
