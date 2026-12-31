"""MCP over HTTP, and the refresh of tokens that are about to run out."""
from __future__ import annotations

import asyncio
from pathlib import Path
import time

from fastapi import FastAPI
import httpx
import pytest
from starlette.testclient import TestClient

from openprogram.extensions.mcp.token_storage import (
    FileTokenStorage,
    refresh_all_expiring_mcp_tokens,
)
from openprogram.interfaces.mcp_server.http_transport import register_mcp_http_routes
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from tests.component.operations.limited_sign_in import limited_sign_in  # noqa: F401


def _setup_state_env(monkeypatch, tmp_path: Path) -> Path:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state_dir))
    return state_dir


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=frozenset({"http://127.0.0.1:18100"}),
    )


def test_mcp_over_http_belongs_to_the_client_that_began_it(monkeypatch, tmp_path: Path, limited_sign_in):  # noqa: F811
    _setup_state_env(monkeypatch, tmp_path)
    app = FastAPI()
    mgr = register_mcp_http_routes(app)
    try:
        own = limited_sign_in("mcp:invoke", workspace_id="ws_mcp_1")
        other = limited_sign_in("mcp:invoke", workspace_id="ws_mcp_2")
        client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

        # Unauthenticated rejected
        unauth = client.post("/v1/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert unauth.status_code == 401
        assert client.post("/api/mcp/http", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}).status_code == 401
        # Legacy /mcp is protected as a WebUI route by OwnerAuthMiddleware (403 for a limited caller) and not mounted in http_transport (404 directly)
        assert client.post(
            "/mcp",
            headers=own,
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        ).status_code == 403
        assert TestClient(app).post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}).status_code == 404

        # Initialize returns Mcp-Session-Id + protocolVersion
        init_resp = client.post(
            "/v1/mcp",
            headers=own,
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        assert init_resp.status_code == 200
        sid = init_resp.headers["mcp-session-id"]
        assert len(sid) >= 32
        assert init_resp.json()["result"]["protocolVersion"] == "2025-11-25"

        # Alternate /api/mcp/http alias honors same session & ownership enforcement
        other_post = client.post(
            "/api/mcp/http",
            headers={**other, "Mcp-Session-Id": sid},
            json={"jsonrpc": "2.0", "id": 99, "method": "ping"},
        )
        assert other_post.status_code == 403
        assert (
            client.get(
                "/v1/mcp?once=1",
                headers={**other, "Mcp-Session-Id": sid},
            ).status_code
            == 403
        )
        assert (
            client.delete(
                "/v1/mcp",
                headers={**other, "Mcp-Session-Id": sid},
            ).status_code
            == 403
        )

        # Notification returns 202 Accepted
        note_resp = client.post(
            "/v1/mcp",
            headers={**own, "Mcp-Session-Id": sid},
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert note_resp.status_code == 202

        # tools/list as SSE when Accept prefers text/event-stream
        sse_resp = client.post(
            "/v1/mcp",
            headers={
                **own,
                "Mcp-Session-Id": sid,
                "Accept": "text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert sse_resp.status_code == 200
        assert "text/event-stream" in sse_resp.headers["content-type"]
        assert "event: message" in sse_resp.text
        assert "tools_list" in sse_resp.text

        # GET /v1/mcp?once=1 SSE notification channel
        get_sse = client.get(
            "/v1/mcp?once=1",
            headers={**own, "Mcp-Session-Id": sid},
        )
        assert get_sse.status_code == 200
        assert "event: ready" in get_sse.text

        # tools/call tools_list over JSON; runtime tool_call denied without wildcard scope
        call_resp = client.post(
            "/api/mcp/http",
            headers={**own, "Mcp-Session-Id": sid},
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "tools_list", "arguments": {}}},
        )
        assert call_resp.status_code == 200
        assert call_resp.json()["result"]["isError"] is False

        denied_runtime = client.post(
            "/v1/mcp",
            headers={**own, "Mcp-Session-Id": sid},
            json={
                "jsonrpc": "2.0",
                "id": 30,
                "method": "tools/call",
                "params": {"name": "tool_call", "arguments": {"name": "bash", "arguments": {}}},
            },
        )
        assert denied_runtime.status_code == 200
        assert denied_runtime.json()["error"]["code"] == -32003

        # DELETE /v1/mcp tears down session cleanly
        del_resp = client.delete(
            "/v1/mcp",
            headers={**own, "Mcp-Session-Id": sid},
        )
        assert del_resp.status_code == 200
        assert del_resp.json()["closed"] is True
        after_del = client.post(
            "/v1/mcp",
            headers={**own, "Mcp-Session-Id": sid},
            json={"jsonrpc": "2.0", "id": 4, "method": "ping"},
        )
        assert after_del.status_code == 404
    finally:
        asyncio.run(mgr.aclose_all())


def test_a_token_that_runs_out_soon_is_refreshed_once_and_keeps_its_refresh_token(monkeypatch, tmp_path: Path):
    _setup_state_env(monkeypatch, tmp_path)
    expiring = FileTokenStorage("expiring_srv")
    fresh = FileTokenStorage("fresh_srv")
    now_ts = time.time()

    async def _seed_tokens():
        await expiring.set_tokens(
            OAuthToken(access_token="old_acc", token_type="Bearer", expires_in=60, refresh_token="keep_rt_1")
        )
        await expiring.set_client_info(
            OAuthClientInformationFull(
                client_id="cid_1",
                client_secret="csec_1",
                redirect_uris=["http://127.0.0.1:9999/callback"],
            )
        )
        expiring.set_discovery({"oauth_metadata": {"token_endpoint": "https://auth.example.com/oauth/token"}})

        await fresh.set_tokens(
            OAuthToken(access_token="fresh_acc", token_type="Bearer", expires_in=3600, refresh_token="rt_fresh")
        )
        fresh.set_discovery({"oauth_metadata": {"token_endpoint": "https://auth.example.com/oauth/token"}})

    asyncio.run(_seed_tokens())

    refresh_calls: list[str] = []

    def _oauth_handler(request: httpx.Request) -> httpx.Response:
        refresh_calls.append(request.content.decode("utf-8"))
        # Omit refresh_token to verify RFC 6749 §6 preservation of keep_rt_1
        return httpx.Response(200, json={"access_token": "new_acc_2", "token_type": "Bearer", "expires_in": 3600})

    assert expiring.needs_proactive_refresh(margin_s=300.0, now=now_ts) is True
    assert fresh.needs_proactive_refresh(margin_s=300.0, now=now_ts) is False

    res = refresh_all_expiring_mcp_tokens(
        margin_s=300.0,
        transport=httpx.MockTransport(_oauth_handler),
        now=now_ts,
    )
    assert res["checked"] == 2
    assert res["refreshed"] == 1
    assert len(refresh_calls) == 1
    assert "refresh_token=keep_rt_1" in refresh_calls[0]

    updated_tok = asyncio.run(expiring.get_tokens())
    assert updated_tok is not None
    assert updated_tok.access_token == "new_acc_2"
    assert updated_tok.refresh_token == "keep_rt_1"

    # expiring_srv now has expires_in=3600, so 0 refreshed and no duplicate HTTP call!
    again = refresh_all_expiring_mcp_tokens(
        margin_s=300.0,
        transport=httpx.MockTransport(_oauth_handler),
        now=now_ts,
    )
    assert again["refreshed"] == 0
    assert len(refresh_calls) == 1


def test_a_token_is_not_refreshed_at_an_address_of_the_cloud_host(monkeypatch, tmp_path: Path):
    from openprogram.extensions.mcp.token_storage import refresh_expiring_mcp_token
    from openprogram.host.security.url_policy import URLPolicyError

    _setup_state_env(monkeypatch, tmp_path)
    ssrf_store = FileTokenStorage("ssrf_srv")

    async def _seed_ssrf():
        await ssrf_store.set_tokens(
            OAuthToken(access_token="acc", token_type="Bearer", expires_in=30, refresh_token="rt_ssrf")
        )
        await ssrf_store.set_client_info(
            OAuthClientInformationFull(
                client_id="cid_s",
                redirect_uris=["http://127.0.0.1:9999/callback"],
            )
        )
        ssrf_store.set_discovery({"oauth_metadata": {"token_endpoint": "http://169.254.169.254/latest/meta-data"}})

    asyncio.run(_seed_ssrf())
    with pytest.raises(URLPolicyError):
        refresh_expiring_mcp_token("ssrf_srv", margin_s=300.0, transport=None)
