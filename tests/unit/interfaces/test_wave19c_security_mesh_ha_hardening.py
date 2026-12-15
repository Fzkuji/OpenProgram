"""Wave 19C Adversarial Security, Multi-Tenant Isolation, Postgres HA & Mesh Hardening tests."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from pathlib import Path
import sqlite3
import types
from typing import Any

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
    get_api_key_store,
    request_usage_scope,
    reset_api_key_store,
)
from openprogram.interfaces.server.routes.identity import mesh as _routes_mesh
from openprogram.models.usage.context import usage_scope
from openprogram.operations.mesh.coordinator import MeshCoordinator, validate_mesh_route
from openprogram.state.protocols import oauth21 as _oauth_mod
from openprogram.state.protocols.a2a import reset_a2a_store
from openprogram.state.protocols.mcp_tasks import reset_mcp_task_store
from openprogram.state.mesh_state import MeshStateStore
from openprogram.state.protocols.oauth21 import get_oauth21_store, reset_oauth21_store


def _reset_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(tmp_path))
    reset_api_key_store()
    reset_oauth21_store()
    reset_mcp_task_store()
    reset_a2a_store()
    reset_a2a_service()
    reset_elicitation_registry()


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def _make_mesh_pair(tmp_path: Path):
    nodes_by_url: dict[str, tuple[MeshCoordinator, Any]] = {}

    def _build(name: str, port: int):
        store = MeshStateStore(db_path=tmp_path / f"{name}_mesh.sqlite")
        url = f"http://127.0.0.1:{port}"

        def _resolver(target: str):
            entry = nodes_by_url.get(target.rstrip("/"))
            return httpx.ASGITransport(app=entry[1]) if entry is not None else None

        coord = MeshCoordinator(store=store, transport_resolver=_resolver, local_routes_provider=lambda: [url])
        app = FastAPI()
        app.state.mesh_coordinator = coord

        @app.middleware("http")
        async def _usage(request, call_next):
            with request_usage_scope(request.scope):
                return await call_next(request)

        _routes_mesh.register(app, coordinator=coord)
        raw = bytes.fromhex((f"{port:04x}" * 16)[:64])
        auth_state = OwnerAuthState.from_raw_token(
            raw,
            owner_principal_id=f"owner/install/{port:016x}",
            bind_host="127.0.0.1",
            port=port,
            allowed_origins=(),
        )
        wrapped = OwnerAuthMiddleware(app, auth_state, mesh_store=store)
        nodes_by_url[url] = (coord, wrapped)
        return store, coord, wrapped, auth_state, url

    return _build("a", 18211), _build("b", 18212)


def test_p0_1_2_3_mesh_peer_privilege_isolation_anti_spoofing_ssrf_and_encryption(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _reset_env(monkeypatch, tmp_path)
    (st_a, coord_a, app_a, auth_a, url_a), (st_b, coord_b, _app_b, auth_b, url_b) = _make_mesh_pair(tmp_path)
    owner_hdr_a = {"Authorization": f"Bearer {auth_a.token}"}
    owner_hdr_b = {"Authorization": f"Bearer {auth_b.token}"}
    keys = get_api_key_store()
    member_key, _ = keys.issue_key("member-ws", workspace_id="default", role="member")
    member_hdr = {"Authorization": f"Bearer {member_key}"}

    # Verify outbound_token is encrypted at rest in SQLite & PostgreSQL-portable CASE WHEN is used
    mesh_state_src = Path("openprogram/state/mesh_state.py").read_text(encoding="utf-8")
    assert "MAX(mesh_sessions.message_count" not in mesh_state_src
    assert "WHEN excluded.message_count > mesh_sessions.message_count" in mesh_state_src

    async def _scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_a),
            base_url=url_a,
        ) as cli_a:
            # Publish local project & session on Node A
            assert (
                await cli_a.post(
                    "/api/mesh/projects/publish",
                    headers=owner_hdr_a,
                    json={"project_id": "proj-local", "name": "LocalProject"},
                )
            ).status_code == 200
            assert (
                await cli_a.post(
                    "/api/mesh/sessions/publish",
                    headers=owner_hdr_a,
                    json={"session_id": "sess-local", "project_id": "proj-local", "title": "LocalSecret"},
                )
            ).status_code == 200

            # Pair B with A using read_projects-only permissions
            pr = await cli_a.post(
                "/api/mesh/pairings",
                headers=owner_hdr_a,
                json={"permissions": ["read_projects"]},
            )
            assert pr.status_code == 200
            code = pr.json()["code"]
            await coord_b.join_remote(url_a, code)

            # Check P0-3: stored outbound_token in raw SQLite DB is encrypted (encv1:) and not plaintext opm1.
            with sqlite3.connect(st_a.db_path) as conn:
                raw_out = conn.execute("SELECT outbound_token FROM mesh_peers WHERE node_id = ?", (st_b.get_identity().node_id,)).fetchone()[0]
            assert isinstance(raw_out, str) and raw_out.startswith("encv1:")
            assert "opm1." not in raw_out

            # Peer B's outbound token to A
            peer_a_on_b = st_b.get_peer(st_a.get_identity().node_id)
            assert peer_a_on_b is not None and peer_a_on_b.outbound_token
            peer_b_hdr = {"Authorization": f"Bearer {peer_a_on_b.outbound_token}"}

            # P0-1: Member API key and mesh_peer CANNOT call operator-only routes
            for hdr in (peer_b_hdr, member_hdr):
                assert (await cli_a.post("/api/mesh/pairings", headers=hdr, json={})).status_code == 403
                assert (await cli_a.post("/api/mesh/join", headers=hdr, json={"remote_url": url_b, "code": "x"})).status_code == 403
                assert (await cli_a.delete(f"/api/mesh/peers/{st_b.get_identity().node_id}", headers=hdr)).status_code == 403
                assert (
                    await cli_a.patch(
                        f"/api/mesh/peers/{st_b.get_identity().node_id}/permissions",
                        headers=hdr,
                        json={"permissions": ["read_projects", "remote_exec", "revoke_peers"]},
                    )
                ).status_code == 403
                assert (
                    await cli_a.post(
                        "/api/mesh/projects/publish",
                        headers=hdr,
                        json={"project_id": "proj-local", "deleted": True},
                    )
                ).status_code == 403
                assert (
                    await cli_a.post(
                        "/api/mesh/sessions/publish",
                        headers=hdr,
                        json={"session_id": "sess-local", "deleted": True},
                    )
                ).status_code == 403
                assert (await cli_a.post("/api/mesh/sync/trigger", headers=hdr)).status_code == 403
                assert (await cli_a.post("/api/mesh/outbox/flush", headers=hdr)).status_code == 403

            # Peer B also lacks send_messages, sync_memory, revoke_peers, transitive_introduce
            assert (
                await cli_a.post(
                    "/api/mesh/messages",
                    headers=peer_b_hdr,
                    json={"session_id": "sess-local", "content": "hi"},
                )
            ).status_code == 403
            assert (await cli_a.get("/api/mesh/state", headers=peer_b_hdr)).status_code == 403
            assert (await cli_a.put("/api/mesh/state/ns/k", headers=peer_b_hdr, json={"value": 1})).status_code == 403
            assert (
                await cli_a.post(
                    "/api/mesh/revocations",
                    headers=peer_b_hdr,
                    json={"node_id": st_a.get_identity().node_id, "lamport_ts": 1},
                )
            ).status_code == 403

            # Upgrade Peer B to full DEFAULT_PEER_PERMISSIONS, verify P0-2 anti-spoofing + CRLF SSE sanitization
            assert (
                await cli_a.patch(
                    f"/api/mesh/peers/{st_b.get_identity().node_id}/permissions",
                    headers=owner_hdr_a,
                    json={"permissions": ["read_projects", "send_messages", "sync_memory", "revoke_peers", "transitive_introduce"]},
                )
            ).status_code == 200

            # Peer B CANNOT self-revoke Node A
            self_rev = await cli_a.post(
                "/api/mesh/revocations",
                headers=peer_b_hdr,
                json={"node_id": st_a.get_identity().node_id, "lamport_ts": 5},
            )
            assert self_rev.status_code == 400
            assert not st_a.is_revoked(st_a.get_identity().node_id)

            # Peer B CANNOT delete/overwrite Node A's local session or freeze CRDT clock via sync/events
            node_a_id = st_a.get_identity().node_id
            await cli_a.post(
                "/api/mesh/sync/delta",
                headers=peer_b_hdr,
                json={
                    "source_node_id": st_b.get_identity().node_id,
                    "lamport_clock": 1,
                    "sessions": [{"session_id": "sess-local", "owner_node_id": node_a_id, "deleted": True, "updated_at": 9e12}],
                    "projects": [{"project_id": "proj-local", "owner_node_id": node_a_id, "deleted": True, "updated_at": 9e12}],
                },
            )
            assert any(s["session_id"] == "sess-local" for s in st_a.list_unified_sessions())
            assert any(p["project_id"] == "proj-local" for p in st_a.list_unified_projects())

            spoof_crdt = await cli_a.post(
                "/api/mesh/events/ingest",
                headers=peer_b_hdr,
                json={
                    "type": "mesh.crdt_updated",
                    "entry": {"namespace": "x", "key": "k", "value": "pwn", "lamport_ts": 2**62, "origin_node_id": st_b.get_identity().node_id},
                },
            )
            assert spoof_crdt.status_code == 400

            # CRLF SSE injection sanitized
            await cli_a.post(
                "/api/mesh/events/ingest",
                headers=peer_b_hdr,
                json={"type": "mesh.custom\r\ndata: injected", "msg": "hi"},
            )
            sse_resp = await cli_a.get("/api/mesh/events?once=true", headers=owner_hdr_a)
            assert "\ndata: injected" not in sse_resp.text

            # P0-3 SSRF & transitive mesh_id protection
            for bad_route in (
                "http://169.254.169.254",
                "http://metadata.google.internal",
                "http://user:pass@127.0.0.1:18212",
                "http://127.0.0.1:18212/evil?q=1",
            ):
                with pytest.raises(Exception):
                    validate_mesh_route(bad_route)
                jr = await cli_a.post("/api/mesh/join", headers=owner_hdr_a, json={"remote_url": bad_route, "code": "x"})
                assert jr.status_code == 400

            # Transitive introduction must NOT allow overwriting local mesh_id
            orig_mesh_id = st_a.get_identity().mesh_id
            res_doc, st_code, err_m = await coord_a.handle_peer_introduction(
                introducer_peer=st_a.get_peer(st_b.get_identity().node_id),  # type: ignore[arg-type]
                payload={
                    "target_node_id": node_a_id,
                    "new_node_id": "node_fake",
                    "new_routes": ["http://169.254.169.254"],
                    "new_code": "bad",
                },
            )
            assert res_doc is None and st_code == 400 and "invalid" in (err_m or "").lower()
            assert st_a.get_identity().mesh_id == orig_mesh_id

            # P1-1 / P1-2: upsert_peer preserves custom permissions when permissions=None
            st_a.update_peer_permissions(st_b.get_identity().node_id, ["read_projects"])
            st_a.upsert_peer(
                node_id=st_b.get_identity().node_id,
                mesh_id=orig_mesh_id,
                display_name="Computer-B-Updated",
                routes=[url_b],
            )
            assert st_a.get_peer(st_b.get_identity().node_id).permissions == ("read_projects",)  # type: ignore[union-attr]

            # P1-8: >500 message delta pagination does not lose messages
            for i in range(515):
                st_b.record_message(
                    f"bulk_{i}",
                    session_id="sess-bulk",
                    owner_node_id=st_b.get_identity().node_id,
                    origin_node_id=st_b.get_identity().node_id,
                    role="user",
                    content=f"msg-{i}",
                    status="delivered",
                )
            st_a.update_peer_permissions(st_b.get_identity().node_id, ["read_projects", "send_messages", "sync_memory"])
            # B serves its messages only to a peer it lets send messages (read_projects alone gets none).
            st_b.update_peer_permissions(st_a.get_identity().node_id, ["read_projects", "send_messages", "sync_memory"])
            await coord_a.sync_with_peer(st_b.get_identity().node_id)
            assert len(st_a.list_messages("sess-bulk", limit=600)) == 500  # list_messages caps at 500
            # Verify specific last message synced beyond 500
            assert st_a.get_message("bulk_514") is not None

            # Verify bad int input returns 400 instead of 500
            assert (
                await cli_a.post("/api/mesh/search", headers=owner_hdr_a, json={"query": "msg", "limit": True})
            ).status_code == 400

    asyncio.run(_scenario())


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
    wrapped = OwnerAuthMiddleware(app, auth_state)
    owner_hdr = {"Authorization": f"Bearer {auth_state.token}"}
    keys = get_api_key_store()
    key_a, _ = keys.issue_key("ws-a-admin", workspace_id="ws-a", role="admin")
    key_b, _ = keys.issue_key("ws-b-admin", workspace_id="ws-b", role="admin")
    hdr_a = {"Authorization": f"Bearer {key_a}"}
    hdr_b = {"Authorization": f"Bearer {key_b}"}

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
