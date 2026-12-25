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
import hashlib
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform.language import explained
from openprogram.host._platform.filesystem import replace_file, restrict_descriptor_to_user
from openprogram.models.auth.credential_provider import (
    ProviderAuthConfig,
    register_provider_config,
)
from openprogram.models.auth.account.account_labels import token_identity
from openprogram.models.auth.types import (
    AuthConfigError,
    AuthError,
    AuthNeedsReauthError,
    AuthRefreshError,
    Credential,
    CredentialData,
)

_log = logging.getLogger(__name__)


PROVIDER_ID = "gemini-subscription"
_REFRESH_SKEW_SECONDS = 300
_SPENT_KEY = "spent_refresh_token"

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
            "Gemini CLI OAuth client ID not found. Install @google/gemini-cli or set GOOGLE_GEMINI_CLI_CLIENT_ID.",
            zh="找不到 Gemini CLI 的 OAuth 客户端 ID。请安装 @google/gemini-cli，或设置 GOOGLE_GEMINI_CLI_CLIENT_ID。",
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
            zh="Google 登录没有刷新令牌。请重新登录。",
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
                zh="Google 登录已过期或已被撤销。请重新登录。",
            )
        raise explained(RuntimeError(f"OAuth refresh failed {response.status_code}"), f"续期登录失败：{response.status_code}")
    if response.status_code != 200:
        raise explained(RuntimeError(f"OAuth refresh failed {response.status_code}"), f"续期登录失败：{response.status_code}")
    data = response.json()
    if "access_token" not in data:
        raise explained(RuntimeError("OAuth refresh response missing 'access_token'"), "续期登录的响应缺少 access_token")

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


def _refresh_token_digest(refresh_token: str) -> str:
    return hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()[:24]


def _normalize_expiry_ms(raw: Any) -> int:
    if isinstance(raw, bool) or raw is None:
        return 0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0
    if val <= 0:
        return 0
    # Google's oauth_creds.json stores ``expiry_date`` in epoch milliseconds;
    # tolerate epoch seconds if another tool wrote seconds.
    return int(val * 1000) if val < 10_000_000_000 else int(val)


def _delegated_gemini_path(cred: Credential) -> Path:
    store_path = (cred.payload.data or {}).get("store_path")
    if isinstance(store_path, str) and store_path.strip():
        return Path(store_path).expanduser()
    return gemini_cli_credentials_path()


def _read_delegated_gemini_file(path: Path) -> Optional[dict[str, Any]]:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    access = data.get("access_token")
    if not isinstance(access, str) or not access.strip():
        return None
    return data


