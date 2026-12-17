"""Wave 23A E2E Tests: Live Multi-Computer Unified OS Fabric."""
from __future__ import annotations

import asyncio
from pathlib import Path
import threading
import time
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.host.backend.mesh import MeshExecutionBackend, get_mesh_relay_rpc_hook, register_mesh_relay_rpc_hook
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes.identity import mesh as _routes_mesh
from openprogram.interfaces.server.routes.identity import mesh_compute as _routes_mesh_compute
from openprogram.interfaces.server.routes.identity import mesh_exec as _routes_mesh_exec
from openprogram.interfaces.server.routes.identity import mesh_fabric as _routes_mesh_fabric
from openprogram.models.auth.tenant_resolver import (
    reset_tenant_resolver_state,
    select_tenant_deployment,
)
from openprogram.operations.mesh import remote_ops
from openprogram.operations.mesh.continuity import MeshContinuityHub, reset_mesh_continuity_hub
from openprogram.operations.mesh.coordinator import MeshCoordinator, reset_mesh_coordinator
from openprogram.operations.mesh.llm_mesh_bridge import (
    MeshInferencePoolBridge,
    mesh_inference_secret_name,
    reset_mesh_inference_bridge,
)
from openprogram.operations.mesh.relay_rpc import bootstrap_mesh_relay_rpc
from openprogram.operations.mesh.relay_tunnel import MeshRelayBroker, reset_mesh_relay_broker
from openprogram.operations.mesh.remote_ops import handoff_session
from openprogram.operations.mesh.telemetry import NodeTelemetrySnapshot, publish_local_telemetry
from openprogram.programs.tools.files import (
    apply_patch as file_apply_patch,
    edit as file_edit,
    glob as file_glob,
    grep as file_grep,
    list as file_list,
    read as file_read,
    write as file_write,
)
from openprogram.programs.tools.files._remote import set_mesh_backend_factory
from openprogram.state.mesh_state import (
    ALL_PEER_PERMISSIONS,
    DEFAULT_PEER_PERMISSIONS,
    MeshStateStore,
    reset_mesh_state_store,
)
from openprogram.state.provider_pools import (
    get_tenant_provider_pool_store,
    reset_tenant_provider_pool_store,
)
from openprogram.state.secrets.vault import get_secret_vault, reset_secret_vault
from openprogram.state.store import SessionNodeWriter, _current_turn_id, _store
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.snapshot.checkpoint import CheckpointStore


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
    from openprogram.state.store.session.session_store import shared as _ss_shared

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
    monkeypatch.setattr(_ss_shared, "_default_store", None)
    return state


@pytest.fixture(autouse=True)
def _clean_wave23a_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    register_mesh_relay_rpc_hook(None)
    set_mesh_backend_factory(None)
    reset_mesh_continuity_hub()
    reset_mesh_inference_bridge()
    reset_mesh_coordinator()
    reset_mesh_relay_broker()
    reset_mesh_state_store()
    reset_tenant_provider_pool_store()
    reset_secret_vault()
    reset_tenant_resolver_state()
    yield
    register_mesh_relay_rpc_hook(None)
    set_mesh_backend_factory(None)
    reset_mesh_continuity_hub()
    reset_mesh_inference_bridge()
    reset_mesh_coordinator()
    reset_mesh_relay_broker()
    reset_mesh_state_store()
    reset_tenant_provider_pool_store()
    reset_secret_vault()
    reset_tenant_resolver_state()


