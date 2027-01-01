"""Unified provider-credential validation — one entry point, every surface.

Validating a *credential* must never invoke a *model*. Each provider KIND has a
model-independent auth probe (``GET /models``, ``GET /key`` for OpenRouter,
``x-api-key /v1/models`` for Anthropic, ``?key=`` for Google, or the
``CredentialProvider`` credential status for OAuth providers). A completion ping runs
ONLY as layer 2 — when a caller explicitly names a model to check that one
model's reachability.

``validate_credential`` returns a single structured ``CredentialResult`` with a
closed-enum ``status`` so every surface (save-key verify, the connectivity
button, the CLI/TUI status rows) renders the same distinctions: key rejected vs
key-fine-no-balance vs key-fine-that-model-is-down.

See ``docs/design/providers/auth/credential-validation-unification.md``.
"""
from __future__ import annotations

import contextvars
import dataclasses
import logging
import os
import re
import time
from dataclasses import asdict, dataclass
from typing import Any, Optional
from urllib.parse import urlparse

from openprogram.host._platform.language import chinese_of
from openprogram.models.usage.probe_log import KIND_CREDENTIAL, probe

_log = logging.getLogger(__name__)


# status taxonomy (doc §7)
VALID = "valid"
INVALID_CREDENTIAL = "invalid_credential"
VALID_NO_BALANCE = "valid_no_balance"
VALID_MODEL_UNAVAILABLE = "valid_model_unavailable"
# A 403 that names the region or plan: the key may be fine, but it cannot be
# used from here or on this plan (``errors.not_served``).
NOT_AVAILABLE = "not_available"
MISSING = "missing"
NOT_APPLICABLE = "not_applicable"
UNKNOWN = "unknown"

#: The detail of a check that could not run because the provider has no
#: address here (a custom provider removed from the config): not set up.
NO_BASE_URL = "No base URL resolvable."
NO_BASE_URL_ZH = "没有可用的 Base URL。"

# ``ok`` / green Valid means usable *now* — only the exact persist-grade
# ``valid``. Probe-only statuses (no balance, model down) must never be ok.
_OK_STATUSES = frozenset({VALID})

# Layer-1 GET /models (and siblings) is auth-only: a 200 proves the key was
# accepted, not that the account can complete. These kinds have no cheap
# billing endpoint; only OpenRouter ``GET /key`` (or a layer-2 ping / live
# 200 chat) may treat a 200 as usable-proven.
_AUTH_ONLY_KINDS = frozenset({
    "openai_bearer", "anthropic_native", "anthropic_compat", "google_query",
})


@dataclass
class CredentialResult:
    provider_id: str
    status: str
    ok: bool
    kind: str
    via: Optional[str] = None
    http_status: Optional[int] = None
    latency_ms: Optional[int] = None
    model: Optional[str] = None
    detail: Optional[str] = None
    cached: bool = False
    #: ``detail`` in Chinese, where the check wrote it.
    detail_zh: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)

    def to_connectivity(self) -> dict:
        """The shape the React ``Connectivity`` component + ``verify_key``
        already read: ``{ok, latency_ms, model?, via?, note?, error?}``."""
        d: dict[str, Any] = {"ok": self.ok, "latency_ms": self.latency_ms}
        if self.via:
            d["via"] = self.via
        if self.model:
            d["model"] = self.model
        d["status"] = self.status
        if self.status == VALID_MODEL_UNAVAILABLE and self.detail:
            d["note"] = self.detail
            if self.detail_zh:
                d["note_zh"] = self.detail_zh
        if not self.ok:
            d["error"] = self.detail or (f"HTTP {self.http_status}" if self.http_status else "failed")
            if self.detail_zh:
                d["error_zh"] = self.detail_zh
        return d


def _result(
    provider_id: str, status: str, *, kind: str, via: str | None = None,
    http_status: int | None = None, latency_ms: int | None = None,
    model: str | None = None, detail: str | None = None, cached: bool = False, zh: str | None = None,
) -> CredentialResult:
    return CredentialResult(
        provider_id=provider_id, status=status, ok=status in _OK_STATUSES,
        kind=kind, via=via, http_status=http_status, latency_ms=latency_ms,
        model=model, detail=detail, cached=cached, detail_zh=zh,
    )


def _provider_api(provider_id: str) -> str | None:
    """The wire API a provider speaks (``anthropic-messages`` /
    ``openai-completions`` / …), used to pick the right auth probe.

    Delegates to the one derivation (``providers.default_api_for``):
    the provider's own static-model wire, else an override, else the
    ``…/anthropic`` community heuristic — so credential, fetch, and chat
    all classify a provider identically and can't disagree."""
    try:
        from openprogram.models.providers.catalog.metadata import default_api_for
        return default_api_for(provider_id)
    except Exception:
        return None


def _kind_for(provider_id: str) -> str:
    """How a key of ``provider_id`` is checked, from the provider's connection
    entry (``auth/login/login_method_registry.py``): ``oauth`` for a provider
    signed in to (its stored login is read), ``cloud`` for a cloud credential
    chain, else the probe style (``openai_bearer``, ``anthropic_native``,
    ``anthropic_compat``, ``google_query``, ``openrouter_key``)."""
    from openprogram.models.auth.login.login_method_registry import check_style
    style = check_style(provider_id)
    return "oauth" if style == "login" else style


# status-code interpretation (doc §7)
# Statuses where the request authenticated + routed but the chosen model is
# transiently unavailable — only reachable past auth, so the key is proven good.
_MODEL_DOWN_STATUSES = frozenset({429, 500, 502, 503, 504})


def _is_model_unavailable(status: int, body: str) -> bool:
    if status in _MODEL_DOWN_STATUSES:
        return True
    if status == 404:
        low = (body or "").lower()
        return "no endpoints" in low or "data policy" in low or "guardrail" in low
    return False


def _is_not_available(status: int, body: str) -> bool:
    """A 403 whose body says the region or the plan is not served."""
    from openprogram.models.providers.failures.errors import not_served
    return status == 403 and bool(not_served(body or ""))


