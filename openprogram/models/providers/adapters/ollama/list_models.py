"""Ollama model discovery: ``/v1/models`` (with ``/api/tags`` fallback) + ``/api/show`` introspection.

Ollama's OpenAI-compatible ``/v1/models`` only returns ``{id, object, created, owned_by}``.
Enriching each model via ``POST /api/show`` retrieves its real capabilities
(``vision``, ``thinking``, ``tools``), effective ``num_ctx`` / ``context_length``,
and multimodal projector markers so local models like ``qwen3.5`` and ``gemma4``
work with images, thinking chains, and full context windows out of the box.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import re
import time
from typing import Any

from openprogram.host._platform.language import tr

_log = logging.getLogger(__name__)

_MAX_INTROSPECT_MODELS = 64
_MAX_WORKERS = 8
_PER_MODEL_TIMEOUT_S = 3.0
_NUM_CTX_RE = re.compile(r"(?im)^\s*num_ctx\s+(\d+)\s*$")
_VISION_FAMILIES = frozenset({
    "clip", "mllama", "qwen2vl", "qwen25vl", "qwen3vl", "qwen35", "gemma3", "gemma4",
    "llava", "pixtral", "internvl", "minicpmv",
})


def _parse_num_ctx(parameters: Any) -> int | None:
    if not isinstance(parameters, str) or not parameters:
        return None
    match = _NUM_CTX_RE.search(parameters)
    if not match:
        return None
    try:
        val = int(match.group(1))
    except ValueError:
        return None
    return val if val > 0 else None


def _parse_show_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized capability and context metadata from ``/api/show``."""
    out: dict[str, Any] = {}
    caps_raw = data.get("capabilities")
    caps = {str(c).strip().lower() for c in caps_raw if isinstance(c, str)} if isinstance(caps_raw, list) else set()
    if caps:
        out["vision"] = "vision" in caps
        out["reasoning"] = "thinking" in caps or "reasoning" in caps
        out["tools"] = "tools" in caps

    model_info = data.get("model_info") if isinstance(data.get("model_info"), dict) else {}
    ctx_candidates: list[int] = []
    has_vision_info = False
    for key, value in model_info.items():
        if not isinstance(key, str):
            continue
        low = key.lower()
        if low.endswith(".context_length") or low == "context_length":
            if isinstance(value, (int, float)) and not isinstance(value, bool) and int(value) > 0:
                ctx_candidates.append(int(value))
        if (
            ".vision." in low
            or low.startswith("clip.")
            or low.startswith("vision.")
            or "projector" in low
            or "mmproj" in low
            or low.endswith(".vision_encoder")
        ):
            has_vision_info = True

    if has_vision_info and not out.get("vision"):
        out["vision"] = True

    if "vision" not in out:
        details = data.get("details") if isinstance(data.get("details"), dict) else {}
        families: set[str] = set()
        fam = details.get("family")
        if isinstance(fam, str) and fam:
            families.add(fam.strip().lower())
        fams = details.get("families")
        if isinstance(fams, list):
            families.update(str(f).strip().lower() for f in fams if isinstance(f, str))
        if families & _VISION_FAMILIES:
            out["vision"] = True

    # Modelfile ``PARAMETER num_ctx`` reflects the configured runtime window
    # and takes precedence over raw architecture training context when set.
    num_ctx = _parse_num_ctx(data.get("parameters"))
    if num_ctx is not None:
        out["context_window"] = num_ctx
    elif ctx_candidates:
        out["context_window"] = max(ctx_candidates)

    if out.get("vision"):
        out["input"] = ["text", "image"]
    return out


def _fetch_tags_fallback(client: Any, root: str, headers: dict[str, str], timeout: float) -> list[dict[str, Any]] | None:
    try:
        r = client.get(f"{root}/api/tags", headers=headers, timeout=timeout)
        if not 200 <= r.status_code < 300:
            return None
        data = r.json()
    except Exception:
        return None
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return None
    items: list[dict[str, Any]] = []
    for row in models:
        if not isinstance(row, dict):
            continue
        mid = row.get("model") or row.get("name")
        if not isinstance(mid, str) or not mid:
            continue
        entry: dict[str, Any] = {"id": mid, "name": mid}
        details = row.get("details")
        if isinstance(details, dict) and details.get("context_length"):
            entry["context_length"] = details["context_length"]
        items.append(entry)
    return items