def _make_node_app(
    coord: MeshCoordinator,
    *,
    port: int = 18100,
    inf_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    auth = _auth_state(port=port)
    app = FastAPI()
    app.state.mesh_coordinator = coord
    if inf_transport is not None:
        app.state.mesh_inference_proxy_transport = inf_transport
    app.add_middleware(OwnerAuthMiddleware, auth_state=auth, mesh_store=coord.store())
    _routes_mesh.register(app, coordinator=coord)
    _routes_mesh_compute.register(app, coordinator=coord)
    _routes_mesh_exec.register(app, coordinator=coord)
    _routes_mesh_fabric.register(app, coordinator=coord)
    return app


def _pair_nodes(
    tmp_path: Path,
    *,
    permissions_a_to_b: list[str] | None = None,
    permissions_b_to_a: list[str] | None = None,
) -> tuple[
    MeshStateStore,
    MeshStateStore,
    MeshCoordinator,
    MeshCoordinator,
    FastAPI,
    FastAPI,
]:
    st_a = MeshStateStore(tmp_path / "node_a_mesh.db")
    st_a.update_identity(display_name="Laptop-A")
    st_b = MeshStateStore(tmp_path / "node_b_mesh.db")
    st_b.update_identity(display_name="Workstation-B")
    apps: dict[str, FastAPI] = {}

    def _resolver(route: str) -> httpx.AsyncBaseTransport:
        target = apps.get(route.rstrip("/"))
        assert target is not None, f"unregistered test route: {route}"
        return httpx.ASGITransport(app=target)

    coord_a = MeshCoordinator(
        store=st_a,
        transport_resolver=_resolver,
        local_routes_provider=lambda: ["http://127.0.0.1:18100"],
    )
    coord_b = MeshCoordinator(
        store=st_b,
        transport_resolver=_resolver,
        local_routes_provider=lambda: ["http://127.0.0.1:18200"],
    )
    app_a = _make_node_app(coord_a, port=18100)
    app_b = _make_node_app(coord_b, port=18200)
    apps["http://127.0.0.1:18100"] = app_a
    apps["http://127.0.0.1:18200"] = app_b

    async def _pair() -> None:
        code, _grant = st_b.create_pairing_code(
            label="pair-b",
            permissions=permissions_b_to_a or ALL_PEER_PERMISSIONS,
        )
        await coord_a.join_remote(
            "http://127.0.0.1:18200",
            code,
            local_routes=["http://127.0.0.1:18100"],
        )
        if permissions_a_to_b is not None:
            nid_b = st_b.get_identity().node_id
            peer_b = st_a.get_peer(nid_b)
            assert peer_b is not None
            st_a.upsert_peer(
                node_id=nid_b,
                mesh_id=peer_b.mesh_id,
                display_name=peer_b.display_name,
                routes=peer_b.routes,
                active_route=peer_b.active_route,
                outbound_token=peer_b.outbound_token,
                permissions=permissions_a_to_b,
                status=peer_b.status,
            )

    asyncio.run(_pair())
    return st_a, st_b, coord_a, coord_b, app_a, app_b


def _reg_proj(st: MeshStateStore, project_id: str, workdir: Path, *, repo_fp: str = "fp_shared") -> str:
    nid = st.get_identity().node_id
    st.upsert_projects(
        nid,
        [
            {
                "project_id": project_id,
                "name": project_id,
                "workdir": str(workdir),
                "repo_fingerprint": repo_fp,
            }
        ],
    )
    return f"{nid}:{project_id}"


def test_wave23a_session_store_replication_handoff_and_secret_scrubbing(tmp_path: Path):
    st_a, st_b, coord_a, coord_b, _app_a, _app_b = _pair_nodes(tmp_path)
    ss_a = SessionStore(tmp_path / "sessions_a")
    ss_b = SessionStore(tmp_path / "sessions_b")
    try:
        coord_a.set_session_store(ss_a)
        coord_b.set_session_store(ss_b)

        proj_dir = tmp_path / "proj_a"
        proj_dir.mkdir()
        mpid_a = _reg_proj(st_a, "demo_repo", proj_dir, repo_fp="fp_demo_1")
        _reg_proj(st_b, "demo_repo_b", proj_dir, repo_fp="fp_demo_1")

        sid = "sess_unified_01"
        ss_a.create_session(sid, "default", title="Cross-Device Architecture", mesh_project_id=mpid_a)
        ss_a.append_after_head(
            sid,
            {
                "id": "m1",
                "role": "user",
                "content": "Deploy with token sk-proj-abcdefghijklmnopqrstuvwxyz1234567890",
                "timestamp": 100.0,
            },
        )
        ss_a.append_after_head(
            sid,
            {
                "id": "m2",
                "role": "assistant",
                "content": "Deployment check verified cleanly.",
                "timestamp": 101.0,
            },
        )
        st_a.upsert_sessions(
            st_a.get_identity().node_id,
            [{"session_id": sid, "title": "Cross-Device Architecture", "mesh_project_id": mpid_a}],
        )

        # Delta sync propagates scrubbed SessionStore turns into Node B's real SessionStore DAG
        res = asyncio.run(coord_a.sync_with_peer(st_b.get_identity().node_id))
        assert res["ok"] is True

        sess_b_meta = ss_b.get_session(sid)
        assert sess_b_meta is not None
        assert sess_b_meta["title"] == "Cross-Device Architecture"
        msgs_b = ss_b.get_messages(sid)
        assert len(msgs_b) == 2
        assert "sk-proj-abcdefghijklmnopqrstuvwxyz" not in msgs_b[0]["content"]
        assert "REDACTED" in msgs_b[0]["content"]
        assert msgs_b[1]["content"] == "Deployment check verified cleanly."

        # Append one more turn on Node A and hand off session ownership A -> B; no duplicates on B
        ss_a.append_after_head(
            sid,
            {"id": "m3", "role": "user", "content": "Finish rollout on GPU rig", "timestamp": 102.0},
        )
        handoff_res = asyncio.run(
            handoff_session(coord_a, session_id=sid, target_node_id=st_b.get_identity().node_id)
        )
        assert handoff_res["ok"] is True
        assert st_b.get_session(sid)["owner_node_id"] == st_b.get_identity().node_id

        msgs_b_after = ss_b.get_messages(sid)
        assert [m["content"] for m in msgs_b_after[-1:]] == ["Finish rollout on GPU rig"]
        assert len(msgs_b_after) == 3

        # Re-sync must stay strictly idempotent
        asyncio.run(coord_b.sync_with_peer(st_a.get_identity().node_id))
        assert len(ss_b.get_messages(sid)) == 3
    finally:
        ss_a.close()
        ss_b.close()


def test_wave23a_live_peer_gpu_inference_routing_and_revocation(tmp_path: Path):
    # Joining records only the default permissions for the remote; A's owner
    # names B an inference host explicitly.
    st_a, st_b, coord_a, coord_b, _app_a, app_b = _pair_nodes(
        tmp_path, permissions_a_to_b=[*DEFAULT_PEER_PERMISSIONS, "inference_host"]
    )
    nid_b = st_b.get_identity().node_id

    # Stub upstream Ollama endpoint on Node B's localhost proxy transport
    captured_reqs: list[tuple[str, bytes]] = []

    async def _fake_ollama(request: httpx.Request) -> httpx.Response:
        captured_reqs.append((str(request.url), request.content))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-mesh-1",
                "model": "llama3.3:70b",
                "choices": [{"message": {"role": "assistant", "content": "pong from peer GPU"}}],
            },
        )

    app_b.state.mesh_inference_proxy_transport = httpx.MockTransport(_fake_ollama)

    # Node B advertises its local GPU Ollama model and syncs telemetry CRDT -> Node A
    publish_local_telemetry(
        st_b,
        snapshot=NodeTelemetrySnapshot.from_dict(
            {
                "node_id": nid_b,
                "os": "linux",
                "arch": "x86_64",
                "gpu_devices": [{"index": 0, "name": "NVIDIA A100", "vram_total_gb": 80.0, "vram_free_gb": 72.0}],
                "local_llm_models": [
                    {
                        "backend": "ollama",
                        "model": "llama3.3:70b",
                        "base_url": "http://127.0.0.1:11434/v1",
                        "context_len": 32768,
                    }
                ],
                "updated_at": time.time(),
            }
        ),
        propagate_crdt=True,
    )
    asyncio.run(coord_a.sync_with_peer(nid_b))

    pool = get_tenant_provider_pool_store()
    vault = get_secret_vault()
    bridge = MeshInferencePoolBridge(st_a)
    sync_out = bridge.sync_to_provider_pool(pool, secret_vault=vault, priority=5)
    assert len(sync_out["upserted"]) == 1

    # select_tenant_deployment must return peer's REAL opm1 outbound_token!
    resolved = select_tenant_deployment("openai-completions", workspace_id="default")
    assert resolved is not None
    assert resolved.deployment.secret_name == mesh_inference_secret_name(nid_b)
    assert resolved.credential.payload.auth_value == st_a.get_peer(nid_b).outbound_token
    assert resolved.base_url == "http://127.0.0.1:18200/api/mesh/inference/proxy/ollama/llama3.3%3A70b"

    # Execute actual HTTP request using the EXACT credential resolved by TenantResolver against Node B's ASGI app
    async def _call_proxy() -> tuple[int, dict[str, Any]]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_b),
            base_url="http://127.0.0.1:18200",
        ) as cli:
            r = await cli.post(
                "/api/mesh/inference/proxy/ollama/llama3.3%3A70b/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {resolved.credential.payload.auth_value}",
                    **resolved.headers,
                },
                json={"model": "llama3.3:70b", "messages": [{"role": "user", "content": "ping"}]},
            )
            return r.status_code, r.json()

    status_code, body = asyncio.run(_call_proxy())
    assert status_code == 200
    assert body["choices"][0]["message"]["content"] == "pong from peer GPU"
    assert len(captured_reqs) == 1
    assert captured_reqs[0][0].startswith("http://127.0.0.1:11434/v1/v1/chat/completions") or (
        "127.0.0.1:11434/v1/chat/completions" in captured_reqs[0][0]
    )

    # Master opm1.* token must NEVER be persisted in SecretVaultStore; revoking Node B immediately blocks resolver
    sec_name = mesh_inference_secret_name(nid_b)
    assert vault.get_secret_value("workspace", "default", sec_name) is None
    asyncio.run(coord_a.revoke_node(nid_b, reason="decommissioned"))
    assert select_tenant_deployment("openai-completions", workspace_id="default") is None
    assert vault.get_secret_value("workspace", "default", sec_name) is None