_NOT_AVAILABLE_DETAIL = "Not available in your region or plan (HTTP 403)."
_NOT_AVAILABLE_DETAIL_ZH = "在你的地区或套餐中不可用（HTTP 403）。"


_SECRET_LIKE = re.compile(r"(sk|pk|rk|key|tok)[-_][A-Za-z0-9*_\-.]{4,}|[A-Za-z0-9*_\-]{24,}", re.I)
#: The key the running check sends, so a provider that echoes it in its
#: error (a dotted Zhipu id.secret, a base64 secret split by ``/``) has the
#: exact value cut out, not only what looks like a key.
_KEY_IN_CHECK: "contextvars.ContextVar[str]" = contextvars.ContextVar("key_in_check", default="")


def _provider_message(body: str, limit: int = 160, secret: str | None = None) -> str:
    """The provider's own error sentence in ``body`` (``error.message``,
    ``message`` or ``error``), with the key being checked (``secret``, else
    the running check's) and anything shaped like a key or a secret cut
    out; empty when there is none."""
    try:
        import json
        data = json.loads(body or "")
    except (TypeError, ValueError):
        return ""
    found = ""
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            found = error.get("message") or error.get("code") or ""
        elif isinstance(error, str):
            found = error
        found = found or data.get("message") or data.get("detail") or ""
    if not isinstance(found, str):
        return ""
    from openprogram.state.secrets.removal import remove_secrets
    key = (secret if secret is not None else _KEY_IN_CHECK.get()) or ""
    for value in {key, key.strip()}:
        if len(value) >= 4:
            found = found.replace(value, "…")
    found = _SECRET_LIKE.sub("…", " ".join(found.split()))
    return remove_secrets(found)[:limit].rstrip()


def _with_reason(detail: str, body: str) -> str:
    said = _provider_message(body)
    return f"{detail} {said}" if said else detail


def _is_no_balance(status: int, body: str) -> bool:
    """402, or any 4xx whose body says the credit is spent — checked before
    401/403 because some providers (OpenCode Zen) answer a zero balance
    with 401 ``CreditsError``."""
    if status == 402:
        return True
    from openprogram.models.providers.failures.errors import is_billing_exhausted
    return is_billing_exhausted(body)


def _is_refused(status: int, body: str) -> bool:
    """A refusal of the key itself: 401, 403, or another status whose body says so (Google: 400)."""
    from openprogram.models.providers.failures.errors import read_failure
    return status in (401, 403) or read_failure(Exception(body or ""), http_status=status).name == "key"


# auth-only HTTP probe
def _http_get(
    url: str, *, headers: dict | None = None, params: dict | None = None,
    timeout: float = 15.0, configured_url: str | None = None,
) -> tuple[int, str, int] | None:
    """``(status, body, latency_ms)`` or ``None`` on a transport error."""
    from openprogram.host.security import safe_http
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin

    t0 = time.time()
    try:
        client = (
            safe_http.configured_safe_client(
                "webui.model_listing.configured",
                configured_url,
                owner_exception=OwnerURLException(
                    consumer="webui.model_listing.configured",
                    origin=normalize_origin(configured_url),
                ),
            )
            if configured_url is not None
            else safe_http.safe_client("webui.model_listing.fixed")
        )
        with client:
            r = client.get(
                url, headers=headers or {}, params=params or {}, timeout=timeout
            )
    except Exception:
        return None
    return (r.status_code, r.text, int((time.time() - t0) * 1000))


def _openrouter_exhausted(body: str) -> bool:
    """OpenRouter ``/key`` reports ``data.limit_remaining`` — ``0`` (not null)
    means the key's credit limit is used up."""
    try:
        import json
        d = json.loads(body).get("data", {})
        rem = d.get("limit_remaining")
        return rem is not None and float(rem) <= 0
    except Exception:
        return False


def _keep_openrouter_limit(provider_id: str, api_key: str, res: tuple[int, str, int] | None) -> None:
    """Keep what the key may still spend, read from the same ``/key`` answer.

    Recorded only for a key that is stored (or the environment key): a key
    being checked before it is saved has no place to be shown yet.
    """
    if res is None or res[0] != 200:
        return
    try:
        import json
        import time as _time
        from openprogram.models.usage.quota import account_for_token, default_store
        from openprogram.models.usage.quota_fetchers import openrouter
        account = account_for_token(provider_id, api_key)
        limits = openrouter.parse(json.loads(res[1]), _time.time())
        if limits and account is not None and (account or _is_environment_key(provider_id, api_key)):
            default_store.observe(provider_id, account, limits, force_write=True, replace_source=True)
    except Exception:
        _log.debug("OpenRouter key limit not kept", exc_info=True)


def _is_environment_key(provider_id: str, api_key: str) -> bool:
    try:
        from openprogram.models.auth.env_api_keys import resolve_provider_key
        return resolve_provider_key(provider_id) == api_key
    except Exception:
        return False


