"""Wave 19C Adversarial Security, Workspace Isolation and Postgres HA tests."""
from __future__ import annotations

import asyncio
import base64
import hashlib
from pathlib import Path
import types

from fastapi import FastAPI
import httpx
import pytest

from openprogram.extensions.mcp.elicitation import (
    elicitation_callback,
    get_elicitation_registry,
    reset_elicitation_registry,
)
from openprogram.interfaces.a2a import (
    A2AClient,
    A2AClientError,
    register_a2a_routes,
    reset_a2a_service,
    set_a2a_task_handler,
)
from openprogram.interfaces.a2a.protocol import validate_a2a_message
from openprogram.interfaces.mcp_server.http_transport import register_mcp_http_routes
from openprogram.interfaces.mcp_server.oauth21 import register_oauth21_routes
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import (
    request_usage_scope,
)
from openprogram.models.usage.context import usage_scope
from openprogram.state.protocols import oauth21 as _oauth_mod
from openprogram.state.protocols.a2a import reset_a2a_store
from openprogram.state.protocols.mcp_tasks import reset_mcp_task_store
from openprogram.state.protocols.oauth21 import get_oauth21_store, reset_oauth21_store
from tests.support.limited_callers import LimitedCallers, limited_authority


def _reset_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    reset_oauth21_store()
    reset_mcp_task_store()
    reset_a2a_store()
    reset_a2a_service()
    reset_elicitation_registry()


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def test_p0_4_5_6_7_and_p1_oauth21_mcp_elicitation_and_a2a_hardening(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _reset_env(monkeypatch, tmp_path)
    app = FastAPI()

    @app.middleware("http")
    async def _attach_usage(request, call_next):
        with request_usage_scope(request.scope):
            return await call_next(request)

    app.state.mcp_mgr = register_mcp_http_routes(app)
    register_oauth21_routes(app)
    register_a2a_routes(app)
    raw_owner = b"\x11" * 32
    auth_state = OwnerAuthState.from_raw_token(
        raw_owner,
        owner_principal_id="owner/install/fedcba9876543210",
        bind_host="127.0.0.1",
        port=18220,
        allowed_origins=(),
    )
    wrapped = LimitedCallers(app, OwnerAuthMiddleware(app, auth_state), {
        "a": limited_authority("admin", workspace_id="ws-a", name="a"),
        "b": limited_authority("admin", workspace_id="ws-b", name="b"),
    })
    owner_hdr = {"Authorization": f"Bearer {auth_state.token}"}
    hdr_a = {"Authorization": "Bearer a"}
    hdr_b = {"Authorization": "Bearer b"}

    async def _scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=wrapped),
            base_url="http://127.0.0.1:18220",
        ) as client:
            # P2-6: Unknown /.well-known/oauth-protected-resource subpath -> 404
            assert (await client.get("/.well-known/oauth-protected-resource/arbitrary/evil")).status_code == 404

            # DCR client registration
            dcr = await client.post(
                "/oauth/register",
                json={
                    "client_name": "SharedClient",
                    "redirect_uris": ["http://127.0.0.1:54322/cb"],
                    "token_endpoint_auth_method": "none",
                    "scope": "mcp:invoke",
                },
            )
            assert dcr.status_code == 201
            shared_cid = dcr.json()["client_id"]
            verifier = "pkce_verifier_secret_string_at_least_43_chars_long"
            challenge = _s256(verifier)

            # P0-7: GET /oauth/authorize returns consent challenge (never mints code or redirects!)
            get_authz = await client.get(
                "/oauth/authorize",
                headers={
                    "Cookie": f"{auth_state.cookie_name}={auth_state.cookie_value}",
                    "Origin": "http://127.0.0.1:18220",
                },
                params={
                    "response_type": "code",
                    "client_id": shared_cid,
                    "redirect_uri": "http://127.0.0.1:54322/cb",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "resource": "http://127.0.0.1:18220/v1/mcp",
                    "scope": "mcp:invoke",
                    "redirect": "true",
                },
            )
            assert get_authz.status_code == 200
            authz_doc = get_authz.json()
            assert authz_doc["consent_required"] is True
            assert "code" not in authz_doc
            consent_tok = authz_doc["consent_token"]

            # Cookie POST without consent_token is rejected; with consent_token succeeds ONCE and replay fails
            no_consent = await client.post(
                "/oauth/authorize",
                headers={
                    "Cookie": f"{auth_state.cookie_name}={auth_state.cookie_value}",
                    "Origin": "http://127.0.0.1:18220",
                },
                json={
                    "response_type": "code",
                    "client_id": shared_cid,
                    "redirect_uri": "http://127.0.0.1:54322/cb",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "resource": "http://127.0.0.1:18220/v1/mcp",
                    "scope": "mcp:invoke",
                },
            )
            assert no_consent.status_code == 400

            with_consent = await client.post(
                "/oauth/authorize",
                headers={
                    "Cookie": f"{auth_state.cookie_name}={auth_state.cookie_value}",
                    "Origin": "http://127.0.0.1:18220",
                },
                json={
                    "response_type": "code",
                    "client_id": shared_cid,
                    "redirect_uri": "http://127.0.0.1:54322/cb",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "resource": "http://127.0.0.1:18220/v1/mcp",
                    "scope": "mcp:invoke",
                    "consent_token": consent_tok,
                },
            )
            assert with_consent.status_code == 200
            assert "code" in with_consent.json()
            # Replay rejected
            assert (
                await client.post(
                    "/oauth/authorize",
                    headers={
                        "Cookie": f"{auth_state.cookie_name}={auth_state.cookie_value}",
                        "Origin": "http://127.0.0.1:18220",
                    },
                    json={
                        "response_type": "code",
                        "client_id": shared_cid,
                        "redirect_uri": "http://127.0.0.1:54322/cb",
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                        "resource": "http://127.0.0.1:18220/v1/mcp",
                        "scope": "mcp:invoke",
                        "consent_token": consent_tok,
                    },
                )
            ).status_code == 400

            # Requesting scope exceeding registered client scope returns 400
            over_scope = await client.post(
                "/oauth/authorize",
                headers=owner_hdr,
                json={
                    "response_type": "code",
                    "client_id": shared_cid,
                    "redirect_uri": "http://127.0.0.1:54322/cb",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "resource": "http://127.0.0.1:18220/v1/mcp",
                    "scope": "mcp:write",
                },
            )
            assert over_scope.status_code == 400

            # P0-5: Tenant A and Tenant B authorize SAME client_id -> isolated MCP sessions & tasks
            toks = []
            for h in (hdr_a, hdr_b):
                c_res = await client.post(
                    "/oauth/authorize",
                    headers=h,
                    json={
                        "response_type": "code",
                        "client_id": shared_cid,
                        "redirect_uri": "http://127.0.0.1:54322/cb",
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                        "resource": "http://127.0.0.1:18220/v1/mcp",
                        "scope": "mcp:invoke",
                    },
                )
                assert c_res.status_code == 200
                t_res = await client.post(
                    "/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": c_res.json()["code"],
                        "client_id": shared_cid,
                        "redirect_uri": "http://127.0.0.1:54322/cb",
                        "code_verifier": verifier,
                        "resource": "http://127.0.0.1:18220/v1/mcp",
                    },
                )
                assert t_res.status_code == 200
                toks.append(t_res.json()["access_token"])

            # P0-7: verify_access_token sets role="paired", never "admin"
            owner_tok_code = with_consent.json()["code"]
            owner_tok_res = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": owner_tok_code,
                    "client_id": shared_cid,
                    "redirect_uri": "http://127.0.0.1:54322/cb",
                    "code_verifier": verifier,
                    "resource": "http://127.0.0.1:18220/v1/mcp",
                },
            )
            verified_owner_oauth = get_oauth21_store().verify_access_token(
                owner_tok_res.json()["access_token"],
                expected_resource="http://127.0.0.1:18220/v1/mcp",
            )
            assert verified_owner_oauth is not None and verified_owner_oauth["role"] == "paired"

            oauth_hdr_a = {"Authorization": f"Bearer {toks[0]}"}
            oauth_hdr_b = {"Authorization": f"Bearer {toks[1]}"}
            init_a = await client.post("/v1/mcp", headers=oauth_hdr_a, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            init_b = await client.post("/v1/mcp", headers=oauth_hdr_b, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            sid_a = init_a.headers["Mcp-Session-Id"]
            sid_b = init_b.headers["Mcp-Session-Id"]
            # Tenant B cannot hijack Tenant A's MCP session even using the same OAuth client_id
            assert (
                await client.post(
                    "/v1/mcp",
                    headers={**oauth_hdr_b, "Mcp-Session-Id": sid_a},
                    json={"jsonrpc": "2.0", "id": 2, "method": "tasks/list"},
                )
            ).status_code == 403
            # Tenant A creates MCP task; Tenant B cannot read/list/cancel it
            create_task_r = await client.post(
                "/v1/mcp",
                headers={**oauth_hdr_a, "Mcp-Session-Id": sid_a},
                json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "tools_list", "arguments": {}, "task": {"ttl": 60000}}},
            )
            task_a_id = create_task_r.json()["result"]["task"]["taskId"]
            b_get = await client.post(
                "/v1/mcp",
                headers={**oauth_hdr_b, "Mcp-Session-Id": sid_b},
                json={"jsonrpc": "2.0", "id": 4, "method": "tasks/get", "params": {"taskId": task_a_id}},
            )
            assert b_get.json()["error"]["code"] == -32003

            # P1-3: DCR capacity overflow does NOT delete existing active clients
            monkeypatch.setattr(_oauth_mod, "MAX_REGISTERED_CLIENTS", 2)
            assert (await client.post("/oauth/register", json={"client_name": "Second", "redirect_uris": ["http://127.0.0.1:54323/cb"]})).status_code == 201
            over_dcr = await client.post("/oauth/register", json={"client_name": "Third", "redirect_uris": ["http://127.0.0.1:54324/cb"]})
            assert over_dcr.status_code == 429
            assert get_oauth21_store().get_client(shared_cid) is not None

            # P0-6: MCP Elicitation fail-closed when workspace_id=None + UsageContext capture
            reg = get_elicitation_registry()
            loop = asyncio.get_running_loop()
            fut_none = loop.create_future()
            rec_none = reg.create(mode="form", message="SecretOwnerPrompt", loop=loop, future=fut_none, workspace_id=None)
            assert (await client.get("/api/mcp/elicitations", headers=hdr_b)).json()["elicitations"] == []
            assert (
                await client.post(
                    f"/api/mcp/elicitations/{rec_none.elicitation_id}/respond",
                    headers=hdr_b,
                    json={"action": "accept", "content": {}},
                )
            ).status_code == 403
            with usage_scope(workspace_id="ws-a"):
                bg_cb = asyncio.create_task(
                    elicitation_callback(None, types.SimpleNamespace(message="ScopedWS", requestedSchema={"type": "object"}))
                )
                await asyncio.sleep(0)
                pending_a = reg.list_pending(workspace_id="ws-a")
                assert len(pending_a) == 1
                assert reg.list_pending(workspace_id="ws-b") == []
                reg.resolve(pending_a[0]["elicitation_id"], "decline", workspace_id="ws-a")
                await bg_cb

            # P0-4 & P1-8 & P1-9: A2A Push Config Hijack, Message Byte Cap, Resubscribe No-Hang & Concurrent Run Guard
            set_a2a_task_handler(lambda rec, _msg: f"done {rec.task_id}")
            t_a = (
                await client.post(
                    "/a2a",
                    headers=hdr_a,
                    json={"jsonrpc": "2.0", "id": "a1", "method": "message/send", "params": {"message": {"role": "user", "parts": [{"kind": "text", "text": "hello"}]}}},
                )
            ).json()["result"]["id"]
            t_b = (
                await client.post(
                    "/a2a",
                    headers=hdr_b,
                    json={"jsonrpc": "2.0", "id": "b1", "method": "message/send", "params": {"message": {"role": "user", "parts": [{"kind": "text", "text": "hello"}]}}},
                )
            ).json()["result"]["id"]

            set_a_cfg = await client.post(
                "/a2a",
                headers=hdr_a,
                json={
                    "jsonrpc": "2.0",
                    "id": "cfg1",
                    "method": "tasks/pushNotificationConfig/set",
                    "params": {
                        "taskId": t_a,
                        "pushNotificationConfig": {"id": "shared_cfg_1", "url": "https://example.com/hook-a", "token": "tok-a"},
                    },
                },
            )
            assert set_a_cfg.status_code == 200 and "result" in set_a_cfg.json()
            hijack_cfg = await client.post(
                "/a2a",
                headers=hdr_b,
                json={
                    "jsonrpc": "2.0",
                    "id": "cfg2",
                    "method": "tasks/pushNotificationConfig/set",
                    "params": {
                        "taskId": t_b,
                        "pushNotificationConfig": {"id": "shared_cfg_1", "url": "https://example.com/hook-b", "token": "tok-b"},
                    },
                },
            )
            assert hijack_cfg.json()["error"]["code"] == -32003
            list_a_cfg = await client.post(
                "/a2a",
                headers=hdr_a,
                json={"jsonrpc": "2.0", "id": "cfg3", "method": "tasks/pushNotificationConfig/list", "params": {"taskId": t_a}},
            )
            assert list_a_cfg.json()["result"][0]["url"] == "https://example.com/hook-a"

            # tasks/resubscribe on terminal task returns promptly without hanging
            resub = await client.post(
                "/a2a",
                headers=hdr_a,
                json={"jsonrpc": "2.0", "id": "resub1", "method": "tasks/resubscribe", "params": {"id": t_a}},
            )
            assert resub.status_code == 200 and "completed" in resub.text

            # Oversized data part rejected
            with pytest.raises(ValueError, match="256 KiB"):
                validate_a2a_message({"role": "user", "parts": [{"kind": "data", "data": {"blob": "x" * 300_000}}]})

            # P1-5: A2AClient rejects oversized card and malformed SSE JSON cleanly
            class _BadCardTransport(httpx.AsyncBaseTransport):
                async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                    if request.url.path.endswith("agent-card.json"):
                        return httpx.Response(200, content=b'{"name":"big","url":"http://127.0.0.1:18220","pad":"' + b"a" * 600_000 + b'"}')
                    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"data: {not-json}\n\n")

            bad_cli = A2AClient(transport=_BadCardTransport())
            with pytest.raises(A2AClientError, match="exceeded"):
                await bad_cli.discover_agent_card("http://127.0.0.1:18220", allow_private=True)
            with pytest.raises(A2AClientError, match="invalid A2A SSE JSON"):
                async for _ev in bad_cli.stream_message("http://127.0.0.1:18220/a2a", "hi", allow_private=True):
                    pass

            # Bool in historyLength rejected cleanly
            bad_hl = await client.post(
                "/a2a",
                headers=hdr_a,
                json={"jsonrpc": "2.0", "id": "hl1", "method": "tasks/get", "params": {"id": t_a, "historyLength": True}},
            )
            assert bad_hl.json()["error"]["code"] == -32602

    asyncio.run(_scenario())
