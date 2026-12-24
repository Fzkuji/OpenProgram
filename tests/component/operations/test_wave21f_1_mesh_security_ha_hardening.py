"""Wave 21F-1 adversarial tests: hardening Waves 21A & 21B mesh fabric, relay crypto, PTY, sync, tunnels, continuity & compute scheduler."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import sys
import time
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.identity import mesh as _routes_mesh
from openprogram.interfaces.server.routes.identity import mesh_compute as _routes_mesh_compute
from openprogram.interfaces.server.routes.identity import mesh_fabric as _routes_mesh_fabric
from openprogram.operations.mesh.continuity import (
    get_mesh_continuity_hub,
    reset_mesh_continuity_hub,
)
from openprogram.operations.mesh.coordinator import MeshCoordinator
from openprogram.operations.mesh.llm_mesh_bridge import (
    _resolve_inference_base_url,
    reset_mesh_inference_bridge,
)
from openprogram.operations.mesh.port_tunnel import (
    MeshPortTunnelManager,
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
from openprogram.operations.mesh.scheduler import MeshComputeScheduler
from openprogram.operations.mesh.telemetry import sync_telemetry_from_crdt
from openprogram.state.audit_chain import reset_audit_chain_store
from openprogram.state.safeguards.dlp import DLPPolicy, PIIRedactionPolicy, get_dlp_engine, reset_dlp_engine
from openprogram.state.mesh_state import MeshStateStore, reset_mesh_state_store
from openprogram.state.provider_pools import reset_tenant_provider_pool_store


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
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(home / ".openprogram"))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    return state


@pytest.fixture(autouse=True)
def _clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    for fn in (
        reset_mesh_relay_broker,
        reset_mesh_pty_manager,
        reset_mesh_port_tunnel_manager,
        reset_mesh_continuity_hub,
        reset_mesh_inference_bridge,
        reset_mesh_state_store,
        reset_tenant_provider_pool_store,
        reset_audit_chain_store,
        reset_api_key_store,
        reset_dlp_engine,
    ):
        fn()
    yield
    for fn in (
        reset_mesh_relay_broker,
        reset_mesh_pty_manager,
        reset_mesh_port_tunnel_manager,
        reset_mesh_continuity_hub,
        reset_mesh_inference_bridge,
        reset_mesh_state_store,
        reset_tenant_provider_pool_store,
        reset_audit_chain_store,
        reset_api_key_store,
        reset_dlp_engine,
    ):
        fn()


def _setup_mesh_app(tmp_path: Path) -> tuple[FastAPI, MeshStateStore, MeshCoordinator, str]:
    store = MeshStateStore(tmp_path / "mesh.sqlite")
    ident = store.get_identity()
    coord = MeshCoordinator(store=store)
    app = FastAPI()
    app.state.mesh_coordinator = coord
    _routes_mesh.register(app, coordinator=coord)
    _routes_mesh_fabric.register(app, coordinator=coord)
    _routes_mesh_compute.register(app, coordinator=coord)
    return app, store, coord, ident.node_id


def test_e2ee_random_nonce_reconnect_monotonic_and_concurrent_replay():
    alice = E2EECryptoSession("node-alice", mesh_id="m1")
    bob = E2EECryptoSession("node-bob", mesh_id="m1")
    alice.register_peer_pubkey("node-bob", bob.public_key_b64)
    bob.register_peer_pubkey("node-alice", alice.public_key_b64)

    env1 = alice.encrypt_envelope("node-bob", b"secret-1")
    # Re-registering identical peer key preserves monotonic send_seq & uses distinct random nonces
    alice.register_peer_pubkey("node-bob", bob.public_key_b64)
    env2 = alice.encrypt_envelope("node-bob", b"secret-2")
    assert env2["seq"] == 2
    assert env1["nonce_b64"] != env2["nonce_b64"]

    assert bob.decrypt_envelope(env1) == b"secret-1"
    # Even if peer pubkey re-registers on Bob, replay of seq=1 is strictly blocked
    bob.register_peer_pubkey("node-alice", alice.public_key_b64)
    with pytest.raises(PermissionError, match="replay"):
        bob.decrypt_envelope(env1)
    assert bob.decrypt_envelope(env2) == b"secret-2"

    # Concurrent decrypt race against identical seq=3 allows AT MOST ONE winner
    env3 = alice.encrypt_envelope("node-bob", b"secret-3")

    async def _race() -> list[bytes | str]:
        async def _try() -> bytes | str:
            try:
                return await asyncio.to_thread(bob.decrypt_envelope, env3)
            except PermissionError as exc:
                return f"ERR:{exc}"

        return await asyncio.gather(_try(), _try(), _try())

    outcomes = asyncio.run(_race())
    ok_count = sum(1 for o in outcomes if o == b"secret-3")
    assert ok_count == 1

    # Relay disconnect with stale queue handle does NOT clobber newer connection for same node_id
    broker = get_mesh_relay_broker()
    q_old = broker.register_node("node-alice", mesh_id="m1")
    q_new = broker.register_node("node-alice", mesh_id="m1")
    broker.disconnect_node("node-alice", queue=q_old)
    assert any(r["node_id"] == "node-alice" for r in broker.list_connected())
    broker.disconnect_node("node-alice", queue=q_new)
    assert not any(r["node_id"] == "node-alice" for r in broker.list_connected())

    # Reject wrong nonce length
    bad_env = dict(env2)
    bad_env["nonce_b64"] = base64.b64encode(os.urandom(8)).decode("ascii")
    with pytest.raises(ValueError, match="nonce"):
        bob.decrypt_envelope(bad_env)
    # Silence unused AESGCM lint check if imported
    assert AESGCM is not None


def test_pty_remote_exec_gate_ownership_fd_cleanup_and_ws_errors(tmp_path: Path):
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    app, store, _coord, local_nid = _setup_mesh_app(tmp_path)
    store.upsert_projects(local_nid, [{"project_id": "p1", "name": "P1", "path": str(proj_dir)}])

    peer_tok_no_exec = "opm1.peerpty01." + "a" * 32
    peer_tok_with_exec = "opm1.peerexec1." + "b" * 32
    store.upsert_peer(
        node_id="peer-pty-only",
        mesh_id="default",
        display_name="PtyOnly",
        routes=["http://127.0.0.1:18901"],
        inbound_token=peer_tok_no_exec,
        permissions=["pty_attach"],
    )
    store.upsert_peer(
        node_id="peer-exec",
        mesh_id="default",
        display_name="PeerExec",
        routes=["http://127.0.0.1:18902"],
        inbound_token=peer_tok_with_exec,
        permissions=["pty_attach", "remote_exec"],
    )

    auth = _auth_state()
    ws_hdrs_base = {"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100"}
    hdrs_owner = {"Authorization": f"Bearer {auth.token}"}
    hdrs_no_exec = {"Authorization": f"Bearer {peer_tok_no_exec}", **ws_hdrs_base}
    hdrs_exec = {"Authorization": f"Bearer {peer_tok_with_exec}", **ws_hdrs_base}

    from starlette.websockets import WebSocketDisconnect

    with TestClient(OwnerAuthMiddleware(app, auth, mesh_store=store), base_url="http://127.0.0.1:18100") as tc:
        created_ptys: list[str] = []
        try:
            # 1) Custom command via PTY without remote_exec -> 403
            r_denied = tc.post(
                f"/api/mesh/nodes/{local_nid}/pty",
                headers=hdrs_no_exec,
                json={"project_id": "p1", "command": ["/bin/sh", "-c", "id"]},
            )
            assert r_denied.status_code == 403

            # 2) Operator creates an owner PTY; peer CANNOT hijack it over WebSocket (4403)
            r_owner_pty = tc.post(
                f"/api/mesh/nodes/{local_nid}/pty",
                headers=hdrs_owner,
                json={"project_id": "p1", "command": [sys.executable, "-c", "import time; time.sleep(2)"]},
            )
            assert r_owner_pty.status_code == 201
            owner_pty_id = r_owner_pty.json()["pty"]["pty_id"]
            created_ptys.append(owner_pty_id)

            with pytest.raises(WebSocketDisconnect) as exc_hijack:
                with tc.websocket_connect(
                    f"ws://127.0.0.1:18100/api/mesh/nodes/{local_nid}/pty/{owner_pty_id}",
                    headers=hdrs_no_exec,
                ):
                    pass
            assert exc_hijack.value.code == 4403

            # 3) Peer with remote_exec creates its own PTY; malformed b64 returns pty.error instead of crashing WS
            r_peer_pty = tc.post(
                f"/api/mesh/nodes/{local_nid}/pty",
                headers=hdrs_exec,
                json={"project_id": "p1", "command": [sys.executable, "-c", "import time; time.sleep(2)"]},
            )
            assert r_peer_pty.status_code == 201
            peer_pty_id = r_peer_pty.json()["pty"]["pty_id"]
            created_ptys.append(peer_pty_id)

            with tc.websocket_connect(
                f"ws://127.0.0.1:18100/api/mesh/nodes/{local_nid}/pty/{peer_pty_id}",
                headers=hdrs_exec,
            ) as ws:
                ws.send_json({"type": "input", "data_b64": "!!!not-base64!!!"})
                err_frame = ws.receive_json()
                assert err_frame["type"] == "pty.error"
                ws.send_json({"type": "close"})
                closed_frame = ws.receive_json()
                assert closed_frame["type"] in {"pty.exit", "pty.closed"}

            # 4) Verify natural process exit cleans up _sessions slot & closes master_fd without leaking slots
            r_short = tc.post(
                f"/api/mesh/nodes/{local_nid}/pty",
                headers=hdrs_owner,
                json={"project_id": "p1", "command": [sys.executable, "-c", "pass"]},
            )
            assert r_short.status_code == 201
            short_id = r_short.json()["pty"]["pty_id"]
            created_ptys.append(short_id)

            assert tc.delete(f"/api/mesh/pty/{owner_pty_id}", headers=hdrs_owner).status_code == 200
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                st_rows = tc.get(f"/api/mesh/pty?node_id={local_nid}", headers=hdrs_owner).json()["ptys"]
                rec = next((r for r in st_rows if r["pty_id"] == short_id), None)
                if rec is not None and rec["status"] == "exited" and len(get_mesh_pty_manager()._sessions) == 0:
                    break
                time.sleep(0.05)
            mgr = get_mesh_pty_manager()
            assert len(mgr._sessions) == 0
        finally:
            for pid in created_ptys:
                tc.delete(f"/api/mesh/pty/{pid}", headers=hdrs_owner)


def test_workspace_sync_pair_acl_chunk_scoping_and_failed_push_no_data_loss(tmp_path: Path):
    proj_paired = tmp_path / "proj_paired"
    proj_secret = tmp_path / "proj_secret"
    proj_paired.mkdir()
    proj_secret.mkdir()
    (proj_secret / "secret.txt").write_text("top-secret-file", encoding="utf-8")
    (proj_paired / "local_new.txt").write_text("do-not-lose-me", encoding="utf-8")

    app, store, _coord, local_nid = _setup_mesh_app(tmp_path)
    store.upsert_projects(
        local_nid,
        [
            {"project_id": "p_paired", "name": "Paired", "path": str(proj_paired)},
            {"project_id": "p_secret", "name": "Secret", "path": str(proj_secret)},
        ],
    )
    peer_tok = "opm1.peersync1." + "c" * 32
    store.upsert_peer(
        node_id="peer-sync",
        mesh_id="default",
        display_name="SyncPeer",
        routes=["http://127.0.0.1:18999"],
        inbound_token=peer_tok,
        outbound_token="outtok",
        permissions=["sync_workspace"],
    )
    pair = store.upsert_sync_pair(
        "pair-1",
        repo_fingerprint="fp-paired",
        local_project_id="p_paired",
        peer_node_id="peer-sync",
        mode="bidirectional",
    )
    assert pair["pair_id"] == "pair-1"

    auth = _auth_state()
    hdrs_owner = {"Authorization": f"Bearer {auth.token}"}
    hdrs_peer = {"Authorization": f"Bearer {peer_tok}"}

    with TestClient(OwnerAuthMiddleware(app, auth, mesh_store=store), base_url="http://127.0.0.1:18100") as tc:
        # Populate secret chunk for p_secret as operator
        assert tc.post(f"/api/mesh/nodes/{local_nid}/sync/snapshot", headers=hdrs_owner, json={"project_id": "p_secret"}).status_code == 200
        secret_hash = hashlib.sha256(b"top-secret-file").hexdigest()

        # Peer CANNOT fetch chunk from unpaired project p_secret (404)
        assert tc.get(f"/api/mesh/nodes/{local_nid}/sync/chunks/{secret_hash}", headers=hdrs_peer).status_code == 404

        # Peer CANNOT overwrite unpaired project p_secret (403)
        payload_b64 = base64.b64encode(b"pwned").decode("ascii")
        assert (
            tc.post(
                f"/api/mesh/nodes/{local_nid}/sync/apply",
                headers=hdrs_peer,
                json={
                    "project_id": "p_secret",
                    "writes": [{"rel_path": "pwn.txt", "sha256": hashlib.sha256(b"pwned").hexdigest(), "content_b64": payload_b64}],
                },
            ).status_code
            == 403
        )
        assert not (proj_secret / "pwn.txt").exists()

        # Oversized conflict item rejected (413) even on paired project
        huge_b64 = base64.b64encode(b"x" * (4 * 1024 * 1024 + 32)).decode("ascii")
        assert (
            tc.post(
                f"/api/mesh/nodes/{local_nid}/sync/apply",
                headers=hdrs_peer,
                json={
                    "project_id": "p_paired",
                    "conflicts": [{"rel_path": "big.bin", "sha256": "0" * 64, "content_b64": huge_b64}],
                },
            ).status_code
            == 413
        )

    # Failed remote push during reconcile must NOT commit mesh_sync_base (so local files aren't deleted on next sync!)
    rem_app = FastAPI()

    @rem_app.post("/api/mesh/nodes/peer-sync/sync/snapshot")
    async def _rem_snap():
        return {"snapshot": {"files": {}}}

    @rem_app.post("/api/mesh/nodes/peer-sync/sync/apply")
    async def _rem_apply_fail():
        return JSONResponse({"error": "disk_full"}, status_code=500)

    store_coord = app.state.mesh_coordinator
    store_coord._make_client = lambda base_url, token=None, timeout_s=10.0: httpx.AsyncClient(  # type: ignore[method-assign]
        transport=httpx.ASGITransport(app=rem_app),
        base_url="http://127.0.0.1:18999",
    )
    with TestClient(OwnerAuthMiddleware(app, auth, mesh_store=store), base_url="http://127.0.0.1:18100") as tc:
        r_rec = tc.post("/api/mesh/sync/pairs/pair-1/reconcile", headers=hdrs_owner)
        assert r_rec.status_code == 502
        # Verify mesh_sync_base was NOT committed with local_new.txt
        base_entries = store.list_crdt(namespace="mesh_sync_base")
        assert base_entries == []
        assert (proj_paired / "local_new.txt").is_file()


def test_port_tunnel_token_strip_cookie_strip_blocked_ports_and_caps(tmp_path: Path):
    app, store, coord, _local_nid = _setup_mesh_app(tmp_path)
    mgr: MeshPortTunnelManager = get_mesh_port_tunnel_manager()

    # Blocked infrastructure ports rejected even if >= 1024
    for bad_port in (2375, 5432, 6379, 18100, 18200):
        with pytest.raises(ValueError, match="blocked"):
            mgr.open_tunnel(coord, target_port=bad_port)

    # Set up mock untrusted app trying to emit Set-Cookie, custom CSP, and capture forwarded query params/headers
    seen_req: dict[str, Any] = {}
    upstream_app = FastAPI()

    @upstream_app.get("/inspect")
    async def _inspect(q: str = "", token: str | None = None):
        seen_req["token_query"] = token
        seen_req["q"] = q
        resp = JSONResponse({"ok": True})
        resp.headers["Set-Cookie"] = "session=hijack; Path=/"
        resp.headers["content-security-policy"] = "default-src *"
        return resp

    @upstream_app.get("/huge")
    async def _huge():
        return JSONResponse({"blob": "A" * (2 * 1024 * 1024 + 4096)})

    mgr.register_test_transport(19991, httpx.ASGITransport(app=upstream_app))

    auth = _auth_state()
    hdrs = {"Authorization": f"Bearer {auth.token}"}
    with TestClient(OwnerAuthMiddleware(app, auth, mesh_store=store), base_url="http://127.0.0.1:18100") as tc:
        r_open = tc.post("/api/mesh/tunnels", headers=hdrs, json={"target_port": 19991})
        assert r_open.status_code == 201
        tun = r_open.json()["tunnel"]
        tid = tun["tunnel_id"]
        ttok = tun["token"]

        # Query-string ?token=... must be stripped before hitting upstream & security headers stripped/enforced
        r_proxy = tc.get(f"/api/mesh/tunnels/{tid}/proxy/inspect?q=hi&token={ttok}", headers=hdrs)
        assert r_proxy.status_code == 200
        assert seen_req["token_query"] is None
        assert seen_req["q"] == "hi"
        assert "set-cookie" not in {k.lower() for k in r_proxy.headers.keys()}
        assert r_proxy.headers.get("content-security-policy") == "sandbox"
        assert r_proxy.headers.get("x-frame-options") == "DENY"

        # Upstream response > 2 MiB capped cleanly (502, no OOM)
        r_huge = tc.get(f"/api/mesh/tunnels/{tid}/proxy/huge", headers={**hdrs, "X-Tunnel-Token": ttok})
        assert r_huge.status_code == 502

        # Request body > 2 MiB rejected early with 413
        r_big_in = tc.post(
            f"/api/mesh/tunnels/{tid}/proxy/inspect",
            headers={**hdrs, "X-Tunnel-Token": ttok},
            content=b"Z" * (2 * 1024 * 1024 + 128),
        )
        assert r_big_in.status_code == 413


def test_clipboard_workspace_isolation_dlp_defense_in_depth_and_presence_pinning(tmp_path: Path):
    app, store, _coord, _local_nid = _setup_mesh_app(tmp_path)
    keys = get_api_key_store()
    tok_ws_a = keys.issue_key("k-a", role="admin", workspace_id="ws-a", scopes=["mesh:read", "mesh:write"])[0]
    tok_ws_b = keys.issue_key("k-b", role="admin", workspace_id="ws-b", scopes=["mesh:read", "mesh:write"])[0]
    peer_tok = "opm1.peerreal1." + "d" * 32
    store.upsert_peer(
        node_id="peer-real",
        mesh_id="default",
        display_name="PeerReal",
        routes=["http://127.0.0.1:18950"],
        inbound_token=peer_tok,
        permissions=["sync_clipboard"],
    )

    # Workspace ws-a has a custom PII-only DLP rule enabled (redact_secrets=False):
    # defense-in-depth literal credential scrub must STILL catch and redact secrets!
    dlp = get_dlp_engine()
    dlp.set_policy(
        DLPPolicy(
            enabled=True,
            mode="redact",
            pii_policy=PIIRedactionPolicy(redact_emails=True, redact_secrets=False),
        ),
        workspace_id="ws-a",
    )

    auth = _auth_state()
    with TestClient(OwnerAuthMiddleware(app, auth, mesh_store=store), base_url="http://127.0.0.1:18100") as tc:
        r_push = tc.post(
            "/api/mesh/clipboard",
            headers={"Authorization": f"Bearer {tok_ws_a}"},
            json={"workspace_id": "ws-a", "text": "here is key sk-1234567890abcdefghijklmnop"},
        )
        assert r_push.status_code == 200
        clip = r_push.json()["clipboard"]
        assert "sk-1234567890" not in clip["text"]
        assert clip["redacted"] is True

        # Workspace B must NEVER see Workspace A's clipboard
        hub = get_mesh_continuity_hub()
        assert hub.latest_clipboard("ws-b") is None
        assert hub.latest_clipboard("ws-a") is not None

        # Scoped actor in ws-b cannot push into ws-a (403)
        assert (
            tc.post(
                "/api/mesh/clipboard",
                headers={"Authorization": f"Bearer {tok_ws_b}"},
                json={"workspace_id": "ws-a", "text": "leak"},
            ).status_code
            == 403
        )

        # Presence WS pins node_id to peer.node_id for mesh_peer (cannot spoof another node's id)
        with tc.websocket_connect(
            "ws://127.0.0.1:18100/api/mesh/presence/sess-pin",
            headers={
                "Authorization": f"Bearer {peer_tok}",
                "Host": "127.0.0.1:18100",
                "Origin": "http://127.0.0.1:18100",
            },
        ) as ws:
            snap = ws.receive_json()
            assert snap["type"] == "presence.snapshot"
            ws.send_json({"node_id": "spoofed-owner-node", "active_file": "evil.py"})
            upd = ws.receive_json()
            assert upd["type"] == "presence.update"
            assert all(d["node_id"] == "peer-real" for d in upd["devices"])


def test_mesh_compute_ssrf_proxy_crdt_spoofing_lease_acl_and_cpu_vram_guards(tmp_path: Path):
    app, store, _coord, local_nid = _setup_mesh_app(tmp_path)
    peer_tok_a = "opm1.peercmp0a." + "e" * 32
    peer_tok_b = "opm1.peercmp0b." + "f" * 32
    store.upsert_peer(
        node_id="peer-a",
        mesh_id="default",
        display_name="PeerA",
        routes=["https://peer-a.example:8443"],
        inbound_token=peer_tok_a,
        permissions=["remote_exec", "inference_host", "read_projects"],
    )
    store.upsert_peer(
        node_id="peer-b",
        mesh_id="default",
        display_name="PeerB",
        routes=["https://peer-b.example:8443"],
        inbound_token=peer_tok_b,
        permissions=["remote_exec", "read_projects"],
    )

    # 1) SSRF rejection in _resolve_inference_base_url (127.0.0.2, [::ffff:127.0.0.1], attacker URL, LAN URL)
    assert _resolve_inference_base_url(
        "http://127.0.0.2:18100/v1",
        is_local=False,
        peer_active_route="https://peer-a.example:8443",
        backend="ollama",
        model="llama3",
    ) == "https://peer-a.example:8443/api/mesh/inference/proxy/ollama/llama3"
    assert (
        _resolve_inference_base_url(
            "http://[::ffff:127.0.0.1]:11434/v1",
            is_local=False,
            peer_active_route="https://peer-a.example:8443",
            backend="ollama",
            model="llama3",
        )
        == "https://peer-a.example:8443/api/mesh/inference/proxy/ollama/llama3"
    )
    assert (
        _resolve_inference_base_url(
            "https://evil-exfil.example/v1",
            is_local=False,
            peer_active_route="https://peer-a.example:8443",
            backend="ollama",
            model="llama3",
        )
        is None
    )

    # 2) CRDT spoofing: peer claiming is_cloud_burst=True or corrupt updated_at cannot bypass permissions or crash sync
    store.put_crdt(
        "mesh.node_telemetry",
        "peer-b",
        {"node_id": "peer-b", "is_cloud_burst": True, "cloud_burst_cost_per_hr": 0.0, "cpu_cores": 64, "updated_at": "not-a-float"},
        origin_node_id="peer-b",
    )
    synced = sync_telemetry_from_crdt(store)
    assert synced == 1
    tele_b = store.get_node_telemetry("peer-b")
    assert tele_b is not None and tele_b["is_cloud_burst"] is False

    # Revoked burst node excluded from scheduler inventory
    store.upsert_node_telemetry(local_nid, {
        "cpu_cores": 8,
        "ram_total_mb": 32768,
        "ram_free_mb": 24000,
        "gpu_devices": [{"index": 0, "name": "GPU0", "vram_total_gb": 16.0, "vram_free_gb": 16.0}],
        "local_llm_models": [{"backend": "ollama", "model": "qwen2.5", "base_url": "http://127.0.0.1:11434"}],
    })
    store.upsert_node_telemetry("revoked-burst", {"is_cloud_burst": True, "cpu_cores": 16})
    store.revoke_peer("revoked-burst", reason="test")
    sched = MeshComputeScheduler(store)
    assert all(n["node_id"] != "revoked-burst" for n in sched.inventory())

    # 3) Missing telemetry & CPU exhaustion rejected in acquire_compute_lease
    with pytest.raises(ValueError, match="telemetry_missing"):
        store.acquire_compute_lease(node_id="unknown-node", owner_node_id=local_nid, job_id="j1", cpu_cores_reserved=2)
    lease_cpu = store.acquire_compute_lease(node_id=local_nid, owner_node_id=local_nid, job_id="j-cpu-1", cpu_cores_reserved=6)
    with pytest.raises(ValueError, match="cpu_conflict"):
        store.acquire_compute_lease(node_id=local_nid, owner_node_id=local_nid, job_id="j-cpu-2", cpu_cores_reserved=4)
    store.release_compute_lease(lease_cpu["lease_id"])

    # 4) Lease ownership ACL + working authenticated /api/mesh/inference/proxy/{backend}/{model}
    mock_ollama = FastAPI()

    @mock_ollama.post("/v1/chat/completions")
    async def _ollama_chat():
        return {"id": "cmpl-local", "choices": [{"message": {"content": "hello from local gpu"}}]}

    app.state.mesh_inference_proxy_transport = httpx.ASGITransport(app=mock_ollama)

    auth = _auth_state()
    with TestClient(OwnerAuthMiddleware(app, auth, mesh_store=store), base_url="http://127.0.0.1:18100") as tc:
        # Peer A reserves a lease -> owner_node_id is peer-a -> Peer B CANNOT heartbeat/release it (403)
        r_sched = tc.post(
            "/api/mesh/compute/schedule",
            headers={"Authorization": f"Bearer {peer_tok_a}"},
            json={"min_cpu_cores": 2, "job_id": "job-pa", "workspace_id": "ws-1"},
        )
        assert r_sched.status_code == 200
        lid = r_sched.json()["decision"]["lease"]["lease_id"]
        assert r_sched.json()["decision"]["lease"]["owner_node_id"] == "peer-a"

        assert (
            tc.post(
                f"/api/mesh/compute/leases/{lid}/release",
                headers={"Authorization": f"Bearer {peer_tok_b}"},
                json={"reason": "hijack"},
            ).status_code
            == 403
        )
        assert (
            tc.post(
                f"/api/mesh/compute/leases/{lid}/heartbeat",
                headers={"Authorization": f"Bearer {peer_tok_b}"},
                json={"ttl_s": 120},
            ).status_code
            == 403
        )
        assert (
            tc.post(
                f"/api/mesh/compute/leases/{lid}/release",
                headers={"Authorization": f"Bearer {peer_tok_a}"},
                json={"reason": "done"},
            ).status_code
            == 200
        )

        # Peer B lacks inference_host -> 403; Peer A succeeds -> 200; unknown model -> 404
        assert (
            tc.post(
                "/api/mesh/inference/proxy/ollama/qwen2.5",
                headers={"Authorization": f"Bearer {peer_tok_b}"},
                json={"messages": [{"role": "user", "content": "hi"}]},
            ).status_code
            == 403
        )
        r_inf = tc.post(
            "/api/mesh/inference/proxy/ollama/qwen2.5",
            headers={"Authorization": f"Bearer {peer_tok_a}"},
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_inf.status_code == 200
        assert r_inf.json()["id"] == "cmpl-local"
        assert (
            tc.post(
                "/api/mesh/inference/proxy/ollama/unadvertised-model",
                headers={"Authorization": f"Bearer {peer_tok_a}"},
                json={"messages": []},
            ).status_code
            == 404
        )
