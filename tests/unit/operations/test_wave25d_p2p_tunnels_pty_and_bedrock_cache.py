"""Wave 25D Tests: Serverless E2EE P2P Port Tunnels, P2P Interactive PTY Bridge & Bedrock toolConfig Caching."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest
from starlette.websockets import WebSocketDisconnect

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import reset_api_key_store
from openprogram.interfaces.server.routes.identity import mesh_fabric as _routes_mesh_fabric
from openprogram.models.providers.adapters.amazon_bedrock.amazon_bedrock import _convert_tool_config_bedrock
from openprogram.models.providers.types import Model, ModelCost, Tool
from openprogram.operations.mesh.approval_bridge import reset_mesh_approval_bridge
from openprogram.operations.mesh.coordinator import MeshCoordinator, reset_mesh_coordinator
from openprogram.operations.mesh.lan_discovery import reset_mesh_lan_discovery
from openprogram.operations.mesh.p2p_udp import P2PUDPTransport
from openprogram.operations.mesh.port_tunnel import get_mesh_port_tunnel_manager
from openprogram.operations.mesh.pty_bridge import get_mesh_pty_manager
from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel, build_local_mesh_relay_dispatch
from openprogram.operations.mesh.relay_tunnel import MeshRelayBroker
from openprogram.state.mesh_state import ALL_PEER_PERMISSIONS, MeshStateStore, reset_mesh_state_store


def _auth_state(port: int = 18100) -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=port,
        allowed_origins=frozenset({f"http://127.0.0.1:{port}"}),
    )


def _owner_headers(auth: OwnerAuthState, port: int = 18100) -> dict[str, str]:
    return {
        "Host": f"127.0.0.1:{port}",
        "Origin": f"http://127.0.0.1:{port}",
        "Authorization": f"Bearer {auth.token}",
    }


@pytest.fixture(autouse=True)
def _isolated_wave25d_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state))
    monkeypatch.setattr(paths, "get_state_dir", lambda: state)
    reset_mesh_lan_discovery()
    reset_mesh_coordinator()
    reset_mesh_state_store()
    reset_mesh_approval_bridge()
    reset_api_key_store()
    yield
    reset_mesh_lan_discovery()
    reset_mesh_coordinator()
    reset_mesh_state_store()
    reset_mesh_approval_bridge()
    reset_api_key_store()


def _setup_p2p_pair(tmp_path: Path, *, mesh_id: str, project_id: str = "proj-b"):
    st_a = MeshStateStore(db_path=tmp_path / f"{mesh_id}_a.db")
    st_b = MeshStateStore(db_path=tmp_path / f"{mesh_id}_b.db")
    nid_a = st_a.update_identity(display_name="Mac-Client", mesh_id=mesh_id).node_id
    nid_b = st_b.update_identity(display_name="Linux-Worker", mesh_id=mesh_id).node_id

    # Zero HTTP routes -> traffic MUST travel over E2EE P2P UDP
    st_a.upsert_peer(
        node_id=nid_b,
        mesh_id=mesh_id,
        display_name="Linux-Worker",
        routes=(),
        permissions=tuple(ALL_PEER_PERMISSIONS),
        status="online",
    )
    st_b.upsert_peer(
        node_id=nid_a,
        mesh_id=mesh_id,
        display_name="Mac-Client",
        routes=(),
        permissions=tuple(ALL_PEER_PERMISSIONS),
        status="online",
    )

    proj_dir = tmp_path / f"{mesh_id}_proj"
    proj_dir.mkdir(parents=True, exist_ok=True)
    st_b.upsert_projects(nid_b, [{"project_id": project_id, "name": "Demo", "workdir": str(proj_dir)}])

    coord_a = MeshCoordinator(store=st_a)
    coord_b = MeshCoordinator(store=st_b)
    rpc_a = MeshRelayRpcChannel(
        node_id=nid_a,
        mesh_id=mesh_id,
        broker=MeshRelayBroker(),
        store=st_a,
        local_dispatch=build_local_mesh_relay_dispatch(coord_a),
    )
    rpc_b = MeshRelayRpcChannel(
        node_id=nid_b,
        mesh_id=mesh_id,
        broker=MeshRelayBroker(),
        store=st_b,
        local_dispatch=build_local_mesh_relay_dispatch(coord_b),
    )
    coord_a.set_relay_rpc(rpc_a)
    coord_b.set_relay_rpc(rpc_b)
    p2p_a = P2PUDPTransport(rpc_a)
    p2p_b = P2PUDPTransport(rpc_b)
    rpc_a.attach_p2p_transport(p2p_a)
    rpc_b.attach_p2p_transport(p2p_b)
    return (st_a, st_b), (nid_a, nid_b), (coord_a, coord_b), (rpc_a, rpc_b), (p2p_a, p2p_b)


# ---------------------------------------------------------------------------
# 1. Serverless E2EE P2P Port-Tunnel Provision, Proxy & Ownership/Relay Guards
# ---------------------------------------------------------------------------


def test_wave25d_serverless_p2p_port_tunnel_provision_proxy_and_security(tmp_path: Path) -> None:
    """Port tunnels work end-to-end with zero peer HTTP routes over E2EE P2P UDP + security headers."""
    (st_a, st_b), (nid_a, nid_b), (coord_a, _coord_b), (rpc_a, _rpc_b), (p2p_a, p2p_b) = _setup_p2p_pair(
        tmp_path, mesh_id="mesh-tun"
    )
    # Add an unauthorized third peer C on B's store to verify tunnel ownership checks
    nid_c = "node-intruder-c"
    st_b.upsert_peer(
        node_id=nid_c,
        mesh_id="mesh-tun",
        display_name="Intruder",
        routes=(),
        permissions=tuple(ALL_PEER_PERMISSIONS),
        status="online",
    )

    seen_reqs: list[str] = []

    def _app_handler(request: httpx.Request) -> httpx.Response:
        seen_reqs.append(f"{request.method}:{request.url.path}:{request.url.query.decode()}")
        return httpx.Response(200, json={"served": "p2p-localhost", "q": dict(request.url.params)})

    mgr = get_mesh_port_tunnel_manager()
    mgr.register_test_transport(3456, httpx.MockTransport(_app_handler))

    app_a = FastAPI()
    _routes_mesh_fabric.register(app_a, coordinator=coord_a)
    auth_a = _auth_state(18100)
    hdrs_a = _owner_headers(auth_a, 18100)

    async def _run() -> None:
        pa = await p2p_a.start(host="127.0.0.1", port=0)
        pb = await p2p_b.start(host="127.0.0.1", port=0)
        try:
            p2p_a.register_peer_candidates(nid_b, [("127.0.0.1", pb)])
            p2p_b.register_peer_candidates(nid_a, [("127.0.0.1", pa)])
            assert await p2p_a.punch_peer(nid_b, timeout_s=2.0) is not None

            transport = httpx.ASGITransport(app=OwnerAuthMiddleware(app_a, auth_a))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18100") as cli:
                create_r = await cli.post(
                    "/api/mesh/tunnels",
                    json={"target_node_id": nid_b, "target_port": 3456, "ttl_s": 300},
                    headers=hdrs_a,
                )
                assert create_r.status_code == 201
                tun = create_r.json()["tunnel"]
                tid = tun["tunnel_id"]
                tok = tun["token"]
                assert st_b.get_port_tunnel(tid) is not None

                # Invalid token rejected
                bad_tok = await cli.get(
                    f"/api/mesh/tunnels/{tid}/proxy/hello",
                    headers={**hdrs_a, "X-Tunnel-Token": "wrong-token"},
                )
                assert bad_tok.status_code == 403

                # Proxied HTTP request travels over E2EE P2P UDP to B's 127.0.0.1:3456 mock transport
                ok_r = await cli.get(
                    f"/api/mesh/tunnels/{tid}/proxy/hello?x=42",
                    headers={**hdrs_a, "X-Tunnel-Token": tok},
                )
                assert ok_r.status_code == 200
                assert ok_r.json() == {"served": "p2p-localhost", "q": {"x": "42"}}
                assert ok_r.headers["x-content-type-options"] == "nosniff"
                assert ok_r.headers["x-frame-options"] == "DENY"
                assert ok_r.headers["content-security-policy"] == "sandbox"
                assert seen_reqs == ["GET:/hello:x=42"]

                # Transitive provisioning attempt via RPC must be rejected
                tr_status, _tr_body = await rpc_a.call_peer(
                    nid_b,
                    "POST",
                    "/api/mesh/tunnels",
                    {"target_node_id": "node-other", "target_port": 3456},
                    timeout_s=4.0,
                )
                assert tr_status == 403

                # Another peer C cannot close A's tunnel on B
                c_peer = st_b.get_peer(nid_c)
                assert c_peer is not None
                forbid_st, _forbid_body = await _rpc_b._local_dispatch(
                    c_peer, "DELETE", f"/api/mesh/tunnels/{tid}", None
                )
                assert forbid_st == 403

                # Owner node A closes tunnel cleanly & propagates close to B over P2P
                del_r = await cli.delete(f"/api/mesh/tunnels/{tid}", headers=hdrs_a)
                assert del_r.status_code == 200
                b_rec = st_b.get_port_tunnel(tid)
                assert b_rec is not None and b_rec["status"] == "closed"
        finally:
            mgr.register_test_transport(3456, None)
            await p2p_a.stop()
            await p2p_b.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Serverless E2EE P2P PTY Spawn, Live Stream Push, Input/Resize & ACL
# ---------------------------------------------------------------------------


def test_wave25d_serverless_p2p_pty_spawn_live_stream_input_resize_and_ownership(tmp_path: Path) -> None:
    """Spawn PTY over E2EE P2P UDP, receive live stdout frames pre-exit, send input/resize, enforce ACL."""
    (_st_a, st_b), (nid_a, nid_b), (coord_a, _coord_b), (rpc_a, _rpc_b), (p2p_a, p2p_b) = _setup_p2p_pair(
        tmp_path, mesh_id="mesh-pty"
    )
    st_b.upsert_peer(
        node_id="node-other-peer",
        mesh_id="mesh-pty",
        display_name="OtherPeer",
        routes=(),
        permissions=tuple(ALL_PEER_PERMISSIONS),
        status="online",
    )

    app_a = FastAPI()
    _routes_mesh_fabric.register(app_a, coordinator=coord_a)
    auth_a = _auth_state(18100)
    hdrs_a = _owner_headers(auth_a, 18100)
    pty_mgr = get_mesh_pty_manager()

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        pa = await p2p_a.start(host="127.0.0.1", port=0)
        pb = await p2p_b.start(host="127.0.0.1", port=0)
        pty_id = ""
        try:
            p2p_a.register_peer_candidates(nid_b, [("127.0.0.1", pb)])
            p2p_b.register_peer_candidates(nid_a, [("127.0.0.1", pa)])
            assert await p2p_a.punch_peer(nid_b, timeout_s=2.0) is not None

            transport = httpx.ASGITransport(app=OwnerAuthMiddleware(app_a, auth_a))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18100") as cli:
                sp = await cli.post(
                    f"/api/mesh/nodes/{nid_b}/pty",
                    json={"project_id": "proj-b", "command": ["/bin/sh"], "cols": 80, "rows": 24},
                    headers=hdrs_a,
                )
                assert sp.status_code == 201
                pty_id = sp.json()["pty"]["pty_id"]

            # Ownership enforcement: another peer cannot inject input, resize, or close A's PTY
            other_peer = st_b.get_peer("node-other-peer")
            assert other_peer is not None
            in_code, _ = await _rpc_b._local_dispatch(
                other_peer,
                "POST",
                f"/api/mesh/nodes/{nid_b}/pty/{pty_id}/input",
                {"data": "id\n"},
            )
            assert in_code == 403
            del_code, _ = await _rpc_b._local_dispatch(
                other_peer,
                "DELETE",
                f"/api/mesh/nodes/{nid_b}/pty/{pty_id}",
                None,
            )
            assert del_code == 403

            frames: list[dict[str, Any]] = []
            saw_marker = asyncio.Event()

            async def _on_frame(fr: dict[str, Any]) -> None:
                frames.append(fr)
                if "WAVE25D_P2P_OK" in str(fr.get("data_utf8") or ""):
                    saw_marker.set()

            stream_task = asyncio.create_task(
                rpc_a.call_peer_stream(
                    nid_b,
                    "POST",
                    f"/api/mesh/nodes/{nid_b}/pty/{pty_id}/stream",
                    {"idle_timeout_s": 8.0},
                    on_frame=_on_frame,
                    idle_timeout_s=10.0,
                )
            )
            deadline = loop.time() + 3.0
            while loop.time() < deadline:
                await asyncio.sleep(0)
                live = pty_mgr._sessions.get(pty_id)
                if live is not None and live.subscribers:
                    break

            r_resize = await rpc_a.call_peer(
                nid_b,
                "POST",
                f"/api/mesh/nodes/{nid_b}/pty/{pty_id}/resize",
                {"cols": 100, "rows": 30},
                timeout_s=4.0,
            )
            assert r_resize[0] == 200
            r_input = await rpc_a.call_peer(
                nid_b,
                "POST",
                f"/api/mesh/nodes/{nid_b}/pty/{pty_id}/input",
                {"data": "echo WAVE25D_P2P_OK\n"},
                timeout_s=4.0,
            )
            assert r_input[0] == 200
            await asyncio.wait_for(saw_marker.wait(), timeout=4.0)
            # Prove live frame streamed BEFORE PTY exited!
            assert not any(f.get("type") == "pty.closed" for f in frames)

            await rpc_a.call_peer(
                nid_b,
                "POST",
                f"/api/mesh/nodes/{nid_b}/pty/{pty_id}/input",
                {"data": "exit 0\n"},
                timeout_s=4.0,
            )
            fin_code, fin_body = await asyncio.wait_for(stream_task, timeout=5.0)
            assert fin_code == 200 and fin_body["streamed"] is True
            assert any(f.get("type") == "pty.closed" for f in frames)
        finally:
            if pty_id:
                await pty_mgr.close_session(pty_id, store=st_b)
            await p2p_a.stop()
            await p2p_b.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Remote WebSocket PTY Attach Bridge Over E2EE P2P UDP + Auth Guards
# ---------------------------------------------------------------------------


def test_wave25d_ws_mesh_pty_remote_bridge_over_p2p(tmp_path: Path) -> None:
    """ws_mesh_pty_attach for remote node_id bridges owner WS over E2EE P2P UDP and enforces WS auth."""
    (st_a, st_b), (nid_a, nid_b), (coord_a, _coord_b), (_rpc_a, _rpc_b), (p2p_a, p2p_b) = _setup_p2p_pair(
        tmp_path, mesh_id="mesh-wspty"
    )
    pty_mgr = get_mesh_pty_manager()
    pty_holder: dict[str, str] = {}

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        pa = await p2p_a.start(host="127.0.0.1", port=0)
        pb = await p2p_b.start(host="127.0.0.1", port=0)
        p2p_a.register_peer_candidates(nid_b, [("127.0.0.1", pb)])
        p2p_b.register_peer_candidates(nid_a, [("127.0.0.1", pa)])
        assert await p2p_a.punch_peer(nid_b, timeout_s=2.0) is not None
        try:
            yield
        finally:
            if pty_holder.get("id"):
                await pty_mgr.close_session(pty_holder["id"], store=st_b)
            await p2p_a.stop()
            await p2p_b.stop()

    app_a = FastAPI(lifespan=_lifespan)
    _routes_mesh_fabric.register(app_a, coordinator=coord_a)
    auth_a = _auth_state(18100)
    hdrs_a = _owner_headers(auth_a, 18100)

    with TestClient(OwnerAuthMiddleware(app_a, auth_a), base_url="http://127.0.0.1:18100") as cli:
        sp = cli.post(
            f"/api/mesh/nodes/{nid_b}/pty",
            json={"project_id": "proj-b", "command": ["/bin/sh"]},
            headers=hdrs_a,
        )
        assert sp.status_code == 201
        pty_id = sp.json()["pty"]["pty_id"]
        pty_holder["id"] = pty_id

        # Unauthenticated WS must be rejected
        with pytest.raises(WebSocketDisconnect):
            with cli.websocket_connect(
                f"/api/mesh/nodes/{nid_b}/pty/{pty_id}",
                headers={"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100"},
            ):
                pass

        # Authenticated owner WS bridges live over E2EE P2P UDP
        with cli.websocket_connect(f"/api/mesh/nodes/{nid_b}/pty/{pty_id}", headers=hdrs_a) as ws:
            ws.send_json({"type": "input", "data": "echo WS_BRIDGE_P2P_OK\n"})
            collected = ""
            for _ in range(25):
                ev = ws.receive_json()
                collected += str(ev.get("data_utf8") or "")
                if "WS_BRIDGE_P2P_OK" in collected:
                    break
            assert "WS_BRIDGE_P2P_OK" in collected
            ws.send_json({"type": "close"})

        # Revoked peer WS attach must be rejected (4403)
        st_a.revoke_peer(nid_b, reason="compromised")
        with pytest.raises(WebSocketDisconnect):
            with cli.websocket_connect(f"/api/mesh/nodes/{nid_b}/pty/{pty_id}", headers=hdrs_a):
                pass


# ---------------------------------------------------------------------------
# 4. Amazon Bedrock toolConfig Prompt-Cache Checkpoint
# ---------------------------------------------------------------------------


def test_wave25d_bedrock_tool_config_prompt_cache_checkpoint() -> None:
    """_convert_tool_config_bedrock appends cachePoint on Claude Bedrock models according to retention."""
    tools = [
        Tool(
            name="read_file",
            description="Read a file from disk",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        )
    ]
    claude_model = Model(
        id="anthropic.claude-sonnet-4-20250514-v1:0",
        name="Claude Sonnet 4",
        api="amazon-bedrock",
        provider="amazon-bedrock",
        base_url="",
        cost=ModelCost(input=3.0, output=15.0, cache_read=0.3, cache_write=3.75),
    )
    titan_model = Model(
        id="amazon.titan-text-express-v1",
        name="Titan Express",
        api="amazon-bedrock",
        provider="amazon-bedrock",
        base_url="",
    )

    cfg_short = _convert_tool_config_bedrock(tools, "auto", claude_model, cache_retention="short")
    assert cfg_short is not None
    assert cfg_short["tools"][-1] == {"cachePoint": {"type": "default"}}
    assert cfg_short["tools"][0]["toolSpec"]["name"] == "read_file"

    cfg_long = _convert_tool_config_bedrock(tools, "auto", claude_model, cache_retention="long")
    assert cfg_long is not None
    assert cfg_long["tools"][-1] == {"cachePoint": {"type": "default", "ttl": "ONE_HOUR"}}

    cfg_none = _convert_tool_config_bedrock(tools, "auto", claude_model, cache_retention="none")
    assert cfg_none is not None
    assert len(cfg_none["tools"]) == 1
    assert "cachePoint" not in cfg_none["tools"][-1]

    cfg_titan = _convert_tool_config_bedrock(tools, "auto", titan_model, cache_retention="short")
    assert cfg_titan is not None
    assert len(cfg_titan["tools"]) == 1
    assert "cachePoint" not in cfg_titan["tools"][-1]
