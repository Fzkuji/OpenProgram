"""Wave 26C Tests: Serverless E2EE P2P multi-MiB workspace sync & on-demand session history."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from openprogram.interfaces.server.remote_machines.mesh_bridge import forward_ws_action_via_mesh
from openprogram.operations.mesh import workspace_sync
from openprogram.operations.mesh.coordinator import MeshCoordinator, reset_mesh_coordinator
from openprogram.operations.mesh.lan_discovery import reset_mesh_lan_discovery
from openprogram.operations.mesh.p2p_udp import P2PUDPTransport
from openprogram.operations.mesh.relay_rpc import (
    MeshRelayRpcChannel,
    build_local_mesh_relay_dispatch,
    required_permission_for_mesh_path,
)
from openprogram.operations.mesh.relay_tunnel import MeshRelayBroker
from openprogram.operations.mesh.workspace_sync import (
    fetch_chunk_via_relay_rpc,
    reconcile_sync_pair_remote,
    store_chunk,
)
from openprogram.state import mesh_state as _ms
from openprogram.state.mesh_state import ALL_PEER_PERMISSIONS, MeshStateStore, reset_mesh_state_store


@pytest.fixture(autouse=True)
def _isolated_wave26c_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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
    monkeypatch.setattr(workspace_sync, "get_state_dir", lambda: state)
    monkeypatch.setattr(p2p_nat, "default_stun_servers", lambda: ())
    reset_mesh_lan_discovery()
    reset_mesh_coordinator()
    reset_mesh_state_store()
    yield
    reset_mesh_lan_discovery()
    reset_mesh_coordinator()
    reset_mesh_state_store()


async def _start_p2p_mesh_pair(
    tmp_path: Path,
    *,
    mesh_id: str,
    project_id: str = "proj-sync",
    perms_on_b: tuple[str, ...] = tuple(ALL_PEER_PERMISSIONS),
    mode_on_b: str = "bidirectional",
    pair_on_b: bool = True,
):
    loop = asyncio.get_running_loop()
    st_a = MeshStateStore(db_path=tmp_path / f"{mesh_id}_a.db")
    st_b = MeshStateStore(db_path=tmp_path / f"{mesh_id}_b.db")
    nid_a = st_a.update_identity(display_name="Mac-Alpha", mesh_id=mesh_id).node_id
    nid_b = st_b.update_identity(display_name="Linux-Beta", mesh_id=mesh_id).node_id

    # Zero HTTP routes: all communication MUST traverse live E2EE P2P UDP.
    st_a.upsert_peer(
        node_id=nid_b,
        mesh_id=mesh_id,
        display_name="Linux-Beta",
        routes=(),
        permissions=tuple(ALL_PEER_PERMISSIONS),
        status="online",
    )
    st_b.upsert_peer(
        node_id=nid_a,
        mesh_id=mesh_id,
        display_name="Mac-Alpha",
        routes=(),
        permissions=perms_on_b,
        status="online",
    )

    dir_a = tmp_path / f"{mesh_id}_ws_a"
    dir_b = tmp_path / f"{mesh_id}_ws_b"
    dir_a.mkdir(parents=True, exist_ok=True)
    dir_b.mkdir(parents=True, exist_ok=True)

    st_a.upsert_projects(nid_a, [{"project_id": project_id, "name": "SyncDemo", "workdir": str(dir_a)}])
    st_b.upsert_projects(nid_b, [{"project_id": project_id, "name": "SyncDemo", "workdir": str(dir_b)}])

    pair_id = f"pair-{mesh_id}"
    st_a.upsert_sync_pair(
        pair_id,
        repo_fingerprint=f"fp-{mesh_id}",
        local_project_id=project_id,
        peer_node_id=nid_b,
        mode="bidirectional",
    )
    if pair_on_b:
        st_b.upsert_sync_pair(
            f"{pair_id}-b",
            repo_fingerprint=f"fp-{mesh_id}",
            local_project_id=project_id,
            peer_node_id=nid_a,
            mode=mode_on_b,
        )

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

    # Wire E2EE X25519 keys without touching a central server broker.
    rpc_a.crypto.register_peer_pubkey(nid_b, rpc_b.crypto.public_key_b64)
    rpc_b.crypto.register_peer_pubkey(nid_a, rpc_a.crypto.public_key_b64)

    udp_a = P2PUDPTransport(rpc_a)
    udp_b = P2PUDPTransport(rpc_b)
    rpc_a.attach_p2p_transport(udp_a)
    rpc_b.attach_p2p_transport(udp_b)

    pa = await udp_a.start(host="127.0.0.1", port=0)
    pb = await udp_b.start(host="127.0.0.1", port=0)
    assert pa and pb
    udp_a.register_peer_candidates(nid_b, [("127.0.0.1", pb)])
    udp_b.register_peer_candidates(nid_a, [("127.0.0.1", pa)])
    assert await udp_a.punch_peer(nid_b, timeout_s=2.0) is not None

    rpc_a.start(loop)
    rpc_b.start(loop)

    return {
        "st_a": st_a,
        "st_b": st_b,
        "nid_a": nid_a,
        "nid_b": nid_b,
        "dir_a": dir_a,
        "dir_b": dir_b,
        "pair_id": pair_id,
        "project_id": project_id,
        "coord_a": coord_a,
        "coord_b": coord_b,
        "rpc_a": rpc_a,
        "rpc_b": rpc_b,
        "udp_a": udp_a,
        "udp_b": udp_b,
    }


async def _teardown_pair(ctx: dict[str, Any]) -> None:
    await ctx["rpc_a"].stop()
    await ctx["rpc_b"].stop()
    await ctx["udp_a"].stop()
    await ctx["udp_b"].stop()


def test_wave26c_p2p_bidirectional_sync_small_deletes_and_conflicts(tmp_path: Path):
    async def _run():
        ctx = await _start_p2p_mesh_pair(tmp_path, mesh_id="m26c-small")
        try:
            dir_a: Path = ctx["dir_a"]
            dir_b: Path = ctx["dir_b"]

            (dir_a / "from_a.py").write_text("alpha = 1\n", encoding="utf-8")
            (dir_b / "from_b.py").write_text("beta = 2\n", encoding="utf-8")
            (dir_a / "shared.txt").write_text("base\n", encoding="utf-8")
            (dir_b / "shared.txt").write_text("base\n", encoding="utf-8")

            report1 = await reconcile_sync_pair_remote(ctx["coord_a"], ctx["pair_id"])
            assert set(report1["delta"]["push_paths"]) == {"from_a.py"}
            assert set(report1["delta"]["pull_paths"]) == {"from_b.py"}
            assert (dir_a / "from_b.py").read_text(encoding="utf-8") == "beta = 2\n"
            assert (dir_b / "from_a.py").read_text(encoding="utf-8") == "alpha = 1\n"

            # Now test concurrent conflict + propagation of deletion over P2P UDP.
            (dir_a / "shared.txt").write_text("edited-on-a\n", encoding="utf-8")
            (dir_b / "shared.txt").write_text("edited-on-b\n", encoding="utf-8")
            (dir_a / "from_a.py").unlink()

            report2 = await reconcile_sync_pair_remote(ctx["coord_a"], ctx["pair_id"])
            assert report2["delta"]["conflict_paths"] == ["shared.txt"]
            assert report2["delta"]["delete_remote_paths"] == ["from_a.py"]
            assert not (dir_b / "from_a.py").exists()
            assert any(p.name.startswith("shared.conflict-") for p in dir_a.iterdir())
            assert any(p.name.startswith("shared.conflict-") for p in dir_b.iterdir())

            assert ctx["udp_a"].stats()["packets_sent"] > 0
            assert ctx["udp_b"].stats()["packets_received"] > 0
        finally:
            await _teardown_pair(ctx)

    asyncio.run(_run())


def test_wave26c_p2p_streaming_pull_and_multipart_push_over_frame_limit(tmp_path: Path):
    async def _run():
        ctx = await _start_p2p_mesh_pair(tmp_path, mesh_id="m26c-large")
        try:
            dir_a: Path = ctx["dir_a"]
            dir_b: Path = ctx["dir_b"]

            # Both payloads exceed the 300 KiB inline limit & 512 KiB E2EE base64 frame limit.
            payload_from_a = (b"A-LARGE-SYNC-BLOCK-" * 24_800)  # ~471 KiB
            payload_from_b = (b"B-STREAM-SYNC-BLOCK-" * 25_600)  # ~512 KiB
            (dir_a / "large_from_a.bin").write_bytes(payload_from_a)
            (dir_b / "large_from_b.bin").write_bytes(payload_from_b)

            report = await reconcile_sync_pair_remote(ctx["coord_a"], ctx["pair_id"], timeout_s=30.0)
            assert report["delta"]["push_paths"] == ["large_from_a.bin"]
            assert report["delta"]["pull_paths"] == ["large_from_b.bin"]

            pulled_path = dir_a / "large_from_b.bin"
            pushed_path = dir_b / "large_from_a.bin"
            assert pulled_path.exists()
            assert pushed_path.exists()
            assert hashlib.sha256(pulled_path.read_bytes()).hexdigest() == hashlib.sha256(payload_from_b).hexdigest()
            assert hashlib.sha256(pushed_path.read_bytes()).hexdigest() == hashlib.sha256(payload_from_a).hexdigest()

            # Re-fetching the large chunk explicitly via fetch_chunk_via_relay_rpc exercises stream reassembly.
            b_hash = hashlib.sha256(payload_from_b).hexdigest()
            streamed_bytes = await fetch_chunk_via_relay_rpc(ctx["rpc_a"], ctx["nid_b"], b_hash, timeout_s=20.0)
            assert streamed_bytes == payload_from_b
        finally:
            await _teardown_pair(ctx)

    asyncio.run(_run())


def test_wave26c_p2p_sync_security_boundaries_and_acls(tmp_path: Path):
    async def _run():
        # Path ACL fail-closed checks
        assert required_permission_for_mesh_path("POST", "/api/mesh/nodes/n1/sync/snapshot") == "sync_workspace"
        assert required_permission_for_mesh_path("POST", "/api/mesh/nodes/n1/sync/apply") == "sync_workspace"
        assert required_permission_for_mesh_path("POST", "/api/mesh/nodes/n1/sync/chunks/part") == "sync_workspace"
        assert required_permission_for_mesh_path("GET", "/api/mesh/nodes/n1/sync/chunks/" + ("a" * 64)) == "sync_workspace"
        assert (
            required_permission_for_mesh_path("POST", "/api/mesh/nodes/n1/sync/chunks/" + ("a" * 64) + "/stream")
            == "sync_workspace"
        )
        assert required_permission_for_mesh_path("DELETE", "/api/mesh/nodes/n1/sync/chunks/part") is None
        assert required_permission_for_mesh_path("POST", "/api/mesh/nodes/n1/sync/unknown") is None

        # 1. Peer lacking sync_workspace permission gets 403
        ctx_no_perm = await _start_p2p_mesh_pair(
            tmp_path,
            mesh_id="m26c-noperm",
            perms_on_b=("read_projects",),
        )
        try:
            st_code, err_doc = await ctx_no_perm["rpc_a"].call_peer(
                ctx_no_perm["nid_b"],
                "POST",
                f"/api/mesh/nodes/{ctx_no_perm['nid_b']}/sync/snapshot",
                {"project_id": ctx_no_perm["project_id"]},
            )
            assert st_code == 403
            assert err_doc.get("error") == "peer_missing_sync_workspace_permission"
        finally:
            await _teardown_pair(ctx_no_perm)

        # 2. Transitive sync, unpaired project, push_only rejection, cross-project CAS probe, bad offset/hash
        ctx = await _start_p2p_mesh_pair(
            tmp_path,
            mesh_id="m26c-sec",
            mode_on_b="push_only",
        )
        try:
            nid_b = ctx["nid_b"]
            pid = ctx["project_id"]

            # Store a chunk belonging ONLY to an unpaired secret project on B.
            secret_bytes = b"top-secret-other-project"
            secret_hash = store_chunk(secret_bytes, store=ctx["st_b"], project_id="other-secret-proj")

            # Transitive targeting third node -> 403
            st_t, d_t = await ctx["rpc_a"].call_peer(
                nid_b,
                "POST",
                "/api/mesh/nodes/third-node/sync/snapshot",
                {"project_id": pid},
            )
            assert st_t == 403 and d_t.get("error") == "transitive_relay_op_forbidden"

            # Unpaired project -> 403 sync_pair_required
            st_u, d_u = await ctx["rpc_a"].call_peer(
                nid_b,
                "POST",
                f"/api/mesh/nodes/{nid_b}/sync/snapshot",
                {"project_id": "unpaired-proj"},
            )
            assert st_u == 403 and d_u.get("error") == "sync_pair_required"

            # GET unpaired project's CAS chunk -> 404 chunk_not_found
            st_g, d_g = await ctx["rpc_a"].call_peer(
                nid_b,
                "GET",
                f"/api/mesh/nodes/{nid_b}/sync/chunks/{secret_hash}",
            )
            assert st_g == 404 and d_g.get("error") == "chunk_not_found"

            # Inbound apply & chunks/part blocked when receiver mode is push_only -> 403
            st_po, d_po = await ctx["rpc_a"].call_peer(
                nid_b,
                "POST",
                f"/api/mesh/nodes/{nid_b}/sync/apply",
                {
                    "project_id": pid,
                    "writes": [{"rel_path": "evil.txt", "sha256": secret_hash}],
                    "deletes": [],
                    "conflicts": [],
                },
            )
            assert st_po == 403 and d_po.get("error") == "sync_pair_mode_forbids_inbound_writes"

            # Switch receiver to bidirectional, verify CAS probe and offset mismatch fail closed
            ctx["st_b"].upsert_sync_pair(
                f"{ctx['pair_id']}-b",
                repo_fingerprint="fp-m26c-sec",
                local_project_id=pid,
                peer_node_id=ctx["nid_a"],
                mode="bidirectional",
            )
            st_probe, d_probe = await ctx["rpc_a"].call_peer(
                nid_b,
                "POST",
                f"/api/mesh/nodes/{nid_b}/sync/apply",
                {
                    "project_id": pid,
                    "writes": [{"rel_path": "stolen.txt", "sha256": secret_hash}],
                    "deletes": [],
                    "conflicts": [],
                },
            )
            assert st_probe == 404 and d_probe.get("error") == "chunk_not_found"

            st_off, d_off = await ctx["rpc_a"].call_peer(
                nid_b,
                "POST",
                f"/api/mesh/nodes/{nid_b}/sync/chunks/part",
                {
                    "project_id": pid,
                    "sha256": "f" * 64,
                    "offset": 128,
                    "total_size": 256,
                    "chunk_b64": "",
                    "final": True,
                },
            )
            assert st_off == 409 and d_off.get("error") == "chunk_part_offset_mismatch"
        finally:
            await _teardown_pair(ctx)

    asyncio.run(_run())


def test_wave26c_on_demand_p2p_session_history_hydration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def _run():
        ctx = await _start_p2p_mesh_pair(tmp_path, mesh_id="m26c-hist")
        try:
            sid = "sess-p2p-history-1"
            ctx["st_b"].record_message(
                "msg-b-1",
                session_id=sid,
                owner_node_id=ctx["nid_b"],
                origin_node_id=ctx["nid_b"],
                role="user",
                content="Run diagnostics on GPU cluster",
                status="delivered",
                reply_text="All 4 GPUs healthy.",
                lamport_ts=5,
            )
            # Ensure Node A has ZERO replicated messages locally before opening session.
            assert ctx["st_a"].list_messages(sid) == []

            monkeypatch.setattr(_ms, "_DEFAULT_STORE", ctx["st_a"])
            monkeypatch.setattr(
                "openprogram.operations.mesh.coordinator.get_mesh_coordinator",
                lambda: ctx["coord_a"],
            )

            sent_frames: list[dict[str, Any]] = []

            class _FakePage:
                async def send_text(self, text: str) -> None:
                    sent_frames.append(json.loads(text))

            handled = await forward_ws_action_via_mesh(
                _FakePage(),
                ctx["nid_b"],
                {"action": "get_history", "session_id": sid, "request_id": "req-hist-1"},
            )
            assert handled is True
            assert len(sent_frames) == 1
            frame = sent_frames[0]
            assert frame["type"] == "history"
            assert frame["session_id"] == sid
            assert frame["request_id"] == "req-hist-1"
            assert len(frame["messages"]) == 1
            assert frame["messages"][0]["content"] == "Run diagnostics on GPU cluster"
            assert frame["messages"][0]["reply_text"] == "All 4 GPUs healthy."
        finally:
            await _teardown_pair(ctx)

    asyncio.run(_run())


def test_wave26c_mesh_chat_reads_text_and_emits_chat_ack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def _run():
        st_a = MeshStateStore(db_path=tmp_path / "m_chat_a.db")
        nid_a = st_a.update_identity(display_name="Phone-Host", mesh_id="m_chat").node_id
        st_a.upsert_peer(
            node_id="peer-remote-1",
            mesh_id="m_chat",
            display_name="Remote-WS",
            routes=(),
            permissions=tuple(ALL_PEER_PERMISSIONS),
            status="online",
        )
        coord_a = MeshCoordinator(store=st_a)
        monkeypatch.setattr(_ms, "_DEFAULT_STORE", st_a)
        monkeypatch.setattr(
            "openprogram.operations.mesh.coordinator.get_mesh_coordinator",
            lambda: coord_a,
        )

        captured: list[dict[str, Any]] = []

        class _FakeBroker:
            async def dispatch_streaming_turn(
                self,
                coord,
                *,
                session_id: str,
                content: str,
                target_node_id: str,
                project_id: str | None = None,
                client_msg_id: str | None = None,
                force_takeover: bool = False,
                on_frame=None,
            ) -> None:
                captured.append({
                    "session_id": session_id,
                    "content": content,
                    "target_node_id": target_node_id,
                    "project_id": project_id,
                    "origin": nid_a,
                })
                assert on_frame is not None
                await on_frame({"frame_type": "start", "stream_id": "s1", "seq": 1, "payload": {}})
                await on_frame({"frame_type": "delta", "stream_id": "s1", "seq": 2, "payload": {"text": "ok"}})
                await on_frame({"frame_type": "done", "stream_id": "s1", "seq": 3, "payload": {"reply_text": "ok"}})

        monkeypatch.setattr(
            "openprogram.operations.mesh.turn_stream.get_mesh_turn_stream_broker",
            lambda: _FakeBroker(),
        )

        sent_frames: list[dict[str, Any]] = []

        class _FakePage:
            async def send_text(self, text: str) -> None:
                sent_frames.append(json.loads(text))

        handled = await forward_ws_action_via_mesh(
            _FakePage(),
            "peer-remote-1",
            {
                "action": "chat",
                "text": "hello remote",
                "session_id": "local_test_sess",
                "project_id": "proj-1",
                "client_request_id": "req-ios-1",
            },
        )
        assert handled is True
        assert captured[0]["content"] == "hello remote"
        ack = next((f for f in sent_frames if f.get("type") == "chat_ack"), None)
        assert ack is not None
        assert ack["data"]["client_request_id"] == "req-ios-1"
        assert ack["data"]["session_id"] == "local_test_sess"
        assert ack["data"]["text"] == "hello remote"
        assert any(
            f.get("type") == "chat_response" and f.get("data", {}).get("type") == "result"
            for f in sent_frames
        )

    asyncio.run(_run())