def _interpret(
    provider_id: str, kind: str, res: tuple[int, str, int] | None, *,
    via: str, balance_body: bool = False, require_json: bool = False,
) -> CredentialResult:
    if res is None:
        return _result(
            provider_id, UNKNOWN, kind=kind, via=via,
            detail=(f"Couldn't reach {provider_id} to verify (network/timeout). "
                    "Saved anyway; it'll be validated on first use."),
            zh=f"无法连接 {provider_id} 进行验证（网络错误或超时）。密钥仍会保存，并在第一次使用时验证。",
        )
    status, body, latency = res
    if status == 200:
        if require_json:
            try:
                import json
                data = json.loads(body)
                from openprogram.models.providers.catalog.local import is_local_provider
                if is_local_provider(provider_id):
                    rows = data.get("data") if isinstance(data, dict) and "data" in data else data.get("models") if isinstance(data, dict) else None
                    if not isinstance(rows, list) or "error" in data:
                        return _result(provider_id, UNKNOWN, kind=kind, via=via, http_status=200, latency_ms=latency, detail="Endpoint returned an invalid model listing.",
                                       zh="端点返回的模型列表无效。")
            except (TypeError, ValueError):
                return _result(
                    provider_id, UNKNOWN, kind=kind, via=via,
                    http_status=200, latency_ms=latency,
                    detail="Endpoint returned non-JSON content.",
                    zh="端点返回的内容不是 JSON。",
                )
        if balance_body and _openrouter_exhausted(body):
            return _result(provider_id, VALID_NO_BALANCE, kind=kind, via=via,
                           http_status=200, latency_ms=latency,
                           detail="Key works — credit limit is used up. Add funds in the OpenRouter dashboard.",
                           zh="密钥有效，但额度上限已用完。请在 OpenRouter 控制台充值。")
        # 200 on a non-billing endpoint is still a probe ``valid`` (auth
        # accepted). Callers must not persist that as usable ``valid`` unless
        # this is OpenRouter ``GET /key`` (``balance_body=True``, remaining > 0)
        # or a later layer-2 ping / live chat proves the key can complete.
        return _result(provider_id, VALID, kind=kind, via=via, http_status=200, latency_ms=latency)
    if _is_no_balance(status, body):
        return _result(provider_id, VALID_NO_BALANCE, kind=kind, via=via,
                       http_status=status, latency_ms=latency,
                       detail="Key works — account has no balance/credits. Add funds to use it.",
                       zh="密钥有效，但账号没有余额或额度点数。请充值后使用。")
    if _is_not_available(status, body):
        return _result(provider_id, NOT_AVAILABLE, kind=kind, via=via, http_status=status,
                       latency_ms=latency, detail=_NOT_AVAILABLE_DETAIL, zh=_NOT_AVAILABLE_DETAIL_ZH)
    if _is_refused(status, body):
        # The provider's own reason ("This API key has expired") says more
        # than the status does.
        return _result(provider_id, INVALID_CREDENTIAL, kind=kind, via=via,
                       http_status=status, latency_ms=latency,
                       detail=_with_reason(f"Key rejected (HTTP {status}).", body),
                       zh=_with_reason(f"密钥被拒绝（HTTP {status}）。", body))
    # 404/400/5xx on the *auth* endpoint is ambiguous for key validity — don't
    # brand the key bad; report unknown so a save still succeeds.
    return _result(provider_id, UNKNOWN, kind=kind, via=via, http_status=status,
                   latency_ms=latency, detail=f"HTTP {status}.")


def _layer1_probe(provider_id: str, kind: str, api_key: str, base: str | None,
                  timeout: float) -> CredentialResult:
    """Model-independent auth probe — the canonical "is THIS KEY valid"."""
    if kind == "openrouter_key":
        res = _http_get(base.rstrip("/") + "/key",
                        headers={"Authorization": f"Bearer {api_key}"}, timeout=timeout,
                        configured_url=base)
        _keep_openrouter_limit(provider_id, api_key, res)
        return _interpret(provider_id, kind, res, via="GET /key", balance_body=True)
    if kind == "anthropic_native":
        res = _http_get("https://api.anthropic.com/v1/models",
                        headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
                        timeout=timeout)
        return _interpret(provider_id, kind, res, via="GET /v1/models")
    if kind == "anthropic_compat":
        # Same Anthropic-style probe, but against the provider's own host
        # (base already resolved by validate_credential). MiniMax & friends
        # expose Anthropic's GET /v1/models, so this proves the key without
        # an inference call. Local Anthropic-compatible endpoints may omit keys.
        headers = {"anthropic-version": "2023-06-01"}
        if api_key:
            headers["x-api-key"] = api_key
        res = _http_get(base.rstrip("/") + "/v1/models",
                        headers=headers,
                        timeout=timeout, configured_url=base)
        return _interpret(provider_id, kind, res, via="GET /v1/models", require_json=True)
    if kind == "google_query":
        from openprogram.host.security.url_policy import normalize_origin
        if base and normalize_origin(base) != "https://generativelanguage.googleapis.com":
            url = base.rstrip("/") + "/models"
            configured_url = base
        else:
            url = "https://generativelanguage.googleapis.com/v1beta/models"
            configured_url = None
        res = _http_get(url, params={"key": api_key, "pageSize": 1}, timeout=timeout,
                        configured_url=configured_url)
        return _interpret(provider_id, kind, res, via="GET /v1beta/models")
    # openai_bearer (default)
    res = _http_get(base.rstrip("/") + "/models",
                    headers={"Authorization": f"Bearer {api_key}"} if api_key else {}, timeout=timeout,
                    configured_url=base)
    return _interpret(
        provider_id, kind, res, via="GET /models", require_json=True
    )


def _layer2_response(
    provider_id: str, kind: str, via: str, model: str,
    status: int, text: str, latency: int,
) -> CredentialResult:
    """Map a completion-ping HTTP result onto the probe taxonomy."""
    from openprogram.models.providers.catalog.local import is_local_provider
    if status == 200 and is_local_provider(provider_id):
        try:
            import json
            data = json.loads(text)
            if kind in ("anthropic_native", "anthropic_compat"):
                content = data.get("content") if isinstance(data, dict) else None
                valid = isinstance(content, list) and "error" not in data
            else:
                choices = data.get("choices") if isinstance(data, dict) else None
                valid = isinstance(choices, list) and bool(choices) and isinstance(choices[0], dict) and isinstance(choices[0].get("message"), dict) and "error" not in data
        except (TypeError, ValueError):
            valid = False
        if not valid:
            return _result(provider_id, UNKNOWN, kind=kind, via=via, http_status=200, latency_ms=latency, model=model, detail="Endpoint returned an invalid chat completion.",
                           zh="端点返回的对话补全结果无效。")
    if status == 200:
        return _result(provider_id, VALID, kind=kind, via=via,
                       http_status=200, latency_ms=latency, model=model)
    if _is_no_balance(status, text):
        return _result(provider_id, VALID_NO_BALANCE, kind=kind, via=via,
                       http_status=status, latency_ms=latency, model=model,
                       detail="Key works — account has no balance/credits.",
                       zh="密钥有效，但账号没有余额或额度点数。")
    if _is_model_unavailable(status, text):
        return _result(provider_id, VALID_MODEL_UNAVAILABLE, kind=kind,
                       via=via, http_status=status, latency_ms=latency,
                       model=model,
                       detail=(f"Key authenticated. Model {model} is unavailable right now "
                               f"(HTTP {status})."),
                       zh=f"密钥已通过验证。模型 {model} 现在不可用（HTTP {status}）。")
    if _is_not_available(status, text):
        return _result(provider_id, NOT_AVAILABLE, kind=kind, via=via, http_status=status,
                       latency_ms=latency, model=model, detail=_NOT_AVAILABLE_DETAIL, zh=_NOT_AVAILABLE_DETAIL_ZH)
    if _is_refused(status, text):
        return _result(provider_id, INVALID_CREDENTIAL, kind=kind, via=via,
                       http_status=status, latency_ms=latency, model=model,
                       detail=_with_reason(f"Key rejected (HTTP {status}).", text),
                       zh=_with_reason(f"密钥被拒绝（HTTP {status}）。", text))
    return _result(provider_id, UNKNOWN, kind=kind, via=via, http_status=status,
                   latency_ms=latency, model=model, detail=_with_reason(f"HTTP {status}.", text))


