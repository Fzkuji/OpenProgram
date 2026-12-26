"""Connectivity probe — the one-shot "PING" behind the Settings →
Provider → Connectivity check button.

Credential validation now lives in ``credentials.validate_credential`` — a
model-independent auth probe (``GET /key`` / ``GET /models`` / ``x-api-key
/v1/models`` / ``?key=`` / CredentialProvider) with an inference ping only as layer 2
when a model is named. ``test_provider`` is a thin adapter that delegates to it
and reshapes the result into the ``{ok, latency_ms, model?, note?,
error?}`` dict the React ``Connectivity`` component reads.

The one exception is **Codex / ChatGPT-subscription**, which has no auth-only
listing endpoint (the ChatGPT backend CF-blocks ``/chat/completions`` and 403s
on listing), so it keeps its dedicated streaming ``/codex/responses`` ping
below. See ``docs/reference/design/providers/auth/credential-validation-unification.html``.
"""
from __future__ import annotations

import time
from typing import Any

from openprogram.host._platform.language import tr
from openprogram.models.usage.probe_log import KIND_CONNECTIVITY, probe


# Providers whose ``test`` flow needs the Codex Responses body shape (no
# auth-only endpoint exists for them). Currently just ``openai-codex`` —
# Gemini-subscription's CodeAssist endpoint uses a different shape again and
# isn't covered yet.
_CODEX_RESPONSES_PROVIDERS = frozenset({"openai-codex"})


@probe(KIND_CONNECTIVITY)
def test_provider(
    provider_id: str,
    model: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """One-shot connectivity check. Delegates to the unified validator for
    every provider except Codex (dedicated streaming path below)."""
    if provider_id in _CODEX_RESPONSES_PROVIDERS:
        return _codex_ping(provider_id, model, timeout)

    from .credentials import validate_credential

    return validate_credential(
        provider_id, model=model, timeout=timeout, use_cache=False
    ).to_connectivity()


def _chatgpt_account_from_store(provider_id: str) -> str:
    try:
        from openprogram.models.auth.store import get_store
        for row in get_store().get(provider_id).credentials:
            if not row.enabled:
                continue
            acct = (row.identity or {}).get("account_id") or (row.metadata or {}).get("account_id")
            if isinstance(acct, str) and acct.strip():
                return acct.strip()
    except Exception:
        return ""
    return ""


def _codex_ping(
    provider_id: str, model: str | None, timeout: float
) -> dict[str, Any]:
    """Codex-only probe: a streaming ``/codex/responses`` PING. Cloudflare
    blanket-blocks ``/chat/completions`` from non-residential IPs and the
    backend rejects ``stream: false`` with a 400, so we open the stream, read
    the initial status code, and tear the connection down without consuming the
    SSE."""
    from openprogram.host.security import safe_http
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin
    from openprogram.models.auth.env_api_keys import resolve_api_key_with_auth_store
    from openprogram.models.providers.settings.storage import _resolve_base_url

    api_key = resolve_api_key_with_auth_store(provider_id)
    base = _resolve_base_url(provider_id)
    if not base:
        return {"ok": False, "error": tr("No base URL resolvable", "没有可用的 Base URL")}

    if not model:
        from openprogram.models.providers import get_models
        ms = get_models(provider_id)
        if not ms:
            return {"ok": False, "error": tr("No model available to test with", "没有可用于测试的模型")}
        model = ms[0].id

    url = base.rstrip("/") + "/codex/responses"
    body = {
        "model": model,
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "PING"}]}],
        "instructions": "",
        "stream": True,
        "store": False,
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "originator": "openprogram",
        "OpenAI-Beta": "responses=experimental",
    }
    # A ChatGPT sign-in: the one a request would use now.
    if not api_key:
        try:
            from openprogram.models.auth.credential_provider import get_credential_provider
            cred = get_credential_provider().acquire_sync(provider_id)
            api_key = cred.payload.auth_value or None
        except Exception:
            return {
                "ok": False,
                "error": tr("No usable Codex sign-in. "
                            "Run `openprogram providers keys openai-codex add`.",
                            "没有可用的 Codex 登录。请运行 openprogram providers keys openai-codex add。"),
            }
    if api_key:
        from openprogram.models.providers.adapters.openai_codex.oauth import _get_account_id_from_jwt
        account_id = _get_account_id_from_jwt(api_key) or _chatgpt_account_from_store(provider_id)
        if account_id:
            headers["chatgpt-account-id"] = account_id
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    t0 = time.time()
    try:
        with safe_http.configured_safe_client(
            "webui.model_listing.configured",
            base,
            owner_exception=OwnerURLException(
                consumer="webui.model_listing.configured",
                origin=normalize_origin(base),
            ),
        ) as client:
            with client.stream("POST", url, headers=headers, json=body) as r:
                latency_ms = int((time.time() - t0) * 1000)
                if r.status_code != 200:
                    return {
                        "ok": False,
                        "error": tr(f"HTTP {r.status_code} for {normalize_origin(url)}",
                                    f"{normalize_origin(url)} 返回 HTTP {r.status_code}"),
                        "latency_ms": latency_ms,
                    }
        return {"ok": True, "latency_ms": latency_ms, "model": model}
    except Exception as e:
        return {
            "ok": False,
            "error": tr(f"Request failed: {type(e).__name__} for {normalize_origin(url)}",
                        f"请求 {normalize_origin(url)} 失败：{type(e).__name__}"),
        }
