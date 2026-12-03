"""What the web search's key has left of its limit: Tavily's, by its ``/usage``.

After yetone/magpie ``internal/gateway/search_quota.go`` (MIT License,
Copyright (c) yetone). Tavily says it at ``GET https://api.tavily.com/usage``,
for the key it is asked with: the key's own limit when it has one, else its
account plan's (which every key of the account spends), and the
pay-as-you-go credit left past the plan. A read that fails is said as
unknown with why, never as 0 used. A read is kept :data:`KEEP_S` (Tavily
allows ``/usage`` ten times in ten minutes); ``fresh`` reads it again.

OpenProgram's search reads one key for Tavily (``auth.services.service_key``),
so there is one row; it is named by its masked self. The key goes only to
Tavily's own address, as a search's does.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable, Optional

#: Tavily's usage endpoint.
USAGE_URL = "https://api.tavily.com/usage"
#: How long a read is kept before it is read again (magpie ``searchQuotaKeep``).
KEEP_S = 120.0
#: How long a read may take.
TIMEOUT_S = 15.0

_kept: dict[str, tuple[float, dict[str, Any]]] = {}
_lock = threading.Lock()


class UsageUnread(ValueError):
    """A reply that does not say what the key has left."""


def mask(key: str) -> str:
    """A key as it is shown: its first and last four characters (magpie ``MaskSearchKey``)."""
    key = key.strip()
    if len(key) <= 12:
        return "····"
    return f"{key[:4]}····{key[-4:]}"


def _number(fields: dict[str, Any], name: str) -> tuple[Optional[float], bool, bool]:
    """A field's number, whether it is null, and whether it is there as either."""
    if name not in fields:
        return None, False, False
    value = fields[name]
    if value is None:
        return None, True, True
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, False, False
    return float(value), False, True


def read_tavily_usage(body: Any) -> dict[str, Any]:
    """Tavily's ``/usage`` reply as what the key has left (magpie ``readTavilyUsage``).

    ``key.limit`` is null for a key with no limit of its own; with
    ``account.plan_limit`` null too, it has none. A reply missing what it
    takes raises :class:`UsageUnread`: unknown, never 0."""
    data = json.loads(body) if isinstance(body, (str, bytes)) else body
    if not isinstance(data, dict):
        raise UsageUnread("not a JSON object")
    key = data.get("key")
    account = data.get("account") if isinstance(data.get("account"), dict) else {}
    if not isinstance(key, dict):
        raise UsageUnread("no key in the reply")
    out: dict[str, Any] = {"known": False, "used": 0, "limit": 0}
    plan = account.get("current_plan")
    if isinstance(plan, str) and plan:
        out["plan"] = plan
    paygo_limit, null, there = _number(account, "paygo_limit")
    if there and not null:
        paygo_used, null, there = _number(account, "paygo_usage")
        if there and not null:
            out["paygo_left"] = int(max(0.0, paygo_limit - paygo_used))
    key_used, key_used_null, key_used_there = _number(key, "usage")
    key_limit, key_limit_null, there = _number(key, "limit")
    if not there:
        raise UsageUnread("no key limit in the reply")
    plan_limit, plan_limit_null, plan_there = _number(account, "plan_limit")
    if not key_limit_null:
        if not key_used_there or key_used_null:
            raise UsageUnread("no key usage in the reply")
        out.update(used=int(key_used), limit=int(key_limit), of="key")
    elif plan_there and not plan_limit_null:
        plan_used, null, there = _number(account, "plan_usage")
        if not there or null:
            raise UsageUnread("no plan usage in the reply")
        out.update(used=int(plan_used), limit=int(plan_limit), of="plan")
    elif plan_there and plan_limit_null:
        out.update(unlimited=True, used=int(key_used or 0))
    else:
        raise UsageUnread("no plan limit in the reply")
    out["known"] = True
    # a key's own limit is a hard stop; a plan's goes on into pay-as-you-go
    out["used_up"] = (not out.get("unlimited") and out["used"] >= out["limit"]
                      and (out.get("of") == "key" or not out.get("paygo_left")))
    return out


def _ask(key: str) -> tuple[int, str]:
    """``(status, body)`` of Tavily's ``/usage`` asked with ``key``."""
    from openprogram.host.security import safe_http
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin
    consumer = "webui.model_listing.configured"
    client = safe_http.configured_safe_client(
        consumer, USAGE_URL,
        owner_exception=OwnerURLException(consumer=consumer, origin=normalize_origin(USAGE_URL)))
    with client:
        response = client.get(USAGE_URL, headers={"Authorization": f"Bearer {key}", "Accept": "application/json",
                                                  "User-Agent": "OpenProgram"}, timeout=TIMEOUT_S)
    return response.status_code, response.text


def _key() -> str:
    from openprogram.models.auth.services import service_key
    return service_key("tavily") or ""


def search_quotas(fresh: bool = False, *, kept_only: bool = False,
                  ask: Optional[Callable[[str], tuple[int, str]]] = None,
                  now: Optional[float] = None) -> list[dict[str, Any]]:
    """Each search key's quota, ``[]`` for none OpenProgram can ask (magpie
    ``SearchQuotas``): a read newer than :data:`KEEP_S` is used again unless
    ``fresh``; ``kept_only`` asks nothing, telling only what was last read."""
    try:
        key = _key()
    except Exception:  # noqa: BLE001 - no key store: no key
        key = ""
    if not key:
        return []
    now = time.time() if now is None else now
    with _lock:
        kept = _kept.get(key)
    if kept is not None and (kept_only or not fresh and now - kept[0] < KEEP_S):
        return [dict(kept[1])]
    if kept_only:
        return []
    row: dict[str, Any]
    try:
        status, body = (ask or _ask)(key)
        if status != 200:
            raise UsageUnread(f"Tavily answered {status}: {body[:200]}")
        row = read_tavily_usage(body)
    except Exception as exc:  # noqa: BLE001 - a read that fails is unknown, with why
        row = {"known": False, "used": 0, "limit": 0,
               "err": str(exc).replace(key, mask(key)) or type(exc).__name__}
    row = {"service": "tavily", "key": mask(key), **row, "read_at": now}
    with _lock:
        _kept[key] = (now, row)
    return [dict(row)]


def forget() -> None:
    """Drop every kept read (tests)."""
    with _lock:
        _kept.clear()


__all__ = ["KEEP_S", "UsageUnread", "forget", "mask", "read_tavily_usage", "search_quotas"]
