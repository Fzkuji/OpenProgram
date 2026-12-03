"""Amazon Bedrock Mantle's models: its OpenAI-style ``/v1/models``.

After yetone/magpie ``internal/provider/bedrock_mantle_test.go``
(``TestMantleListSigned``; MIT License, Copyright (c) yetone): asked with the
Bedrock API key as a Bearer, else signed with SigV4 for ``bedrock-mantle``
with the access key, never both. Each model is given the endpoint and API
it is asked on (``bedrock_auth.mantle_route``) at the region's address.

Contract: success → ``list[dict]``, failure → ``{"error": ...}``.
"""
from __future__ import annotations

from typing import Any


def fetch(provider_id: str, timeout: float) -> Any:
    import httpx

    from openprogram.host.security.safe_http import configured_safe_client
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin
    from openprogram.models.auth.env_api_keys import resolve_api_key_with_auth_store

    from ...shared import bedrock_auth

    region = bedrock_auth.region()
    bases = bedrock_auth.mantle_bases(region)
    url = bases["default"] + "/models"
    key = bedrock_auth.key_of(resolve_api_key_with_auth_store(provider_id))
    if key:
        headers = {"Authorization": f"Bearer {key}"}
    else:
        try:
            keys = bedrock_auth.access_key()
        except bedrock_auth.NoAccessKey as exc:
            return {"error": str(exc)}
        headers = bedrock_auth.signed("GET", url, b"", keys, region, "bedrock-mantle")
    origin = normalize_origin(url)
    try:
        with configured_safe_client(
            "provider.configured_api", origin,
            owner_exception=OwnerURLException(consumer="provider.configured_api", origin=origin),
        ) as client:
            reply = client.get(url, headers=headers, timeout=timeout)
        reply.raise_for_status()
        data = reply.json()
    except httpx.HTTPStatusError as exc:
        return {"error": f"HTTP {exc.response.status_code}"}
    except Exception as exc:  # noqa: BLE001 - the listing's contract is an error row
        return {"error": type(exc).__name__}
    out: list[dict[str, Any]] = []
    for raw in data.get("data") or []:
        mid = raw.get("id") if isinstance(raw, dict) else None
        if not mid:
            continue
        endpoint, api = bedrock_auth.mantle_route(mid)
        out.append({"id": mid, "name": mid, "endpoint": endpoint, "api": api, "base_url": bases[endpoint]})
    return out
