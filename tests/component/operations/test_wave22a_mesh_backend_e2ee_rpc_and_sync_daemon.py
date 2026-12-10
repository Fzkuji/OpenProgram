"""Wave 22A tests: MeshExecutionBackend, mesh:// URIs, E2EE NAT Relay RPC, Continuous Sync & Auto GPU Pool."""
from __future__ import annotations

import asyncio
import ast
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.host.backend import SHELLS, backend_for
from openprogram.host.backend.mesh import (
    MeshExecutionBackend,
    format_mesh_uri,
    get_mesh_relay_rpc_hook,
    parse_mesh_uri,
    register_mesh_relay_rpc_hook,
)
from openprogram.host.machines import Connection, Machine
from openprogram.host.machines.remote import RemoteFS
from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.identity import mesh as _routes_mesh
from openprogram.interfaces.server.routes.identity import mesh_exec as _routes_mesh_exec
from openprogram.interfaces.server.routes.identity import mesh_fabric as _routes_mesh_fabric
from openprogram.operations.mesh.continuity import reset_mesh_continuity_hub
from openprogram.operations.mesh.coordinator import MeshCoordinator, reset_mesh_coordinator
from openprogram.operations.mesh.port_tunnel import reset_mesh_port_tunnel_manager
from openprogram.operations.mesh.pty_bridge import get_mesh_pty_manager, reset_mesh_pty_manager
from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel, required_permission_for_mesh_path
from openprogram.operations.mesh.relay_tunnel import get_mesh_relay_broker, reset_mesh_relay_broker
from openprogram.operations.mesh.remote_ops import dispatch_node_exec, dispatch_node_file_op
from openprogram.operations.mesh.unified_exec import execute_mesh_uri_op, resolve_mesh_backend
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
from openprogram.state.audit_chain import get_audit_chain_store, reset_audit_chain_store
from openprogram.state.mesh_state import (
    DEFAULT_PEER_PERMISSIONS,
    MeshPeer,
    MeshStateStore,
    reset_mesh_state_store,
)
from openprogram.state.provider_pools import get_tenant_provider_pool_store, reset_tenant_provider_pool_store


def _auth_state(port: int = 18100) -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=port,
        allowed_origins=frozenset({f"http://127.0.0.1:{port}"}),
    )


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(state))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    return state


@pytest.fixture(autouse=True)
def _clean_wave22a_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    register_mesh_relay_rpc_hook(None)
    resets = (
        reset_mesh_relay_broker,
        reset_mesh_pty_manager,
        reset_mesh_port_tunnel_manager,
        reset_mesh_continuity_hub,
        reset_mesh_coordinator,
        reset_mesh_state_store,
        reset_audit_chain_store,
        reset_api_key_store,
        reset_tenant_provider_pool_store,
    )
    for fn in resets:
        fn()
    yield
    register_mesh_relay_rpc_hook(None)
    asyncio.run(get_mesh_pty_manager().close_all())
    for fn in resets:
        fn()


class _SyncTestClientTransport(httpx.BaseTransport):
    def __init__(self, tc: TestClient) -> None:
        self._tc = tc

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        resp = self._tc.request(
            request.method,
            request.url.raw_path.decode("ascii"),
            content=request.content,
            headers=dict(request.headers),
        )
        return httpx.Response(status_code=resp.status_code, headers=resp.headers, content=resp.content)


def _pair_stores(
    store_a: MeshStateStore,
    coord_a: MeshCoordinator,
    store_b: MeshStateStore,
    coord_b: MeshCoordinator,
    *,
    route_a: str,
    route_b: str,
    permissions: tuple[str, ...] = (*DEFAULT_PEER_PERMISSIONS, "remote_exec", "write_files", "sync_workspace", "inference_host"),
) -> tuple[str, str]:
    id_a = store_a.get_identity()
    id_b = store_b.get_identity()
    tok_ab = f"opm1.{id_b.node_id}.secret_token_ab_1234567890abcdef"
    tok_ba = f"opm1.{id_a.node_id}.secret_token_ba_1234567890abcdef"
    store_a.upsert_peer(
        node_id=id_b.node_id,
        mesh_id=id_a.mesh_id,
        display_name="Node B",
        routes=[route_b],
        active_route=route_b,
        inbound_token=tok_ba,
        outbound_token=tok_ab,
        status="online",
        permissions=permissions,
    )
    store_b.upsert_peer(
        node_id=id_a.node_id,
        mesh_id=id_b.mesh_id,
        display_name="Node A",
        routes=[route_a],
        active_route=route_a,
        inbound_token=tok_ab,
        outbound_token=tok_ba,
        status="online",
        permissions=permissions,
    )
    return tok_ab, tok_ba


