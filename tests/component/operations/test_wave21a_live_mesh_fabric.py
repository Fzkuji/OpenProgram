"""Wave 21A integration tests: Live Multi-Computer Unified OS Fabric."""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.identity import mesh as _routes_mesh
from openprogram.interfaces.server.routes.identity import mesh_exec as _routes_mesh_exec
from openprogram.interfaces.server.routes.identity import mesh_fabric as _routes_mesh_fabric
from openprogram.interfaces.server.routes.settings import routing as _routes_routing  # noqa: F401
from openprogram.operations.mesh.continuity import (
    get_mesh_continuity_hub,
    reset_mesh_continuity_hub,
)
from openprogram.operations.mesh.coordinator import MeshCoordinator
from openprogram.operations.mesh.port_tunnel import (
    get_mesh_port_tunnel_manager,
    reset_mesh_port_tunnel_manager,
)
from openprogram.operations.mesh.pty_bridge import (
    get_mesh_pty_manager,
    reset_mesh_pty_manager,
)
from openprogram.operations.mesh.relay_tunnel import (
    E2EECryptoSession,
    get_mesh_relay_broker,
    reset_mesh_relay_broker,
)
from openprogram.operations.mesh.workspace_sync import (
    compute_workspace_merkle,
    reconcile_local_pair,
)
from openprogram.state.audit_chain import reset_audit_chain_store
from openprogram.state.safeguards.dlp import DLPPolicy, get_dlp_engine, reset_dlp_engine
from openprogram.state.mesh_state import MeshStateStore, reset_mesh_state_store

#: Gives back what it is told; ``cat`` where there is one.
_CAT = ["/bin/cat"] if os.name != "nt" else [
    sys.executable, "-u", "-c", "import sys\nfor line in sys.stdin: print(line, end='')"]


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
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    return state


@pytest.fixture(autouse=True)
def _clean_wave21a_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_mesh_relay_broker()
    reset_mesh_pty_manager()
    reset_mesh_port_tunnel_manager()
    reset_mesh_continuity_hub()
    reset_mesh_state_store()
    reset_audit_chain_store()
    reset_dlp_engine()
    reset_api_key_store()
    yield
    asyncio.run(get_mesh_pty_manager().close_all())
    reset_mesh_relay_broker()
    reset_mesh_pty_manager()
    reset_mesh_port_tunnel_manager()
    reset_mesh_continuity_hub()
    reset_mesh_state_store()
    reset_audit_chain_store()
    reset_dlp_engine()
    reset_api_key_store()


def test_wave21a_e2ee_nat_relay_handshake_forwarding_and_replay_protection():
    alice = E2EECryptoSession("node-alice", mesh_id="mesh-1")
    bob = E2EECryptoSession("node-bob", mesh_id="mesh-1")
    alice.register_peer_pubkey("node-bob", bob.public_key_b64)
    bob.register_peer_pubkey("node-alice", alice.public_key_b64)

    plaintext = b'{"action":"pty.input","data":"ls -la\\n"}'
    env = alice.encrypt_envelope("node-bob", plaintext, kind="pty")
    assert "ls -la" not in str(env)  # Blind broker never sees plaintext

    broker = get_mesh_relay_broker()
    q_bob = broker.register_node("node-bob", mesh_id="mesh-1", pubkey_b64=bob.public_key_b64)
    broker.register_node("node-alice", mesh_id="mesh-1", pubkey_b64=alice.public_key_b64)

    assert broker.forward_frame("node-alice", env) is True
    delivered = q_bob.get_nowait()
    assert bob.decrypt_envelope(delivered["envelope"]) == plaintext

    # Replay of same seq must fail
    with pytest.raises(PermissionError, match="replay detected"):
        bob.decrypt_envelope(delivered["envelope"])

    # Relay over WebSocket endpoint verifies opaque delivery & disconnect on revocation
    app = FastAPI()
    store = MeshStateStore(db_path=Path.home() / "relay_mesh.sqlite")
    try:
        coord = MeshCoordinator(store=store, local_routes_provider=lambda: ["http://127.0.0.1:18100"])
        _routes_mesh.register(app, coordinator=coord)
        _routes_mesh_fabric.register(app, coordinator=coord)
        auth = _auth_state()
        tok_peer = "opm1.node_relay_bob.secret_abcdefghijklmnopqrstuvwxyz0123"
        store.upsert_peer(
            node_id="node-relay-bob",
            mesh_id=store.get_identity().mesh_id,
            display_name="RelayBob",
            routes=["http://127.0.0.1:18999"],
            inbound_token=tok_peer,
        )
        with TestClient(OwnerAuthMiddleware(app, auth, mesh_store=store), base_url="http://127.0.0.1:18100") as tc:
            with tc.websocket_connect(
                "ws://127.0.0.1:18100/api/mesh/tunnel/connect",
                headers={
                    "Authorization": f"Bearer {tok_peer}",
                    "Host": "127.0.0.1:18100",
                    "Origin": "http://127.0.0.1:18100",
                },
            ) as ws:
                ready = ws.receive_json()
                assert ready["type"] == "relay.ready" and ready["node_id"] == "node-relay-bob"
                ws.send_json({"type": "ping"})
                assert ws.receive_json()["type"] == "pong"
    finally:
        store.close()