def _layer2_post(
    url: str, *, headers: dict, json_body: dict, timeout: float,
    configured_url: str | None, params: dict | None = None,
) -> tuple[int, str, int] | None:
    from openprogram.host.security import safe_http
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin

    t0 = time.time()
    try:
        client = (
            safe_http.configured_safe_client(
                "webui.model_listing.configured",
                configured_url,
                owner_exception=OwnerURLException(
                    consumer="webui.model_listing.configured",
                    origin=normalize_origin(configured_url),
                ),
            )
            if configured_url is not None
            else safe_http.safe_client("webui.model_listing.fixed")
        )
        with client:
            r = client.post(
                url, headers=headers, json=json_body,
                params=params or {}, timeout=timeout,
            )
    except Exception:
        return None
    return (r.status_code, r.text, int((time.time() - t0) * 1000))


def _layer2_ping(provider_id: str, kind: str, api_key: str, base: str | None,
                 model: str, timeout: float) -> CredentialResult:
    """Inference ping — "can I reach THIS model right now?".

    OpenAI-shaped kinds POST ``/chat/completions``; Anthropic-shaped kinds
    POST ``/v1/messages``; Google POSTs ``:generateContent``. A kind that
    cannot be pinged safely is left ``unknown`` rather than painted Valid.
    """
    from openprogram.host.security.url_policy import normalize_origin

    if kind in ("openai_bearer", "openrouter_key"):
        if not base:
            return _result(provider_id, UNKNOWN, kind=kind, model=model,
                           detail=NO_BASE_URL, zh=NO_BASE_URL_ZH)
        if _provider_api(provider_id) == "openai-responses":
            # A Responses provider's models refuse ``max_tokens`` on chat
            # completions; ask the way its requests are sent.
            path = "/responses"
            # ``store: false``: a key check leaves no stored response in the account.
            body = {"model": model, "input": "PING", "max_output_tokens": 16, "store": False}
        else:
            path = "/chat/completions"
            body = {"model": model, "messages": [{"role": "user", "content": "PING"}],
                    "max_tokens": 4}
        url = base.rstrip("/") + path
        res = _layer2_post(
            url,
            headers={
                "Content-Type": "application/json",
                **({"Authorization": f"Bearer {api_key}"} if api_key else {}),
            },
            json_body=body,
            timeout=timeout,
            configured_url=base,
        )
        if res is None:
            return _result(
                provider_id, UNKNOWN, kind=kind, model=model,
                detail=f"Request failed for {normalize_origin(url)}",
                zh=f"对 {normalize_origin(url)} 的请求失败",
            )
        status, text, latency = res
        return _layer2_response(
            provider_id, kind, f"POST {path}", model, status, text, latency,
        )

    if kind in ("anthropic_native", "anthropic_compat"):
        if kind == "anthropic_native":
            url = "https://api.anthropic.com/v1/messages"
            configured_url = None
        else:
            if not base:
                return _result(provider_id, UNKNOWN, kind=kind, model=model,
                               detail=NO_BASE_URL, zh=NO_BASE_URL_ZH)
            url = base.rstrip("/") + "/v1/messages"
            configured_url = base
        headers = {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
        }
        if api_key:
            headers["x-api-key"] = api_key
        res = _layer2_post(
            url,
            headers=headers,
            json_body={
                "model": model,
                "max_tokens": 4,
                "messages": [{"role": "user", "content": "PING"}],
            },
            timeout=timeout,
            configured_url=configured_url,
        )
        if res is None:
            return _result(
                provider_id, UNKNOWN, kind=kind, model=model,
                detail=f"Request failed for {normalize_origin(url)}",
                zh=f"对 {normalize_origin(url)} 的请求失败",
            )
        status, text, latency = res
        return _layer2_response(
            provider_id, kind, "POST /v1/messages", model, status, text, latency,
        )

    if kind == "google_query":
        mid = model[7:] if model.startswith("models/") else model
        if base and normalize_origin(base) != "https://generativelanguage.googleapis.com":
            url = base.rstrip("/") + f"/models/{mid}:generateContent"
            configured_url = base
        else:
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{mid}:generateContent"
            )
            configured_url = None
        res = _layer2_post(
            url,
            headers={"Content-Type": "application/json"},
            json_body={
                "contents": [{"parts": [{"text": "PING"}]}],
                "generationConfig": {"maxOutputTokens": 4},
            },
            timeout=timeout,
            configured_url=configured_url,
            params={"key": api_key},
        )
        if res is None:
            return _result(
                provider_id, UNKNOWN, kind=kind, model=model,
                detail=f"Request failed for {normalize_origin(url)}",
                zh=f"对 {normalize_origin(url)} 的请求失败",
            )
        status, text, latency = res
        return _layer2_response(
            provider_id, kind, "POST /v1beta/models:generateContent",
            model, status, text, latency,
        )

    return _result(
        provider_id, UNKNOWN, kind=kind, model=model,
        detail=f"No safe completion ping for {kind}; usability not confirmed.",
        zh=f"{kind} 没有可以安全使用的测试消息，未能确认密钥可用。",
    )


