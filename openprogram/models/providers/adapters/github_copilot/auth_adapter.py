"""GitHub Copilot auth adapter.

Copilot's auth has two tiers:

  1. A **GitHub OAuth token** with ``read:user`` scope, minted by the
     device-code flow (see :mod:`providers.oauth.github_copilot`).
     Long-lived in practice — GitHub OAuth access tokens don't expire on
     a short clock, so the existing refresh function is a no-op that
     extends the cached expiry window.

  2. A **Copilot API token** minted on demand by exchanging the GitHub
     OAuth token at ``api.github.com/copilot_internal/v2/token``. Used
     as the actual bearer for Copilot chat completions; expires in ~30
     minutes; we re-mint it from the GitHub OAuth token as needed.

The adapter registers Copilot with CredentialProvider using the **GitHub OAuth
token** as the primary credential. The ``api_token`` exchange happens
transparently inside :mod:`providers.shared.github_copilot_headers`
(unchanged). This split matches what OpenClaw / pi-ai do: the short-
lived api_token is never persisted in the credential store, only the
long-lived GitHub token is.

A GitHub token can also be pasted (:func:`import_pasted_token`) or imported at profile initialization
from ``COPILOT_GITHUB_TOKEN``, ``GH_TOKEN``, or ``GITHUB_TOKEN``.
"""
from __future__ import annotations

import dataclasses
import logging
import time
from typing import Any, Optional

from openprogram.host._platform.language import tr
from openprogram.models.auth.credential_provider import (
    ProviderAuthConfig,
    register_provider_config,
)
from openprogram.models.auth.types import (
    AuthError,
    AuthNeedsReauthError,
    AuthRefreshError,
    Credential,
    CredentialData,
    LoginUi,
)
from openprogram.models.providers.shared.github_copilot_headers import (
    build_copilot_static_headers,
)
from . import token_cache

_log = logging.getLogger(__name__)


PROVIDER_ID = "github-copilot"
_LONG_LIVED_HORIZON_MS = 30 * 24 * 3600 * 1000


def _is_copilot_session_token(value: str) -> bool:
    """True when ``value`` is already an exchanged short-lived Copilot session token."""
    return "tid=" in value and ";exp=" in value


def _github_api_base_url(cred: Credential) -> Optional[str]:
    """Optional GitHub Enterprise API base URL attached to ``cred``."""
    for src in (cred.payload.data or {}, cred.metadata or {}):
        if isinstance(src, dict):
            url = src.get("github_api_url")
            if isinstance(url, str) and url.strip():
                return url.strip()
    return None


def _classify_exchange_error(exc: Exception) -> AuthError:
    if isinstance(exc, AuthError):
        return exc
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None) if resp is not None else getattr(exc, "status_code", None)
    text = str(exc).lower()
    if status in (401, 403) or any(
        marker in text for marker in ("401", "403", "unauthorized", "invalid or revoked", "bad credentials")
    ):
        return AuthNeedsReauthError(
            f"GitHub Copilot refused the GitHub token ({exc}); sign in again.",
            provider_id=PROVIDER_ID,
            zh=f"GitHub Copilot 拒绝了 GitHub 令牌（{exc}）；请重新登录。",
        )
    return AuthRefreshError(
        f"GitHub Copilot session token exchange failed: {exc}",
        provider_id=PROVIDER_ID,
        zh=f"换取 GitHub Copilot 会话令牌失败：{exc}",
    )


def _exchange_session_token(cred: Credential, *, force_refresh: bool = False) -> str:
    """Exchange ``cred``'s GitHub OAuth/PAT token for a short-lived Copilot API token."""
    raw = (cred.payload.auth_value or "").strip()
    if not raw:
        raise AuthNeedsReauthError(
            "GitHub Copilot credential has no token; sign in again.",
            provider_id=PROVIDER_ID,
            zh="GitHub Copilot 凭据中没有令牌；请重新登录。",
        )
    if _is_copilot_session_token(raw):
        return raw
    base_url = _github_api_base_url(cred)
    if force_refresh:
        token_cache.invalidate(raw)
    try:
        api_token = token_cache.get_copilot_api_token(
            raw, base_url=base_url, force_refresh=force_refresh
        )
    except Exception as exc:
        raise _classify_exchange_error(exc) from exc
    # Alias the minted session token in ``token_cache._cache`` so callers like
    # ``list_models.fetch`` that pass ``resolve_api_key_sync("github-copilot")``
    # into ``get_copilot_api_token`` hit the warm cache instead of re-exchanging.
    entry = token_cache._cache.get(raw)
    if entry is not None and api_token:
        token_cache._cache[api_token] = entry
    return api_token


