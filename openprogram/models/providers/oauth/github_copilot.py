"""
GitHub Copilot OAuth provider.

Implements device code flow with enterprise domain support.

Mirrors utils/oauth/github-copilot.ts
"""

from __future__ import annotations

import asyncio
import time
from urllib.parse import urlparse

from openprogram.host._platform.language import explained, tr
from openprogram.models.providers.oauth.types import OAuthAuthInfo, OAuthCredentials, OAuthLoginCallbacks
from openprogram.host.security.safe_http import safe_async_client

_CLIENT_ID = "Iv1.b507a08c87ecfe98"
_DEFAULT_BASE_URL = "https://api.github.com"
_DEVICE_CODE_URL = "https://github.com/login/device/code"
_ACCESS_TOKEN_URL = "https://github.com/login/oauth/access_token"


def normalize_domain(domain: str) -> str:
    """Normalize a domain string, stripping protocol if present."""
    domain = domain.strip()
    parsed = urlparse(domain if "://" in domain else f"https://{domain}")
    return parsed.netloc or parsed.path


async def login_github_copilot(callbacks: OAuthLoginCallbacks) -> OAuthCredentials:
    """Login with GitHub Copilot device code flow."""
    async with safe_async_client("provider.oauth.fixed") as client:
        # Step 1: Request device code
        resp = await client.post(
            _DEVICE_CODE_URL,
            headers={"Accept": "application/json"},
            data={
                "client_id": _CLIENT_ID,
                "scope": "read:user",
            },
        )
        resp.raise_for_status()
        device_data = resp.json()

        verification_url = device_data.get("verification_uri", "https://github.com/login/device")
        user_code = device_data.get("user_code", "")
        device_code = device_data.get("device_code", "")
        interval = device_data.get("interval", 5)

        # Notify user
        callbacks.on_auth(OAuthAuthInfo(
            url=verification_url,
            instructions=tr(f"Enter code: {user_code}", f"输入代码：{user_code}"),
        ))
        if callbacks.on_progress:
            callbacks.on_progress(tr(f"Visit {verification_url} and enter code: {user_code}",
                                     f"请打开 {verification_url} 并输入代码：{user_code}"))

        # Step 2: Poll for access token, bounded by the device code's lifetime
        # so a never-approved (or misbehaving) flow can't spin forever.
        deadline = time.time() + float(device_data.get("expires_in", 900) or 900)
        while time.time() < deadline:
            await asyncio.sleep(interval)
            poll_resp = await client.post(
                _ACCESS_TOKEN_URL,
                headers={"Accept": "application/json"},
                data={
                    "client_id": _CLIENT_ID,
                    "device_code": device_code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
            )
            poll_data = poll_resp.json()

            if "access_token" in poll_data:
                access_token = poll_data["access_token"]
                expires_at = int(time.time() * 1000) + 8 * 3600 * 1000  # 8 hours
                return OAuthCredentials(
                    refresh="",
                    access=access_token,
                    expires=expires_at,
                )

            error = poll_data.get("error", "")
            if error == "authorization_pending":
                continue
            elif error == "slow_down":
                interval += 5
                continue
            elif error in ("access_denied", "expired_token"):
                raise explained(RuntimeError(f"GitHub login failed: {error}"), f"GitHub 登录失败：{error}")
            else:
                # Unrecognized error / malformed body — don't busy-loop forever.
                raise explained(RuntimeError("GitHub login failed: malformed response"), "GitHub 登录失败：响应格式不正确")
        raise explained(TimeoutError("GitHub device-code login timed out — the code expired before approval."),
                        "GitHub 设备代码登录超时：代码在批准之前已过期。")


async def refresh_github_copilot_token(credentials: OAuthCredentials) -> OAuthCredentials:
    """Validate and refresh GitHub Copilot token expiry against GitHub API."""
    if not credentials.access:
        raise explained(RuntimeError("GitHub Copilot token is missing; please sign in again."), "没有 GitHub Copilot 令牌；请重新登录。")
    headers = {
        "Authorization": f"token {credentials.access}",
        "Accept": "application/json",
        "User-Agent": "OpenProgram",
    }
    now_ms = int(time.time() * 1000)
    expires_at = now_ms + 8 * 3600 * 1000
    async with safe_async_client("provider.oauth.fixed") as client:
        resp = await client.get(
            "https://api.github.com/copilot_internal/v2/token",
            headers=headers,
        )
        if resp.status_code in (401, 403):
            raise explained(RuntimeError("GitHub Copilot token is invalid or revoked; please sign in again."),
                            "GitHub Copilot 令牌无效或已被撤销；请重新登录。")
        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError:
                data = {}
            raw_exp = data.get("expires_at") if isinstance(data, dict) else None
            if isinstance(raw_exp, (int, float)) and raw_exp * 1000 > now_ms:
                expires_at = int(raw_exp * 1000)
        elif resp.status_code == 404 or resp.status_code >= 400:
            user_resp = await client.get(f"{_DEFAULT_BASE_URL}/user", headers=headers)
            if user_resp.status_code in (401, 403):
                raise explained(RuntimeError("GitHub Copilot token is invalid or revoked; please sign in again."),
                                "GitHub Copilot 令牌无效或已被撤销；请重新登录。")
            user_resp.raise_for_status()
    return OAuthCredentials(
        refresh=credentials.refresh,
        access=credentials.access,
        expires=expires_at,
    )


class _GitHubCopilotOAuthProvider:
    id = "github-copilot"
    name = "GitHub Copilot"
    uses_callback_server = False

    async def login(self, callbacks: OAuthLoginCallbacks) -> OAuthCredentials:
        return await login_github_copilot(callbacks)

    async def refresh_token(self, credentials: OAuthCredentials) -> OAuthCredentials:
        return await refresh_github_copilot_token(credentials)

    def get_api_key(self, credentials: OAuthCredentials) -> str:
        return credentials.access

    def modify_models(self, models, credentials):
        return models


github_copilot_oauth_provider = _GitHubCopilotOAuthProvider()