def test_wave23a_live_e2ee_nat_relay_rpc_bootstrap_and_sync(tmp_path: Path):
    st_a = MeshStateStore(tmp_path / "nat_a.db")
    st_a.update_identity(display_name="NAT-Laptop-A")
    st_b = MeshStateStore(tmp_path / "nat_b.db")
    st_b.update_identity(display_name="NAT-Rig-B", mesh_id=st_a.get_identity().mesh_id)
    nid_a = st_a.get_identity().node_id
    nid_b = st_b.get_identity().node_id

    # Pair with UNREACHABLE direct routes (127.0.0.1:1) to force E2EE relay RPC path!
    tok_ab = "opm1.pair_ab_secret_token_material_0123456789abcdef"
    tok_ba = "opm1.pair_ba_secret_token_material_0123456789abcdef"
    st_a.upsert_peer(
        node_id=nid_b,
        mesh_id=st_a.get_identity().mesh_id,
        display_name="NAT-Rig-B",
        routes=["http://127.0.0.1:1"],
        active_route="http://127.0.0.1:1",
        outbound_token=tok_ab,
        inbound_token=tok_ba,
        permissions=["read_projects", "read_files", "write_files", "remote_exec", "send_messages", "sync_memory"],
        status="online",
    )
    st_b.upsert_peer(
        node_id=nid_a,
        mesh_id=st_a.get_identity().mesh_id,
        display_name="NAT-Laptop-A",
        routes=["http://127.0.0.1:1"],
        active_route="http://127.0.0.1:1",
        outbound_token=tok_ba,
        inbound_token=tok_ab,
        # Intentionally omit "write_files" for one check later, start with full perms first:
        permissions=["read_projects", "read_files", "write_files", "remote_exec", "send_messages", "sync_memory"],
        status="online",
    )

    proj_b = tmp_path / "nat_repo_b"
    proj_b.mkdir()
    (proj_b / "hello.txt").write_text("from nat peer b\n", encoding="utf-8")
    mpid_b = _reg_proj(st_b, "nat_proj", proj_b, repo_fp="fp_nat_1")

    ss_a = SessionStore(tmp_path / "nat_ss_a")
    ss_b = SessionStore(tmp_path / "nat_ss_b")
    try:
        coord_a = MeshCoordinator(store=st_a)
        coord_b = MeshCoordinator(store=st_b)
        coord_a.set_session_store(ss_a)
        coord_b.set_session_store(ss_b)
        coord_b.set_local_handler(lambda sid, content, _pid: f"nat-b handled {sid}: {content}")

        broker = MeshRelayBroker()

        async def _run_relay_flow() -> None:
            loop = asyncio.get_running_loop()
            chan_a = bootstrap_mesh_relay_rpc(coord_a, broker=broker, loop=loop, register_global_hook=True)
            chan_b = bootstrap_mesh_relay_rpc(coord_b, broker=broker, loop=loop, register_global_hook=False)
            chan_a.sync_peer_keys_from_broker()
            chan_b.sync_peer_keys_from_broker()
            assert get_mesh_relay_rpc_hook() is not None

            try:
                # 1. Cross-node delta sync completely over blind E2EE relay
                sync_res = await coord_a.sync_with_peer(nid_b)
                assert sync_res["ok"] is True
                assert sync_res["transport"] == "relay_rpc"
                assert any(p["mesh_project_id"] == mpid_b for p in st_a.list_unified_projects())

                # 2. Cross-node chat message delivery completely over E2EE relay
                msg_res = await coord_a.dispatch_message(
                    session_id="sess_nat_01",
                    content="run over nat relay",
                    mesh_project_id=mpid_b,
                    target_node_id=nid_b,
                )
                assert msg_res["status"] == "delivered"
                assert msg_res["message"]["reply_text"] == "nat-b handled sess_nat_01: run over nat relay"

                # 3. Synchronous MeshExecutionBackend (from worker thread) transparently using global relay RPC hook
                backend = MeshExecutionBackend(
                    nid_b,
                    mpid_b,
                    route="http://127.0.0.1:1",
                    token=tok_ab,
                    store=st_a,
                )

                def _worker_ops() -> tuple[str, int, str]:
                    txt = backend.read_file("hello.txt")
                    backend.write_file("written_via_relay.txt", "relay e2ee ok")
                    exec_res = backend.run("cat written_via_relay.txt")
                    return txt, exec_res.exit_code, exec_res.stdout

                read_txt, code, out = await asyncio.to_thread(_worker_ops)
                assert read_txt == "from nat peer b\n"
                assert code == 0
                assert out == "relay e2ee ok"

                # 4. Zero-trust ACL still rejects missing write_files over relay RPC
                st_b.upsert_peer(
                    node_id=nid_a,
                    mesh_id=st_a.get_identity().mesh_id,
                    display_name="NAT-Laptop-A",
                    routes=["http://127.0.0.1:1"],
                    active_route="http://127.0.0.1:1",
                    outbound_token=tok_ba,
                    inbound_token=tok_ab,
                    permissions=["read_projects", "read_files"],
                    status="online",
                )
                with pytest.raises(PermissionError):
                    await asyncio.to_thread(backend.write_file, "blocked.txt", "nope")
            finally:
                await chan_a.stop()
                await chan_b.stop()

        asyncio.run(_run_relay_flow())
    finally:
        ss_a.close()
        ss_b.close()