def _oauth_token(cred) -> str:
    """Read the bearer from a Credential. Auth v2 stores it on ``payload.auth_value``;
    leftover migrated payloads may still expose ``access_token``."""
    payload = getattr(cred, "payload", None)
    if payload is None:
        return ""
    return (
        getattr(payload, "auth_value", None)
        or getattr(payload, "access_token", None)
        or ""
    )


def _xai_subscription_probe(provider_id: str, kind: str, token: str) -> CredentialResult:
    """Live auth check against the Grok CLI chat proxy (not api.x.ai)."""
    from openprogram.models.providers.adapters.xai_subscription.headers import (
        CLI_CHAT_PROXY_BASE_URL,
        grok_cli_headers,
    )
    url = CLI_CHAT_PROXY_BASE_URL.rstrip("/") + "/models"
    headers = {
        "Authorization": f"Bearer {token}",
        **grok_cli_headers("grok-4.5"),
    }
    res = _http_get(
        url,
        headers=headers,
        configured_url=CLI_CHAT_PROXY_BASE_URL,
    )
    return _interpret(
        provider_id, kind, res, via="GET /models", require_json=True,
    )


def _oauth_check(provider_id: str, kind: str, cred=None) -> CredentialResult:
    """A sign-in carries no key to probe: read its stored state (``cred``, else
    the one a request would use now), refreshing it when near expiry."""
    try:
        from openprogram.models.auth.credential_provider import get_credential_provider
        manager = get_credential_provider()
        cred = manager.prepare(cred) if cred is not None else manager.acquire_sync(provider_id)
    except Exception as exc:
        return _result(provider_id, INVALID_CREDENTIAL if "refresh" in str(exc).lower() else UNKNOWN,
                       kind=kind, via="CredentialProvider",
                       detail=(f"Not signed in, or the sign-in could not be read — run "
                               f"`openprogram providers keys {provider_id} add`."),
                       zh=f"没有登录，或无法读取登录信息；请运行 openprogram providers keys {provider_id} add。")
    st = getattr(cred, "status", None)
    token = _oauth_token(cred)
    if st == "needs_login":
        return _result(provider_id, INVALID_CREDENTIAL, kind=kind, via="CredentialProvider",
                       detail=f"Sign-in expired — run `openprogram providers keys {provider_id} add`.",
                       zh=f"登录已过期；请运行 openprogram providers keys {provider_id} add。")
    if not token:
        return _result(provider_id, UNKNOWN, kind=kind, via="CredentialProvider",
                       detail="Sign-in state unknown.",
                       zh="登录状态未知。")
    if provider_id == "xai-subscription":
        live = _xai_subscription_probe(provider_id, kind, token)
        # Transport failure: still treat the stored login as valid so Check
        # does not bounce back to "unknown" after a flaky proxy hop.
        if live.http_status is not None or live.status != UNKNOWN:
            return live
    return _result(provider_id, VALID, kind=kind, via="CredentialProvider", detail="Signed in.", zh="已登录。")


def check_credential(provider_id: str, cred, *, timeout: float = 15.0) -> CredentialResult:
    """Check one stored credential: a sign-in is read (and refreshed), a key
    is probed against the provider (its own base URL first) and, when the
    probe only proves the key is accepted, pinged once to prove it can answer."""
    if cred.kind not in ("api_key", "credential_process"):
        return _oauth_check(provider_id, "oauth", cred)
    from openprogram.models.auth.resolver import resolve_connection
    try:
        conn = resolve_connection(cred)
    except Exception as exc:
        return _result(provider_id, INVALID_CREDENTIAL, kind=_kind_for(provider_id),
                       detail=str(exc)[:200], zh=chinese_of(exc)[:200])
    if conn is None:
        return _result(provider_id, MISSING, kind=_kind_for(provider_id),
                       detail="This credential has no key to send.",
                       zh="这个凭据没有可以发送的密钥。")
    return validate_credential(provider_id, api_key=conn.auth_value, base_url=conn.base_url,
                               timeout=timeout, use_cache=False, prove_usable=True)


# 60s cache (doc §8)
_CACHE_TTL_S = 60.0
_cache: dict[tuple, tuple[float, CredentialResult]] = {}


def _cache_get(key: tuple) -> CredentialResult | None:
    ent = _cache.get(key)
    if ent is None:
        return None
    ts, res = ent
    if time.time() - ts > _CACHE_TTL_S:
        _cache.pop(key, None)
        return None
    return dataclasses.replace(res, cached=True)


def _cache_put(key: tuple, res: CredentialResult) -> None:
    _cache[key] = (time.time(), res)


def probe_proves_usable(result: CredentialResult) -> bool:
    """True only when the probe itself proved the key can complete now.

    OpenRouter ``GET /key`` with remaining > 0, a layer-2 completion 200, a
    live OAuth token, or (implicitly) a later chat 200. Layer-1 ``GET /models``
    200 is auth-only and does **not** prove usable.
    """
    if getattr(result, "status", None) != VALID:
        return False
    kind = getattr(result, "kind", "") or ""
    via = getattr(result, "via", "") or ""
    if kind == "openrouter_key" and via.startswith("GET /key"):
        return True
    if via.startswith("POST "):
        return True
    if kind == "oauth" or via == "CredentialProvider":
        return True
    return False


def status_from_probe(probe_status: str, *, usable_proven: bool = False) -> str | None:
    """The credential status a check result sets (``models/auth/types.py``
    ``CredentialStatus``), or ``None`` to leave it as it is.

    ``ready`` only when the check proved the key can answer now: an
    auth-only listing 200 does not clear a spent quota."""
    if probe_status == VALID:
        return "ready" if usable_proven else None
    if probe_status == VALID_NO_BALANCE:
        return "quota"
    if probe_status == INVALID_CREDENTIAL:
        return "invalid_key"
    return None


