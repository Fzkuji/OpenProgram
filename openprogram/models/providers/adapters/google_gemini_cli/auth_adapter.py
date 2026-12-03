"""Google Gemini CLI auth adapter.

Supports browser PKCE OAuth against Google's installed-app OAuth client
(matching ``@google/gemini-cli-core``) with automatic token refresh, plus
adopting an existing ``~/.gemini/oauth_creds.json`` file written by the
``gemini`` CLI as a delegated read-only credential.

The Google API provider owns Gemini API keys.
"""
from __future__ import annotations

import dataclasses
import functools
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Optional

from openprogram.models.auth.credential_provider import (
    ProviderAuthConfig,
    register_provider_config,
)
from openprogram.models.auth.account.account_labels import token_identity
from openprogram.models.auth.types import (
    AuthConfigError,
    AuthNeedsReauthError,
    Credential,
    CredentialData,
)

_log = logging.getLogger(__name__)


PROVIDER_ID = "gemini-subscription"

OAUTH_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
# Discovered at runtime from the locally installed `@google/gemini-cli-core`
# or overridden via env vars so no OAuth client credentials live in source.
OAUTH_CLIENT_ID = ""
OAUTH_CLIENT_SECRET = ""
OAUTH_SCOPES = [
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "openid",
]

_OAUTH_ID_RE = re.compile(r"""OAUTH_CLIENT_ID\s*=\s*['"]([^'"]+)['"]""")
_OAUTH_SECRET_RE = re.compile(r"""OAUTH_CLIENT_SECRET\s*=\s*['"]([^'"]+)['"]""")


def _gemini_cli_oauth_candidates(bin_path: str) -> list[Path]:
    resolved = Path(bin_path).resolve()
    candidates: list[Path] = []
    for base in (resolved.parent, resolved.parent.parent):
        candidates.append(base / "node_modules" / "@google" / "gemini-cli-core" / "dist" / "src" / "code_assist" / "oauth2.js")
        candidates.append(base / "bundle" / "gemini.js")
        # Hoisted node_modules layout (e.g. npm install -g sibling package).
        candidates.append(base.parent / "@google" / "gemini-cli-core" / "dist" / "src" / "code_assist" / "oauth2.js")
        candidates.append(base.parent / "gemini-cli-core" / "dist" / "src" / "code_assist" / "oauth2.js")
    return candidates


@functools.lru_cache(maxsize=8)
def _discover_gemini_cli_oauth_for_path(bin_path: str) -> tuple[str, str]:
    if not bin_path:
        return ("", "")
    for candidate in _gemini_cli_oauth_candidates(bin_path):
        try:
            text = candidate.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        id_match = _OAUTH_ID_RE.search(text)
        secret_match = _OAUTH_SECRET_RE.search(text)
        if id_match:
            return (id_match.group(1), secret_match.group(1) if secret_match else "")
    return ("", "")


def _discover_gemini_cli_oauth() -> tuple[str, str]:
    return _discover_gemini_cli_oauth_for_path(shutil.which("gemini") or "")


def _client_id() -> str:
    explicit = os.environ.get("GOOGLE_GEMINI_CLI_CLIENT_ID") or OAUTH_CLIENT_ID
    if explicit:
        return explicit
    return _discover_gemini_cli_oauth()[0]


def _client_secret() -> str:
    explicit = os.environ.get("GOOGLE_GEMINI_CLI_CLIENT_SECRET") or OAUTH_CLIENT_SECRET
    if explicit:
        return explicit
    return _discover_gemini_cli_oauth()[1]


def build_pkce_config():
    """PKCE OAuth config matching ``@google/gemini-cli-core``'s browser sign-in."""
    from openprogram.models.auth.methods.pkce_oauth import PkceConfig

    client_id = _client_id()
    if not client_id:
        raise AuthConfigError(
            "Gemini CLI OAuth client ID not found. Install @google/gemini-cli or set GOOGLE_GEMINI_CLI_CLIENT_ID."
        )
    secret = _client_secret()
    extra_token = {"client_secret": secret} if secret else {}
    return PkceConfig(
        authorize_url=OAUTH_AUTHORIZE_URL,
        token_url=OAUTH_TOKEN_URL,
        client_id=client_id,
        scopes=list(OAUTH_SCOPES),
        callback_port=0,
        callback_path="/oauth2callback",
        callback_host="127.0.0.1",
        callback_bind_ip="127.0.0.1",
        extra_authorize_params={
            "access_type": "offline",
            "prompt": "consent",
        },
        extra_token_params=extra_token,
        also_prompt_paste=True,
    )


