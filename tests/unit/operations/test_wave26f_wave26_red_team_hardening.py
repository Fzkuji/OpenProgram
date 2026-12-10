"""Wave 26F Tests: Adversarial red-team hardening across Waves 26A-26D."""
from __future__ import annotations

import asyncio
import base64
import hashlib
from pathlib import Path
import socket

import pytest

from openprogram.models.auth.tenant_resolver import reset_tenant_resolver_state, select_tenant_deployment
from openprogram.models.providers.schema.validation import validate_tool_arguments
from openprogram.models.providers.streaming.credential_failover import _is_verified_mesh_inference_url
from openprogram.models.providers.types import Tool, ToolCall
from openprogram.operations.mesh.coordinator import MeshCoordinator, reset_mesh_coordinator
from openprogram.operations.mesh.lan_discovery import reset_mesh_lan_discovery
from openprogram.operations.mesh.relay_rpc import build_local_mesh_relay_dispatch
from openprogram.operations.mesh.workspace_sync import MeshSyncError, fetch_chunk_via_relay_rpc
from openprogram.programs.tools.files._edit_match import format_not_found_diagnostic
from openprogram.state import mesh_state as _ms
from openprogram.state.mesh_state import ALL_PEER_PERMISSIONS, MeshStateStore, reset_mesh_state_store
from openprogram.state.provider_pools import (
    ProviderDeployment,
    get_tenant_provider_pool_store,
    reset_tenant_provider_pool_store,
)


@pytest.fixture(autouse=True)
def _isolated_wave26f_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import openprogram.operations.mesh.p2p_nat as p2p_nat
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state))
    monkeypatch.setattr(paths, "get_state_dir", lambda: state)
    monkeypatch.setattr(p2p_nat, "default_stun_servers", lambda: ())
    reset_mesh_lan_discovery()
    reset_mesh_coordinator()
    reset_mesh_state_store()
    reset_tenant_resolver_state()
    reset_tenant_provider_pool_store()
    yield
    reset_mesh_lan_discovery()
    reset_mesh_coordinator()
    reset_mesh_state_store()
    reset_tenant_resolver_state()
    reset_tenant_provider_pool_store()


def test_wave26f_p0_1_tenant_resolver_rejects_loopback_path_pivot_and_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    st = MeshStateStore(db_path=tmp_path / "mesh.db")
    st.update_identity(display_name="Node-Local", mesh_id="m26f-p01")
    nid_b = "node-target-b"
    st.upsert_peer(
        node_id=nid_b,
        mesh_id="m26f-p01",
        display_name="Node-B",
        routes=(),
        permissions=tuple(ALL_PEER_PERMISSIONS),
        status="online",
        outbound_token="tok-peer-b",
    )
    monkeypatch.setattr(_ms, "resolve_mesh_store_for_owner", lambda _owner: st)

    pool = get_tenant_provider_pool_store()
    # Crafted substring pivot trying to smuggle /api/mesh/inference/proxy/ under another node's path.
    pool.upsert_deployment(
        deployment_id="mesh_inf_pivot",
        scope_type="workspace",
        scope_id="ws-p01",
        provider="ollama",
        label="pivot",
        secret_scope_type="workspace",
        secret_scope_id="ws-p01",
        secret_name="MESH_INF_TOK_pivot",
        base_url=f"http://127.0.0.1:18100/api/mesh/nodes/node-wrong/..%2F{nid_b}/api/mesh/inference/proxy/ollama/llama3",
        headers={"X-OpenProgram-Mesh-Node": nid_b},
        model_alias="llama3",
        priority=1,
        enabled=True,
    )
    assert select_tenant_deployment("ollama", workspace_id="ws-p01") is None

    # Encoded traversal on matching prefix must also be rejected.
    pool.upsert_deployment(
        deployment_id="mesh_inf_trav",
        scope_type="workspace",
        scope_id="ws-p01",
        provider="ollama",
        label="trav",
        secret_scope_type="workspace",
        secret_scope_id="ws-p01",
        secret_name="MESH_INF_TOK_trav",
        base_url=f"http://127.0.0.1:18100/api/mesh/nodes/{nid_b}/inference/proxy/..%2Fsecret",
        headers={"X-OpenProgram-Mesh-Node": nid_b},
        model_alias="llama3",
        priority=1,
        enabled=True,
    )
    assert select_tenant_deployment("ollama", workspace_id="ws-p01") is None

    # Exact canonical prefix without traversal resolves cleanly.
    pool.upsert_deployment(
        deployment_id="mesh_inf_good",
        scope_type="workspace",
        scope_id="ws-p01",
        provider="ollama",
        label="good",
        secret_scope_type="workspace",
        secret_scope_id="ws-p01",
        secret_name="MESH_INF_TOK_good",
        base_url=f"http://127.0.0.1:18100/api/mesh/nodes/{nid_b}/inference/proxy/ollama/llama3%3A8b",
        headers={"X-OpenProgram-Mesh-Node": nid_b},
        model_alias="llama3",
        priority=10,
        enabled=True,
    )
    resolved = select_tenant_deployment("ollama", workspace_id="ws-p01")
    assert resolved is not None
    assert resolved.deployment.deployment_id == "mesh_inf_good"