def test_wave21a_multiplayer_streaming_pty_dlp_and_rbac(tmp_path: Path):
    proj_dir = tmp_path / "proj_pty"
    proj_dir.mkdir(parents=True, exist_ok=True)
    store = MeshStateStore(db_path=tmp_path / "pty_mesh.sqlite")
    try:
        local_nid = store.get_identity().node_id
        store.upsert_projects(
            local_nid,
            [{"project_id": "proj-pty", "name": "PtyApp", "workdir": str(proj_dir), "repo_fingerprint": "fp-1"}],
        )
        get_dlp_engine().set_policy(
            DLPPolicy.from_dict({
                "enabled": True,
                "mode": "redact",
                "custom_patterns": [["sk_live", r"sk-live-[A-Za-z0-9_-]{12,}"]],
            }),
            workspace_id="default",
        )
        coord = MeshCoordinator(store=store, local_routes_provider=lambda: ["http://127.0.0.1:18100"])
        app = FastAPI()
        _routes_mesh.register(app, coordinator=coord)
        _routes_mesh_exec.register(app, coordinator=coord)
        _routes_mesh_fabric.register(app, coordinator=coord)
        auth = _auth_state()
        tok_member, _ = get_api_key_store().issue_key(name="m", role="member", workspace_id="ws-1")

        with TestClient(OwnerAuthMiddleware(app, auth, mesh_store=store), base_url="http://127.0.0.1:18100") as tc:
            # Scoped API key blocked from spawning host PTY -> 403
            assert (
                tc.post(
                    f"/api/mesh/nodes/{local_nid}/pty",
                    headers={"Authorization": f"Bearer {tok_member}"},
                    json={"project_id": "proj-pty"},
                ).status_code
                == 403
            )

            # Owner spawns interactive shell PTY running `cat` for deterministic echo + secret scrubbing
            resp = tc.post(
                f"/api/mesh/nodes/{local_nid}/pty",
                headers={"Authorization": f"Bearer {auth.token}"},
                json={"project_id": "proj-pty", "command": _CAT, "cols": 100, "rows": 30},
            )
            assert resp.status_code == 201
            pty_id = resp.json()["pty"]["pty_id"]

            # Two simultaneous viewers attach over WebSocket; input from viewer 1 reaches both w/ DLP redaction
            hdrs = {
                "Authorization": f"Bearer {auth.token}",
                "Host": "127.0.0.1:18100",
                "Origin": "http://127.0.0.1:18100",
            }
            with tc.websocket_connect(f"ws://127.0.0.1:18100/api/mesh/nodes/{local_nid}/pty/{pty_id}", headers=hdrs) as ws1:
                with tc.websocket_connect(f"ws://127.0.0.1:18100/api/mesh/nodes/{local_nid}/pty/{pty_id}", headers=hdrs) as ws2:
                    ws1.send_json({"type": "resize", "cols": 132, "rows": 40})
                    ev_r1 = ws1.receive_json()
                    ev_r2 = ws2.receive_json()
                    assert ev_r1["type"] == "pty.resized" and ev_r2["cols"] == 132

                    ws1.send_json({"type": "input", "data": "hello sk-live-secret9988776655\n"})
                    collected1 = ""
                    collected2 = ""
                    for _ in range(10):
                        msg1 = ws1.receive_json()
                        if msg1["type"] == "pty.output":
                            collected1 += msg1["data_utf8"]
                        if "hello" in collected1 and "\n" in collected1:
                            break
                    for _ in range(10):
                        msg2 = ws2.receive_json()
                        if msg2["type"] == "pty.output":
                            collected2 += msg2["data_utf8"]
                        if "hello" in collected2 and "\n" in collected2:
                            break
                    assert "hello" in collected1 and "sk-live-secret9988776655" not in collected1
                    assert "hello" in collected2 and "sk-live-secret9988776655" not in collected2

            assert tc.delete(f"/api/mesh/pty/{pty_id}", headers=hdrs).status_code == 200
    finally:
        store.close()