def _introspect_one(
    root: str,
    model_id: str,
    headers: dict[str, str],
    timeout: float,
) -> tuple[str, dict[str, Any]]:
    from openprogram.host.security import safe_http
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin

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
            overall_timeout=max(timeout + 0.5, 1.5),
        ) as client:
            r = client.post(
                f"{root}/api/show",
                headers=headers,
                json={"model": model_id},
                timeout=timeout,
            )
            if not 200 <= r.status_code < 300:
                return model_id, {}
            payload = r.json()
            if not isinstance(payload, dict):
                return model_id, {}
            return model_id, _parse_show_payload(payload)
    except Exception:
        _log.debug("ollama /api/show failed for %s", model_id, exc_info=True)
        return model_id, {}


def fetch(provider_id: str, timeout: float) -> Any:
    """List Ollama models and enrich capabilities via ``/api/show``."""
    from openprogram.host.security import safe_http
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin
    from openprogram.models.auth.env_api_keys import resolve_api_key_with_auth_store
    from openprogram.models.providers.catalog.local_discovery import server_root_url
    from openprogram.models.providers.settings.storage import _resolve_base_url

    api_key = resolve_api_key_with_auth_store(provider_id)
    base = _resolve_base_url(provider_id)
    if not base:
        return {"error": tr(f"No base URL resolvable for {provider_id}", f"{provider_id} 没有可用的 Base URL")}
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    root = server_root_url(base)
    origin = normalize_origin(base)
    deadline = time.monotonic() + max(timeout, 1.0)

    items: list[dict[str, Any]] | None = None
    try:
        with safe_http.configured_safe_client(
            "webui.model_listing.configured",
            base,
            owner_exception=OwnerURLException(
                consumer="webui.model_listing.configured",
                origin=origin,
            ),
        ) as client:
            r = client.get(base + "/models", headers=headers, timeout=timeout)
            if r.status_code == 404 and root:
                fallback = _fetch_tags_fallback(client, root, headers, max(0.5, deadline - time.monotonic()))
                if fallback is not None:
                    items = fallback
            if items is None:
                if not 200 <= r.status_code < 300:
                    return {"error": tr(f"HTTP {r.status_code} for {origin}", f"{origin} 返回 HTTP {r.status_code}")}
                data = r.json()
                if not isinstance(data, dict):
                    return {"error": tr("unexpected response shape", "响应的结构不符合预期")}
                if "error" in data:
                    return {"error": tr("Provider returned an error response", "服务商返回了错误")}
                raw_items = data.get("data") if "data" in data else data.get("models")
                if not isinstance(raw_items, list):
                    return {"error": tr("unexpected response shape", "响应的结构不符合预期")}
                items = [
                    dict(it) if isinstance(it, dict) else {"id": it, "name": it}
                    for it in raw_items
                    if isinstance(it, (dict, str))
                ]
    except ValueError:
        return {"error": tr(f"Non-JSON response from {origin}/models", f"{origin}/models 返回的不是 JSON")}
    except Exception as e:
        return {"error": tr(f"{type(e).__name__} for {origin}", f"请求 {origin} 失败：{type(e).__name__}")}

    if not items or not root:
        return items

    # Enrich discovered models concurrently with /api/show within the remaining budget.
    remaining = deadline - time.monotonic()
    if remaining <= 0.2:
        return items

    to_probe = [
        str(it.get("id") or it.get("name"))
        for it in items[:_MAX_INTROSPECT_MODELS]
        if it.get("id") or it.get("name")
    ]
    if not to_probe:
        return items

    enriched: dict[str, dict[str, Any]] = {}
    per_req = min(_PER_MODEL_TIMEOUT_S, max(0.5, remaining))
    workers = min(_MAX_WORKERS, len(to_probe))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(_introspect_one, root, mid, headers, per_req): mid
            for mid in to_probe
        }
        try:
            for fut in as_completed(futures, timeout=max(0.2, deadline - time.monotonic())):
                try:
                    mid, info = fut.result()
                    if info:
                        enriched[mid] = info
                except Exception:
                    _log.debug("ollama show worker error", exc_info=True)
        except TimeoutError:
            _log.debug("ollama /api/show introspection hit budget limit")

    out: list[dict[str, Any]] = []
    for it in items:
        mid = str(it.get("id") or it.get("name") or "")
        info = enriched.get(mid)
        if info:
            merged = dict(it)
            # Only overwrite context_window when /api/show reported one.
            for k, v in info.items():
                if k == "context_window" and not v:
                    continue
                merged[k] = v
            out.append(merged)
        else:
            out.append(it)
    return out