def _first_id_from_models_json(body: str) -> str | None:
    """First model id from an OpenAI / Anthropic / Google list payload."""
    try:
        import json
        data = json.loads(body)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    rows = data.get("data") or data.get("models") or []
    if not isinstance(rows, list):
        return None
    for row in rows:
        if isinstance(row, str) and row.strip():
            mid = row.strip()
        elif isinstance(row, dict):
            mid = row.get("id") or row.get("name") or ""
            if not isinstance(mid, str):
                continue
            mid = mid.strip()
        else:
            continue
        if mid:
            if mid.startswith("models/"):
                mid = mid[len("models/"):]
            return mid
    return None


def resolve_ping_model(provider_id: str, *, layer1_body: str | None = None) -> str | None:
    """Name a real model for an explicit layer-2 ping. Never invents an id.

    Preference: an enabled model for this provider, then the first id from a
    layer-1 ``/models`` body, then the provider catalog / browse list.
    """
    try:
        from openprogram.models.providers import get_models
        enabled = [m for m in get_models(provider_id) if getattr(m, "id", None)]
        if enabled:
            return enabled[0].id
    except Exception:
        # Fall through to the /models body and the catalog.
        _log.debug("enabled models unavailable for %s", provider_id, exc_info=True)
    if layer1_body:
        mid = _first_id_from_models_json(layer1_body)
        if mid:
            return mid
    try:
        from openprogram.models.listing.listing import list_models_for_provider
        for row in list_models_for_provider(provider_id):
            mid = (row or {}).get("id")
            if mid:
                return mid
    except Exception:
        # No probe model is a reported outcome, not an error.
        _log.debug("model listing unavailable for %s", provider_id, exc_info=True)
    return None


def _maybe_layer2_usable(
    provider_id: str, kind: str, api_key: str, base: str | None,
    layer1: CredentialResult, timeout: float,
) -> CredentialResult:
    """If layer-1 is auth-only 200, run a cheap completion ping against a real model."""
    if layer1.status != VALID or probe_proves_usable(layer1):
        return layer1
    if kind not in _AUTH_ONLY_KINDS:
        return layer1
    model = resolve_ping_model(provider_id)
    if not model:
        return _result(
            provider_id, UNKNOWN, kind=kind, via=layer1.via,
            http_status=layer1.http_status, latency_ms=layer1.latency_ms,
            detail=("Key accepted, but no model is configured or listed to "
                    "confirm it is usable."),
            zh="密钥已被接受，但没有配置或列出模型，无法确认它可用。",
        )
    ping = _layer2_ping(provider_id, kind, api_key, base, model, timeout)
    if ping.status == UNKNOWN and ping.http_status is not None and 400 <= ping.http_status < 500:
        # The provider accepted the key (layer 1 answered 200) and the test
        # message was turned down for something other than the key or the
        # balance (those have statuses of their own): the key works.
        return _result(
            provider_id, VALID_MODEL_UNAVAILABLE, kind=kind, via=ping.via,
            http_status=ping.http_status, latency_ms=ping.latency_ms, model=model,
            detail=f"Key accepted; the test message failed: {ping.detail}",
            zh=f"密钥已被接受；测试消息失败：{ping.detail_zh or ping.detail}",
        )
    return ping


_VERTEX_EXCLUDED_TOKENS = ("image", "tts", "embedding", "live", "nano-banana")


def _is_vertex_candidate(provider_id: str, model_id: str) -> bool:
    low = model_id.lower()
    if provider_id == "google-vertex-anthropic":
        return "claude" in low
    return low.startswith("gemini-") and not any(tok in low for tok in _VERTEX_EXCLUDED_TOKENS)


def _vertex_catalog_sort_key(provider_id: str, model_id: str) -> tuple[int, ...]:
    low = model_id.lower()
    if provider_id == "google-vertex-anthropic":
        return (0 if "haiku" in low else 1,)
    is_preview = 1 if "preview" in low else 0
    tier = 0 if "flash-lite" in low else 1 if "flash" in low else 2
    return (is_preview, tier)


def _vertex_ping_models(provider_id: str, model: str | None) -> list[str]:
    """Return up to two active candidate models for a Vertex validation probe."""
    if model:
        return [model]
    candidates: list[str] = []
    try:
        from openprogram.models.providers import get_models
        for m in get_models(provider_id):
            mid = getattr(m, "id", None)
            if mid and _is_vertex_candidate(provider_id, mid):
                candidates.append(mid)
    except Exception:
        _log.debug("enabled models unavailable for %s", provider_id, exc_info=True)

    try:
        from openprogram.models.listing.listing import list_models_for_provider
        rows = [
            (str(row.get("id")), str(row.get("release_date") or ""))
            for row in list_models_for_provider(provider_id, cached_only=True)
            if isinstance(row, dict) and row.get("id") and _is_vertex_candidate(provider_id, str(row.get("id")))
        ]
        rows.sort(key=lambda item: item[1], reverse=True)
        rows.sort(key=lambda item: _vertex_catalog_sort_key(provider_id, item[0]))
        candidates.extend(mid for mid, _ in rows)
    except Exception:
        _log.debug("model listing unavailable for %s", provider_id, exc_info=True)

    if not candidates:
        candidates.extend(
            ["claude-haiku-4-5@20251001"]
            if provider_id == "google-vertex-anthropic"
            else ["gemini-3.5-flash-lite", "gemini-3-flash-preview"]
        )

    deduped: list[str] = []
    seen: set[str] = set()
    for mid in candidates:
        if mid not in seen:
            seen.add(mid)
            deduped.append(mid)
            if len(deduped) >= 2:
                break
    return deduped


def _vertex_ping_model(provider_id: str, model: str | None) -> str:
    return _vertex_ping_models(provider_id, model)[0]


