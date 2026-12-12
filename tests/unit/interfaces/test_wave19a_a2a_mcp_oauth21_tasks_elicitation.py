"""Wave 19A tests: A2A v0.3/v1.0, MCP 2025-11-25 OAuth 2.1, Tasks, Elicitation & Structured Outputs."""
from __future__ import annotations

import asyncio
import base64
import hashlib
from pathlib import Path
import types
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
import httpx
import pytest

from openprogram.extensions.mcp.elicitation import (
    elicitation_callback,
    get_elicitation_registry,
    register_elicitation_handler,
    reset_elicitation_registry,
)
from openprogram.interfaces.a2a import (
    A2AClient,
    A2AClientError,
    register_a2a_routes,
    reset_a2a_service,
    set_a2a_task_handler,
)
from openprogram.interfaces.mcp_server.http_transport import register_mcp_http_routes
from openprogram.interfaces.mcp_server.oauth21 import register_oauth21_routes
from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, request_usage_scope, reset_api_key_store
from openprogram.state.protocols.a2a import reset_a2a_store
from openprogram.state.safeguards.dlp import DLPPolicy, get_dlp_engine, reset_dlp_engine
from openprogram.state.protocols.mcp_tasks import reset_mcp_task_store
from openprogram.state.protocols.oauth21 import reset_oauth21_store

_OWNER_RAW = bytes.fromhex("cd" * 32)


def _reset_wave19a_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state_dir))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(state_dir))
    reset_oauth21_store()
    reset_mcp_task_store()
    reset_a2a_store()
    reset_a2a_service()
    reset_api_key_store()
    reset_dlp_engine()
    reset_elicitation_registry()


