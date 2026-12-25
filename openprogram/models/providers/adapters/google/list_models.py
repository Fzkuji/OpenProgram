"""Google AI Studio model list — ``/v1beta/models`` (query-param key).

Convention module (see ``openai_codex/list_models.py`` for the pattern): the
dispatcher loads ``fetch(provider_id, timeout)`` by directory name.

Differs from the OpenAI-compatible shape: the api key is a query param
(``?key=``, not a Bearer header); ``name`` is ``"models/<id>"`` rather than the
bare id; friendly fields are ``displayName`` + ``inputTokenLimit``. We filter to
chat-style models (``generateContent`` in ``supportedGenerationMethods``) so
embeddings and AQA-only entries don't pollute the picker.

Contract: success → ``list[dict]``, failure → ``{"error": ...}``.
"""
from __future__ import annotations

from typing import Any

from openprogram.host._platform.language import tr


def fetch(provider_id: str, timeout: float) -> Any:
    import httpx

    from openprogram.models.auth.env_api_keys import resolve_api_key_with_auth_store

    api_key = resolve_api_key_with_auth_store(provider_id)
    if not api_key:
        return {"error": tr("No GOOGLE_GENERATIVE_AI_API_KEY set", "没有设置 GOOGLE_GENERATIVE_AI_API_KEY")}
    try:
        from openprogram.host.security.safe_http import safe_client

        with safe_client("provider.fixed_api") as client:
            r = client.get(
                "https://generativelanguage.googleapis.com/v1beta/models",
                params={"key": api_key},
                timeout=timeout,
            )
        r.raise_for_status()
        data = r.json()
    except httpx.HTTPStatusError as e:
        return {"error": f"HTTP {e.response.status_code}"}
    except Exception as e:
        return {"error": type(e).__name__}
    out = []
    for it in (data.get("models") or []):
        # name field is "models/gemini-2.5-flash" — strip prefix.
        raw = it.get("name") or ""
        mid = raw.split("/", 1)[1] if "/" in raw else raw
        if not mid:
            continue
        methods = it.get("supportedGenerationMethods") or []
        # Filter to chat-style models; skip embeddings, AQA, etc.
        if methods and "generateContent" not in methods:
            continue
        entry = {
            "id": mid,
            "name": it.get("displayName") or mid,
        }
        ctx = it.get("inputTokenLimit")
        if ctx:
            entry["context_window"] = int(ctx)
        out.append(entry)
    return out