def test_wave22a_mesh_uri_parsing_and_execution_backend_over_asgi(tmp_path: Path):
    # 1. mesh:// URI parsing and validation
    tgt = parse_mesh_uri("mesh://node-b/proj-api/src/main.py")
    assert tgt.node_id == "node-b"
    assert tgt.project_id == "proj-api"
    assert tgt.rel_path == "src/main.py"
    assert format_mesh_uri(tgt.node_id, tgt.project_id, tgt.rel_path) == "mesh://node-b/proj-api/src/main.py"

    for bad in (
        "http://node-b/proj",
        "mesh://node-b/proj/../../etc/passwd",
        "mesh://node-b/proj/a\\b",
        "mesh://node-b/proj?x=1",
        "mesh://bad..id/proj",
    ):
        with pytest.raises(ValueError):
            parse_mesh_uri(bad)

    # 2. Full remote execution & file ops via MeshExecutionBackend against live peer ASGI app
    proj_dir = tmp_path / "peer_proj"
    proj_dir.mkdir(parents=True)
    (proj_dir / "hello.txt").write_text("hello from peer\n", encoding="utf-8")

    store_a = MeshStateStore(tmp_path / "node_a.sqlite")
    store_b = MeshStateStore(tmp_path / "node_b.sqlite")
    coord_a = MeshCoordinator(store=store_a)
    coord_b = MeshCoordinator(store=store_b)
    nid_b = store_b.get_identity().node_id
    store_b.upsert_projects(
        nid_b,
        [{"project_id": "proj-remote", "name": "Remote Project", "workdir": str(proj_dir), "repo_fingerprint": "fp-rem"}],
    )
    tok_ab, _ = _pair_stores(
        store_a,
        coord_a,
        store_b,
        coord_b,
        route_a="http://127.0.0.1:18101",
        route_b="http://127.0.0.1:18102",
    )

    app_b = FastAPI()
    _routes_mesh.register(app_b, coordinator=coord_b)
    _routes_mesh_exec.register(app_b, coordinator=coord_b)
    _routes_mesh_fabric.register(app_b, coordinator=coord_b)
    wrapped_b = OwnerAuthMiddleware(app_b, auth_state=_auth_state(18102), mesh_store=store_b)

    with TestClient(wrapped_b, base_url="http://127.0.0.1:18102") as tc_b:
        transport = _SyncTestClientTransport(tc_b)
        backend = MeshExecutionBackend(
            nid_b,
            "proj-remote",
            store=store_a,
            transport=transport,
        )
        assert backend.read_file("hello.txt") == "hello from peer\n"
        backend.write_file("sub/new.txt", "written remotely\n")
        assert (proj_dir / "sub" / "new.txt").read_text(encoding="utf-8") == "written remotely\n"
        entries = backend.list_files()
        assert any(e["name"] == "hello.txt" for e in entries)
        matches = backend.grep_files("written")
        assert any("new.txt" in m["path"] for m in matches)

        res = backend.run("cat sub/new.txt", timeout=10.0)
        assert res.exit_code == 0
        assert "written remotely" in res.stdout

        rc, out_b, _ = backend.run_bytes("cat", data=b"piped-bytes-check", timeout=10.0)
        assert rc == 0
        assert out_b == b"piped-bytes-check"

        # Machine/Shell registry integration & RemoteFS compatibility
        assert "mesh" in SHELLS and SHELLS["mesh"].remote_files is True
        mesh_machine = Machine(
            "peer-b",
            "Peer B",
            Connection("mesh", {"node_id": nid_b, "project_id": "proj-remote", "route": "http://127.0.0.1:18102", "token": tok_ab}),
        )
        resolved_b = backend_for(mesh_machine)
        assert isinstance(resolved_b, MeshExecutionBackend)
        rfs = RemoteFS(mesh_machine)
        rfs.backend._transport = transport  # type: ignore[attr-defined]
        assert rfs.read_bytes("hello.txt") == b"hello from peer\n"

    # SSRF metadata IP/host route must be rejected
    with pytest.raises(ValueError, match="metadata|forbidden"):
        MeshExecutionBackend("node-x", "p", route="http://169.254.169.254", token="tok")