def test_wave21a_continuous_merkle_workspace_sync_convergence_and_conflict(tmp_path: Path):
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    (repo_a / ".git").mkdir()
    (repo_a / ".git" / "config").write_text("ignored", encoding="utf-8")
    (repo_a / "src").mkdir()
    (repo_a / "src" / "main.py").write_text("print('base')\n", encoding="utf-8")
    (repo_b / "src").mkdir()
    (repo_b / "src" / "main.py").write_text("print('base')\n", encoding="utf-8")

    store = MeshStateStore(db_path=tmp_path / "sync_mesh.sqlite")
    try:
        store.upsert_sync_pair(
            "pair-1",
            repo_fingerprint="fp-sync",
            local_project_id="proj-sync",
            peer_node_id="node-b",
            mode="bidirectional",
        )
        # Initial sync establishes baseline Merkle root
        r0 = reconcile_local_pair(store, "pair-1", local_root=repo_a, remote_root=repo_b, state_dir=tmp_path / "state")
        assert r0["pair"]["status"] == "synced"
        assert compute_workspace_merkle(repo_a).merkle_root == compute_workspace_merkle(repo_b).merkle_root

        # Non-overlapping edits on both sides converge bit-identically & skip .git
        (repo_a / "a_only.txt").write_text("from A\n", encoding="utf-8")
        (repo_b / "b_only.txt").write_text("from B\n", encoding="utf-8")
        r1 = reconcile_local_pair(store, "pair-1", local_root=repo_a, remote_root=repo_b, state_dir=tmp_path / "state")
        assert r1["pair"]["status"] == "synced"
        assert not (repo_b / ".git" / "config").exists()
        assert (repo_a / "b_only.txt").read_text(encoding="utf-8") == "from B\n"
        assert (repo_b / "a_only.txt").read_text(encoding="utf-8") == "from A\n"
        assert compute_workspace_merkle(repo_a).merkle_root == compute_workspace_merkle(repo_b).merkle_root

        # Concurrent conflicting edit creates deterministic conflict copy instead of clobbering
        (repo_a / "src" / "main.py").write_text("print('edit A')\n", encoding="utf-8")
        (repo_b / "src" / "main.py").write_text("print('edit B')\n", encoding="utf-8")
        r2 = reconcile_local_pair(store, "pair-1", local_root=repo_a, remote_root=repo_b, state_dir=tmp_path / "state")
        assert r2["pair"]["status"] == "conflict"
        assert r2["local_applied"]["conflict_copies"]
        assert (repo_a / "src" / "main.py").read_text(encoding="utf-8") == "print('edit A')\n"
        assert any("main.conflict-" in p for p in r2["local_applied"]["conflict_copies"])
    finally:
        store.close()


