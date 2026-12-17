"""Wave 24A Tests: Unified Single-OS Multi-Computer Mesh Bridge, Live Token Streaming & Cross-Node Approvals."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.remote_machines import forward as _remote_forward
from openprogram.interfaces.server.remote_machines import http_proxy as _remote_http_proxy
from openprogram.interfaces.server.routes.execution import approvals as _routes_approvals
from openprogram.interfaces.server.routes.identity import mesh as _routes_mesh
from openprogram.interfaces.server.routes.identity import mesh_fabric as _routes_mesh_fabric
from openprogram.interfaces.server.websocket_actions import project as _ws_project
from openprogram.interfaces.server.websocket_actions.session import listing as _ws_listing
from openprogram.operations.mesh.approval_bridge import (
    get_mesh_approval_bridge,
    reset_mesh_approval_bridge,
)
from openprogram.operations.mesh.continuity import (
    MeshContinuityHub,
    reset_mesh_continuity_hub,
)
from openprogram.operations.mesh.coordinator import (
    MeshCoordinator,
    reset_mesh_coordinator,
)
from openprogram.operations.mesh.relay_rpc import (
    bootstrap_mesh_relay_rpc,
    register_mesh_relay_rpc_hook,
)
from openprogram.operations.mesh.relay_tunnel import reset_mesh_relay_broker
from openprogram.operations.mesh.turn_stream import (
    get_mesh_turn_stream_broker,
    reset_mesh_turn_stream_broker,
)
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import CapabilitySet, CommandKind
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.waits import DurableWaitStore
from openprogram.runtime.permissions.approvals.escalation import (
    reset_approval_escalation_router,
)
from openprogram.runtime.permissions.approvals.quorum import QuorumApprovalEvaluator
from openprogram.state.mesh_state import (
    ALL_PEER_PERMISSIONS,
    MeshStateStore,
    reset_mesh_state_store,
)
from openprogram.state.session_collab import reset_session_collab_store
from openprogram.state.store.session.session_store import shared as _ss_shared


def _auth_state(port: int = 18100) -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=port,
        allowed_origins=frozenset({f"http://127.0.0.1:{port}"}),
    )


def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(state))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    monkeypatch.setattr(_ss_shared, "_default_store", None)
    return state


@pytest.fixture(autouse=True)
def _clean_wave24a(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_env(tmp_path, monkeypatch)
    register_mesh_relay_rpc_hook(None)
    reset_mesh_turn_stream_broker()
    reset_mesh_approval_bridge()
    reset_mesh_continuity_hub()
    reset_mesh_coordinator()
    reset_mesh_relay_broker()
    reset_mesh_state_store()
    reset_api_key_store()
    reset_approval_escalation_router()
    reset_session_collab_store()
    yield
    register_mesh_relay_rpc_hook(None)
    reset_mesh_turn_stream_broker()
    reset_mesh_approval_bridge()
    reset_mesh_continuity_hub()
    reset_mesh_coordinator()
    reset_mesh_relay_broker()
    reset_mesh_state_store()
    reset_api_key_store()
    reset_approval_escalation_router()
    reset_session_collab_store()


def _wire_transport(apps_by_route: dict[str, FastAPI], *coords: MeshCoordinator) -> None:
    transports = {r: httpx.ASGITransport(app=app) for r, app in apps_by_route.items()}

    def _resolve(route: str) -> httpx.AsyncBaseTransport | None:
        return transports.get(route.rstrip("/"))

    for c in coords:
        c.set_transport_resolver(_resolve)


def _pair_two(
    state_dir: Path,
    tmp_path: Path,
    *,
    route_a: str = "http://127.0.0.1:18100",
    route_b: str = "http://127.0.0.1:18200",
    set_default_a: bool = True,
):
    from openprogram.state import mesh_state as _ms

    st_a = MeshStateStore(state_dir / "agents" / "mesh_federation.db" if set_default_a else tmp_path / "node_a.db")
    if set_default_a:
        _ms._DEFAULT_STORE = st_a
    st_a.update_identity(display_name="MacBook-A")
    st_b = MeshStateStore(tmp_path / "node_b.db")
    st_b.update_identity(display_name="Workstation-B")

    coord_a = MeshCoordinator(store=st_a, local_routes_provider=lambda: [route_a])
    coord_b = MeshCoordinator(store=st_b, local_routes_provider=lambda: [route_b])
    if set_default_a:
        import openprogram.operations.mesh.coordinator as _coord_mod

        _coord_mod._DEFAULT_COORD = coord_a

    app_a = FastAPI()
    app_a.state.mesh_coordinator = coord_a
    auth_a = _auth_state(18100)
    app_a.add_middleware(OwnerAuthMiddleware, auth_state=auth_a, mesh_store=st_a)
    _routes_mesh.register(app_a, coordinator=coord_a)
    _routes_mesh_fabric.register(app_a, coordinator=coord_a)
    _routes_approvals.register(app_a)

    app_b = FastAPI()
    app_b.state.mesh_coordinator = coord_b
    auth_b = _auth_state(18200)
    app_b.add_middleware(OwnerAuthMiddleware, auth_state=auth_b, mesh_store=st_b)
    _routes_mesh.register(app_b, coordinator=coord_b)
    _routes_mesh_fabric.register(app_b, coordinator=coord_b)
    _routes_approvals.register(app_b)

    _wire_transport({route_a: app_a, route_b: app_b}, coord_a, coord_b)

    code_b, _ = st_b.create_pairing_code(label="pair-b", permissions=ALL_PEER_PERMISSIONS)
    asyncio.run(coord_a.join_remote(route_b, code_b, local_routes=[route_a]))
    return st_a, st_b, coord_a, coord_b, app_a, app_b, auth_a, auth_b


class _FakeWsPage:
    def __init__(self) -> None:
        from types import SimpleNamespace

        self.frames: list[dict[str, Any]] = []
        self.state = SimpleNamespace(authority={"kind": "owner", "principal_id": "owner/install/0123456789abcdef"})

    async def send_text(self, text: str) -> None:
        import json

        self.frames.append(json.loads(text))


def test_wave24a_unified_project_session_listing_search_and_revocation(tmp_path: Path):
    state_dir = tmp_path / "home" / ".openprogram"
    st_a, st_b, coord_a, coord_b, app_a, app_b, _auth_a, _auth_b = _pair_two(state_dir, tmp_path)

    # Pair a third computer Node C onto Node A
    route_c = "http://127.0.0.1:18300"
    st_c = MeshStateStore(tmp_path / "node_c.db")
    st_c.update_identity(display_name="GPU-Rig-C")
    coord_c = MeshCoordinator(store=st_c, local_routes_provider=lambda: [route_c])
    app_c = FastAPI()
    app_c.add_middleware(OwnerAuthMiddleware, auth_state=_auth_state(18300), mesh_store=st_c)
    _routes_mesh.register(app_c, coordinator=coord_c)
    _wire_transport(
        {"http://127.0.0.1:18100": app_a, "http://127.0.0.1:18200": app_b, route_c: app_c},
        coord_a,
        coord_b,
        coord_c,
    )
    code_c, _ = st_c.create_pairing_code(label="pair-c", permissions=ALL_PEER_PERMISSIONS)
    asyncio.run(coord_a.join_remote(route_c, code_c, local_routes=["http://127.0.0.1:18100"]))

    nid_b = st_b.get_identity().node_id
    nid_c = st_c.get_identity().node_id

    st_b.upsert_projects(
        nid_b,
        [{"project_id": "proj_b", "name": "Backend Core", "workdir": "/srv/b/core", "session_count": 1}],
    )
    st_b.upsert_sessions(
        nid_b,
        [{"session_id": "sess_b_1", "project_id": "proj_b", "title": "Optimize Mesh Stream", "last_message_preview": "streaming ok"}],
    )
    st_c.upsert_projects(
        nid_c,
        [{"project_id": "proj_c", "name": "Trainer CUDA", "workdir": "/srv/c/cuda", "session_count": 1}],
    )
    st_c.upsert_sessions(
        nid_c,
        [{"session_id": "sess_c_1", "project_id": "proj_c", "title": "Tune Kernel", "last_message_preview": "cuda throughput"}],
    )

    asyncio.run(coord_a.sync_all_peers())

    snap = _ws_project._projects_snapshot("sess_b_1")
    assert snap["status"] == "ready"
    proj_ids = {p["id"]: p for p in snap["projects"]}
    assert f"@{nid_b}/proj_b" in proj_ids
    assert f"@{nid_c}/proj_c" in proj_ids
    assert proj_ids[f"@{nid_b}/proj_b"]["mesh"] is True
    assert snap["current_project_id"] == f"@{nid_b}/proj_b"

    page_all = _ws_listing.build_sessions_page()
    row_map = {r["id"]: r for r in page_all["rows"]}
    assert "sess_b_1" in row_map and row_map["sess_b_1"]["machine_id"] == nid_b
    assert "sess_c_1" in row_map and row_map["sess_c_1"]["machine_id"] == nid_c

    page_b_only = _ws_listing.build_sessions_page(project_id=f"@{nid_b}/proj_b")
    assert [r["id"] for r in page_b_only["rows"]] == ["sess_b_1"]

    # Instant disappearance on peer revocation
    asyncio.run(coord_a.revoke_node(nid_c, reason="test revoke"))
    snap_after = _ws_project._projects_snapshot(None)
    assert f"@{nid_c}/proj_c" not in {p["id"] for p in snap_after["projects"]}
    assert f"@{nid_b}/proj_b" in {p["id"] for p in snap_after["projects"]}


def test_wave24a_live_token_streaming_ws_forward_lease_and_relay_fallback(tmp_path: Path):
    state_dir = tmp_path / "home" / ".openprogram"
    st_a, st_b, coord_a, coord_b, _app_a, app_b, _auth_a, _auth_b = _pair_two(state_dir, tmp_path)
    nid_a = st_a.get_identity().node_id
    nid_b = st_b.get_identity().node_id

    st_b.upsert_projects(nid_b, [{"project_id": "proj_b", "name": "Peer Repo", "workdir": "/tmp/peer_repo"}])
    st_b.upsert_sessions(nid_b, [{"session_id": "sess_stream_b", "project_id": "proj_b", "title": "Live Stream"}])
    asyncio.run(coord_a.sync_all_peers())

    seen_project_ids: list[str | None] = []

    async def _peer_b_stream_handler(session_id: str, content: str, project_id: str | None, emit) -> str:
        seen_project_ids.append(project_id)
        if content == "trigger_error":
            raise RuntimeError("boom_from_peer_b")
        await emit("thinking", {"text": "analyzing workspace"})
        await emit("delta", {"text": "Hello "})
        await emit("tool_start", {"tool": "bash", "cmd": "pytest"})
        await emit("tool_end", {"tool": "bash", "exit_code": 0})
        await emit("delta", {"text": "from B"})
        await emit("diff", {"path": "a.py", "added": 2})
        return "Hello from B"

    coord_b.set_local_stream_handler(_peer_b_stream_handler)

    # 1. WS forward from Computer A page streams live ordered frames from Computer B
    page = _FakeWsPage()
    ok = asyncio.run(
        _remote_forward.forward(
            page,
            {
                "action": "chat",
                "session_id": "sess_stream_b",
                "project_id": f"@{nid_b}/proj_b",
                "content": "run check",
                "client_msg_id": "cid_stream_1",
            },
        )
    )
    assert ok is True
    assert seen_project_ids == ["proj_b"]
    stream = [f for f in page.frames if "frame_type" in f]
    frame_types = [f["frame_type"] for f in stream]
    assert frame_types == ["start", "thinking", "delta", "tool_start", "tool_end", "delta", "diff", "done"]
    deltas = "".join(f["content"] for f in stream if f["frame_type"] == "delta")
    assert deltas == "Hello from B"
    assert stream[-1]["reply_text"] == "Hello from B"
    # The page also gets the frames of a chat on this computer, which draw the reply.
    assert page.frames[0]["type"] == "chat_ack"
    events = [f["data"]["event"] for f in page.frames if f["type"] == "chat_response" and "event" in f["data"]]
    assert "".join(event["text"] for event in events if event["type"] == "text") == "Hello from B"

    # Mirror stream buffer on Node B also contains exact frames & SSE replay respects after_seq
    client_b = TestClient(app_b, base_url="http://127.0.0.1:18200")
    tok_b_from_a = st_a.get_peer(nid_b).outbound_token
    sse_resp = client_b.get(
        "/api/mesh/sessions/sess_stream_b/stream?after_seq=3&once=true",
        headers={"Authorization": f"Bearer {tok_b_from_a}"},
    )
    assert sse_resp.status_code == 200
    assert '"seq": 4' in sse_resp.text and '"seq": 2' not in sse_resp.text

    # 2. Failure emits error instead of silent echo stub
    err_page = _FakeWsPage()
    asyncio.run(
        _remote_forward.forward(
            err_page,
            {"action": "chat", "session_id": "sess_stream_b", "content": "trigger_error", "client_msg_id": "cid_err"},
        )
    )
    assert any(f.get("type") == "operation_error" or f.get("frame_type") == "error" for f in err_page.frames)
    assert "trigger_error" not in "".join(str(f.get("reply_text") or "") for f in err_page.frames)

    # 3. Continuity lease held by a third online peer blocks non-owner streaming turn
    st_b.upsert_peer(
        node_id="peer_c_holder",
        mesh_id=st_b.get_identity().mesh_id,
        display_name="Holder-C",
        routes=["http://127.0.0.1:18399"],
        status="online",
    )
    MeshContinuityHub(store=st_b).acquire_lease("sess_stream_b", node_id="peer_c_holder", ttl_s=60.0)
    with pytest.raises(PermissionError, match="session_lease_held_by_peer"):
        asyncio.run(
            get_mesh_turn_stream_broker().dispatch_streaming_turn(
                coord_a,
                session_id="sess_stream_b",
                content="conflict turn",
                target_node_id=nid_b,
                origin_node_id=nid_a,
            )
        )
    MeshContinuityHub(store=st_b).release_lease("sess_stream_b", node_id="peer_c_holder")

    # 4. E2EE Relay RPC fallback streams JSON frames cleanly when direct HTTP routes are severed
    async def _test_relay_fallback() -> None:
        rpc_a = bootstrap_mesh_relay_rpc(coord_a, loop=asyncio.get_running_loop(), register_global_hook=False)
        rpc_b = bootstrap_mesh_relay_rpc(coord_b, loop=asyncio.get_running_loop(), register_global_hook=False)
        try:
            rpc_a.sync_peer_keys_from_broker()
            rpc_b.sync_peer_keys_from_broker()
            coord_a.set_transport_resolver(lambda _r: httpx.MockTransport(lambda _req: (_ for _ in ()).throw(httpx.ConnectError("down"))))
            relay_page = _FakeWsPage()
            handled = await _remote_forward.forward(
                relay_page,
                {
                    "action": "chat",
                    "session_id": "sess_stream_b",
                    "content": "via relay",
                    "client_msg_id": "cid_relay_1",
                },
            )
            assert handled is True
            assert [f["frame_type"] for f in relay_page.frames if "frame_type" in f][-1] == "done"
            assert "".join(f.get("content", "") for f in relay_page.frames if f.get("frame_type") == "delta") == "Hello from B"
        finally:
            await rpc_a.stop()
            await rpc_b.stop()

    asyncio.run(_test_relay_fallback())


def test_wave24a_http_proxy_middleware_and_cross_computer_approvals_quorum(tmp_path: Path):
    state_dir = tmp_path / "home" / ".openprogram"
    st_a, st_b, coord_a, coord_b, app_a, app_b, auth_a, _auth_b = _pair_two(state_dir, tmp_path)
    nid_a = st_a.get_identity().node_id
    nid_b = st_b.get_identity().node_id

    # Mount project/session endpoints on Node B & RemoteMachineHttpProxyMiddleware on Node A
    @app_b.get("/api/projects/{project_id}/info")
    async def _b_proj_info(project_id: str, request: Request):
        return JSONResponse({
            "project_id": project_id,
            "hop": request.headers.get("x-openprogram-remote-hop"),
            "peer": nid_b,
        })

    @app_b.post("/api/sessions/{session_id}/ping")
    async def _b_sess_ping(session_id: str, request: Request):
        body = await request.json()
        return JSONResponse({"session_id": session_id, "echo": body.get("msg"), "peer": nid_b})

    st_b.upsert_projects(nid_b, [{"project_id": "proj_b", "name": "B App", "workdir": "/srv/b"}])
    st_b.upsert_sessions(nid_b, [{"session_id": "sess_proxy_b", "project_id": "proj_b", "title": "Proxy Target"}])
    asyncio.run(coord_a.sync_all_peers())

    # Override mesh HTTP proxy to use coord_a's in-process ASGI transport via request_peer_http automatically
    proxied_app_a = OwnerAuthMiddleware(_remote_http_proxy.RemoteMachineHttpProxyMiddleware(app_a), auth_a, mesh_store=st_a)
    client_a = TestClient(proxied_app_a, base_url="http://127.0.0.1:18100")
    owner_hdr_a = {"Authorization": f"Bearer {auth_a.token}", "Origin": "http://127.0.0.1:18100"}

    r_proj = client_a.get(f"/api/projects/@{nid_b}/proj_b/info", headers=owner_hdr_a)
    assert r_proj.status_code == 200
    assert r_proj.json() == {"project_id": "proj_b", "hop": "1", "peer": nid_b}

    r_sess = client_a.post(
        "/api/sessions/sess_proxy_b/ping",
        headers=owner_hdr_a,
        json={"msg": "hello-remote"},
    )
    assert r_sess.status_code == 200
    assert r_sess.json()["peer"] == nid_b

    # Now test Cross-Computer Approvals, Four-Eyes Quorum, and Questions
    estore_b = ExecutionStore(tmp_path / "node_b_exec")
    rev_b = estore_b.create_revision(manifest={"entrypoint": "chat"})
    wstore_b = DurableWaitStore(estore_b)
    attempts_b = AttemptStore(estore_b)

    def _open_b_wait(eid: str, kind: str, request: dict[str, Any], policy: dict[str, Any]):
        ex = estore_b.create_execution(
            execution_id=eid,
            run_id=f"run_{eid}",
            session_id="sess_proxy_b",
            revision_id=rev_b.revision_id,
            capabilities=CapabilitySet(
                pause=True,
                safe_point_kinds=("agent.provider.decision.after",),
                state_schema_version=1,
            ),
        )
        leased, reserved = attempts_b.lease(ex.execution_id, expected_version=ex.status_version, owner_id="worker-b")
        attempt, active = attempts_b.activate(leased.attempt_id, generation=leased.generation, expected_execution_version=reserved.status_version)
        return wstore_b.open_wait(
            execution_id=active.execution_id,
            attempt_id=attempt.attempt_id,
            generation=attempt.generation,
            kind=kind,
            request=request,
            policy_snapshot=policy,
            expires_at=9_999_999_999,
        )

    w_simple = _open_b_wait(
        "exec_mesh_b1",
        "approval",
        {"summary": "Deploy service sk-proj-secretmaterial0123456789abcdef", "workspace_id": "default", "tool": "bash"},
        {"version": 1, "allowed_scopes": ["once", "session"]},
    )
    w_quorum = _open_b_wait(
        "exec_mesh_b2",
        "approval",
        {"summary": "Rotate production DB key", "workspace_id": "default", "tool": "rotate_key"},
        {"version": 1, "allowed_scopes": ["once", "session"]},
    )
    QuorumApprovalEvaluator(wait_store=wstore_b).open_quorum(
        approval_id=w_quorum.wait_id,
        workspace_id="default",
        session_id="sess_proxy_b",
        execution_id="exec_mesh_b2",
        action_summary="Rotate production DB key",
        required_approvals=2,
        distinct_principals_only=True,
        created_by="initiator_b",
    )
    w_question = _open_b_wait(
        "exec_mesh_b3",
        "confirm",
        {"prompt": "Proceed with deployment?", "tool": "deploy", "workspace_id": "default"},
        {"version": 1},
    )

    # Wire approval handler on Node B to point at Node B's isolated wait store
    @app_b.post("/api/mesh/waits/{wait_id}/resolve")
    async def _override_wait_resolve_b(wait_id: str, request: Request):
        body = await request.json()
        try:
            res = await asyncio.to_thread(
                get_mesh_approval_bridge().handle_incoming_wait_resolution,
                wait_id,
                decision=str(body.get("decision") or "approve"),
                reason=str(body.get("reason") or ""),
                scope=str(body.get("scope") or "once"),
                actor_principal=str(body.get("actor_principal") or f"{nid_a}/owner"),
                answer=body.get("answer"),
                peer_node_id=nid_a,
                wait_store=wstore_b,
                coord=coord_b,
            )
            return JSONResponse(res)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            msg = str(exc)
            code = 409 if ("duplicate_quorum_voter" in msg or "already terminal" in msg) else 400
            return JSONResponse({"error": msg}, status_code=code)

    # FastAPI keeps first registered route unless ordered carefully -> put route via router insert at front or use custom path?
    # Better: make sure app_b uses Node B's store cleanly by placing our override BEFORE _routes_mesh.register OR inspecting app_b.routes[-1]:
    app_b.routes.insert(0, app_b.routes.pop())

    # Publish Node B waits into mesh:waits CRDT & sync onto Node A
    pub = get_mesh_approval_bridge().publish_local_waits(coord_b, wait_store=wstore_b)
    assert pub["active_count"] == 3
    asyncio.run(coord_a.sync_with_peer(nid_b))

    # Scoped API key on Node A cannot see remote owner mesh waits
    raw_scoped, _ = get_api_key_store().issue_key(
        name="scoped-a",
        workspace_id="ws-a",
        scopes=["approvals:read", "approvals:write"],
    )
    scoped_hdr = {"Authorization": f"Bearer {raw_scoped}", "Origin": "http://127.0.0.1:18100"}
    assert client_a.get("/api/approvals/pending?include_all=true", headers=scoped_hdr).json()["approvals"] == []

    # Unrestricted owner on Node A sees all 3 remote waits with secret scrubbed
    r_pending = client_a.get("/api/approvals/pending?include_all=true", headers=owner_hdr_a)
    assert r_pending.status_code == 200
    waits_a = {w["wait_id"]: w for w in r_pending.json()["approvals"]}
    assert {w_simple.wait_id, w_quorum.wait_id, w_question.wait_id} <= set(waits_a.keys())
    assert "sk-proj-secretmaterial" not in waits_a[w_simple.wait_id]["request"]["summary"]

    # Node A owner approves simple wait -> Node B wait resolves!
    r_dec1 = client_a.post(
        f"/api/approvals/{w_simple.wait_id}/decide",
        headers=owner_hdr_a,
        json={"decision": "approve", "scope": "session", "reason": "approved from A"},
    )
    assert r_dec1.status_code == 200, r_dec1.text
    assert r_dec1.json()["remote"] is True
    assert wstore_b.get_wait(w_simple.wait_id).status.value == "resolved"

    # Node A owner answers confirm/question wait -> Node B wait resolves!
    r_ask = client_a.post(
        f"/api/approvals/{w_question.wait_id}/decide",
        headers=owner_hdr_a,
        json={"decision": "approve", "answer": True},
    )
    assert r_ask.status_code == 200, r_ask.text
    assert wstore_b.get_wait(w_question.wait_id).status.value == "resolved"

    # Four-Eyes Quorum: vote 1 from Node A advances quorum to 1/2 (still pending_quorum!)
    r_q1 = client_a.post(
        f"/api/approvals/{w_quorum.wait_id}/decide",
        headers=owner_hdr_a,
        json={"decision": "approve", "reason": "first eyes from A"},
    )
    assert r_q1.status_code == 200, r_q1.text
    assert r_q1.json()["status"] == "pending_quorum"
    assert wstore_b.get_wait(w_quorum.wait_id).status.value == "open"

    # Second distinct eyes on Node B completes quorum and resolves wait!
    res_q2 = get_mesh_approval_bridge().handle_incoming_wait_resolution(
        w_quorum.wait_id,
        decision="approve",
        actor_principal=f"{nid_b}/second-owner",
        peer_node_id=nid_b,
        wait_store=wstore_b,
        coord=coord_b,
    )
    assert res_q2["wait_resolved"] is True
    assert wstore_b.get_wait(w_quorum.wait_id).status.value == "resolved"
    assert CommandKind.WAIT_ANSWER is not None
