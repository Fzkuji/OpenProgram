"""llama.cpp ``llama-server`` model discovery: ``/v1/models`` enriched with ``/props``."""
from __future__ import annotations

import logging
from typing import Any

from openprogram.models.providers.catalog.local_discovery import (
    fetch_openai_compat_models as _fetch_openai_compat,
)

_log = logging.getLogger(__name__)


def _fetch_props(root: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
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
            r = client.get(f"{root}/props", headers=headers, timeout=timeout)
            if not 200 <= r.status_code < 300:
                return {}
            data = r.json()
    except Exception:
        _log.debug("llamacpp /props enrichment skipped", exc_info=True)
        return {}
    if not isinstance(data, dict):
        return {}

    meta: dict[str, Any] = {}
    dgs = data.get("default_generation_settings")
    if isinstance(dgs, dict):
        n_ctx = dgs.get("n_ctx")
        if isinstance(n_ctx, (int, float)) and not isinstance(n_ctx, bool) and int(n_ctx) > 0:
            meta["context_window"] = int(n_ctx)
    modalities = data.get("modalities")
    if isinstance(modalities, dict):
        if modalities.get("vision") is True:
            meta["vision"] = True
            meta["input"] = ["text", "image"]
        elif modalities.get("vision") is False:
            meta["vision"] = False
    chat_template = data.get("chat_template")
    if isinstance(chat_template, str) and ("<think>" in chat_template or "reasoning_content" in chat_template):
        meta["reasoning"] = True
    return meta


def fetch(provider_id: str, timeout: float) -> Any:
    """List llama.cpp models and enrich with server ``/props`` when available."""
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
    props = _fetch_props(root, headers, min(3.0, max(0.5, timeout)))

    out: list[dict[str, Any]] = []
    for it in items:
        row = dict(it) if isinstance(it, dict) else {"id": it, "name": it}
        # ``llama-server`` exposes active n_ctx in /props and training ctx in meta.n_ctx_train.
        if props.get("context_window"):
            row["context_window"] = props["context_window"]
        if "vision" in props and "vision" not in row:
            row["vision"] = props["vision"]
            if props["vision"]:
                row["input"] = ["text", "image"]
        if props.get("reasoning") and "reasoning" not in row:
            row["reasoning"] = True
        out.append(row)
    return out