def _write_back_gemini_cli_file(path: Path, updated: dict[str, Any]) -> None:
    """Persist rotated tokens back to ``~/.gemini/oauth_creds.json`` atomically."""
    try:
        existing = (
            json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        )
        if not isinstance(existing, dict):
            existing = {}
    except (OSError, json.JSONDecodeError):
        existing = {}
    merged = {**existing, **updated}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        fd = os.open(
            tmp,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0),
            0o600,
        )
        try:
            restrict_descriptor_to_user(fd)
            os.write(fd, (json.dumps(merged, indent=2) + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        replace_file(tmp, path)
    except OSError as exc:
        _log.warning(
            "could not save refreshed Gemini CLI credentials to %s: %s",
            path,
            type(exc).__name__,
        )


def _update_delegated_state(
    cred: Credential,
    *,
    spent: str,
    detail: str = "",
    id_token: str = "",
) -> None:
    """Update ``needs_login`` / ``ready`` and spent refresh-token digest on ``cred``."""
    from openprogram.models.auth.credential_provider import get_credential_provider
    from openprogram.models.auth.selection import clear, mark

    store = get_credential_provider().store
    new_identity = token_identity(id_token) if id_token else {}

    def _mutate(row: Credential) -> None:
        if spent:
            row.metadata[_SPENT_KEY] = spent
        else:
            row.metadata.pop(_SPENT_KEY, None)
        for k, v in new_identity.items():
            if v:
                row.identity[k] = v

    try:
        store.update(PROVIDER_ID, cred.id, _mutate)
        if spent or detail:
            mark(PROVIDER_ID, cred.id, "needs_login", message=detail[:200])
        elif cred.status == "needs_login" or (cred.metadata or {}).get(_SPENT_KEY):
            clear(PROVIDER_ID, cred.id)
    except Exception:
        _log.debug("delegated gemini-subscription state update skipped", exc_info=True)

    if spent:
        cred.metadata[_SPENT_KEY] = spent
    else:
        cred.metadata.pop(_SPENT_KEY, None)


def _post_google_token_refresh(refresh_token: str, client_id: str, client_secret: str) -> dict[str, Any]:
    from openprogram.host.security.safe_http import safe_client

    form: dict[str, str] = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    if client_secret:
        form["client_secret"] = client_secret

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
                zh="Google 登录已过期或已被撤销。请重新登录。",
            )
        raise AuthRefreshError(
            f"OAuth refresh failed {response.status_code}",
            provider_id=PROVIDER_ID,
            zh=f"续期登录失败：{response.status_code}",
        )
    if response.status_code != 200:
        raise AuthRefreshError(
            f"OAuth refresh failed {response.status_code}",
            provider_id=PROVIDER_ID,
            zh=f"续期登录失败：{response.status_code}",
        )
    data = response.json()
    if not isinstance(data, dict) or "access_token" not in data:
        raise AuthRefreshError(
            "OAuth refresh response missing 'access_token'",
            provider_id=PROVIDER_ID,
            zh="续期登录的响应缺少 access_token",
        )
    return data


def _imported_view_from_file_data(cred: Credential, file_data: dict[str, Any]) -> Credential:
    access = str(file_data.get("access_token") or "").strip()
    id_tok = str(file_data.get("id_token") or "")
    identity = dict(cred.identity or {})
    for k, v in token_identity(id_tok).items():
        if v:
            identity[k] = v
    viewed_payload = dataclasses.replace(cred.payload, auth_value=access)
    return dataclasses.replace(
        cred,
        payload=viewed_payload,
        identity=identity,
        status="ready",
        cooldown_until_ms=0,
        last_error=None,
    )


def _gemini_view(cred: Credential, *, force_refresh: bool = False) -> Credential:
    """Re-read ``~/.gemini/oauth_creds.json`` for imported credentials,
    reviving externally renewed tokens and refreshing expiring ones."""
    if cred.kind != "import":
        return cred

    target = _delegated_gemini_path(cred)
    file_data = _read_delegated_gemini_file(target)
    if file_data is None:
        raise AuthConfigError(
            f"{target} holds no Gemini CLI OAuth login. "
            "Sign in with Google, or run `gemini` to populate it.",
            provider_id=PROVIDER_ID,
            zh=f"{target} 中没有 Gemini CLI 的 OAuth 登录。请使用 Google 登录，或运行 gemini 写入登录信息。",
        )

    now_ms = int(time.time() * 1000)
    skew_ms = _REFRESH_SKEW_SECONDS * 1000
    expiry_ms = _normalize_expiry_ms(file_data.get("expiry_date"))
    is_fresh = not force_refresh and (expiry_ms == 0 or now_ms + skew_ms < expiry_ms)
    if is_fresh:
        if cred.status == "needs_login" or (cred.metadata or {}).get(_SPENT_KEY):
            _update_delegated_state(
                cred,
                spent="",
                id_token=str(file_data.get("id_token") or ""),
            )
            _log.info("gemini-subscription: revived renewed login from %s", target)
        return _imported_view_from_file_data(cred, file_data)

    from openprogram.models.auth import refresh_lock

    with refresh_lock.held(target):
        latest = _read_delegated_gemini_file(target) or file_data
        latest_expiry_ms = _normalize_expiry_ms(latest.get("expiry_date"))
        latest_access = str(latest.get("access_token") or "").strip()
        prev_access = str(file_data.get("access_token") or "").strip()
        if (
            (not force_refresh and (latest_expiry_ms == 0 or now_ms + skew_ms < latest_expiry_ms))
            or (force_refresh and latest_access and latest_access != prev_access and (latest_expiry_ms == 0 or now_ms < latest_expiry_ms))
        ):
            _update_delegated_state(
                cred,
                spent="",
                id_token=str(latest.get("id_token") or ""),
            )
            return _imported_view_from_file_data(cred, latest)

        refresh_token = str(latest.get("refresh_token") or "").strip()
        if not refresh_token:
            msg = f"The Google sign-in in {target} expired and has no refresh_token. Run `gemini` to sign in again."
            _update_delegated_state(cred, spent="", detail=msg)
            raise AuthNeedsReauthError(msg, provider_id=PROVIDER_ID,
                                       zh=f"{target} 中的 Google 登录已过期，并且没有刷新令牌。请运行 gemini 重新登录。")

        digest = _refresh_token_digest(refresh_token)
        recorded_spent = str((cred.metadata or {}).get(_SPENT_KEY) or "")
        if recorded_spent and recorded_spent == digest:
            raise AuthNeedsReauthError(
                f"The Google sign-in in {target} expired or was revoked. Run `gemini` to sign in again.",
                provider_id=PROVIDER_ID,
                zh=f"{target} 中的 Google 登录已过期或已被撤销。请运行 gemini 重新登录。",
            )

        client_id = str(latest.get("client_id") or "").strip() or _client_id()
        client_secret = str(latest.get("client_secret") or "").strip() or _client_secret()
        if not client_id:
            # Without local OAuth client credentials we cannot call Google's
            # token endpoint ourselves: still allow tokens that have not yet
            # passed hard expiry, and mark truly expired ones without a spent
            # digest so an external ``gemini`` CLI renewal revives them at once.
            if expiry_ms > now_ms and not force_refresh:
                return _imported_view_from_file_data(cred, latest)
            msg = (
                f"The Google sign-in in {target} has expired; run `gemini` to renew it "
                "or set GOOGLE_GEMINI_CLI_CLIENT_ID."
            )
            _update_delegated_state(cred, spent="", detail=msg)
            raise AuthNeedsReauthError(msg, provider_id=PROVIDER_ID,
                                       zh=f"{target} 中的 Google 登录已过期；请运行 gemini 续期，或设置 GOOGLE_GEMINI_CLI_CLIENT_ID。")

        try:
            refreshed = _post_google_token_refresh(refresh_token, client_id, client_secret)
        except AuthNeedsReauthError as exc:
            # Check if ``gemini`` CLI rotated the file concurrently outside our lock.
            after = _read_delegated_gemini_file(target)
            after_exp = _normalize_expiry_ms(after.get("expiry_date")) if after else 0
            if (
                after
                and str(after.get("refresh_token") or "").strip() not in ("", refresh_token)
                and (after_exp == 0 or after_exp > now_ms)
            ):
                _update_delegated_state(
                    cred,
                    spent="",
                    id_token=str(after.get("id_token") or ""),
                )
                return _imported_view_from_file_data(cred, after)
            _update_delegated_state(cred, spent=digest, detail=str(exc))
            raise

        new_expiry_ms = int(time.time() * 1000) + int(refreshed.get("expires_in") or 3600) * 1000
        updated_file_fields: dict[str, Any] = {
            "access_token": refreshed["access_token"],
            "refresh_token": refreshed.get("refresh_token") or refresh_token,
            "expiry_date": new_expiry_ms,
        }
        if refreshed.get("id_token"):
            updated_file_fields["id_token"] = refreshed["id_token"]
        if refreshed.get("scope"):
            updated_file_fields["scope"] = refreshed["scope"]
        if refreshed.get("token_type"):
            updated_file_fields["token_type"] = refreshed["token_type"]
        _write_back_gemini_cli_file(target, updated_file_fields)
        merged_data = {**latest, **updated_file_fields}
        _update_delegated_state(
            cred,
            spent="",
            id_token=str(merged_data.get("id_token") or ""),
        )
        _log.info("gemini-subscription: refreshed delegated login in %s", target)
        return _imported_view_from_file_data(cred, merged_data)


def refresh_delegated_login(cred: Credential) -> Credential:
    """Force-refresh an imported ``gemini-subscription`` credential after a 401."""
    return _gemini_view(cred, force_refresh=True)


def revive_delegated_logins() -> None:
    """Revive any ``needs_login`` imported Gemini CLI credentials whose on-disk
    ``~/.gemini/oauth_creds.json`` has been renewed externally."""
    from openprogram.models.auth.credential_provider import get_credential_provider

    manager = get_credential_provider()
    for cred in list(manager.store.get(PROVIDER_ID).credentials):
        if cred.kind != "import" or not cred.enabled:
            continue
        if cred.status != "needs_login" and not (cred.metadata or {}).get(_SPENT_KEY):
            continue
        try:
            _gemini_view(cred)
        except AuthError:
            continue
        except Exception:
            _log.debug("gemini-subscription delegated revival skipped for %s", cred.id, exc_info=True)


def _reread_login() -> None:
    """Refresh stale OAuth logins and re-read delegated CLI files for ``gemini-subscription``; never raises."""
    from openprogram.models.auth.credential_provider import get_credential_provider

    manager = get_credential_provider()
    for cred in list(manager.store.get(PROVIDER_ID).credentials):
        try:
            if cred.kind == "import":
                if cred.enabled:
                    _gemini_view(cred)
                continue
            if cred.kind != "oauth" or cred.read_only or cred.status == "needs_login":
                continue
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
            refresh_skew_seconds=_REFRESH_SKEW_SECONDS,
            refresh=_gemini_refresh,
            async_refresh=None,
            view=_gemini_view,
            reread_login=_reread_login,
        )
    )


register_gemini_cli_auth()


__all__ = [
    "PROVIDER_ID",
    "build_pkce_config",
    "gemini_cli_credentials_path",
    "import_from_gemini_cli",
    "refresh_delegated_login",
    "register_gemini_cli_auth",
    "revive_delegated_logins",
]