def _make_wave19a_app() -> tuple[FastAPI, OwnerAuthState, Any]:
    app = FastAPI()

    @app.middleware("http")
    async def _attach_usage(request, call_next):
        with request_usage_scope(request.scope):
            return await call_next(request)

    @app.get("/api/secrets/ping")
    async def _secrets_ping():
        return JSONResponse({"ok": True})

    mgr = register_mcp_http_routes(app)
    app.state.mcp_mgr = mgr
    register_oauth21_routes(app)
    register_a2a_routes(app)
    auth_state = OwnerAuthState.from_raw_token(
        _OWNER_RAW,
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18200,
        allowed_origins=(),
    )
    wrapped = OwnerAuthMiddleware(app, auth_state)
    return app, auth_state, wrapped


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def test_mcp_oauth21_dcr_pkce_rfc8707_audience_and_replay_protection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _reset_wave19a_state(monkeypatch, tmp_path)
    _app, auth_state, wrapped = _make_wave19a_app()
    owner_hdr = {"Authorization": f"Bearer {auth_state.token}"}
    keys = get_api_key_store()
    viewer_key, _ = keys.issue_key("viewer-key", workspace_id="ws-1", role="viewer")
    viewer_hdr = {"Authorization": f"Bearer {viewer_key}"}

    async def _scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=wrapped),
            base_url="http://127.0.0.1:18200",
        ) as client:
            # 1) Unauthenticated MCP POST triggers RFC 9728 WWW-Authenticate challenge
            unauth = await client.post("/v1/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            assert unauth.status_code == 401
            www_auth = unauth.headers.get("www-authenticate", "")
            assert 'resource_metadata="http://127.0.0.1:18200/.well-known/oauth-protected-resource/v1/mcp"' in www_auth

            # 2) Public RFC 9728 & RFC 8414 discovery
            prm = await client.get("/.well-known/oauth-protected-resource/v1/mcp")
            assert prm.status_code == 200
            assert prm.json()["resource"] == "http://127.0.0.1:18200/v1/mcp"
            asm = await client.get("/.well-known/oauth-authorization-server")
            assert asm.status_code == 200
            assert asm.json()["code_challenge_methods_supported"] == ["S256"]

            # 3) DCR rejects non-loopback http redirect_uri; accepts loopback http
            bad_dcr = await client.post(
                "/oauth/register",
                json={"client_name": "Evil", "redirect_uris": ["http://evil.example/cb"]},
            )
            assert bad_dcr.status_code == 400
            dcr = await client.post(
                "/oauth/register",
                json={
                    "client_name": "Good Client",
                    "redirect_uris": ["http://127.0.0.1:54321/callback"],
                    "token_endpoint_auth_method": "client_secret_post",
                    "scope": "mcp:invoke",
                },
            )
            assert dcr.status_code == 201
            client_id = dcr.json()["client_id"]
            client_secret = dcr.json()["client_secret"]

            # 4) /oauth/authorize requires auth + blocks plain PKCE + blocks scope escalation
            assert (await client.post("/oauth/authorize", json={"response_type": "code"})).status_code == 401
            verifier = "a_very_secure_pkce_verifier_string_with_length_over_43"
            challenge = _s256(verifier)
            esc = await client.post(
                "/oauth/authorize",
                headers=viewer_hdr,
                json={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": "http://127.0.0.1:54321/callback",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "resource": "http://127.0.0.1:18200/v1/mcp",
                    "scope": "mcp:invoke",
                },
            )
            assert esc.status_code == 403

            plain_rej = await client.post(
                "/oauth/authorize",
                headers=owner_hdr,
                json={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": "http://127.0.0.1:54321/callback",
                    "code_challenge": challenge,
                    "code_challenge_method": "plain",
                    "resource": "http://127.0.0.1:18200/v1/mcp",
                    "scope": "mcp:invoke",
                },
            )
            assert plain_rej.status_code == 400

            # 5) Owner authorizes code -> exchange -> RFC 8707 audience enforced
            authz = await client.post(
                "/oauth/authorize",
                headers=owner_hdr,
                json={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": "http://127.0.0.1:54321/callback",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "resource": "http://127.0.0.1:18200/v1/mcp",
                    "scope": "mcp:invoke",
                },
            )
            assert authz.status_code == 200
            code = authz.json()["code"]

            # Wrong PKCE verifier fails
            bad_tok = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "redirect_uri": "http://127.0.0.1:54321/callback",
                    "code_verifier": "wrong_verifier_string_that_is_at_least_43_chars_long",
                },
            )
            assert bad_tok.status_code == 400

            tok = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "redirect_uri": "http://127.0.0.1:54321/callback",
                    "code_verifier": verifier,
                    "resource": "http://127.0.0.1:18200/v1/mcp",
                },
            )
            assert tok.status_code == 200
            at1 = tok.json()["access_token"]
            rt1 = tok.json()["refresh_token"]
            assert at1.startswith("op_mcp_at_")

            # Access token works on /v1/mcp, REJECTED by RFC 8707 on /api/secrets/ping & /a2a
            mcp_hdr = {"Authorization": f"Bearer {at1}"}
            init_r = await client.post(
                "/v1/mcp",
                headers=mcp_hdr,
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            )
            assert init_r.status_code == 200
            assert init_r.json()["result"]["protocolVersion"] == "2025-11-25"
            assert (await client.get("/api/secrets/ping", headers=mcp_hdr)).status_code == 401
            assert (await client.get("/a2a/extended-card", headers=mcp_hdr)).status_code == 401

            # Refresh rotation mints rt2 & revokes rt1; replaying rt1 revokes entire family (at2 too!)
            ref = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": rt1,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
            assert ref.status_code == 200
            at2 = ref.json()["access_token"]
            assert (await client.post("/v1/mcp", headers={"Authorization": f"Bearer {at2}"}, json={"jsonrpc": "2.0", "id": 2, "method": "initialize"})).status_code == 200

            replay = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": rt1,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
            assert replay.status_code == 400
            # Entire token family revoked!
            assert (await client.post("/v1/mcp", headers={"Authorization": f"Bearer {at2}"}, json={"jsonrpc": "2.0", "id": 3, "method": "initialize"})).status_code == 401

    asyncio.run(_scenario())