def _gemini_refresh(cred: Credential) -> Credential:
    """Refresh an OAuth access token via Google's token endpoint."""
    payload = cred.payload
    if payload.kind != "oauth":
        raise RuntimeError(
            f"gemini-subscription refresh called with non-OAuth payload kind: {payload.kind!r}"
        )
    refresh_token = payload.data.get("refresh_token", "")
    if not refresh_token:
        raise AuthNeedsReauthError(
            "Google sign-in has no refresh token. Sign in again.",
            provider_id=PROVIDER_ID,
        )

    client_id = payload.data.get("client_id") or _client_id()
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    secret = _client_secret()
    if secret:
        form["client_secret"] = secret

    from openprogram.host.security.safe_http import safe_client

    with safe_client("provider.oauth.fixed") as client:
        response = client.post(
            OAUTH_TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=form,
            timeout=30.0,
        )
    if response.status_code in (400, 401):
        err = ""
        try:
            body = response.json()
            if isinstance(body, dict):
                err = str(body.get("error") or "")
        except ValueError:
            pass
        if response.status_code == 401 or err in ("invalid_grant", "unauthorized_client"):
            raise AuthNeedsReauthError(
                "Google sign-in expired or was revoked. Sign in again.",
                provider_id=PROVIDER_ID,
            )
        raise RuntimeError(f"OAuth refresh failed {response.status_code}")
    if response.status_code != 200:
        raise RuntimeError(f"OAuth refresh failed {response.status_code}")
    data = response.json()
    if "access_token" not in data:
        raise RuntimeError("OAuth refresh response missing 'access_token'")

    expires_at_ms = int(time.time() * 1000) + int(data.get("expires_in") or 3600) * 1000
    new_refresh = data.get("refresh_token") or refresh_token
    new_id_token = data.get("id_token") or payload.data.get("id_token") or ""
    new_payload = CredentialData(
        kind="oauth",
        auth_value=data["access_token"],
        data={
            "refresh_token": new_refresh,
            "expires_at_ms": expires_at_ms,
            "scope": payload.data.get("scope") or list(OAUTH_SCOPES),
            "client_id": client_id,
            "token_endpoint": OAUTH_TOKEN_URL,
            "id_token": new_id_token,
            "extra": dict(payload.data.get("extra") or {}),
        },
    )
    identity = dict(cred.identity or {})
    for k, v in token_identity(new_id_token).items():
        if v:
            identity[k] = v
    return dataclasses.replace(
        cred,
        kind="oauth",
        payload=new_payload,
        status="ready",
        cooldown_until_ms=0,
        last_error=None,
        read_only=False,
        updated_at_ms=int(time.time() * 1000),
        metadata=dict(cred.metadata),
        identity=identity,
    )


def gemini_cli_credentials_path() -> Path:
    return Path.home() / ".gemini" / "oauth_creds.json"


def import_from_gemini_cli(
    *,
    path: Optional[Path] = None,
) -> Optional[Credential]:
    """Read Gemini CLI's OAuth file; return a delegated credential or None."""
    target = Path(path) if path else gemini_cli_credentials_path()
    if not target.exists():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not data.get("access_token"):
        return None

    metadata: dict[str, Any] = {
        "imported_from": "gemini_cli",
        "source_path": str(target),
    }
    if data.get("scope"):
        metadata["scope"] = data["scope"]
    if data.get("token_type"):
        metadata["token_type"] = data["token_type"]

    return Credential(
        provider_id=PROVIDER_ID,
        kind="import",
        payload=CredentialData(
            kind="import",
            data={
                "store_path": str(target),
                "access_key_path": ["access_token"],
                "refresh_key_path": ["refresh_token"],
                "expires_key_path": ["expiry_date"],
            },
        ),
        source="import",
        # The account's email, from the sign-in's id token.
        identity=token_identity(data.get("id_token")),
        metadata=metadata,
        read_only=True,
    )


def _reread_login() -> None:
    """Refresh stale OAuth logins for ``gemini-subscription``; never raises."""
    from openprogram.models.auth.credential_provider import get_credential_provider
    from openprogram.models.auth.types import AuthError

    manager = get_credential_provider()
    for cred in list(manager.store.get(PROVIDER_ID).credentials):
        if cred.kind != "oauth" or cred.read_only or cred.status == "needs_login":
            continue
        try:
            manager.prepare(cred)
        except AuthError as exc:
            _log.info("gemini-subscription login %s: %s", cred.id, exc)
        except Exception as exc:  # noqa: BLE001 - network errors keep current status
            _log.warning(
                "gemini-subscription login %s was not re-read: %s: %s",
                cred.id,
                type(exc).__name__,
                exc,
            )


def register_gemini_cli_auth() -> None:
    register_provider_config(
        ProviderAuthConfig(
            provider_id=PROVIDER_ID,
            refresh_skew_seconds=300,
            refresh=_gemini_refresh,
            async_refresh=None,
            reread_login=_reread_login,
        )
    )


register_gemini_cli_auth()


__all__ = [
    "PROVIDER_ID",
    "build_pkce_config",
    "gemini_cli_credentials_path",
    "import_from_gemini_cli",
    "register_gemini_cli_auth",
]