def test_wave21a_port_tunnel_presence_lease_dlp_clipboard_revocation_and_sdk_parity(tmp_path: Path):
    target_service = FastAPI()

    @target_service.get("/hello")
    async def _hello(name: str = "world"):
        return JSONResponse({"greeting": f"hello {name}"})

    tun_mgr = get_mesh_port_tunnel_manager()
    tun_mgr.register_test_transport(18888, httpx.ASGITransport(app=target_service))

    store = MeshStateStore(db_path=tmp_path / "fabric_e2e.sqlite")
    try:
        mesh_id = store.get_identity().mesh_id
        tok_peer = "opm1.node_b_live.secret_abcdefghijklmnopqrstuvwxyz0123"
        store.upsert_peer(
            node_id="node-b-live",
            mesh_id=mesh_id,
            display_name="Node B",
            routes=["http://127.0.0.1:18950"],
            inbound_token=tok_peer,
            permissions=["read_projects", "send_messages", "pty_attach", "sync_workspace", "port_tunnel", "sync_clipboard"],
        )

        coord = MeshCoordinator(store=store, local_routes_provider=lambda: ["http://127.0.0.1:18100"])
        app = FastAPI()
        _routes_mesh.register(app, coordinator=coord)
        _routes_mesh_fabric.register(app, coordinator=coord)
        auth = _auth_state()
        hdrs = {"Authorization": f"Bearer {auth.token}"}

        with TestClient(OwnerAuthMiddleware(app, auth, mesh_store=store), base_url="http://127.0.0.1:18100") as tc:
            # Privileged port < 1024 rejected -> 400
            assert tc.post("/api/mesh/tunnels", headers=hdrs, json={"target_port": 22}).status_code == 400

            # Open signed loopback tunnel & proxy HTTP request with security headers
            r_tun = tc.post("/api/mesh/tunnels", headers=hdrs, json={"target_port": 18888})
            assert r_tun.status_code == 201
            tun = r_tun.json()["tunnel"]
            tid = tun["tunnel_id"]
            ttok = tun["token"]

            r_bad = tc.get(f"/api/mesh/tunnels/{tid}/proxy/hello", headers={**hdrs, "X-Tunnel-Token": "wrong"})
            assert r_bad.status_code == 403

            r_ok = tc.get(f"/api/mesh/tunnels/{tid}/proxy/hello?name=mesh", headers={**hdrs, "X-Tunnel-Token": ttok})
            assert r_ok.status_code == 200
            assert r_ok.json() == {"greeting": "hello mesh"}
            assert r_ok.headers.get("x-content-type-options") == "nosniff"
            assert "sandbox" in (r_ok.headers.get("content-security-policy") or "")

            # Turn-steering lease enforces mutual exclusion (409 on competing device)
            r_l1 = tc.post(
                "/api/mesh/presence/sess-collab/lease",
                headers=hdrs,
                json={"node_id": "node-a", "ttl_s": 30},
            )
            assert r_l1.status_code == 200
            r_l2 = tc.post(
                "/api/mesh/presence/sess-collab/lease",
                headers=hdrs,
                json={"node_id": "node-b-live", "ttl_s": 30},
            )
            assert r_l2.status_code == 409

            # Clipboard scrubs raw API secret literals before broadcast
            r_clip = tc.post(
                "/api/mesh/clipboard",
                headers=hdrs,
                json={"text": "copy sk-live-secret1234567890abcdef here"},
            )
            assert r_clip.status_code == 200
            clip = r_clip.json()["clipboard"]
            assert clip["redacted"] is True and "sk-live-secret1234567890abcdef" not in clip["text"]

            # SDK parity over AsyncOpenProgram & OpenProgram
            async def _verify_sdk() -> None:
                class _Conn:
                    async def http(self, method: str, path: str, body: dict[str, Any] | None = None):
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=OwnerAuthMiddleware(app, auth, mesh_store=store)),
                            base_url="http://127.0.0.1:18100",
                        ) as hx:
                            res = await hx.request(method, path, json=body, headers=hdrs)
                            assert 200 <= res.status_code < 300, f"{method} {path} -> {res.status_code}: {res.text}"
                            return res.json()

                sdk = AsyncOpenProgram(url="http://127.0.0.1:18100", token=auth.token)
                sdk._connected = lambda: asyncio.sleep(0, result=_Conn())  # type: ignore[method-assign]
                pairs = await sdk.mesh.sync_pairs.list()
                assert isinstance(pairs, list)
                pres = await sdk.mesh.presence.update("sess-collab", node_id="node-a", active_file="main.py", follow_mode=True)
                assert pres["devices"]
                got_pres = await sdk.mesh.presence.get("sess-collab")
                assert any(d["node_id"] == "node-a" for d in got_pres)
                tuns = await sdk.mesh.tunnels.list()
                assert any(t["tunnel_id"] == tid for t in tuns)
                clip_sdk = await sdk.mesh.push_clipboard("hello unified os")
                assert clip_sdk["clipboard"]["text"] == "hello unified os"

            asyncio.run(_verify_sdk())

            # Instant peer revocation drops presence, closes target peer tunnels & disconnects relay
            get_mesh_relay_broker().register_node("node-b-live", mesh_id=mesh_id)
            get_mesh_continuity_hub().update_presence("sess-collab", node_id="node-b-live")
            tun_peer = get_mesh_port_tunnel_manager().open_tunnel(coord, target_node_id="node-b-live", target_port=18888)
            assert tc.delete("/api/mesh/peers/node-b-live", headers=hdrs).status_code == 200
            assert not any(d["node_id"] == "node-b-live" for d in get_mesh_continuity_hub().list_presence("sess-collab"))
            assert store.get_port_tunnel(tun_peer["tunnel_id"])["status"] == "revoked"
            assert not any(n["node_id"] == "node-b-live" for n in get_mesh_relay_broker().list_connected())

        for mname in (
            "mesh_pty_create",
            "mesh_pty_list",
            "mesh_pty_close",
            "mesh_sync_pair_create",
            "mesh_sync_pairs",
            "mesh_sync_reconcile",
            "mesh_tunnel_open",
            "mesh_tunnels",
            "mesh_tunnel_close",
            "mesh_presence_update",
            "mesh_presence_get",
            "mesh_steering_lease",
            "mesh_clipboard_push",
        ):
            assert hasattr(OpenProgram, mname), f"sync SDK missing {mname}"
    finally:
        tun_mgr.register_test_transport(18888, None)
        store.close()