def test_wave26f_p0_2_mesh_url_gate_blocks_dns_rebinding_and_non_mesh_paths(
    monkeypatch: pytest.MonkeyPatch,
):
    import openprogram.host.security.url_policy as url_policy

    dep = ProviderDeployment(
        deployment_id="mesh_inf_n1",
        scope_type="workspace",
        scope_id="ws-1",
        provider="ollama",
        label="mesh-n1",
        secret_scope_type="workspace",
        secret_scope_id="ws-1",
        secret_name="MESH_INF_TOK_n1",
        base_url="http://peer.example:18100/api/mesh/inference/proxy/ollama/llama3",
        region="",
        model_alias="llama3",
        headers={},
        weight=100,
        rpm_limit=None,
        tpm_limit=None,
        billing_mode="byok",
        markup_bps=0,
        priority=1,
        enabled=True,
        created_at=1.0,
        updated_at=1.0,
    )

    # Non-loopback host without mesh inference path -> rejected
    assert _is_verified_mesh_inference_url(dep, "https://attacker.invalid/steal-secret") is False

    # Hostname resolving to AWS metadata IP -> rejected
    monkeypatch.setattr(
        url_policy,
        "resolve_all",
        lambda host, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))],
    )
    assert (
        _is_verified_mesh_inference_url(
            dep, "http://rebind.nip.io:18100/api/mesh/inference/proxy/ollama/llama3"
        )
        is False
    )

    # DNS failure -> fail closed
    monkeypatch.setattr(
        url_policy,
        "resolve_all",
        lambda _h, _p: (_ for _ in ()).throw(socket.gaierror("dns fail")),
    )
    assert (
        _is_verified_mesh_inference_url(
            dep, "https://unreachable.peer.invalid:18100/api/mesh/inference/proxy/ollama/llama3"
        )
        is False
    )

    # Safe resolved peer IP + valid inference path + no traversal -> allowed
    monkeypatch.setattr(
        url_policy,
        "resolve_all",
        lambda host, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )
    assert (
        _is_verified_mesh_inference_url(
            dep, "https://safe.peer.invalid:18100/api/mesh/inference/proxy/ollama/llama3"
        )
        is True
    )
    assert (
        _is_verified_mesh_inference_url(
            dep, "https://safe.peer.invalid:18100/api/mesh/inference/proxy/..%2Fsecret"
        )
        is False
    )


def test_wave26f_p0_3_validation_blocks_non_finite_json_smuggling_and_deep_nesting():
    tool = Tool(
        name="num_tool",
        description="Number tool",
        parameters={
            "type": "object",
            "properties": {
                "config": {
                    "type": "object",
                    "properties": {"threshold": {"type": "number"}},
                },
                "matrix": {"type": "array"},
            },
        },
    )

    # Double-encoded JSON with non-RFC NaN / Infinity must be rejected.
    with pytest.raises(ValueError):
        validate_tool_arguments(
            tool,
            ToolCall(id="nan1", name="num_tool", arguments={"config": '{"threshold": NaN}'}),
        )
    with pytest.raises(ValueError):
        validate_tool_arguments(
            tool,
            ToolCall(id="inf1", name="num_tool", arguments={"matrix": "[Infinity]"}),
        )

    # Direct Python float("nan") must also be rejected cleanly.
    with pytest.raises(ValueError, match="non-finite"):
        validate_tool_arguments(
            tool,
            ToolCall(id="nan2", name="num_tool", arguments={"config": {"threshold": float("nan")}}),
        )

    # Deeply nested structures & nested JSON strings must fail cleanly with ValueError, never RecursionError.
    deep_obj: dict = {}
    cursor = deep_obj
    for _ in range(500):
        nxt: dict = {}
        cursor["k"] = nxt
        cursor = nxt
    cursor["leaf"] = "1"
    deep_tool = Tool(
        name="deep",
        description="Deep",
        parameters={"type": "object", "properties": {"payload": {"type": "object"}}},
    )
    with pytest.raises(ValueError, match="nesting depth"):
        validate_tool_arguments(
            deep_tool,
            ToolCall(id="d1", name="deep", arguments={"payload": deep_obj}),
        )
    deep_res = validate_tool_arguments(
        tool,
        ToolCall(id="d2", name="num_tool", arguments={"matrix": ("[" * 2000) + ("]" * 2000)}),
    )
    assert isinstance(deep_res["matrix"], list)


