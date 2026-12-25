"""Amazon Bedrock model list — ``list_foundation_models`` via boto3.

Convention module (see ``openai_codex/list_models.py`` for the pattern): the
dispatcher loads ``fetch(provider_id, timeout)`` by directory name.

Asks with the Bedrock API key, else signs with the access key, as the
stream does, and sends through the managed transport (``managed_client.py``). boto3 is an optional dependency; absent
it, we return a friendly error rather than tracebacking. We filter to text-in / text-out
models; image / embedding / video entries don't belong in the chat picker.

Contract: success → ``list[dict]``, failure → ``{"error": ...}``.
"""
from __future__ import annotations

from typing import Any

from openprogram.host._platform.language import tr


def fetch(provider_id: str, timeout: float) -> Any:
    try:
        from .managed_client import bedrock_client
    except ImportError:
        return {"error": tr("optional Bedrock provider unavailable", "没有可用的可选组件 Bedrock 服务商")}
    from openprogram.models.auth.env_api_keys import resolve_api_key_with_auth_store

    from ...shared.bedrock_auth import key_of
    try:
        client = bedrock_client("bedrock", key=key_of(resolve_api_key_with_auth_store(provider_id)))
        resp = client.list_foundation_models()
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
    out = []
    for m in resp.get("modelSummaries", []):
        mid = m.get("modelId")
        if not mid:
            continue
        # Filter to TEXT input/output models. Skip image/embedding.
        if "TEXT" not in (m.get("inputModalities") or []):
            continue
        if "TEXT" not in (m.get("outputModalities") or []):
            continue
        out.append({
            "id": mid,
            "name": m.get("modelName") or mid,
        })
    return out