class _SyncTestClientTransport(httpx.BaseTransport):
    """Carries a backend's requests into a paired node's in-memory app."""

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


@pytest.fixture
def mesh_files(tmp_path: Path):
    """The file tools bound to a paired node: the project's ``mesh://`` root and its folder over there."""
    st_a, st_b, _coord_a, _coord_b, _app_a, app_b = _pair_nodes(tmp_path)
    nid_b = st_b.get_identity().node_id
    repo_b = tmp_path / "repo_b_files"
    repo_b.mkdir()
    pid = _reg_proj(st_b, "remote_repo", repo_b, repo_fp="fp_files_1")
    with TestClient(app_b, base_url="http://127.0.0.1:18200") as tc_b:
        transport_b = _SyncTestClientTransport(tc_b)
        set_mesh_backend_factory(
            lambda tgt: MeshExecutionBackend(
                tgt.node_id,
                tgt.project_id,
                route="http://127.0.0.1:18200",
                token=st_a.get_peer(nid_b).outbound_token,
                store=st_a,
                transport=transport_b,
            )
        )
        yield f"mesh://{nid_b}/{pid}", repo_b


def _call_tool(tool: Any, **kwargs: Any) -> str:
    if hasattr(tool, "execute") and callable(tool.execute):
        res = asyncio.run(tool.execute("tc_wave23a", kwargs, None, None))
        return "".join(str(getattr(c, "text", "") or "") for c in (getattr(res, "content", None) or ()))
    return str(tool(**kwargs))