def test_wave22a_e2ee_relay_rpc_fallback_and_zero_trust_acl(tmp_path: Path):
    store_a = MeshStateStore(tmp_path / "relay_a.sqlite")
    store_b = MeshStateStore(tmp_path / "relay_b.sqlite")
    nid_a = store_a.get_identity().node_id
    nid_b = store_b.get_identity().node_id
    broker = get_mesh_relay_broker()

    seen_ciphertext_envelopes: list[dict[str, Any]] = []
    orig_forward = broker.forward_frame

    def _spy_forward(sender_node_id: str, envelope: dict[str, Any]) -> bool:
        seen_ciphertext_envelopes.append(dict(envelope))
        return orig_forward(sender_node_id, envelope)

    broker.forward_frame = _spy_forward  # type: ignore[method-assign]

    proj_b = tmp_path / "b_ws"
    proj_b.mkdir(parents=True)
    (proj_b / "secret_note.txt").write_text("e2ee-secret-payload-999", encoding="utf-8")
    store_b.upsert_projects(
        nid_b,
        [{"project_id": "proj-rel", "name": "Relay Project", "workdir": str(proj_b), "repo_fingerprint": "fp-rel"}],
    )

    # Give Node A all permissions except initially no remote_exec to test fail-closed enforcement
    coord_a = MeshCoordinator(store=store_a)
    coord_b = MeshCoordinator(store=store_b)
    _pair_stores(
        store_a,
        coord_a,
        store_b,
        coord_b,
        route_a="http://127.0.0.1:19991",  # intentionally offline/unreachable direct URLs
        route_b="http://127.0.0.1:19992",
        permissions=("read_projects", "read_files", "write_files", "send_messages"),
    )

    async def _local_dispatch_b(peer: MeshPeer, method: str, path: str, body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        if path == "/api/mesh/messages":
            res = await coord_b.dispatch_message(
                session_id=str((body or {}).get("session_id") or ""),
                content=str((body or {}).get("content") or ""),
                client_msg_id=(body or {}).get("client_msg_id"),
                origin_node_id=peer.node_id,
            )
            return 200, res
        if path == f"/api/mesh/nodes/{nid_b}/files/read":
            res = await dispatch_node_file_op(
                coord_b,
                node_id=nid_b,
                action="read",
                project_id=str((body or {}).get("project_id") or "proj-rel"),
                path=str((body or {}).get("path") or ""),
                origin_node_id=peer.node_id,
            )
            return 200, res
        if path == f"/api/mesh/nodes/{nid_b}/exec":
            res = await dispatch_node_exec(
                coord_b,
                node_id=nid_b,
                project_id=str((body or {}).get("project_id") or "proj-rel"),
                command=list((body or {}).get("command") or []),
                origin_node_id=peer.node_id,
            )
            return 200, res
        return 404, {"error": "unknown"}

    chan_a = MeshRelayRpcChannel(node_id=nid_a, mesh_id="default", broker=broker, store=store_a)
    chan_b = MeshRelayRpcChannel(node_id=nid_b, mesh_id="default", broker=broker, store=store_b, local_dispatch=_local_dispatch_b)
    chan_a.register_peer_key(nid_b, chan_b.crypto.public_key_b64)
    chan_b.register_peer_key(nid_a, chan_a.crypto.public_key_b64)
    coord_a.set_relay_rpc(chan_a)
    coord_b.set_local_handler(lambda sid, txt, pid: f"peer-b-handled:{txt}")

    async def _run_e2ee_scenario() -> None:
        chan_a.start()
        chan_b.start()
        try:
            # 1) Direct HTTP route fails -> coordinator transparently falls back to E2EE relay RPC!
            store_a.upsert_sessions(
                nid_b,
                [{"session_id": "sess-on-b", "title": "Peer B Session"}],
            )
            msg_res = await coord_a.dispatch_message(session_id="sess-on-b", content="hello across NAT")
            assert msg_res["status"] == "delivered"
            assert msg_res["message"]["reply_text"] == "peer-b-handled:hello across NAT"

            # Verify broker never observed plaintext
            raw_broker_blob = json.dumps(seen_ciphertext_envelopes)
            assert "hello across NAT" not in raw_broker_blob
            assert "peer-b-handled" not in raw_broker_blob

            # 2) Replay protection rejects stale envelope seq
            replayed_env = next(e for e in seen_ciphertext_envelopes if e.get("from_node_id") == nid_a)
            with pytest.raises(PermissionError, match="replay"):
                await chan_b.handle_incoming_envelope(replayed_env)

            # 3) Zero-trust permission denial on relay path: missing remote_exec -> 403 + audit log
            st_denied, body_denied = await chan_a.call_peer(
                nid_b,
                "POST",
                f"/api/mesh/nodes/{nid_b}/exec",
                {"project_id": "proj-rel", "command": ["echo", "pwned"]},
            )
            assert st_denied == 403
            assert "remote_exec" in body_denied["error"]
            aud = [
                e for e in get_audit_chain_store().query(category="mesh")
                if e.action == "mesh.relay_remote_exec" and e.outcome == "denied"
            ]
            assert len(aud) >= 1

            # 4) Non-mesh admin path rejected fail-closed
            assert required_permission_for_mesh_path("POST", "/api/admin/shutdown") is None
            st_adm, body_adm = await chan_a.call_peer(nid_b, "POST", "/api/admin/shutdown", {})
            assert st_adm == 403
            assert body_adm["error"] == "relay_path_forbidden"

            # 5) MeshExecutionBackend sync relay fallback hook works inside worker thread
            backend_rel = MeshExecutionBackend(
                nid_b,
                "proj-rel",
                store=store_a,
                rpc_fallback=chan_a.as_sync_hook(),
            )
            file_content = await asyncio.to_thread(backend_rel.read_file, "secret_note.txt")
            assert file_content == "e2ee-secret-payload-999"

            # 6) Revoking peer A on B immediately blocks further relay RPC calls (broker disconnect + zero-trust ACL)
            await coord_b.revoke_node(nid_a, reason="compromised")
            with pytest.raises(ConnectionError, match="not connected to relay broker"):
                await chan_a.call_peer(
                    nid_b,
                    "POST",
                    f"/api/mesh/nodes/{nid_b}/files/read",
                    {"project_id": "proj-rel", "path": "secret_note.txt"},
                )
            st_rev, body_rev = await chan_b._authorize_and_dispatch(
                nid_a,
                "POST",
                f"/api/mesh/nodes/{nid_b}/files/read",
                {"project_id": "proj-rel", "path": "secret_note.txt"},
            )
            assert st_rev == 403
            assert "revoked" in body_rev["error"]
        finally:
            await chan_a.stop()
            await chan_b.stop()

    asyncio.run(_run_e2ee_scenario())


def test_wave22a_continuous_workspace_sync_daemon_and_auto_gpu_pool_sync(tmp_path: Path):
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir(parents=True)
    ws_b.mkdir(parents=True)
    (ws_a / "from_a.py").write_text("print('a')\n", encoding="utf-8")
    (ws_b / "from_b.py").write_text("print('b')\n", encoding="utf-8")

    store_a = MeshStateStore(tmp_path / "daemon_a.sqlite")
    store_b = MeshStateStore(tmp_path / "daemon_b.sqlite")
    nid_b = store_b.get_identity().node_id

    app_b = FastAPI()
    coord_b = MeshCoordinator(store=store_b)
    _routes_mesh.register(app_b, coordinator=coord_b)
    _routes_mesh_fabric.register(app_b, coordinator=coord_b)
    wrapped_b = OwnerAuthMiddleware(app_b, auth_state=_auth_state(18102), mesh_store=store_b)

    async_cli_transport = httpx.ASGITransport(app=wrapped_b)
    coord_a = MeshCoordinator(
        store=store_a,
        transport_resolver=lambda _origin: async_cli_transport,
    )
    _pair_stores(
        store_a,
        coord_a,
        store_b,
        coord_b,
        route_a="http://127.0.0.1:18101",
        route_b="http://127.0.0.1:18102",
    )

    nid_a = store_a.get_identity().node_id
    store_a.upsert_projects(
        nid_a,
        [{"project_id": "proj-sync", "name": "Synced Project", "workdir": str(ws_a), "repo_fingerprint": "fp-sync"}],
    )
    store_b.upsert_projects(
        nid_b,
        [{"project_id": "proj-sync", "name": "Synced Project", "workdir": str(ws_b), "repo_fingerprint": "fp-sync"}],
    )
    store_a.upsert_sync_pair(
        "pair-sync-ab",
        repo_fingerprint="fp-sync",
        local_project_id="proj-sync",
        peer_node_id=nid_b,
        mode="bidirectional",
    )
    store_b.upsert_sync_pair(
        "pair-sync-ba",
        repo_fingerprint="fp-sync",
        local_project_id="proj-sync",
        peer_node_id=nid_a,
        mode="bidirectional",
    )

    # Publish peer GPU local-LLM telemetry so ControlPlaneDaemons auto-syncs into TenantProviderPoolStore
    store_b.upsert_node_telemetry(
        nid_b,
        {
            "cpu_cores": 16,
            "ram_total_mb": 65536,
            "ram_free_mb": 32768,
            "gpus": [{"name": "RTX-4090", "vram_total_mb": 24576, "vram_free_mb": 20000}],
            "local_llm_models": [
                {"backend": "ollama", "model": "qwen2.5-coder:32b", "base_url": "http://127.0.0.1:11434", "context_len": 32768},
            ],
        },
    )
    # Mirror telemetry onto node A's store as synced CRDT telemetry snapshot
    store_a.upsert_node_telemetry(
        nid_b,
        {
            "cpu_cores": 16,
            "ram_total_mb": 65536,
            "ram_free_mb": 32768,
            "gpus": [{"name": "RTX-4090", "vram_total_mb": 24576, "vram_free_mb": 20000}],
            "local_llm_models": [
                {"backend": "ollama", "model": "qwen2.5-coder:32b", "base_url": "http://127.0.0.1:11434", "context_len": 32768},
            ],
        },
    )

    daemons = ControlPlaneDaemons(
        mesh_coordinator=coord_a,
        mesh_sync_interval_s=0.2,
    )
    report = asyncio.run(daemons.run_once())
    assert report.mesh_workspace_pairs_synced >= 1
    assert report.mesh_inference_models_synced >= 1
    assert (ws_a / "from_b.py").read_text(encoding="utf-8") == "print('b')\n"
    assert (ws_b / "from_a.py").read_text(encoding="utf-8") == "print('a')\n"

    deps = get_tenant_provider_pool_store().list_deployments(scope_type="workspace", scope_id="default")
    assert any(d.deployment_id.startswith("mesh_inf_") and d.model_alias == "qwen2.5-coder:32b" for d in deps)


def test_wave22a_unified_mesh_uri_op_route_and_sdk_v2_parity(tmp_path: Path):
    ws_a = tmp_path / "uri_a"
    ws_a.mkdir(parents=True)
    (ws_a / "app.txt").write_text("initial-local", encoding="utf-8")

    store_a = MeshStateStore(tmp_path / "uri_store.sqlite")
    coord_a = MeshCoordinator(store=store_a)
    nid_a = store_a.get_identity().node_id
    store_a.upsert_projects(
        nid_a,
        [{"project_id": "proj-u", "name": "Unified Local", "workdir": str(ws_a), "repo_fingerprint": "fp-u"}],
    )

    app = FastAPI()
    _routes_mesh.register(app, coordinator=coord_a)
    _routes_mesh_exec.register(app, coordinator=coord_a)
    _routes_mesh_fabric.register(app, coordinator=coord_a)
    auth = _auth_state()
    wrapped = OwnerAuthMiddleware(app, auth_state=auth, mesh_store=store_a)
    hdrs = {"Authorization": f"Bearer {auth.token}", "Host": "127.0.0.1:18100"}

    class _Conn:
        async def http(self, method: str, path: str, body: dict[str, Any] | None = None):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=wrapped),
                base_url="http://127.0.0.1:18100",
            ) as hx:
                res = await hx.request(method, path, json=body, headers=hdrs)
                assert 200 <= res.status_code < 300, f"{method} {path} -> {res.status_code}: {res.text}"
                return res.json()

    with TestClient(wrapped, base_url="http://127.0.0.1:18100") as client:
        # Scoped API key rejected (host operator required -> 403)
        scoped_tok = get_api_key_store().issue_key("scoped-u", role="admin", scopes=["mesh:read"], workspace_id="ws-u")[0]
        r_scoped = client.post(
            "/api/mesh/uri/op",
            headers={"Authorization": f"Bearer {scoped_tok}", "Host": "127.0.0.1:18100"},
            json={"uri": f"mesh://{nid_a}/proj-u/app.txt", "action": "read"},
        )
        assert r_scoped.status_code == 403

        # Traversal URI blocked with 400
        r_bad = client.post(
            "/api/mesh/uri/op",
            headers=hdrs,
            json={"uri": f"mesh://{nid_a}/proj-u/../escape", "action": "read"},
        )
        assert r_bad.status_code == 400

        # Resolve backend helper directly
        be, tgt = resolve_mesh_backend(f"mesh://{nid_a}/proj-u/app.txt", coordinator=coord_a)
        assert tgt.node_id == nid_a and tgt.project_id == "proj-u" and be.project_id == "proj-u"

    async def _verify_async() -> None:
        # Async execute_mesh_uri_op + AsyncOpenProgram parity
        sdk = AsyncOpenProgram(url="http://127.0.0.1:18100", token=auth.token)
        sdk._connected = lambda: asyncio.sleep(0, result=_Conn())  # type: ignore[method-assign]

        w_res = await sdk.mesh_uri_op(
            f"mesh://{nid_a}/proj-u/new_file.txt",
            action="write",
            content="hello-unified-os",
        )
        assert w_res["uri"] == f"mesh://{nid_a}/proj-u/new_file.txt"

        r_res = await sdk.mesh_uri_op(f"mesh://{nid_a}/proj-u/new_file.txt", action="read")
        assert r_res["content"] == "hello-unified-os"

        x_res = await sdk.mesh_uri_op(
            f"mesh://{nid_a}/proj-u",
            action="exec",
            command="cat new_file.txt",
        )
        assert x_res["job"]["exit_code"] == 0
        assert "hello-unified-os" in x_res["job"]["stdout"]

        rec_res = await sdk.mesh_reconcile_all_sync_pairs()
        assert "synced" in rec_res

        direct_list = await execute_mesh_uri_op(coord_a, f"mesh://{nid_a}/proj-u", action="list")
        assert any(e["name"] == "app.txt" for e in direct_list["entries"])

    asyncio.run(_verify_async())

    # Synchronous OpenProgram parity
    sync_sdk = OpenProgram(url="http://127.0.0.1:18100", token=auth.token)
    sync_sdk._client._connected = lambda: asyncio.sleep(0, result=_Conn())  # type: ignore[method-assign]
    try:
        out_r = sync_sdk.mesh_uri_op(f"mesh://{nid_a}/proj-u/app.txt", action="read")
        assert out_r["content"] == "initial-local"
        assert isinstance(sync_sdk.mesh_reconcile_all_sync_pairs()["synced"], int)
    finally:
        sync_sdk.close()


def test_wave22a_layer_isolation_and_revoked_peer_fail_closed(tmp_path: Path):
    # 1. openprogram/host/backend/mesh.py must NOT import operations, runtime, or interfaces
    repo_root = Path(__file__).resolve().parents[3]
    mesh_src = (repo_root / "openprogram" / "host" / "backend" / "mesh.py").read_text(encoding="utf-8")
    tree = ast.parse(mesh_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(("openprogram.operations", "openprogram.runtime", "openprogram.interfaces"))
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(("openprogram.operations", "openprogram.runtime", "openprogram.interfaces"))

    # 2. Revoked / offline peer fails closed inside MeshExecutionBackend (never falls back to local disk)
    st = MeshStateStore(tmp_path / "rev_backend.sqlite")
    st.revoke_peer("node-revoked", reason="security")
    be = MeshExecutionBackend("node-revoked", "default", store=st)
    res = be.run("echo should-not-run-locally")
    assert res.exit_code != 0
    assert "revoked" in res.stderr.lower()
    with pytest.raises(PermissionError, match="revoked"):
        be.read_file("any.txt")
    assert get_mesh_relay_rpc_hook() is None
