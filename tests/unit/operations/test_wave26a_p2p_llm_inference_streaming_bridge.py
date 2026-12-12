"""Wave 26A Tests: Serverless E2EE P2P GPU/LLM Inference Streaming Bridge & Pool Integration."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI
import httpx
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import reset_api_key_store
from openprogram.interfaces.server.routes.identity import mesh_compute as _routes_mesh_compute
from openprogram.models.auth.tenant_resolver import select_tenant_deployment
from openprogram.operations.mesh.approval_bridge import reset_mesh_approval_bridge
from openprogram.operations.mesh.coordinator import MeshCoordinator, reset_mesh_coordinator
from openprogram.operations.mesh.lan_discovery import reset_mesh_lan_discovery
from openprogram.operations.mesh.llm_mesh_bridge import (
    MeshInferencePoolBridge,
    register_mesh_inference_test_transport,
    reset_mesh_inference_bridge,
)
from openprogram.operations.mesh.p2p_udp import P2PUDPTransport
from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel, build_local_mesh_relay_dispatch
from openprogram.operations.mesh.relay_tunnel import MeshRelayBroker
from openprogram.state.mesh_state import MeshStateStore, register_mesh_store, reset_mesh_state_store
from openprogram.state.provider_pools import get_tenant_provider_pool_store, reset_tenant_provider_pool_store
from openprogram.state.secrets.vault import reset_secret_vault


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
def _isolated_wave26a_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state))
    monkeypatch.setattr(paths, "get_state_dir", lambda: state)
    register_mesh_inference_test_transport(None)
    reset_mesh_inference_bridge()
    reset_mesh_lan_discovery()
    reset_mesh_coordinator()
    reset_mesh_state_store()
    reset_mesh_approval_bridge()
    reset_tenant_provider_pool_store()
    reset_secret_vault()
    reset_api_key_store()
    yield
    register_mesh_inference_test_transport(None)
    reset_mesh_inference_bridge()
    reset_mesh_lan_discovery()
    reset_mesh_coordinator()
    reset_mesh_state_store()
    reset_mesh_approval_bridge()
    reset_tenant_provider_pool_store()
    reset_secret_vault()
    reset_api_key_store()


def _setup_p2p_gpu_pair(tmp_path: Path, *, mesh_id: str, peer_perms: tuple[str, ...] = ("inference_host", "read_projects")):
    st_a = MeshStateStore(db_path=tmp_path / f"{mesh_id}_a.db")
    st_b = MeshStateStore(db_path=tmp_path / f"{mesh_id}_b.db")
    nid_a = st_a.update_identity(display_name="MacBook", mesh_id=mesh_id).node_id
    nid_b = st_b.update_identity(display_name="GPU-Rig", mesh_id=mesh_id).node_id

    tok_b_out = f"opm1.{nid_b}.gpu_secret_token_0123456789abcdef"
    st_a.upsert_peer(
        node_id=nid_b,
        mesh_id=mesh_id,
        display_name="GPU-Rig",
        routes=(),
        outbound_token=tok_b_out,
        permissions=peer_perms,
        status="online",
    )
    st_b.upsert_peer(
        node_id=nid_a,
        mesh_id=mesh_id,
        display_name="MacBook",
        routes=(),
        inbound_token=tok_b_out,
        permissions=peer_perms,
        status="online",
    )

    llm_models = [
        {
            "backend": "ollama",
            "model": "qwen2.5-coder:32b",
            "base_url": "http://127.0.0.1:11434",
            "context_len": 32768,
            "quantized": True,
        }
    ]
    tele_doc = {
        "os": "linux",
        "gpu_name": "RTX-5090",
        "gpu_vram_gb": 32.0,
        "local_llm_models": llm_models,
    }
    st_b.upsert_node_telemetry(nid_b, tele_doc)
    st_a.upsert_node_telemetry(nid_b, tele_doc)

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
    return (st_a, st_b), (nid_a, nid_b), (coord_a, coord_b), (p2p_a, p2p_b), tok_b_out


# ---------------------------------------------------------------------------
# 1. Serverless P2P GPU Discovery, Pool Sync & Tenant Resolver
# ---------------------------------------------------------------------------


def test_wave26a_serverless_p2p_llm_discovery_pool_sync_and_tenant_resolver(tmp_path: Path) -> None:
    """Peers with routes=() resolve via loopback P2P bridge URLs and pass tenant_resolver validation."""
    (st_a, _st_b), (_nid_a, nid_b), _coords, _p2ps, tok_b_out = _setup_p2p_gpu_pair(tmp_path, mesh_id="mesh-llm-disc")
    register_mesh_store(st_a)

    bridge = MeshInferencePoolBridge(store=st_a)
    # Without local_bridge_origin, serverless P2P peer without HTTP routes is skipped safely
    assert bridge.list_inference_nodes() == []

    # With loopback bridge origin, peer B resolves cleanly to local P2P bridge path
    nodes = bridge.list_inference_nodes(local_bridge_origin="http://127.0.0.1:18100")
    assert len(nodes) == 1
    assert nodes[0]["node_id"] == nid_b
    expected_url = f"http://127.0.0.1:18100/api/mesh/nodes/{nid_b}/inference/proxy/ollama/qwen2.5-coder%3A32b"
    assert nodes[0]["models"][0]["base_url"] == expected_url

    pool = get_tenant_provider_pool_store()
    sync_res = bridge.sync_to_provider_pool(pool, local_bridge_origin="http://127.0.0.1:18100")
    assert len(sync_res["upserted"]) == 1

    # select_tenant_deployment resolves the loopback P2P bridge deployment with B's live outbound token
    resolved = select_tenant_deployment(
        "openai-completions",
        workspace_id="default",
    )
    assert resolved is not None
    assert resolved.base_url == expected_url
    assert resolved.credential.payload.auth_value == tok_b_out
    assert resolved.headers["X-OpenProgram-Mesh-Node"] == nid_b

    # Reject a tampered deployment trying to hijack node_id headers onto a different peer path
    pool.upsert_deployment(
        deployment_id="mesh_inf_tampered",
        scope_type="workspace",
        scope_id="default",
        provider="openai-completions",
        label="Tampered",
        secret_name="MESH_INF_TOK_TAMPERED",
        secret_scope_type="workspace",
        secret_scope_id="default",
        base_url="http://127.0.0.1:18100/api/mesh/nodes/node-wrong/inference/proxy/ollama/x",
        model_alias="x",
        headers={"X-OpenProgram-Mesh-Node": nid_b, "X-OpenProgram-Mesh-Inference": "1"},
        priority=1,
        enabled=True,
    )
    pool.delete_deployment(sync_res["upserted"][0])
    assert select_tenant_deployment("openai-completions", workspace_id="default") is None


# ---------------------------------------------------------------------------
# 2. Serverless P2P Non-Streaming & Live SSE Streaming Inference Over UDP
# ---------------------------------------------------------------------------


def test_wave26a_serverless_p2p_llm_non_streaming_and_live_sse_streaming_over_udp(tmp_path: Path) -> None:
    """Both JSON chat completions and multi-chunk SSE streams traverse E2EE P2P UDP intact."""
    (st_a, _st_b), (nid_a, nid_b), (coord_a, _coord_b), (p2p_a, p2p_b), tok_b_out = _setup_p2p_gpu_pair(
        tmp_path, mesh_id="mesh-llm-stream"
    )

    class _MockOllamaStream(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def __aiter__(self):
            for ch in self._chunks:
                yield ch

    class _MockOllamaTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            body = json.loads((await request.aread()).decode("utf-8"))
            if body.get("stream"):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=_MockOllamaStream([
                        b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n',
                        b'data: {"choices":[{"delta":{"content":" P2P"}}]}\n\n',
                        b"data: [DONE]\n\n",
                    ]),
                )
            return httpx.Response(
                200,
                json={"id": "chatcmpl-p2p", "model": body.get("model"), "choices": [{"message": {"content": "ok-p2p"}}]},
            )

    register_mesh_inference_test_transport(_MockOllamaTransport())

    app_a = FastAPI()
    _routes_mesh_compute.register(app_a, coordinator=coord_a)
    auth_a = _auth_state(18100)
    hdrs_a = _owner_headers(auth_a, 18100)
    p2p_tok_hdrs = {
        "Host": "127.0.0.1:18100",
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {tok_b_out}",
    }

    async def _run() -> None:
        pa = await p2p_a.start(host="127.0.0.1", port=0)
        pb = await p2p_b.start(host="127.0.0.1", port=0)
        try:
            p2p_a.register_peer_candidates(nid_b, [("127.0.0.1", pb)])
            p2p_b.register_peer_candidates(nid_a, [("127.0.0.1", pa)])
            assert await p2p_a.punch_peer(nid_b, timeout_s=2.0) is not None

            transport = httpx.ASGITransport(app=OwnerAuthMiddleware(app_a, auth_a, mesh_store=st_a))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18100") as cli:
                # 1) Non-streaming completion using tenant_resolver's live P2P token
                r_non = await cli.post(
                    f"/api/mesh/nodes/{nid_b}/inference/proxy/ollama/qwen2.5-coder%3A32b/v1/chat/completions",
                    json={"model": "qwen2.5-coder:32b", "stream": False, "messages": [{"role": "user", "content": "hi"}]},
                    headers=p2p_tok_hdrs,
                )
                assert r_non.status_code == 200
                assert r_non.json()["choices"][0]["message"]["content"] == "ok-p2p"

                # 2) Live SSE streaming completion over E2EE P2P UDP
                streamed_bytes = bytearray()
                async with cli.stream(
                    "POST",
                    f"/api/mesh/nodes/{nid_b}/inference/proxy/ollama/qwen2.5-coder%3A32b/v1/chat/completions",
                    json={"model": "qwen2.5-coder:32b", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                    headers=p2p_tok_hdrs,
                ) as s_resp:
                    assert s_resp.status_code == 200
                    assert "text/event-stream" in (s_resp.headers.get("content-type") or "")
                    async for b_chunk in s_resp.aiter_bytes():
                        streamed_bytes.extend(b_chunk)

                sse_text = streamed_bytes.decode("utf-8")
                assert '"content":"Hello"' in sse_text
                assert '"content":" P2P"' in sse_text
                assert "data: [DONE]" in sse_text

                # 3) Discovery endpoint automatically surfaces the loopback P2P bridge URL
                disc = await cli.get("/api/mesh/inference/nodes", headers=hdrs_a)
                assert disc.status_code == 200
                assert "/api/mesh/nodes/" in disc.json()["nodes"][0]["models"][0]["base_url"]
        finally:
            await p2p_a.stop()
            await p2p_b.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Inference Bridge Security Boundaries (Token Scoping, Loopback, ACL)
# ---------------------------------------------------------------------------


def test_wave26a_p2p_inference_security_boundaries(tmp_path: Path) -> None:
    """Enforce strict token scoping, loopback origin check, inference_host permission & path sanitization."""
    (st_a, st_b), (nid_a, nid_b), (coord_a, _coord_b), (p2p_a, p2p_b), tok_b_out = _setup_p2p_gpu_pair(
        tmp_path,
        mesh_id="mesh-llm-sec",
        peer_perms=("read_projects",),  # deliberately lacks inference_host!
    )
    nid_other = "node-other-peer"
    st_a.upsert_peer(
        node_id=nid_other,
        mesh_id="mesh-llm-sec",
        display_name="Other",
        routes=(),
        outbound_token="opm1.other.secret_xyz",
        permissions=("inference_host",),
        status="online",
    )

    app_a = FastAPI()
    _routes_mesh_compute.register(app_a, coordinator=coord_a)
    auth_a = _auth_state(18100)
    hdrs_a = _owner_headers(auth_a, 18100)
    scoped_hdrs = {"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_b_out}"}

    async def _run() -> None:
        pa = await p2p_a.start(host="127.0.0.1", port=0)
        pb = await p2p_b.start(host="127.0.0.1", port=0)
        try:
            p2p_a.register_peer_candidates(nid_b, [("127.0.0.1", pb)])
            p2p_b.register_peer_candidates(nid_a, [("127.0.0.1", pa)])
            assert await p2p_a.punch_peer(nid_b, timeout_s=2.0) is not None

            wrapped = OwnerAuthMiddleware(app_a, auth_a, mesh_store=st_a)
            # Non-loopback client IP must NEVER authenticate with local_p2p_inference token
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=wrapped, client=("203.0.113.5", 4444)),
                base_url="http://127.0.0.1:18100",
            ) as remote_cli:
                r_ext = await remote_cli.post(
                    f"/api/mesh/nodes/{nid_b}/inference/proxy/ollama/qwen2.5-coder%3A32b/v1/chat/completions",
                    json={"messages": []},
                    headers=scoped_hdrs,
                )
                assert r_ext.status_code in {401, 403}

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=wrapped, client=("127.0.0.1", 5555)),
                base_url="http://127.0.0.1:18100",
            ) as cli:
                # tok_b_out fails when nid_b lacks inference_host (401 at auth OR 403 at route)
                r_no_perm = await cli.post(
                    f"/api/mesh/nodes/{nid_b}/inference/proxy/ollama/qwen2.5-coder%3A32b/v1/chat/completions",
                    json={"messages": []},
                    headers=scoped_hdrs,
                )
                assert r_no_perm.status_code in {401, 403}

                # Host operator also blocked from proxying to peer lacking inference_host (403)
                r_op_no_perm = await cli.post(
                    f"/api/mesh/nodes/{nid_b}/inference/proxy/ollama/qwen2.5-coder%3A32b/v1/chat/completions",
                    json={"messages": []},
                    headers=hdrs_a,
                )
                assert r_op_no_perm.status_code == 403

                # Grant permission, then verify cross-node & path-traversal & unadvertised model guards
                st_a.upsert_peer(
                    node_id=nid_b,
                    mesh_id="mesh-llm-sec",
                    display_name="GPU-Rig",
                    routes=(),
                    outbound_token=tok_b_out,
                    permissions=("inference_host",),
                    status="online",
                )
                st_b.upsert_peer(
                    node_id=nid_a,
                    mesh_id="mesh-llm-sec",
                    display_name="MacBook",
                    routes=(),
                    inbound_token=tok_b_out,
                    permissions=("inference_host",),
                    status="online",
                )

                assert (await cli.get("/api/mesh/inference/nodes", headers=scoped_hdrs)).status_code == 401
                assert (
                    await cli.post(
                        f"/api/mesh/nodes/{nid_other}/inference/proxy/ollama/x/v1/chat/completions",
                        json={"messages": []},
                        headers=scoped_hdrs,
                    )
                ).status_code == 401
                assert (
                    await cli.post(
                        f"/api/mesh/nodes/{nid_b}/inference/proxy/ollama/qwen2.5-coder%3A32b/..%2Fetc%2Fpasswd",
                        json={},
                        headers=scoped_hdrs,
                    )
                ).status_code == 400
                assert (
                    await cli.post(
                        f"/api/mesh/nodes/{nid_b}/inference/proxy/ollama/unknown-model/v1/chat/completions",
                        json={},
                        headers=scoped_hdrs,
                    )
                ).status_code == 404
        finally:
            await p2p_a.stop()
            await p2p_b.stop()

    asyncio.run(_run())
