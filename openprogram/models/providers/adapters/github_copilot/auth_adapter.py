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

A GitHub token can also be pasted (:func:`import_pasted_token`) or read from
``COPILOT_GITHUB_TOKEN`` / ``GH_TOKEN`` / ``GITHUB_TOKEN``, which show as
read-only credential rows (``models/auth/store.py`` ``env_rows``).
"""
from __future__ import annotations

from typing import Any, Optional

from openprogram.models.auth.credential_provider import (
    ProviderAuthConfig,
    register_provider_config,
)
from openprogram.models.auth.types import (
    Credential,
    CredentialData,
    LoginUi,
)


PROVIDER_ID = "github-copilot"


def import_pasted_token(token: str) -> Credential:
    """A pasted GitHub token (a classic or fine-grained PAT, or an OAuth
    token) as a credential; Copilot's token exchange accepts either."""
    value = (token or "").strip()
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    if not value:
        from openprogram.models.auth.types import AuthConfigError
        raise AuthConfigError("empty token — nothing to save", provider_id=PROVIDER_ID)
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
    return Credential(
        provider_id=PROVIDER_ID,
        kind="oauth",
        payload=CredentialData(
            kind="oauth",
            auth_value=access_token,
            data={
                "refresh_token": refresh_token,
                "expires_at_ms": expires_at_ms,
                "client_id": "Iv1.b507a08c87ecfe98",
            },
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
        msg = getattr(info, "instructions", "") or f"Open {info.url} to sign in"
        _spawn(ui.show_progress(msg))

    def _on_progress(m: str) -> None:
        _spawn(ui.show_progress(m))

    creds = await login_github_copilot(
        OAuthLoginCallbacks(on_auth=_on_auth, on_progress=_on_progress)
    )
    return import_oauth_credential(
        creds.access,
        getattr(creds, "refresh", "") or "",
        expires_at_ms=getattr(creds, "expires", 0) or 0,
    )


def register_github_copilot_auth() -> None:
    """Register Copilot with :mod:`auth.credential_provider`.

    No refresh fn is registered: GitHub OAuth access tokens don't expire
    short-term, and the Copilot short-lived api_token is minted outside
    CredentialProvider's purview. If a future Copilot change shortens OAuth
    access-token lifetimes, add a ``refresh`` here pointing at
    :func:`providers.oauth.github_copilot.refresh_github_copilot_token`
    (sync-wrapped).
    """
    register_provider_config(
        ProviderAuthConfig(
            provider_id=PROVIDER_ID,
            refresh_skew_seconds=60,
            refresh=None,
            async_refresh=None,
        )
    )


register_github_copilot_auth()


__all__ = [
    "PROVIDER_ID",
    "device_code_login",
    "import_pasted_token",
    "import_oauth_credential",
    "register_github_copilot_auth",
]