def test_wave23a_native_mesh_uri_file_tools(mesh_files):
    root_uri, repo_b = mesh_files
    (repo_b / "src").mkdir()
    (repo_b / "src" / "main.py").write_text("VALUE = 1\n# needle marker\n", encoding="utf-8")
    (repo_b / "README.md").write_text("# Remote Repo\n", encoding="utf-8")
    main_uri = f"{root_uri}/src/main.py"

    # Read-before-edit gate: edit before reading must be refused
    stale_err = _call_tool(file_edit.edit, file_path=main_uri, old_string="VALUE = 1", new_string="VALUE = 2")
    assert "read" in stale_err.lower()

    # Read -> Edit -> Read round-trip succeeds seamlessly via mesh:// URI
    read_out = _call_tool(file_read.execute, file_path=main_uri)
    assert "VALUE = 1" in read_out
    edit_out = _call_tool(file_edit.edit, file_path=main_uri, old_string="VALUE = 1", new_string="VALUE = 42")
    assert edit_out.startswith("Edited ")
    assert (repo_b / "src" / "main.py").read_text(encoding="utf-8") == "VALUE = 42\n# needle marker\n"

    # Write new file via mesh:// URI
    new_uri = f"{root_uri}/src/new_module.py"
    write_out = _call_tool(file_write.execute, file_path=new_uri, content="def ping():\n    return 'pong'\n")
    assert write_out.startswith("Wrote ")
    assert (repo_b / "src" / "new_module.py").exists()

    # List, Glob, and Grep work directly over mesh:// URIs
    ls_out = _call_tool(file_list.list_dir, path=f"{root_uri}/src")
    assert "main.py" in ls_out and "new_module.py" in ls_out

    glob_out = _call_tool(file_glob.glob_tool, pattern="**/*.py", path=root_uri)
    assert main_uri in glob_out and new_uri in glob_out

    grep_out = _call_tool(file_grep.grep, pattern="needle", path=root_uri, output_mode="content")
    assert f"{main_uri}:2:# needle marker" in grep_out

    # Path traversal over mesh:// URI is strictly blocked
    trav = _call_tool(file_read.execute, file_path=f"{root_uri}/../secrets.txt")
    assert trav.startswith("Error")


