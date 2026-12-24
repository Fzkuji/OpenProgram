"""One sign-in to an MCP server that the MCP client and the worker's periodic renewal renew at the same time."""
from __future__ import annotations

import asyncio
import threading
import time
from urllib.parse import parse_qs

import httpx
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
import pytest

from openprogram.extensions.mcp.token_storage import (
    FileTokenStorage, PersistentOAuthProvider, refresh_expiring_mcp_token,
)

SERVER = "https://api.example.com/mcp"


@pytest.fixture()
def storage(tmp_path, monkeypatch) -> FileTokenStorage:
    """A sign-in whose access token has run out."""
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    stored = FileTokenStorage("srv")
    asyncio.run(stored.set_tokens(OAuthToken(access_token="stale", refresh_token="rt", expires_in=-10)))
    asyncio.run(stored.set_client_info(OAuthClientInformationFull(
        client_id="cid", redirect_uris=["http://127.0.0.1:43125/callback"])))
    stored.set_discovery({"auth_server_url": "https://auth.example.com", "oauth_metadata": {
        "issuer": "https://auth.example.com", "authorization_endpoint": "https://auth.example.com/authorize",
        "token_endpoint": "https://auth.example.com/oauth/token"}})
    return stored


def _provider(storage: FileTokenStorage) -> PersistentOAuthProvider:
    async def no_browser(*_args):
        raise AssertionError("a sign-in in the browser was started")

    return PersistentOAuthProvider(
        server_url=SERVER, storage=storage, redirect_handler=no_browser, callback_handler=no_browser,
        client_metadata=OAuthClientMetadata(redirect_uris=["http://127.0.0.1:43125/callback"]))


def test_two_renewals_at_once_use_the_refresh_token_once(storage):
    """The worker's periodic renewal and a request of the client: the server
    takes a refresh token once, and may end the sign-in when it comes again."""
    provider = _provider(storage)
    posted: list[str] = []
    under_way = threading.Event()

    def renewed(request: httpx.Request) -> httpx.Response:
        [token] = parse_qs(request.content.decode())["refresh_token"]
        posted.append(token)
        under_way.set()
        time.sleep(0.3)
        if posted.count(token) > 1:
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(200, json={"access_token": "fresh", "token_type": "Bearer",
                                         "expires_in": 3600, "refresh_token": "rt2"})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "auth.example.com":
            return renewed(request)
        return httpx.Response(200, json={"sent": request.headers.get("Authorization")})

    async def _run():
        periodic = asyncio.create_task(asyncio.to_thread(
            refresh_expiring_mcp_token, "srv", transport=httpx.MockTransport(renewed)))
        assert await asyncio.to_thread(under_way.wait, 10)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), auth=provider) as cx:
            answer = await cx.get(SERVER)
        return answer.json(), await periodic

    answer, periodic = asyncio.run(_run())
    assert posted == ["rt"]
    assert answer == {"sent": "Bearer fresh"} and periodic["refreshed"]


def test_a_cancelled_wait_for_the_renewal_lock_leaves_it_free(storage):
    async def _hold():
        async with storage.renewing():
            pass

    async def _run():
        async with storage.renewing():
            waiting = asyncio.create_task(_hold())
            await asyncio.sleep(0.1)
            waiting.cancel()
            await asyncio.wait([waiting])
        await asyncio.wait_for(_hold(), 5)

    asyncio.run(_run())