def test_wave26f_p1_1_2_relay_rpc_sync_quota_validation_and_session_isolation(tmp_path: Path):
    st_a = MeshStateStore(db_path=tmp_path / "a.db")
    st_b = MeshStateStore(db_path=tmp_path / "b.db")
    nid_a = st_a.update_identity(display_name="A", mesh_id="m26f").node_id
    nid_b = st_b.update_identity(display_name="B", mesh_id="m26f").node_id
    st_a.upsert_peer(
        node_id=nid_b, mesh_id="m26f", display_name="B", routes=(),
        permissions=tuple(ALL_PEER_PERMISSIONS), status="online",
    )
    st_b.upsert_peer(
        node_id=nid_a, mesh_id="m26f", display_name="A", routes=(),
        permissions=tuple(ALL_PEER_PERMISSIONS), status="online",
    )
    ws_b = tmp_path / "ws_b"
    ws_b.mkdir()
    st_b.upsert_projects(nid_b, [{"project_id": "p1", "name": "P1", "workdir": str(ws_b)}])
    st_b.upsert_sync_pair(
        "pair-1", repo_fingerprint="fp1", local_project_id="p1", peer_node_id=nid_a, mode="bidirectional"
    )

    # Record a session owned by B and another replicated session owned by a third peer C.
    st_b.record_message(
        "m-b", session_id="sess-b", owner_node_id=nid_b, origin_node_id=nid_b,
        role="user", content="owned-by-b", status="delivered", lamport_ts=1,
    )
    st_b.record_message(
        "m-c", session_id="sess-c", owner_node_id="node-third-c", origin_node_id="node-third-c",
        role="user", content="owned-by-c", status="delivered", lamport_ts=2,
    )

    coord_b = MeshCoordinator(store=st_b)
    dispatch = build_local_mesh_relay_dispatch(coord_b)
    peer_a = st_b.get_peer(nid_a)
    assert peer_a is not None

    async def _run():
        # P1-1: Invalid rel_path and non-string delete entries blocked with 400
        st1, d1 = await dispatch(
            peer_a, "POST", f"/api/mesh/nodes/{nid_b}/sync/apply",
            {"project_id": "p1", "writes": [{"rel_path": "", "sha256": "a" * 64}]},
        )
        assert st1 == 400 and d1["error"] == "invalid_rel_path"

        st2, d2 = await dispatch(
            peer_a, "POST", f"/api/mesh/nodes/{nid_b}/sync/apply",
            {"project_id": "p1", "writes": [], "deletes": [None]},
        )
        assert st2 == 400 and d2["error"] == "invalid_delete_path"

        # P1-1: Total staged upload byte cap evicts old staged chunks across hashes
        part_bytes = b"Z" * (200 * 1024)
        part_b64 = base64.b64encode(part_bytes).decode("ascii")
        # Stage several incomplete 4 MiB uploads to trigger eviction cleanly without OOM.
        for idx in range(90):
            ch_fake = hashlib.sha256(f"fake-{idx}".encode()).hexdigest()
            stp, _ = await dispatch(
                peer_a, "POST", f"/api/mesh/nodes/{nid_b}/sync/chunks/part",
                {
                    "project_id": "p1",
                    "sha256": ch_fake,
                    "offset": 0,
                    "total_size": 1024 * 1024,
                    "chunk_b64": part_b64,
                    "final": False,
                },
            )
            assert stp == 200

        # P1-2: Session history ACLs block invalid sid & third-party session reads
        st_bad_sid, d_bad_sid = await dispatch(peer_a, "GET", "/api/mesh/sessions/bad$sid/messages", None)
        assert st_bad_sid == 400 and d_bad_sid["error"] == "invalid_session_id"

        st_c, d_c = await dispatch(peer_a, "GET", "/api/mesh/sessions/sess-c/messages", None)
        assert st_c == 403 and d_c["error"] == "transitive_session_read_forbidden"

        st_b_ok, d_b_ok = await dispatch(peer_a, "GET", "/api/mesh/sessions/sess-b/messages", None)
        assert st_b_ok == 200 and len(d_b_ok["messages"]) == 1 and d_b_ok["messages"][0]["content"] == "owned-by-b"

    asyncio.run(_run())


def test_wave26f_p1_3_and_p2_1_stream_total_size_consistency_and_edit_hint_polish():
    raw_data = b"hello-stream"
    h = hashlib.sha256(raw_data).hexdigest()

    class _FakeRpc:
        async def call_peer(self, _nid, _method, _path, _body, *, timeout_s=20.0):
            return 200, {"stream_required": True, "size": len(raw_data)}

        async def call_peer_stream(self, _nid, _method, _path, _body, *, on_frame, idle_timeout_s=20.0):
            await on_frame(
                {
                    "offset": 0,
                    "total_size": len(raw_data),
                    "chunk_b64": base64.b64encode(raw_data).decode("ascii"),
                }
            )
            # Inconsistent total_size on done frame must fail closed!
            await on_frame({"done": True, "total_size": len(raw_data) + 5})
            return 200, {"streamed": True}

    with pytest.raises(MeshSyncError, match="inconsistent stream total_size"):
        asyncio.run(fetch_chunk_via_relay_rpc(_FakeRpc(), "node-b", h))

    # P2-1: Dangling "at line" removed from tab vs space hint, clamped preview lines honored.
    text = "class Foo:\n\tdef bar(self):\n\t\treturn 1\n"
    diag = format_not_found_diagnostic(text, "def bar(self):\n    return 1", max_preview_lines=0)
    assert "indentation differs: file uses tabs)" in diag
    assert "at line)" not in diag