def _patch(*lines: str) -> str:
    return "\n".join(["*** Begin Patch", *lines, "*** End Patch"])


def _texts(folder: Path) -> dict[str, str]:
    return {
        path.relative_to(folder).as_posix(): path.read_text(encoding="utf-8")
        for path in folder.rglob("*") if path.is_file()
    }


def test_wave23a_one_patch_adds_updates_and_deletes_files_on_the_paired_computer(mesh_files):
    root_uri, repo_b = mesh_files
    before = {"main.py": "a = 1\nb = 2\n", "old.py": "old\n"}
    for name, content in before.items():
        (repo_b / name).write_text(content, encoding="utf-8", newline="\n")
    patch = _patch(
        f"*** Add File: {root_uri}/src/new.py", "+x = 1",
        f"*** Update File: {root_uri}/main.py", "@@", " a = 1", "-b = 2", "+b = 20",
        f"*** Delete File: {root_uri}/old.py",
    )

    # Nothing changes over there until the files it changes have been read.
    refused = _call_tool(file_apply_patch.execute, patch=patch)
    assert refused.startswith("Error: read ") and _texts(repo_b) == before

    for name in before:
        _call_tool(file_read.execute, file_path=f"{root_uri}/{name}")
    assert _call_tool(file_apply_patch.execute, patch=patch).splitlines() == [
        f"Added {root_uri}/src/new.py",
        f"Updated {root_uri}/main.py",
        f"Deleted {root_uri}/old.py",
    ]
    assert _texts(repo_b) == {"src/new.py": "x = 1\n", "main.py": "a = 1\nb = 20\n"}