def import_pasted_token(token: str) -> Credential:
    """A pasted GitHub token (a classic or fine-grained PAT, or an OAuth
    token) as a credential; Copilot's token exchange accepts either."""
    value = (token or "").strip()
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    if not value:
        from openprogram.models.auth.types import AuthConfigError
        raise AuthConfigError("empty token — nothing to save", provider_id=PROVIDER_ID, zh="令牌为空，未保存任何内容")
    return Credential(
        provider_id=PROVIDER_ID,
        kind="token",
        payload=CredentialData(kind="token", auth_value=value),
        source="web",
    )


def import_oauth_credential(
    access_token: str,
    refresh_token: str = "",
    *,
    expires_at_ms: int = 0,
    metadata: Optional[dict[str, Any]] = None,
) -> Credential:
    """Wrap the output of a device-code login as a :class:`Credential`.

    The caller ran :func:`providers.oauth.github_copilot.login_github_copilot`
    and got an :class:`OAuthCredentials`; this helper translates it into
    the auth v2 shape without pulling :mod:`providers.oauth` into
    the auth layer.
    """
    md = {"imported_from": "github_device_code"} | (metadata or {})
    data: dict[str, Any] = {
        "refresh_token": refresh_token,
        "expires_at_ms": expires_at_ms,
        "client_id": "Iv1.b507a08c87ecfe98",
    }
    if not refresh_token and expires_at_ms <= 0:
        data["non_expiring"] = True
    return Credential(
        provider_id=PROVIDER_ID,
        kind="oauth",
        payload=CredentialData(
            kind="oauth",
            auth_value=access_token,
            data=data,
        ),
        source="web",
        metadata=md,
        read_only=False,
    )


async def device_code_login(ui: LoginUi) -> Credential:
    """Sign in through GitHub's device-code flow, shown through the login
    ``ui``. Bridges the sync OAuthLoginCallbacks onto the async LoginUi: the
    user_code + verification URL are surfaced through the ui, then we poll
    for the token."""
    import asyncio

    from openprogram.models.providers.oauth.github_copilot import login_github_copilot
    from openprogram.models.providers.oauth.types import OAuthLoginCallbacks

    # on_auth/on_progress are sync callbacks; the ui methods are async. Schedule
    # them as fire-and-forget tasks (these are one-way UI updates — device-code
    # has no blocking prompt) and keep references so they aren't GC'd.
    pending: list[asyncio.Task] = []

    def _spawn(coro) -> None:
        # Fire-and-forget UI update, but retrieve any exception so a failing ui
        # method surfaces instead of becoming a swallowed unretrieved-task
        # warning (and keep a reference so it isn't GC'd mid-flight).
        t = asyncio.ensure_future(coro)
        t.add_done_callback(lambda f: f.cancelled() or f.exception())
        pending.append(t)

    def _on_auth(info) -> None:
        _spawn(ui.open_url(info.url))
        msg = getattr(info, "instructions", "") or tr(f"Open {info.url} to sign in", f"请打开 {info.url} 登录")
        _spawn(ui.show_progress(msg))

    def _on_progress(m: str) -> None:
        _spawn(ui.show_progress(m))

    creds = await login_github_copilot(
        OAuthLoginCallbacks(on_auth=_on_auth, on_progress=_on_progress)
    )
    refresh_tok = getattr(creds, "refresh", "") or ""
    # GitHub device-code OAuth tokens without a refresh_token are long-lived;
    # ignore any synthetic 8-hour TTL so the credential does not self-destruct.
    eff_expires = (getattr(creds, "expires", 0) or 0) if refresh_tok else 0
    return import_oauth_credential(
        creds.access,
        refresh_tok,
        expires_at_ms=eff_expires,
    )