def test_mcp_2025_11_25_tasks_structured_output_and_elicitation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _reset_wave19a_state(monkeypatch, tmp_path)
    app, auth_state, wrapped = _make_wave19a_app()
    owner_hdr = {"Authorization": f"Bearer {auth_state.token}"}
    keys = get_api_key_store()
    other_key, _ = keys.issue_key("other-mcp", workspace_id="ws-2", role="admin")
    other_hdr = {"Authorization": f"Bearer {other_key}"}

    async def _scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=wrapped),
            base_url="http://127.0.0.1:18200",
        ) as client:
            # 1) Version negotiation & outputSchema
            init_legacy = await client.post(
                "/v1/mcp",
                headers=owner_hdr,
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            )
            assert init_legacy.json()["result"]["protocolVersion"] == "2025-03-26"
            assert init_legacy.headers.get("mcp-protocol-version") == "2025-03-26"

            init_modern = await client.post(
                "/v1/mcp",
                headers=owner_hdr,
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            )
            sid = init_modern.headers["mcp-session-id"]
            assert init_modern.json()["result"]["protocolVersion"] == "2025-11-25"
            assert "tasks" in init_modern.json()["result"]["capabilities"]

            tools_r = await client.post(
                "/v1/mcp",
                headers={**owner_hdr, "Mcp-Session-Id": sid},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            tool_map = {t["name"]: t for t in tools_r.json()["result"]["tools"]}
            assert "outputSchema" in tool_map["sessions_list"]
            assert "annotations" in tool_map["sessions_list"]

            # 2) structuredContent alongside content
            tcall = await client.post(
                "/v1/mcp",
                headers={**owner_hdr, "Mcp-Session-Id": sid},
                json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "tools_list", "arguments": {}}},
            )
            assert tcall.status_code == 200
            res_body = tcall.json()["result"]
            assert isinstance(res_body["structuredContent"]["tools"], list)

            # 3) Durable Tasks lifecycle + cross-client isolation
            task_call = await client.post(
                "/v1/mcp",
                headers={**owner_hdr, "Mcp-Session-Id": sid},
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "tools_list", "arguments": {}, "task": {"ttl": 60000}},
                },
            )
            task_id = task_call.json()["result"]["task"]["taskId"]
            task_res = await client.post(
                "/v1/mcp",
                headers={**owner_hdr, "Mcp-Session-Id": sid},
                json={"jsonrpc": "2.0", "id": 5, "method": "tasks/result", "params": {"taskId": task_id}},
            )
            assert isinstance(task_res.json()["result"]["structuredContent"]["tools"], list)
            assert task_res.json()["result"]["_meta"]["io.modelcontextprotocol/related-task"]["taskId"] == task_id

            t_list = await client.post(
                "/v1/mcp",
                headers={**owner_hdr, "Mcp-Session-Id": sid},
                json={"jsonrpc": "2.0", "id": 6, "method": "tasks/list", "params": {}},
            )
            assert any(t["taskId"] == task_id for t in t_list.json()["result"]["tasks"])

            # Cross-client session init & tasks/get denied
            init_other = await client.post("/v1/mcp", headers=other_hdr, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            other_sid = init_other.headers["mcp-session-id"]
            cross_get = await client.post(
                "/v1/mcp",
                headers={**other_hdr, "Mcp-Session-Id": other_sid},
                json={"jsonrpc": "2.0", "id": 7, "method": "tasks/get", "params": {"taskId": task_id}},
            )
            assert cross_get.json()["error"]["code"] == -32003

            # 4) Server->Client elicitation/create over SSE + response validation
            sess_obj = await app.state.mcp_mgr.get(sid)
            assert sess_obj is not None
            elicit_task = asyncio.create_task(
                app.state.mcp_mgr.request_elicitation(
                    sid,
                    message="Provide project tag",
                    requested_schema={
                        "type": "object",
                        "properties": {"tag": {"type": "string"}},
                        "required": ["tag"],
                    },
                    timeout_s=5.0,
                )
            )
            seen_methods: list[str] = []
            note_payload: dict[str, Any] = {}
            for _ in range(4):
                note_tuple = await asyncio.wait_for(sess_obj.notifications.get(), timeout=2.0)
                cand = note_tuple[1]
                seen_methods.append(str(cand.get("method")))
                if cand.get("method") == "elicitation/create":
                    note_payload = cand
                    break
            assert "notifications/tasks/status" in seen_methods
            assert note_payload.get("method") == "elicitation/create"
            elicit_req_id = note_payload["id"]

            # Invalid schema rejected (400); valid accept resolves request_elicitation
            bad_resp = await client.post(
                "/v1/mcp",
                headers={**owner_hdr, "Mcp-Session-Id": sid},
                json={"jsonrpc": "2.0", "id": elicit_req_id, "result": {"action": "accept", "content": {}}},
            )
            assert bad_resp.status_code == 400
            good_resp = await client.post(
                "/v1/mcp",
                headers={**owner_hdr, "Mcp-Session-Id": sid},
                json={"jsonrpc": "2.0", "id": elicit_req_id, "result": {"action": "accept", "content": {"tag": "v19a"}}},
            )
            assert good_resp.status_code == 202
            elicit_out = await elicit_task
            assert elicit_out == {"action": "accept", "content": {"tag": "v19a"}}

        # 5) Client-side elicitation_callback (URL SSRF block + REST API resolve)
        unsafe_url_res = await elicitation_callback(
            None,
            types.SimpleNamespace(message="Auth", url="http://169.254.169.254/latest/meta-data/"),
        )
        assert unsafe_url_res.action == "decline"

        register_elicitation_handler(
            lambda mode, msg, schema, url: {"action": "accept", "content": {"confirm": True}}
        )
        form_res = await elicitation_callback(
            None,
            types.SimpleNamespace(
                message="Confirm?",
                requestedSchema={"type": "object", "properties": {"confirm": {"type": "boolean"}}, "required": ["confirm"]},
            ),
        )
        assert form_res.action == "accept" and form_res.content == {"confirm": True}
        register_elicitation_handler(None)

        # REST pending + resolve
        reg = get_elicitation_registry()
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        rec = reg.create(mode="form", message="Token?", requested_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}}, loop=loop, future=fut)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=wrapped),
            base_url="http://127.0.0.1:18200",
            headers=owner_hdr,
        ) as c2:
            lst = await c2.get("/api/mcp/elicitations")
            assert any(e["elicitation_id"] == rec.elicitation_id for e in lst.json()["elicitations"])
            r_post = await c2.post(
                f"/api/mcp/elicitations/{rec.elicitation_id}/respond",
                json={"action": "accept", "content": {"ok": True}},
            )
            assert r_post.status_code == 200
            assert await fut == {"action": "accept", "content": {"ok": True}}

    asyncio.run(_scenario())