def test_wave23a_a_patch_over_the_peers_write_limit_changes_nothing(mesh_files, monkeypatch):
    """The tool checks the limit the receiving computer enforces, before the first file is written."""
    root_uri, repo_b = mesh_files
    monkeypatch.setattr(remote_ops, "_MAX_WRITE_BYTES", 64)

    at_limit = _patch(f"*** Add File: {root_uri}/fits.txt", "+" + "x" * 63)
    assert _call_tool(file_apply_patch.execute, patch=at_limit) == f"Added {root_uri}/fits.txt"
    assert (repo_b / "fits.txt").stat().st_size == 64

    too_long = _patch(
        f"*** Add File: {root_uri}/small.txt", "+small",
        f"*** Add File: {root_uri}/long.txt", "+" + "x" * 64,
        f"*** Update File: {root_uri}/fits.txt", "@@", "-" + "x" * 63, "+" + "y" * 64,
    )
    assert _call_tool(file_apply_patch.execute, patch=too_long).splitlines() == [
        f"Error: {root_uri}/long.txt exceeds max write size 64 bytes",
        f"Error: {root_uri}/fits.txt exceeds max write size 64 bytes",
    ]
    assert _texts(repo_b) == {"fits.txt": "x" * 63 + "\n"}


def test_wave23a_a_patch_that_fails_halfway_leaves_no_change_to_undo(mesh_files, tmp_path, monkeypatch):
    root_uri, repo_b = mesh_files
    before = {"main.py": "a = 1\n", "old.py": "old\n"}
    for name, content in before.items():
        (repo_b / name).write_text(content, encoding="utf-8", newline="\n")
        _call_tool(file_read.execute, file_path=f"{root_uri}/{name}")
    write_file = MeshExecutionBackend.write_file

    def _loses_the_peer(self, rel_path: str, content: str, **kwargs: Any) -> dict[str, Any]:
        if rel_path == "last.py":
            raise ConnectionError("peer went away")
        return write_file(self, rel_path, content, **kwargs)

    monkeypatch.setattr(MeshExecutionBackend, "write_file", _loses_the_peer)
    sessions = SessionStore(root_path=tmp_path / "sessions")
    sessions._open("s1", create_if_missing=True)
    bound = _store.set(SessionNodeWriter(sessions, "s1")), _current_turn_id.set("turn")
    try:
        result = _call_tool(file_apply_patch.execute, patch=_patch(
            f"*** Update File: {root_uri}/main.py", "@@", "-a = 1", "+a = 2",
            f"*** Delete File: {root_uri}/old.py",
            f"*** Add File: {root_uri}/first.py", "+first",
            f"*** Add File: {root_uri}/last.py", "+last",
        ))
    finally:
        _store.reset(bound[0])
        _current_turn_id.reset(bound[1])

    assert result == "Error: mesh patch failed and rolled back cleanly: peer went away"
    assert _texts(repo_b) == before
    # What the turn recorded agrees: a change still listed would block its Undo.
    journal = {row["path"].rsplit("/", 1)[-1]: row
               for row in CheckpointStore(sessions._session_dir("s1")).list_file_history("turn")}
    assert set(journal) == {"main.py", "old.py", "first.py", "last.py"}
    for name, row in journal.items():
        assert (row["before"]["kind"], row["before"].get("digest")) == (
            row["after"]["kind"], row["after"].get("digest")), name