def _copilot_refresh(cred: Credential) -> Credential:
    """Validate a stored GitHub OAuth credential (recovering any legacy 8-hour
    ``expires_at_ms`` row or handling a forced 401 re-check) while preserving
    the long-lived GitHub token in ``credentials.json``."""
    _exchange_session_token(cred, force_refresh=True)
    now_ms = int(time.time() * 1000)
    old_data = dict(cred.payload.data or {})
    refresh_tok = str(old_data.get("refresh_token") or "")
    new_data = {
        **old_data,
        "expires_at_ms": now_ms + _LONG_LIVED_HORIZON_MS,
    }
    if not refresh_tok:
        new_data["non_expiring"] = True
    new_payload = dataclasses.replace(
        cred.payload,
        auth_value=(cred.payload.auth_value or "").strip(),
        data=new_data,
    )
    return dataclasses.replace(
        cred,
        payload=new_payload,
        status="ready",
        cooldown_until_ms=0,
        last_error=None,
        updated_at_ms=now_ms,
    )


def refresh_session_token(cred: Credential) -> Credential:
    """Force-exchange a fresh short-lived Copilot session token after a 401."""
    from openprogram.models.auth.credential_provider import get_credential_provider

    stored = get_credential_provider().store.find(PROVIDER_ID, cred.id) or cred
    raw_github = str(
        (stored.payload.auth_value if stored is not cred else "")
        or (cred.payload.data or {}).get("_github_token")
        or cred.payload.auth_value
        or ""
    ).strip()
    if not raw_github:
        raise AuthNeedsReauthError(
            "GitHub Copilot credential has no GitHub token; sign in again.",
            provider_id=PROVIDER_ID,
            zh="GitHub Copilot 凭据中没有 GitHub 令牌；请重新登录。",
        )
    source_cred = dataclasses.replace(
        stored,
        payload=dataclasses.replace(stored.payload, auth_value=raw_github),
    )
    api_token = _exchange_session_token(source_cred, force_refresh=True)
    merged_headers = {
        **build_copilot_static_headers(),
        **(source_cred.payload.headers or {}),
    }
    viewed_payload = dataclasses.replace(
        source_cred.payload,
        auth_value=api_token,
        headers=merged_headers,
        data={**(source_cred.payload.data or {}), "_github_token": raw_github},
    )
    return dataclasses.replace(source_cred, payload=viewed_payload)


def _copilot_view(cred: Credential) -> Credential:
    """Exchange the stored GitHub token for a short-lived Copilot session
    bearer and attach Copilot integration headers for request dispatch."""
    raw = (cred.payload.auth_value or "").strip()
    if not raw:
        return cred
    api_token = _exchange_session_token(cred, force_refresh=False)
    merged_headers = {
        **build_copilot_static_headers(),
        **(cred.payload.headers or {}),
    }
    viewed_data = dict(cred.payload.data or {})
    if not _is_copilot_session_token(raw):
        viewed_data["_github_token"] = raw
    viewed_payload = dataclasses.replace(
        cred.payload,
        auth_value=api_token,
        headers=merged_headers,
        data=viewed_data,
    )
    return dataclasses.replace(cred, payload=viewed_payload)


def _reread_login() -> None:
    """Validate/warm stored GitHub Copilot sign-ins without raising."""
    from openprogram.models.auth.credential_provider import get_credential_provider

    manager = get_credential_provider()
    for cred in list(manager.store.get(PROVIDER_ID).credentials):
        if not cred.enabled or cred.status == "needs_login":
            continue
        try:
            manager.prepare(cred)
        except AuthNeedsReauthError as exc:
            from openprogram.models.auth.selection import mark
            mark(PROVIDER_ID, cred.id, "needs_login", message=str(exc)[:200])
            _log.info("github-copilot login %s: %s", cred.id, exc)
        except Exception as exc:  # noqa: BLE001
            _log.debug("github-copilot login %s re-read skipped: %s", cred.id, exc)


def register_github_copilot_auth() -> None:
    """Register Copilot with :mod:`auth.credential_provider`."""
    register_provider_config(
        ProviderAuthConfig(
            provider_id=PROVIDER_ID,
            refresh_skew_seconds=60,
            refresh=_copilot_refresh,
            async_refresh=None,
            view=_copilot_view,
            reread_login=_reread_login,
        )
    )


register_github_copilot_auth()


__all__ = [
    "PROVIDER_ID",
    "device_code_login",
    "import_pasted_token",
    "import_oauth_credential",
    "refresh_session_token",
    "register_github_copilot_auth",
]
