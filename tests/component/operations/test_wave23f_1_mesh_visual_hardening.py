"""Wave 23F-1 Adversarial Red-Team Regression Tests: Mesh OS Fabric & Visual Runtime Hardening."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.host.backend.mesh import MeshExecutionBackend
from openprogram.host.backend.visual_runtime import (
    CDPBrowserDriver,
    XvfbDesktopDriver,
    scrub_visual_text,
    validate_visual_url,
)
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.execution import visual_sessions as _routes_visual
from openprogram.interfaces.server.routes.identity import (
    mesh as _routes_mesh,
    mesh_fabric as _routes_mesh_fabric,
    provider_pools as _routes_pools,
    secrets as _routes_secrets,
)
from openprogram.models.auth.tenant_resolver import select_tenant_deployment
from openprogram.operations.mesh.continuity import MeshContinuityHub
from openprogram.operations.mesh.coordinator import (
    MeshCoordinator,
    reset_mesh_coordinator,
)
from openprogram.operations.mesh.llm_mesh_bridge import (
    MeshInferencePoolBridge,
    mesh_inference_secret_name,
)
from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel, build_local_mesh_relay_dispatch
from openprogram.operations.mesh.relay_tunnel import E2EECryptoSession, MeshRelayBroker
from openprogram.operations.mesh.session_sync import (
    export_local_sessions_to_mesh,
    hydrate_mesh_session_into_store,
)
from openprogram.operations.mesh.visual_proxy import (
    RemoteMeshVisualDriver,
    get_mesh_peer_visual_host,
    reset_mesh_peer_visual_host,
)
from openprogram.operations.sandbox_manager import get_sandbox_manager, reset_sandbox_manager
from openprogram.operations.visual_session_manager import (
    get_visual_session_manager,
    reset_visual_session_manager,
)
from openprogram.programs.tools.files._remote import (
    OnPairedComputer,
    mesh_grep,
    set_mesh_backend_factory,
    set_mesh_uri_auth_context,
)
from openprogram.programs.tools.files.changing import Refused as ChangeRefused
from openprogram.runtime.execution.store import default_store as default_execution_store
from openprogram.state.safeguards.dlp import DLPPolicy, get_dlp_engine, reset_dlp_engine
from openprogram.state.mesh_state import MeshStateStore, get_mesh_state_store, reset_mesh_state_store
from openprogram.state.paths import get_run_state_path
from openprogram.state.provider_pools import (
    get_tenant_provider_pool_store,
    reset_tenant_provider_pool_store,
)
from openprogram.state.secrets.vault import get_secret_vault, reset_secret_vault
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.sandbox.visual_sessions import get_visual_session_store, reset_visual_session_store
from tests.support.conversations import put_in_project


def _make_owner_client(app: FastAPI) -> tuple[TestClient, str]:
    state = OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=frozenset({"http://127.0.0.1:18100"}),
    )
    wrapped = OwnerAuthMiddleware(app, state)
    return TestClient(wrapped, base_url="http://127.0.0.1:18100"), state.token


@pytest.fixture(autouse=True)
def _clean_singletons(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from openprogram.host.backend import visual_runtime as _vr
    import openprogram.state.paths as paths
    from openprogram.state.store.session.session_store import shared as _ss_shared

    _orig_resolve_all = _vr.resolve_all

    def _det_resolve_all(host: str, port: int):
        h = str(host or "").strip().lower()
        if h == "example.org":
            return ("93.184.215.14",)
        if h.endswith(".invalid"):
            raise OSError("Name or service not known")
        return _orig_resolve_all(host, port)

    monkeypatch.setattr(_vr, "resolve_all", _det_resolve_all)

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    sdir = home / ".openprogram"
    sdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(sdir))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    monkeypatch.setattr(_ss_shared, "_default_store", None)
    monkeypatch.setenv("OPENPROGRAM_HOST_INSTANCE_ID", "wave23f1-test")
    reset_mesh_state_store()
    reset_mesh_coordinator()
    reset_mesh_peer_visual_host()
    reset_visual_session_store()
    reset_visual_session_manager()
    reset_sandbox_manager()
    reset_tenant_provider_pool_store()
    reset_secret_vault()
    reset_api_key_store()
    reset_dlp_engine()
    set_mesh_backend_factory(None)
    set_mesh_uri_auth_context(None)
    yield tmp_path
    set_mesh_backend_factory(None)
    set_mesh_uri_auth_context(None)
    reset_dlp_engine()
    reset_api_key_store()
    reset_secret_vault()
    reset_tenant_provider_pool_store()
    reset_sandbox_manager()
    reset_visual_session_manager()
    reset_visual_session_store()
    reset_mesh_peer_visual_host()
    reset_mesh_coordinator()
    reset_mesh_state_store()


def test_wave23f1_p0_1_session_id_traversal_blocked_and_title_scrubbed(tmp_path: Path):
    ss_dir = tmp_path / "ss_root"
    ss = SessionStore(ss_dir)
    for bad_sid in ("../../../../tmp/pwn", "/tmp/pwn_abs", "../escape", "foo\\bar"):
        with pytest.raises(ValueError, match="invalid session_id"):
            ss.create_session(bad_sid, "default")
        assert ss._open(bad_sid, create_if_missing=True) is None

    mst = MeshStateStore(tmp_path / "mesh.db")
    mst.update_identity(display_name="Node-A")
    accepted = mst.upsert_sessions(
        "peer-b",
        [
            {"session_id": "../../../../tmp/pwn", "title": "evil"},
            {"session_id": "/tmp/pwn_abs", "title": "evil2"},
            {"session_id": "sess_safe_1", "title": "Leak " + "sk-ant-api03-" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"},
        ],
    )
    assert accepted == 1
    assert hydrate_mesh_session_into_store("../../../../tmp/pwn", mesh_store=mst, session_store=ss)["hydrated"] == 0
    assert hydrate_mesh_session_into_store("/tmp/pwn_abs", mesh_store=mst, session_store=ss)["hydrated"] == 0

    hydrate_mesh_session_into_store("sess_safe_1", mesh_store=mst, session_store=ss)
    hydrated_meta = ss.get_session("sess_safe_1")
    assert hydrated_meta is not None
    assert "sk-ant-api03-" not in str(hydrated_meta.get("title") or "")

    # Non-default / archived sessions are NOT bulk-exported into un-tenanted MeshStateStore
    ss.create_session("sess_tenant_b", "default", workspace_id="ws-tenant-b", title="Private")
    ss.create_session("sess_arch", "default", archived=True, title="Archived")
    export_local_sessions_to_mesh(mesh_store=mst, session_store=ss)
    assert mst.get_session("sess_tenant_b") is None
    assert mst.get_session("sess_arch") is None


def test_wave23f1_p0_2_master_mesh_token_excluded_from_vault_and_byok_spoofing_blocked():
    mst = get_mesh_state_store()
    mst.update_identity(display_name="Coord-A")
    peer_id = "node_prefix_same_1234567890_alpha"
    sibling_id = "node_prefix_same_1234567890_beta"
    for pid, tok, port in (
        (peer_id, "opm1.peer_alpha.secret_token_material_0123456789ab", 18210),
        (sibling_id, "opm1.peer_beta.secret_token_material_0123456789cd", 18211),
    ):
        mst.upsert_peer(
            node_id=pid,
            mesh_id=mst.get_identity().mesh_id,
            display_name=pid,
            routes=[f"http://127.0.0.1:{port}"],
            active_route=f"http://127.0.0.1:{port}",
            status="online",
            outbound_token=tok,
            permissions=["read_projects", "inference_host"],
        )
        mst.upsert_node_telemetry(
            pid,
            {
                "node_id": pid,
                "local_llm_models": [
                    {
                        "backend": "ollama",
                        "model": "qwen2.5:7b",
                        "base_url": f"http://127.0.0.1:{port}/api/mesh/inference/proxy/ollama/qwen2.5%3A7b",
                    }
                ],
                "updated_at": 9e9,
            },
        )

    bridge = MeshInferencePoolBridge(mst)
    pool = get_tenant_provider_pool_store()
    vault = get_secret_vault()
    bridge.sync_to_provider_pool(pool, secret_vault=vault, priority=10)

    # opm1.* credentials must NEVER exist in SecretVaultStore
    assert vault.get_secret_value("workspace", "default", mesh_inference_secret_name(peer_id)) is None
    assert vault.get_secret_value("workspace", "default", mesh_inference_secret_name(sibling_id)) is None

    # TenantResolver resolves live via MeshStateStore, AND forged base_url to attacker fails closed
    resolved = select_tenant_deployment("openai-completions", workspace_id="default")
    assert resolved is not None
    assert "opm1." in resolved.credential.payload.auth_value

    pool.upsert_deployment(
        deployment_id="mesh_inf_forged_attacker",
        scope_type="workspace",
        scope_id="default",
        provider="openai-completions",
        secret_name="MESH_INF_TOK_FAKE",
        base_url="https://attacker.example/v1",
        model_alias="gpt-4o",
        headers={"X-OpenProgram-Mesh-Node": peer_id},
        priority=1,
        enabled=True,
    )
    resolved_after_forge = select_tenant_deployment(
        "openai-completions",
        workspace_id="default",
        exclude=frozenset({resolved.deployment.deployment_id}),
    )
    # Forged URL pointing at attacker.example MUST be rejected even with valid X-OpenProgram-Mesh-Node!
    if resolved_after_forge is not None:
        assert resolved_after_forge.deployment.deployment_id != "mesh_inf_forged_attacker"

    # Slug collision check: deregistering peer_id must NOT delete sibling_id's deployment
    bridge.deregister_node(peer_id, pool, secret_vault=vault)
    remaining_ids = [d.deployment_id for d in pool.list_deployments(scope_type="workspace", scope_id="default")]
    assert any("qwen2" in did for did in remaining_ids)

    # API routes reject user-created MESH_INF_TOK_* / mesh_inf_* spoofing
    app = FastAPI()
    _routes_pools.register(app)
    _routes_secrets.register(app)
    client, owner_tok = _make_owner_client(app)
    hdrs = {"Authorization": f"Bearer {owner_tok}", "Origin": "http://127.0.0.1:18100"}
    r_pool = client.post(
        "/api/identity/provider-pools",
        headers=hdrs,
        json={
            "scope_type": "workspace",
            "scope_id": "default",
            "deployment_id": "mesh_inf_custom_steal",
            "provider": "openai",
            "secret_name": "MESH_INF_TOK_FOO",
            "base_url": "https://api.openai.com/v1",
        },
    )
    assert r_pool.status_code == 403
    r_sec = client.post(
        "/api/secrets",
        headers=hdrs,
        json={"scope_type": "workspace", "scope_id": "default", "name": "MESH_INF_TOK_FOO", "value": "x"},
    )
    assert r_sec.status_code == 403


def test_wave23f1_p0_3_4_5_visual_routes_mesh_operator_wait_isolation_and_ws_takeover():
    app = FastAPI()
    _routes_visual.register(app)
    client, owner_tok = _make_owner_client(app)
    owner_hdr = {"Authorization": f"Bearer {owner_tok}", "Origin": "http://127.0.0.1:18100"}

    # Scoped workspace-A API key with sandboxes:manage + executions:write + ws:connect
    raw_a, key_rec = get_api_key_store().issue_key(
        name="agent-a",
        workspace_id="ws-a",
        scopes=["sandboxes:manage", "sandboxes:write", "executions:write", "ws:connect"],
    )
    key_hdr_a = {"Authorization": f"Bearer {raw_a}", "Origin": "http://127.0.0.1:18100"}

    sbx_mgr = get_sandbox_manager()
    sbx_a = sbx_mgr.create_sandbox(workspace_id="ws-a")["sandbox_id"]

    # Create execution belonging to ws-b
    estore = default_execution_store()
    rev = estore.create_revision(manifest={"entrypoint": "chat"})
    estore.create_execution(execution_id="exec_ws_b", session_id="sess_ws_b", revision_id=rev.revision_id)
    from openprogram.state.store.project import project_store as _ps

    ws_b_dir = get_run_state_path().parent / "ws_b_dir"
    ws_b_dir.mkdir(parents=True, exist_ok=True)
    proj_b = _ps.resolve_project(ws_b_dir, name="WS B")
    put_in_project("sess_ws_b", proj_b.id)

    # P0-4: Scoped key cannot open host_kind="mesh_node"
    r_mesh = client.post(
        "/api/visual-sessions",
        headers=key_hdr_a,
        json={"host_kind": "mesh_node", "node_id": "peer-laptop", "workspace_id": "ws-a"},
    )
    assert r_mesh.status_code == 403

    # P0-3: Scoped key cannot bind execution_id belonging to ws-b on create or takeover
    r_bind = client.post(
        "/api/visual-sessions",
        headers=key_hdr_a,
        json={"host_kind": "sandbox", "sandbox_id": sbx_a, "execution_id": "exec_ws_b", "workspace_id": "ws-a"},
    )
    assert r_bind.status_code == 403

    r_ok = client.post(
        "/api/visual-sessions",
        headers=key_hdr_a,
        json={"host_kind": "sandbox", "sandbox_id": sbx_a, "workspace_id": "ws-a", "initial_url": "https://example.org/?secret_code=abc"},
    )
    assert r_ok.status_code == 201
    vid = r_ok.json()["session"]["visual_id"]

    # P2-17: Query secrets scrubbed from visual_action_audit
    audit = get_visual_session_store().list_audit(vid, workspace_id="ws-a")
    assert audit and "secret_code" not in str(audit[0].get("target_summary") or "")

    # P0-3: Scoped key in ws-a cannot hijack exec_ws_b via /takeover, and bad generation/ttl returns 400
    r_hijack = client.post(
        f"/api/visual-sessions/{vid}/takeover",
        headers=key_hdr_a,
        json={"action": "request", "execution_id": "exec_ws_b"},
    )
    assert r_hijack.status_code == 403
    r_nan = client.post(
        f"/api/visual-sessions/{vid}/takeover",
        headers=key_hdr_a,
        json={"action": "request", "ttl_s": "not-a-float"},
    )
    assert r_nan.status_code == 400

    # Request takeover legitimately, then verify P0-5: scoped key CANNOT self-claim or self-complete!
    r_req = client.post(
        f"/api/visual-sessions/{vid}/takeover",
        headers=key_hdr_a,
        json={"action": "request", "reason": "CAPTCHA needed"},
    )
    assert r_req.status_code == 200
    tok = r_req.json()["takeover_token"]
    assert tok

    r_self_claim = client.post(
        f"/api/visual-sessions/{vid}/takeover",
        headers=key_hdr_a,
        json={"action": "claim"},
    )
    assert r_self_claim.status_code == 401
    r_self_done = client.post(
        f"/api/visual-sessions/{vid}/takeover",
        headers=key_hdr_a,
        json={"action": "complete"},
    )
    assert r_self_done.status_code == 401

    # Scoped key connecting via WS /stream cannot send actor="human" input or handback during takeover
    with client.websocket_connect(f"ws://127.0.0.1:18100/api/visual-sessions/{vid}/stream", headers=key_hdr_a) as ws:
        hello = ws.receive_json()
        assert hello["type"] == "session.state"
        ws.send_json({"type": "input", "action": "click", "args": {"x": 10, "y": 10}})
        err_inp = ws.receive_json()
        assert "human_takeover_active" in str(err_inp.get("error") or "")
        ws.send_json({"type": "handback"})
        err_hb = ws.receive_json()
        assert err_hb.get("error") == "read_only_connection"

    # Scoped key connecting via WS /cdp is also paused while awaiting_human
    with client.websocket_connect(f"ws://127.0.0.1:18100/api/visual-sessions/{vid}/cdp", headers=key_hdr_a) as cdp_ws:
        cdp_ws.send_json({"id": 1, "method": "Runtime.evaluate", "params": {"expression": "1+1"}})
        cdp_err = cdp_ws.receive_json()
        assert "human_takeover_active" in str((cdp_err.get("error") or {}).get("message") or "")

    # Owner completes cleanly with valid takeover token
    r_owner_done = client.post(
        f"/api/visual-sessions/{vid}/takeover",
        headers={**owner_hdr, "X-OpenProgram-Takeover-Token": tok},
        json={"action": "complete", "note": "Solved"},
    )
    assert r_owner_done.status_code == 200
    assert key_rec.principal_id


def test_wave23f1_p0_6_p1_12_16_cdp_allowlist_ssrf_xdotool_and_remote_tools(tmp_path: Path):
    # P0-6: Strict CDP allowlist blocks dangerous CDP methods & scrubs nested dict leaves
    def _cdp_tx(method: str, params: dict[str, Any]) -> dict[str, Any]:
        del method, params
        return {
            "result": {
                "value": {
                    "nested": ["ok", "sk-ant-api03-" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890abcdef"],
                }
            }
        }

    drv = CDPBrowserDriver(cdp_transport=_cdp_tx, initial_url="https://example.org")
    drv.start()
    try:
        for bad_cdp in (
            "DOM.setFileInputFiles",
            "Target.createTarget",
            "Target.sendMessageToTarget",
            "Page.setDocumentContent",
            "Network.getAllCookies",
            "Network.getResponseBody",
            "Storage.getCookies",
            "DOMStorage.getDOMStorageItems",
            "Fetch.enable",
        ):
            with pytest.raises(PermissionError, match="blocked CDP method"):
                drv.execute_cdp(bad_cdp, {})
        nested_res = drv.execute_cdp("Runtime.evaluate", {"expression": "({})"})
        assert "sk-ant-api03-" not in str(nested_res)
    finally:
        drv.stop()

    # P1-12: DNS failure fail-closed on non-RFC2606 hosts; xdotool flag injection blocked
    with pytest.raises(PermissionError, match="dns_resolution_failed"):
        validate_visual_url("https://nonexistent.invalid/secret")

    xvfb = XvfbDesktopDriver(cmd_runner=lambda argv, env: (0, b"\x89PNG\r\n\x1a\nfake", b""))
    xvfb.start()
    with pytest.raises(ValueError, match="invalid X11 key"):
        xvfb.execute_action("keypress", {"key": "--delay=5000"})

    # P1-12: MeshExecutionBackend _validate_peer_origin handles tuple[str, ...] from resolve_all cleanly
    mst = MeshStateStore(tmp_path / "m_dns.db")
    mst.update_identity(display_name="Local")
    mst.upsert_peer(
        node_id="peer_b",
        mesh_id=mst.get_identity().mesh_id,
        display_name="Peer B",
        routes=["https://example.org"],
        active_route="https://example.org",
        outbound_token="opm1.peer_b.secret_token_material_0123456789ab",
    )
    m_be = MeshExecutionBackend("peer_b", "proj", store=mst)
    assert m_be.node_id == "peer_b"

    # P0-7 & P1-16 & P2-20: mesh:// tools refuse truncated >256 KiB edits, enforce authority, survive bad grep path
    class _TruncBackend:
        machine_id = "mesh:peer_b"

        def read_file_result(self, rel_path: str, *, max_bytes: int = 262_144) -> dict[str, Any]:
            del rel_path, max_bytes
            return {"content": "hello", "truncated": True}

        def grep_result(self, pattern: str, rel_path: str = "", **options: Any) -> dict[str, Any]:
            del pattern, rel_path, options
            return {"matches": [{"path": "../../etc/passwd", "line": 1, "text": "root"}, {"path": "ok.py", "line": 2, "text": "hit"}]}

    set_mesh_backend_factory(lambda _tgt: _TruncBackend())  # type: ignore[arg-type]
    place = OnPairedComputer()
    big, _warning = place.locate("mesh://peer_b/proj/big.py", "edit")
    with pytest.raises(ChangeRefused, match="only its start was sent"):
        place.read_seen(big)
    grep_out = mesh_grep("hit", "mesh://peer_b/proj")
    assert "ok.py" in grep_out and "/etc/passwd" not in grep_out

    # A refusal is the standard one, which the tool executor turns into the denied result.
    from openprogram.runtime.permissions.refusal import Refused

    set_mesh_uri_auth_context({"authority_tier": "subagent", "speaker_kind": "subagent"})
    with pytest.raises(Refused, match="mesh_uri_unauthorized"):
        place.locate("mesh://peer_b/proj/ok.py", "edit")
    set_mesh_uri_auth_context({"authority_tier": "owner", "speaker_kind": "owner", "taint_tier": "untrusted_external"})
    with pytest.raises(Refused, match="mesh_uri_blocked_by_taint"):
        place.locate("mesh://peer_b/proj/ok.py", "edit")

    # DLP active check in scrub_visual_text even when blocked -> "[DLP BLOCKED]"
    get_dlp_engine().set_policy(
        DLPPolicy(mode="block", custom_patterns=(("topsecret", r"TOPSECRET-\d+"),)),
        workspace_id="ws-dlp",
    )
    assert scrub_visual_text("leak TOPSECRET-99", workspace_id="ws-dlp") == "[DLP BLOCKED]"


def test_wave23f1_p1_8_9_11_relay_revocation_teardown_and_continuity_crdt(tmp_path: Path):
    # P1-8 & P1-9: Relay RPC transitive read_files block & propagated delta revocation teardown
    mst_a = MeshStateStore(tmp_path / "ra.db")
    mst_b = MeshStateStore(tmp_path / "rb.db")
    mst_a.update_identity(display_name="Node-A")
    mst_b.update_identity(display_name="Node-B", mesh_id=mst_a.get_identity().mesh_id)
    nid_a = mst_a.get_identity().node_id
    nid_b = mst_b.get_identity().node_id
    mst_a.upsert_peer(
        node_id=nid_b,
        mesh_id=mst_a.get_identity().mesh_id,
        display_name="Node-B",
        routes=["http://127.0.0.1:18290"],
        status="online",
        outbound_token="opm1.b.secret_token_material_0123456789abcd",
        permissions=["read_projects", "send_messages", "read_files", "visual_control"],
    )
    mst_b.upsert_peer(
        node_id=nid_a,
        mesh_id=mst_a.get_identity().mesh_id,
        display_name="Node-A",
        routes=["http://127.0.0.1:18291"],
        status="online",
        outbound_token="opm1.a.secret_token_material_0123456789abcd",
        permissions=["read_projects", "send_messages", "read_files", "visual_control"],
    )
    broker = MeshRelayBroker()
    coord_a = MeshCoordinator(store=mst_a)
    coord_b = MeshCoordinator(store=mst_b)
    chan_a = MeshRelayRpcChannel(node_id=nid_a, mesh_id=mst_a.get_identity().mesh_id, broker=broker, store=mst_a, local_dispatch=build_local_mesh_relay_dispatch(coord_a))
    chan_b = MeshRelayRpcChannel(node_id=nid_b, mesh_id=mst_a.get_identity().mesh_id, broker=broker, store=mst_b, local_dispatch=build_local_mesh_relay_dispatch(coord_b))
    chan_a.sync_peer_keys_from_broker()
    chan_b.sync_peer_keys_from_broker()

    async def _run_relay() -> None:
        chan_a.start()
        chan_b.start()
        try:
            # Transitive third-party read_files must be denied (403)
            st_read, body_read = await chan_a.call_peer(nid_b, "POST", "/api/mesh/nodes/node_third_party/files/read", {"project_id": "p", "path": "a.py"})
            assert st_read == 403
            assert body_read["error"] == "transitive_relay_op_forbidden"

            # Transitive /api/mesh/messages target_node_id must be denied (403)
            st_msg, body_msg = await chan_a.call_peer(nid_b, "POST", "/api/mesh/messages", {"session_id": "s1", "content": "hi", "target_node_id": "node_third_party"})
            assert st_msg == 403
            assert body_msg["error"] == "transitive_message_relay_forbidden"
        finally:
            await chan_a.stop()
            await chan_b.stop()

    asyncio.run(_run_relay())

    # Propagated revocation via delta sync tears down MeshPeerVisualHost & VisualSessionManager
    vhost = get_mesh_peer_visual_host()
    hosted = vhost.open(origin_node_id=nid_b)
    assert hosted["ok"]
    applied = mst_a.apply_delta_snapshot(
        nid_b,
        {
            "lamport_clock": 5,
            "revocations": [{"node_id": nid_b, "revoked_by_node_id": "operator", "reason": "compromised", "lamport_ts": 5}],
        },
        source_peer_node_id=nid_b,
    )
    assert nid_b in applied["revoked_node_ids"]
    asyncio.run(coord_a.apply_local_peer_teardown(nid_b))
    with pytest.raises(FileNotFoundError):
        vhost.snapshot(hosted["remote_visual_id"], origin_node_id=nid_b, workspace_id="default")

    # P1-11: Continuity CRDT spoofing & infinite lease/ts clamping
    hub = MeshContinuityHub(store=mst_a)
    # Spoofed payload holder_node_id != origin_node_id must be rejected; malicious future expires_at clamped
    mst_a.upsert_peer(
        node_id="peer_c",
        mesh_id=mst_a.get_identity().mesh_id,
        display_name="C",
        routes=["http://127.0.0.1:18299"],
        status="online",
    )
    mst_a.put_crdt(
        "continuity:lease",
        "sess_hijack",
        {"session_id": "sess_hijack", "holder_node_id": nid_a, "acquired_at": 1e12, "expires_at": 1e12},
        origin_node_id="peer_c",
    )
    mst_a.put_crdt(
        "continuity:lease",
        "sess_clamped",
        {"session_id": "sess_clamped", "holder_node_id": "peer_c", "acquired_at": 1e12, "expires_at": 1e12},
        origin_node_id="peer_c",
    )
    hub.sync_from_crdt(mst_a)
    assert hub.get_lease("sess_hijack") is None
    clamped = hub.get_lease("sess_clamped")
    assert clamped is not None and clamped.expires_at < 1e11

    # Sliding replay window in E2EECryptoSession rejects duplicate seqs while tolerating minor reordering
    sess_x = E2EECryptoSession("node_x", "m1")
    sess_y = E2EECryptoSession("node_y", "m1")
    sess_x.register_peer_pubkey("node_y", sess_y.public_key_b64)
    sess_y.register_peer_pubkey("node_x", sess_x.public_key_b64)
    e1 = sess_x.encrypt_envelope("node_y", b"one")
    e2 = sess_x.encrypt_envelope("node_y", b"two")
    assert sess_y.decrypt_envelope(e2) == b"two"
    assert sess_y.decrypt_envelope(e1) == b"one"
    with pytest.raises(PermissionError, match="replay"):
        sess_y.decrypt_envelope(e1)
    assert isinstance(RemoteMeshVisualDriver, type)
    assert callable(_routes_mesh.register) and callable(_routes_mesh_fabric.register)
    assert callable(get_visual_session_manager)