def test_wave23a_persistent_replicated_continuity_hub(tmp_path: Path):
    st_a, st_b, coord_a, _coord_b, _app_a, _app_b = _pair_nodes(tmp_path)
    nid_a = st_a.get_identity().node_id
    nid_b = st_b.get_identity().node_id

    hub_a = MeshContinuityHub(store=st_a)
    sid = "sess_collab_99"
    hub_a.update_presence(sid, node_id=nid_a, device_name="Laptop-A", active_file="app.py", cursor_line=17)
    ok_a, lease_a = hub_a.acquire_lease(sid, node_id=nid_a, ttl_s=60.0)
    assert ok_a is True
    assert lease_a.holder_node_id == nid_a

    # Clipboard contains sensitive token -> scrubbed before CRDT replication
    clip_a = hub_a.push_clipboard(
        "copy sk-proj-secretmaterial0123456789abcdefghij here",
        source_node_id=nid_a,
        workspace_id="default",
    )
    assert clip_a.redacted is True
    assert "sk-proj-secretmaterial" not in clip_a.text

    # Replicate A <-> B via MeshCoordinator delta sync
    sync_res = asyncio.run(coord_a.sync_with_peer(nid_b))
    assert sync_res["ok"] is True

    # Simulate fresh process / worker restart on Node B instantiating a clean hub backed by st_b
    hub_b = MeshContinuityHub(store=st_b)

    async def _verify_b() -> None:
        clip_q = hub_b.subscribe_clipboard("default")
        counts = hub_b.sync_from_crdt(st_b)
        assert counts["clipboard"] >= 1
        delivered_clip = await asyncio.wait_for(clip_q.get(), timeout=1.0)
        assert delivered_clip["type"] == "clipboard.update"
        assert "sk-proj-secretmaterial" not in delivered_clip["text"]
        hub_b.unsubscribe_clipboard(clip_q, "default")

    asyncio.run(_verify_b())

    # Node B sees Node A's live cursor presence and cannot steal Node A's active steering lease
    devices = hub_b.list_presence(sid)
    assert any(d["node_id"] == nid_a and d["active_file"] == "app.py" and d["cursor_line"] == 17 for d in devices)
    ok_b, holder = hub_b.acquire_lease(sid, node_id=nid_b, ttl_s=30.0)
    assert ok_b is False
    assert holder.holder_node_id == nid_a

    # Revoking Node A on Node B tombstones its replicated presence and lease
    st_b.revoke_peer(nid_a, reason="revoked")
    hub_b.revoke_peer(nid_a)
    assert all(d["node_id"] != nid_a for d in hub_b.list_presence(sid))
    assert hub_b.get_lease(sid) is None