def test_a2a_server_streaming_dlp_tenant_isolation_ssrf_and_sdk_v2_parity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _reset_wave19a_state(monkeypatch, tmp_path)
    _app, auth_state, wrapped = _make_wave19a_app()
    keys = get_api_key_store()
    key_a, _ = keys.issue_key("a2a-ws-a", workspace_id="ws-a", role="member")
    key_b, _ = keys.issue_key("a2a-ws-b", workspace_id="ws-b", role="member")
    hdr_a = {"Authorization": f"Bearer {key_a}"}
    hdr_b = {"Authorization": f"Bearer {key_b}"}

    async def _scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=wrapped),
            base_url="http://127.0.0.1:18200",
        ) as client:
            # 1) Public discovery works unauthenticated; extended card requires auth
            card = await client.get("/.well-known/agent-card.json")
            assert card.status_code == 200
            assert card.json()["capabilities"]["streaming"] is True
            assert (await client.get("/.well-known/agent.json")).status_code == 200
            assert (await client.get("/a2a/extended-card")).status_code == 401

            # 2) message/send + DLP redaction on outbound artifact
            get_dlp_engine().set_policy(
                DLPPolicy.from_dict({
                    "enabled": True,
                    "mode": "redact",
                    "custom_patterns": [["sk_secret", r"sk-proj-[A-Za-z0-9]{12,}"]],
                }),
                workspace_id="ws-a",
            )
            set_a2a_task_handler(lambda _rec, _msg: "Leak: sk-proj-1234567890abcdef1234")
            send_r = await client.post(
                "/a2a",
                headers=hdr_a,
                json={
                    "jsonrpc": "2.0",
                    "id": "1",
                    "method": "message/send",
                    "params": {"message": {"role": "user", "parts": [{"kind": "text", "text": "hello a2a"}]}},
                },
            )
            assert send_r.status_code == 200
            task_doc = send_r.json()["result"]
            assert task_doc["status"]["state"] == "completed"
            art_txt = task_doc["artifacts"][0]["parts"][0]["text"]
            assert "sk-proj-" not in art_txt
            tid_a = task_doc["id"]

            # 3) Cross-tenant isolation (ws-b cannot read/cancel ws-a task)
            cross_rpc = await client.post(
                "/a2a",
                headers=hdr_b,
                json={"jsonrpc": "2.0", "id": "2", "method": "tasks/get", "params": {"id": tid_a}},
            )
            assert cross_rpc.json()["error"]["code"] == -32003
            assert (await client.get(f"/api/a2a/tasks/{tid_a}", headers=hdr_b)).status_code == 403
            assert (await client.post(f"/api/a2a/tasks/{tid_a}/cancel", headers=hdr_b)).status_code == 403

            # 4) Push webhook SSRF rejection (169.254.169.254)
            ssrf_push = await client.post(
                "/a2a",
                headers=hdr_a,
                json={
                    "jsonrpc": "2.0",
                    "id": "3",
                    "method": "tasks/pushNotificationConfig/set",
                    "params": {
                        "taskId": tid_a,
                        "pushNotificationConfig": {"url": "http://169.254.169.254/hook"},
                    },
                },
            )
            assert ssrf_push.json()["error"]["code"] == -32602

            # 5) Outbound A2AClient against ASGI transport + SSRF rejection on discovery
            set_a2a_task_handler(lambda rec, _msg: f"clean reply {rec.task_id}")
            a2a_cli = A2AClient(transport=httpx.ASGITransport(app=wrapped))
            rem_card = await a2a_cli.discover_agent_card("http://127.0.0.1:18200", allow_private=True)
            assert rem_card["name"] == "OpenProgram Agent Platform"

            stream_events: list[dict[str, Any]] = []
            async for ev in a2a_cli.stream_message(
                "http://127.0.0.1:18200/a2a",
                "stream test",
                headers=hdr_a,
                allow_private=True,
            ):
                stream_events.append(ev)
            assert any(e.get("kind") == "artifact-update" for e in stream_events)
            assert any(e.get("kind") == "status-update" and e.get("final") is True for e in stream_events)

            with pytest.raises(A2AClientError, match="SSRF"):
                await a2a_cli.discover_agent_card("http://169.254.169.254", allow_private=False)

            # 6) SDK v2 async parity
            class _ASGIAdapter:
                def __init__(self, c: httpx.AsyncClient, hdrs: dict[str, str]) -> None:
                    self._c = c
                    self._hdrs = hdrs

                async def http(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
                    resp = await self._c.request(method, path, json=body, headers=self._hdrs)
                    if resp.status_code >= 400:
                        return {"error": resp.text, "status": resp.status_code}
                    return resp.json()

            sdk = AsyncOpenProgram(url="http://127.0.0.1:18200", token=auth_state.token)
            monkeypatch.setattr(sdk, "_connected", lambda: asyncio.sleep(0, result=_ASGIAdapter(client, hdr_a)))
            assert (await sdk.get_a2a_agent_card())["protocolVersion"] == "0.3.0"
            t_res = await sdk.send_a2a_message("hello via sdk")
            assert t_res["status"]["state"] == "completed"
            assert (await sdk.get_a2a_task(t_res["id"]))["id"] == t_res["id"]
            assert any(t["id"] == t_res["id"] for t in await sdk.list_a2a_tasks())
            assert await sdk.list_mcp_elicitations() == []

    asyncio.run(_scenario())

    # 7) Sync wrapper method existence & signature parity check
    for m in (
        "get_a2a_agent_card",
        "send_a2a_message",
        "get_a2a_task",
        "list_a2a_tasks",
        "cancel_a2a_task",
        "discover_remote_a2a_agent",
        "invoke_remote_a2a_agent",
        "list_mcp_elicitations",
        "respond_mcp_elicitation",
    ):
        assert callable(getattr(OpenProgram, m))