def _is_vertex_model_not_found(url: str, status: int, body: str) -> bool:
    """True when an official Vertex host rejected the model id (after authenticating)."""
    if status != 404:
        return False
    host = (urlparse(url).hostname or "").lower()
    if host != "aiplatform.googleapis.com" and not host.endswith(".aiplatform.googleapis.com"):
        return False
    return "publisher model" in (body or "").lower()


def _probe_vertex_candidates(
    provider_id: str,
    candidates: list[str],
    timeout: float,
    build_request: Any,
) -> CredentialResult:
    from openprogram.host.security.url_policy import normalize_origin

    for idx, ping_model in enumerate(candidates):
        url, headers, json_body, configured_url, via = build_request(ping_model)
        res = _layer2_post(
            url,
            headers=headers,
            json_body=json_body,
            timeout=timeout,
            configured_url=configured_url,
        )
        if res is None:
            return _result(
                provider_id, UNKNOWN, kind="google_vertex",
                detail=f"Request failed for {normalize_origin(url)}",
                zh=f"对 {normalize_origin(url)} 的请求失败",
            )
        status, text, latency = res
        if status == 404 and idx + 1 < len(candidates):
            continue
        if _is_vertex_model_not_found(url, status, text):
            return _result(
                provider_id,
                VALID_MODEL_UNAVAILABLE,
                kind="google_vertex",
                via=via,
                http_status=status,
                latency_ms=latency,
                model=ping_model,
                detail=_with_reason(f"Key accepted; model {ping_model} not found on Vertex (HTTP 404).", text),
                zh=_with_reason(f"密钥已被接受；Vertex 上没有模型 {ping_model}（HTTP 404）。", text),
            )
        return _layer2_response(provider_id, "google_vertex", via, ping_model, status, text, latency)
    return _result(provider_id, UNKNOWN, kind="google_vertex", detail="No Vertex probe model available.", zh="没有可用于测试 Vertex 的模型。")


def _vertex_adc_token() -> tuple[str | None, str | None]:
    """Acquire and refresh a GCP ADC bearer token for Vertex AI validation."""
    try:
        import google.auth
        from google.auth.transport.requests import Request

        creds, _project = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        if not creds.valid or not creds.token:
            creds.refresh(Request())
        return (creds.token or None, None if creds.token else "ADC returned no token")
    except Exception as exc:
        return (None, str(exc))


def _validate_google_vertex(
    provider_id: str,
    *,
    api_key: str | None,
    model: str | None,
    timeout: float,
    base_url: str | None,
) -> CredentialResult:
    """Validate Google Vertex AI via Express Mode API key or GCP ADC."""
    base = (base_url or "").strip() or None
    if base is None:
        try:
            from openprogram.models.providers.settings.storage import _resolve_base_url
            base = (_resolve_base_url(provider_id) or "").strip() or None
        except Exception:
            base = None

    if api_key is None:
        from openprogram.models.auth.env_api_keys import resolve_provider_key
        api_key = resolve_provider_key(provider_id)

    candidates = _vertex_ping_models(provider_id, model)

    if api_key and api_key != "<authenticated>" and provider_id == "google-vertex":
        token_ctx = _KEY_IN_CHECK.set(api_key)
        try:
            host_base = (base or "https://aiplatform.googleapis.com/v1beta1").rstrip("/")
            return _probe_vertex_candidates(
                provider_id,
                candidates,
                timeout,
                lambda ping_model: (
                    f"{host_base}/publishers/google/models/{ping_model}:generateContent",
                    {"Content-Type": "application/json", "x-goog-api-key": api_key},
                    {
                        "contents": [{"role": "user", "parts": [{"text": "PING"}]}],
                        "generationConfig": {"maxOutputTokens": 4},
                    },
                    host_base,
                    "POST /v1beta1/publishers/google/models:generateContent",
                ),
            )
        finally:
            _KEY_IN_CHECK.reset(token_ctx)

    if api_key == "<authenticated>":
        project = (
            os.environ.get("GOOGLE_CLOUD_PROJECT")
            or os.environ.get("GCLOUD_PROJECT")
            or os.environ.get("GOOGLE_VERTEX_PROJECT")
            or ""
        ).strip()
        location = (
            os.environ.get("GOOGLE_CLOUD_LOCATION")
            or os.environ.get("GOOGLE_VERTEX_LOCATION")
            or ""
        ).strip()
        if not project or not location:
            return _result(
                provider_id, MISSING, kind="google_vertex",
                detail="Set GOOGLE_CLOUD_PROJECT and GOOGLE_CLOUD_LOCATION for Vertex AI ADC.",
                zh="使用 Vertex AI ADC 需要设置 GOOGLE_CLOUD_PROJECT 和 GOOGLE_CLOUD_LOCATION。",
            )
        bearer, err = _vertex_adc_token()
        if not bearer:
            return _result(
                provider_id, INVALID_CREDENTIAL, kind="google_vertex",
                detail=f"Google ADC authentication failed: {err or 'no token'}",
                zh=f"Google ADC 认证失败：{err or '没有令牌'}",
            )
        version = "v1" if provider_id == "google-vertex-anthropic" else "v1beta1"
        if base:
            host = base.rstrip("/")
        elif location == "global":
            host = f"https://aiplatform.googleapis.com/{version}"
        else:
            host = f"https://{location}-aiplatform.googleapis.com/{version}"

        def _build_adc_request(ping_model: str) -> tuple[str, dict[str, str], dict[str, Any], str, str]:
            headers = {"Content-Type": "application/json", "Authorization": f"Bearer {bearer}"}
            if provider_id == "google-vertex-anthropic":
                return (
                    f"{host}/projects/{project}/locations/{location}/publishers/anthropic/models/{ping_model}:rawPredict",
                    headers,
                    {
                        "anthropic_version": "vertex-2023-10-16",
                        "max_tokens": 4,
                        "messages": [{"role": "user", "content": "PING"}],
                    },
                    host,
                    "POST /v1/publishers/anthropic/models:rawPredict",
                )
            return (
                f"{host}/projects/{project}/locations/{location}/publishers/google/models/{ping_model}:generateContent",
                headers,
                {
                    "contents": [{"role": "user", "parts": [{"text": "PING"}]}],
                    "generationConfig": {"maxOutputTokens": 4},
                },
                host,
                "POST /v1beta1/publishers/google/models:generateContent",
            )

        return _probe_vertex_candidates(provider_id, candidates, timeout, _build_adc_request)

    if provider_id == "google-vertex-anthropic":
        detail = ("No GCP ADC configured — set GOOGLE_CLOUD_PROJECT, "
                  "GOOGLE_CLOUD_LOCATION and run `gcloud auth application-default login`.")
        zh = "没有配置 GCP ADC：请设置 GOOGLE_CLOUD_PROJECT 和 GOOGLE_CLOUD_LOCATION，并运行 gcloud auth application-default login。"
    else:
        detail = ("No Vertex AI API key or GCP ADC configured — add a Vertex API key, "
                  "or set GOOGLE_CLOUD_PROJECT, GOOGLE_CLOUD_LOCATION and run "
                  "`gcloud auth application-default login`.")
        zh = ("没有配置 Vertex AI API 密钥或 GCP ADC：请添加 Vertex API 密钥，或设置 GOOGLE_CLOUD_PROJECT 和 "
              "GOOGLE_CLOUD_LOCATION，并运行 gcloud auth application-default login。")
    return _result(provider_id, MISSING, kind="google_vertex", detail=detail, zh=zh)


