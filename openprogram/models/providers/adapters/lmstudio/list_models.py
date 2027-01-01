"""LM Studio model discovery: ``/v1/models`` enriched with ``/api/v0/models`` metadata."""
from __future__ import annotations

import logging
from typing import Any

from openprogram.models.providers.catalog.local_discovery import (
    fetch_openai_compat_models as _fetch_openai_compat,
)

_log = logging.getLogger(__name__)


def _fetch_v0_metadata(root: str, headers: dict[str, str], timeout: float) -> dict[str, dict[str, Any]]:
    from openprogram.host.security import safe_http
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin

    if not root:
        return {}
    origin = normalize_origin(root)
    try:
        with safe_http.configured_safe_client(
            "webui.model_listing.configured",
            root,
            owner_exception=OwnerURLException(
                consumer="webui.model_listing.configured",
                origin=origin,
            ),
            timeout=timeout,
            overall_timeout=max(timeout + 0.5, 2.0),
        ) as client:
            r = client.get(f"{root}/api/v0/models", headers=headers, timeout=timeout)
            if not 200 <= r.status_code < 300:
                return {}
            data = r.json()
    except Exception:
        _log.debug("lmstudio /api/v0/models enrichment skipped", exc_info=True)
        return {}
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return {}
    by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        mid = row.get("id")
        if not isinstance(mid, str) or not mid:
            continue
        meta: dict[str, Any] = {}
        ctx = row.get("loaded_context_length") or row.get("max_context_length")
        if isinstance(ctx, (int, float)) and not isinstance(ctx, bool) and int(ctx) > 0:
            meta["context_window"] = int(ctx)
        mtype = str(row.get("type") or "").strip().lower()
        caps = {str(c).strip().lower() for c in (row.get("capabilities") or []) if isinstance(c, str)}
        if mtype == "vlm" or "vision" in caps:
            meta["vision"] = True
            meta["input"] = ["text", "image"]
        if "tool_use" in caps or "tools" in caps:
            meta["tools"] = True
        if "reasoning" in caps or "thinking" in caps:
            meta["reasoning"] = True
        by_id[mid] = meta
    return by_id


def fetch(provider_id: str, timeout: float) -> Any:
    """List LM Studio models and enrich with ``/api/v0/models`` when available."""
    from openprogram.models.auth.env_api_keys import resolve_api_key_with_auth_store
    from openprogram.models.providers.catalog.local_discovery import server_root_url
    from openprogram.models.providers.settings.storage import _resolve_base_url

    items = _fetch_openai_compat(provider_id, timeout)
    if not isinstance(items, list) or not items:
        return items

    base = _resolve_base_url(provider_id) or ""
    root = server_root_url(base)
    api_key = resolve_api_key_with_auth_store(provider_id)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    v0 = _fetch_v0_metadata(root, headers, min(3.0, max(0.5, timeout)))
    if not v0:
        return items

    out: list[dict[str, Any]] = []
    for it in items:
        row = dict(it) if isinstance(it, dict) else {"id": it, "name": it}
        mid = str(row.get("id") or row.get("name") or "")
        extra = v0.get(mid)
        if extra:
            row.update(extra)
        out.append(row)
    return out