# public API
@probe(KIND_CREDENTIAL)
def validate_credential(
    provider_id: str, *, api_key: str | None = None, model: str | None = None,
    timeout: float = 15.0, use_cache: bool = True, prove_usable: bool = False,
    base_url: str | None = None,
) -> CredentialResult:
    """Validate a provider credential without invoking a model (unless ``model``
    is given, which additionally checks that one model's reachability).

    ``prove_usable=True`` is for an explicit user Validate / Check: after an
    auth-only layer-1 200 it runs a cheap layer-2 ping so ``valid`` means
    usable now. On-mount checks must leave this False.
    """
    from openprogram.models.auth.provider_policy import UNSUPPORTED_PROVIDERS, API_KEY_REQUIRED, API_KEY_REQUIRED_ZH
    if provider_id in UNSUPPORTED_PROVIDERS:
        return _result(provider_id, INVALID_CREDENTIAL, kind="unsupported", detail=API_KEY_REQUIRED, zh=API_KEY_REQUIRED_ZH)
    kind = _kind_for(provider_id)

    if kind == "oauth":
        return _oauth_check(provider_id, kind)
    if kind == "google_vertex":
        return _validate_google_vertex(
            provider_id, api_key=api_key, model=model, timeout=timeout, base_url=base_url,
        )
    if kind == "cloud":
        return _result(provider_id, NOT_APPLICABLE, kind=kind,
                       detail=("Cloud credential (SigV4 / ADC / deployment-keyed) — not "
                               "covered by the generic auth probe; verified at first use."),
                       zh="云凭据（SigV4、ADC 或按部署设置的密钥）：通用的认证检查不支持它，将在第一次使用时验证。")

    # Resolve the key if the caller didn't hand one in (save-verify passes it).
    if api_key is None:
        from openprogram.models.auth.env_api_keys import resolve_api_key_with_auth_store
        api_key = resolve_api_key_with_auth_store(provider_id)
    from openprogram.models.providers.catalog.local import is_local_provider
    if not api_key and is_local_provider(provider_id):
        api_key = ""
    elif not api_key:
        return _result(provider_id, MISSING, kind=kind,
                       detail=f"No API key — add one with: openprogram providers keys {provider_id} add",
                       zh=f"没有 API 密钥；请运行 openprogram providers keys {provider_id} add 添加")

    if "sk-ant-oat" in api_key:
        return _result(provider_id, INVALID_CREDENTIAL, kind=kind, detail=API_KEY_REQUIRED, zh=API_KEY_REQUIRED_ZH)

    token = _KEY_IN_CHECK.set(api_key)
    try:
        return _validate_key(provider_id, kind, api_key, model=model, timeout=timeout,
                             use_cache=use_cache, prove_usable=prove_usable, base_url=base_url)
    finally:
        _KEY_IN_CHECK.reset(token)


def _validate_key(provider_id: str, kind: str, api_key: str, *, model: str | None,
                  timeout: float, use_cache: bool, prove_usable: bool,
                  base_url: str | None) -> CredentialResult:
    """:func:`validate_credential` once the key to send is known."""
    # Cache only the model-independent (layer-1) result. A prove-usable ping
    # is never served from that cache — it would hide a dead quota.
    # Keyed by the key's digest too: two keys of one provider (a company key
    # and another) never share an answer.
    import hashlib
    cache_key = (provider_id, model or "", base_url or "",
                 hashlib.sha256(api_key.encode()).hexdigest()[:16])
    if use_cache and model is None and not prove_usable:
        hit = _cache_get(cache_key)
        if hit is not None:
            return hit

    base = None
    if kind in ("openai_bearer", "openrouter_key", "anthropic_compat", "google_query"):
        from openprogram.models.providers.settings.storage import _resolve_base_url
        base = base_url or _resolve_base_url(provider_id)
        if not base and kind != "google_query":
            return _result(provider_id, UNKNOWN, kind=kind, detail=NO_BASE_URL, zh=NO_BASE_URL_ZH)

    if model is not None:
        return _layer2_ping(provider_id, kind, api_key, base, model, timeout)

    result = _layer1_probe(provider_id, kind, api_key, base, timeout)
    if use_cache and not prove_usable:
        _cache_put(cache_key, result)
    if prove_usable:
        return _maybe_layer2_usable(provider_id, kind, api_key, base, result, timeout)
    return result


def provider_id_for_env_var(env_var: str) -> str | None:
    """Reverse of the env-var → provider mapping, for the save-key verify path
    which only knows the env var name. Re-exports the canonical reverse map in
    ``providers.env_api_keys`` (one source of truth for provider ↔ env-var)."""
    from openprogram.models.auth.env_api_keys import provider_id_for_env_var as _canon
    return _canon(env_var)

