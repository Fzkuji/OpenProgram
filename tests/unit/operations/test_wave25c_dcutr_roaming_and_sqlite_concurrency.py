"""Wave 25C Tests: Serverless E2EE DCUtR, Authenticated IP:Port Roaming & SQLite Concurrency."""
from __future__ import annotations

import asyncio
from pathlib import Path
import sqlite3
from typing import Any

import httpx
from fastapi import FastAPI
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.identity import mesh_fabric as _routes_mesh_fabric
from openprogram.operations import compliance as _compliance_mod
from openprogram.operations import workspace_purge as _workspace_purge_mod
from openprogram.operations.mesh.approval_bridge import reset_mesh_approval_bridge
from openprogram.operations.mesh.coordinator import MeshCoordinator, reset_mesh_coordinator
from openprogram.operations.mesh.lan_discovery import reset_mesh_lan_discovery
from openprogram.operations.mesh.p2p_nat import NatProfile
from openprogram.operations.mesh.p2p_udp import (
    _PKT_DATA,
    _PKT_KEEPALIVE,
    P2PUDPTransport,
    _encode_packet,
    _sanitize_candidates,
)
from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel
from openprogram.operations.mesh.relay_tunnel import MeshRelayBroker
from openprogram.state.memory.retrieval.embedding import _DiskEmbeddingCache
from openprogram.state.mesh_state import MeshStateStore, reset_mesh_state_store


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
def _isolated_wave25c_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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


async def _drain_tasks(transport: P2PUDPTransport, timeout_s: float = 2.0) -> None:
    for _ in range(4):
        pending = [t for t in list(transport._tasks) if not t.done()]
        if not pending:
            break
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=timeout_s)


def _setup_three_nodes(tmp_path: Path, *, mesh_id: str = "mesh-dcutr", auto_dcutr: bool = False):
    st_a = MeshStateStore(db_path=tmp_path / f"{mesh_id}_a.db")
    st_b = MeshStateStore(db_path=tmp_path / f"{mesh_id}_b.db")
    st_c = MeshStateStore(db_path=tmp_path / f"{mesh_id}_c.db")
    nid_a = st_a.update_identity(display_name="Node-A", mesh_id=mesh_id).node_id
    nid_b = st_b.update_identity(display_name="Node-B", mesh_id=mesh_id).node_id
    nid_c = st_c.update_identity(display_name="Node-C", mesh_id=mesh_id).node_id

    for st, peers in ((st_a, (nid_b, nid_c)), (st_b, (nid_a, nid_c)), (st_c, (nid_a, nid_b))):
        for pid in peers:
            st.upsert_peer(
                node_id=pid,
                mesh_id=mesh_id,
                display_name=pid,
                routes=(),
                permissions=("read_projects",),
                status="online",
            )

    received_b: list[Any] = []
    rpc_a = MeshRelayRpcChannel(node_id=nid_a, mesh_id=mesh_id, broker=MeshRelayBroker(), store=st_a)
    rpc_b = MeshRelayRpcChannel(
        node_id=nid_b,
        mesh_id=mesh_id,
        broker=MeshRelayBroker(),
        store=st_b,
        local_dispatch=lambda peer, _m, _p, body: (received_b.append(body) or (200, {"echo": body, "peer": peer.node_id})),
    )
    rpc_c = MeshRelayRpcChannel(node_id=nid_c, mesh_id=mesh_id, broker=MeshRelayBroker(), store=st_c)

    p2p_a = P2PUDPTransport(rpc_a, auto_dcutr=auto_dcutr)
    p2p_b = P2PUDPTransport(rpc_b, auto_dcutr=auto_dcutr)
    p2p_c = P2PUDPTransport(rpc_c, auto_dcutr=False)
    rpc_a.attach_p2p_transport(p2p_a)
    rpc_b.attach_p2p_transport(p2p_b)
    rpc_c.attach_p2p_transport(p2p_c)

    rpc_a.register_peer_key(nid_b, rpc_b.crypto.public_key_b64)
    rpc_b.register_peer_key(nid_a, rpc_a.crypto.public_key_b64)
    return (st_a, st_b, st_c), (nid_a, nid_b, nid_c), (rpc_a, rpc_b, rpc_c), (p2p_a, p2p_b, p2p_c), received_b


# ---------------------------------------------------------------------------
# 1. Serverless E2EE DCUtR Upgrades 1-Hop Bounce to 0-Hop Direct + Sanitizer
# ---------------------------------------------------------------------------


def test_wave25c_serverless_dcutr_upgrades_peer_hop_to_zero_hop_direct(tmp_path: Path) -> None:
    """E2EE DCUtR via opaque 1-hop C punches A<->B directly without C decrypting or central server."""
    # SSRF / metadata / malformed candidate sanitization
    sanitized = _sanitize_candidates([
        ("169.254.169.254", 18100),
        ("100.100.100.200", 18100),
        ("fd00:ec2::1", 18100),
        ("::ffff:169.254.169.254", 80),
        ("0.0.0.0", 9000),
        ("::", 9000),
        ("224.0.0.1", 9000),
        ("evil.hostname.invalid", 9000),
        ("127.0.0.1", True),
        ("127.0.0.1", 70000),
        ("127.0.0.1", 39001),
        {"ip": "127.0.0.1%lo0", "port": 39001},  # deduplicated
        {"ip": "203.0.113.10", "port": 40000},
    ])
    assert sanitized == [("127.0.0.1", 39001), ("203.0.113.10", 40000)]

    _stores, (nid_a, nid_b, nid_c), (rpc_a, _rpc_b, rpc_c), (p2p_a, p2p_b, p2p_c), received_b = _setup_three_nodes(
        tmp_path, mesh_id="mesh-dc1", auto_dcutr=False
    )

    decrypt_calls: list[str] = []
    orig_decrypt = rpc_c.crypto.decrypt_envelope

    def _spy_decrypt(env: dict[str, Any]) -> bytes:
        decrypt_calls.append(str(env.get("from_node_id") or ""))
        return orig_decrypt(env)

    rpc_c.crypto.decrypt_envelope = _spy_decrypt  # type: ignore[method-assign]

    async def _run() -> None:
        port_a = await p2p_a.start(host="127.0.0.1", port=0)
        port_b = await p2p_b.start(host="127.0.0.1", port=0)
        port_c = await p2p_c.start(host="127.0.0.1", port=0)
        try:
            # Punch ONLY A<->C and B<->C (NO direct A<->B candidates!)
            p2p_a.register_peer_candidates(nid_c, [("127.0.0.1", port_c)])
            p2p_c.register_peer_candidates(nid_a, [("127.0.0.1", port_a)])
            p2p_b.register_peer_candidates(nid_c, [("127.0.0.1", port_c)])
            p2p_c.register_peer_candidates(nid_b, [("127.0.0.1", port_b)])
            assert await p2p_a.punch_peer(nid_c, timeout_s=2.0) is not None
            assert await p2p_b.punch_peer(nid_c, timeout_s=2.0) is not None

            assert p2p_a.can_reach_peer(nid_b) == "peer_hop"
            assert p2p_b.can_reach_peer(nid_a) == "peer_hop"

            route = await p2p_a.upgrade_peer_hop_to_direct(nid_b, via_node_id=nid_c, timeout_s=3.0)
            await _drain_tasks(p2p_b)
            assert route is not None
            # A direct route to B itself: B listens on 127.0.0.1 and, dual-stack, on ::1, and
            # DCUtR punches every candidate B announced, so either loopback may answer first.
            b_addrs = set(p2p_b.local_candidates())
            assert ("127.0.0.1", port_b) in b_addrs
            assert route.addr in b_addrs
            assert p2p_a.can_reach_peer(nid_b) == "p2p_udp"
            assert p2p_b.can_reach_peer(nid_a) == "p2p_udp"
            assert p2p_a.stats()["dcutr_upgrades"] >= 1
            assert decrypt_calls == []

            # Prove subsequent RPC uses 0-hop direct UDP without increasing intermediary C's forward count
            hops_before = p2p_c.stats()["peer_hop_forwards"]
            status, resp = await rpc_a.call_peer(nid_b, "POST", "/api/mesh/projects", {"direct": 1}, timeout_s=4.0)
            assert status == 200
            assert resp["echo"] == {"direct": 1}
            assert received_b == [{"direct": 1}]
            await _drain_tasks(p2p_c)
            assert p2p_c.stats()["peer_hop_forwards"] == hops_before

            # Cooldown guard: unforced retry for unreachable peer stays throttled until cooldown elapses
            assert await p2p_a.upgrade_peer_hop_to_direct("node-missing-peer", force=False) is None
        finally:
            await p2p_a.stop()
            await p2p_b.stop()
            await p2p_c.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Automatic Background DCUtR After Peer-Hop Fallback With NatProfile
# ---------------------------------------------------------------------------


def test_wave25c_auto_dcutr_on_peer_hop_when_nat_profile_present(tmp_path: Path) -> None:
    """When NatProfile is set, 1-hop fallback schedules background DCUtR that upgrades link automatically."""
    _stores, (nid_a, nid_b, nid_c), (rpc_a, _rpc_b, _rpc_c), (p2p_a, p2p_b, p2p_c), _rec = _setup_three_nodes(
        tmp_path, mesh_id="mesh-autodcutr", auto_dcutr=True
    )

    async def _run() -> None:
        port_a = await p2p_a.start(host="127.0.0.1", port=0)
        port_b = await p2p_b.start(host="127.0.0.1", port=0)
        port_c = await p2p_c.start(host="127.0.0.1", port=0)
        try:
            p2p_a.publish_local_endpoints_to_crdt(NatProfile(local_port=port_a, lan_ipv4="127.0.0.1", nat_type="cone"))
            p2p_b.publish_local_endpoints_to_crdt(NatProfile(local_port=port_b, lan_ipv4="127.0.0.1", nat_type="cone"))
            p2p_a.register_peer_candidates(nid_c, [("127.0.0.1", port_c)])
            p2p_c.register_peer_candidates(nid_a, [("127.0.0.1", port_a)])
            p2p_b.register_peer_candidates(nid_c, [("127.0.0.1", port_c)])
            p2p_c.register_peer_candidates(nid_b, [("127.0.0.1", port_b)])
            assert await p2p_a.punch_peer(nid_c, timeout_s=2.0) is not None
            assert await p2p_b.punch_peer(nid_c, timeout_s=2.0) is not None

            status, resp = await rpc_a.call_peer(nid_b, "GET", "/api/mesh/projects", {"q": "hi"}, timeout_s=4.0)
            assert status == 200
            assert resp["echo"] == {"q": "hi"}

            await _drain_tasks(p2p_a, timeout_s=4.0)
            await _drain_tasks(p2p_b, timeout_s=4.0)
            assert p2p_a.can_reach_peer(nid_b) == "p2p_udp"
            assert p2p_b.can_reach_peer(nid_a) == "p2p_udp"
        finally:
            await p2p_a.stop()
            await p2p_b.stop()
            await p2p_c.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. QUIC-Style Authenticated IP:Port Roaming & Spoofed-Source Rejection
# ---------------------------------------------------------------------------


def test_wave25c_quic_style_authenticated_ip_port_roaming_and_spoof_rejection(tmp_path: Path) -> None:
    """Valid HMAC keepalive/DATA migrates peer IP:port seamlessly; spoofed unauthenticated packets are rejected."""
    st_a = MeshStateStore(db_path=tmp_path / "roam_a.db")
    st_b = MeshStateStore(db_path=tmp_path / "roam_b.db")
    nid_a = st_a.update_identity(display_name="Mac-A", mesh_id="mesh-roam").node_id
    nid_b = st_b.update_identity(display_name="Win-B", mesh_id="mesh-roam").node_id
    st_a.upsert_peer(node_id=nid_b, mesh_id="mesh-roam", display_name="Win-B", routes=(), permissions=("read_projects",), status="online")
    st_b.upsert_peer(node_id=nid_a, mesh_id="mesh-roam", display_name="Mac-A", routes=(), permissions=("read_projects",), status="online")

    roam_hits: list[Any] = []
    rpc_a = MeshRelayRpcChannel(node_id=nid_a, mesh_id="mesh-roam", broker=MeshRelayBroker(), store=st_a)
    rpc_b = MeshRelayRpcChannel(
        node_id=nid_b,
        mesh_id="mesh-roam",
        broker=MeshRelayBroker(),
        store=st_b,
        local_dispatch=lambda _p, _m, _path, body: (roam_hits.append(body) or (200, {"migrated": True})),
    )
    p2p_a = P2PUDPTransport(rpc_a)
    p2p_b = P2PUDPTransport(rpc_b)
    rpc_a.attach_p2p_transport(p2p_a)
    rpc_b.attach_p2p_transport(p2p_b)

    class _DummyProto(asyncio.DatagramProtocol):
        pass

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        port_a = await p2p_a.start(host="127.0.0.1", port=0)
        port_b = await p2p_b.start(host="127.0.0.1", port=0)
        atk_t, _ = await loop.create_datagram_endpoint(_DummyProto, local_addr=("127.0.0.1", 0))
        try:
            p2p_a.register_peer_candidates(nid_b, [("127.0.0.1", port_b)])
            p2p_b.register_peer_candidates(nid_a, [("127.0.0.1", port_a)])
            assert await p2p_a.punch_peer(nid_b, timeout_s=2.0) is not None

            # Attacker sends spoofed KEEPALIVE & DATA from another port with forged MAC -> must NOT migrate route!
            rx_before = p2p_a.stats()["packets_received"]
            atk_t.sendto(
                _encode_packet(
                    _PKT_KEEPALIVE,
                    {"from_node_id": nid_b, "mesh_id": "mesh-roam", "ts": 9999999999.0, "mac": "deadbeef" * 4},
                ),
                ("127.0.0.1", port_a),
            )
            atk_t.sendto(
                _encode_packet(
                    _PKT_DATA,
                    {
                        "from_node_id": nid_b,
                        "to_node_id": nid_a,
                        "mesh_id": "mesh-roam",
                        "msg_id": "spoof",
                        "chunk_idx": 0,
                        "total_chunks": 1,
                        "chunk_b64": "e30=",
                        "mac": "0" * 32,
                    },
                ),
                ("127.0.0.1", port_a),
            )
            atk_deadline = loop.time() + 1.5
            while loop.time() < atk_deadline:
                await asyncio.sleep(0)
                await _drain_tasks(p2p_a)
                if p2p_a.stats()["packets_received"] >= rx_before + 2:
                    break
            await _drain_tasks(p2p_a)
            assert p2p_a.stats()["packets_received"] >= rx_before + 2
            assert p2p_a.stats()["direct_peers"][nid_b]["port"] == port_b
            assert p2p_a.stats()["route_migrations"] == 0

            # Node B roams to a brand new UDP port (simulating NAT rebind / Wi-Fi handover)
            await p2p_b.stop()
            port_b_new = await p2p_b.start(host="127.0.0.1", port=0)
            assert port_b_new != port_b

            # Node B emits an authenticated KEEPALIVE from its new port -> Node A migrates seamlessly
            ka = _encode_packet(
                _PKT_KEEPALIVE,
                p2p_b._sign_packet_body(nid_a, _PKT_KEEPALIVE, {"from_node_id": nid_b, "mesh_id": "mesh-roam"}),
            )
            assert p2p_b._raw_send(ka, ("127.0.0.1", port_a))
            deadline = loop.time() + 1.5
            while loop.time() < deadline:
                await asyncio.sleep(0)
                await _drain_tasks(p2p_a)
                if p2p_a.stats()["route_migrations"] >= 1:
                    break
            assert p2p_a.stats()["direct_peers"][nid_b]["port"] == port_b_new
            assert p2p_a.stats()["route_migrations"] == 1

            # RPC from A now lands on B's new port, and _handle_data_chunk re-learns A's direct route on B!
            status, resp = await rpc_a.call_peer(nid_b, "POST", "/api/mesh/projects", {"roam": "ok"}, timeout_s=4.0)
            assert status == 200
            assert resp == {"migrated": True}
            assert roam_hits == [{"roam": "ok"}]
            assert p2p_b.stats()["direct_peers"][nid_a]["port"] == port_a
        finally:
            atk_t.close()
            await p2p_a.stop()
            await p2p_b.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Dead-Route Eviction + Endpoint-Change Self-Healing Broadcast
# ---------------------------------------------------------------------------


def test_wave25c_dead_route_eviction_and_endpoint_change_broadcast(tmp_path: Path) -> None:
    """Consecutive failed direct sends evict dead route & fail over to peer_hop; NAT changes broadcast keepalives."""
    _stores, (nid_a, nid_b, nid_c), (rpc_a, _rpc_b, _rpc_c), (p2p_a, p2p_b, p2p_c), received_b = _setup_three_nodes(
        tmp_path, mesh_id="mesh-heal", auto_dcutr=False
    )

    class _DummyProto(asyncio.DatagramProtocol):
        pass

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        port_a = await p2p_a.start(host="127.0.0.1", port=0)
        port_b = await p2p_b.start(host="127.0.0.1", port=0)
        port_c = await p2p_c.start(host="127.0.0.1", port=0)
        dead_t, _ = await loop.create_datagram_endpoint(_DummyProto, local_addr=("127.0.0.1", 0))
        dead_port = int(dead_t.get_extra_info("sockname")[1])
        dead_t.close()
        try:
            # Punch A<->C and B<->C
            p2p_a.register_peer_candidates(nid_c, [("127.0.0.1", port_c)])
            p2p_c.register_peer_candidates(nid_a, [("127.0.0.1", port_a)])
            p2p_b.register_peer_candidates(nid_c, [("127.0.0.1", port_c)])
            p2p_c.register_peer_candidates(nid_b, [("127.0.0.1", port_b)])
            assert await p2p_a.punch_peer(nid_c, timeout_s=2.0) is not None
            assert await p2p_b.punch_peer(nid_c, timeout_s=2.0) is not None

            # Seed a stale/dead direct route for B on A -> 2 failed sends evict it cleanly while still failing over to C
            p2p_a._record_authenticated_peer_addr(nid_b, ("127.0.0.1", dead_port))
            for idx in (1, 2):
                st_code, _ = await rpc_a.call_peer(nid_b, "POST", "/api/mesh/projects", {"n": idx}, timeout_s=2.5)
                assert st_code == 200
            assert len(received_b) == 2
            assert p2p_a.stats()["stale_routes_evicted"] == 1
            assert p2p_a.can_reach_peer(nid_b) == "peer_hop"

            # Endpoint-change self-healing broadcast on C -> sends keepalives to punched peers A & B
            prof1 = NatProfile(local_port=port_c, lan_ipv4="127.0.0.1", mapped_ip="198.51.100.1", mapped_port=port_c, nat_type="cone")
            res1 = await p2p_c.notify_endpoint_change(prof1)
            assert res1["changed"] is False and res1["notified_peers"] == 0

            prof2 = NatProfile(local_port=port_c, lan_ipv4="127.0.0.1", mapped_ip="198.51.100.2", mapped_port=port_c + 1, nat_type="cone")
            res2 = await p2p_c.notify_endpoint_change(prof2)
            assert res2["changed"] is True
            assert res2["notified_peers"] == 2
            assert p2p_c.stats()["endpoint_changes"] == 1

            res3 = await p2p_c.notify_endpoint_change(prof2)
            assert res3["changed"] is False and res3["notified_peers"] == 0
        finally:
            await p2p_a.stop()
            await p2p_b.stop()
            await p2p_c.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. REST /api/mesh/p2p/upgrade & SQLite High-Concurrency WAL Hardening
# ---------------------------------------------------------------------------


def test_wave25c_p2p_upgrade_route_and_sqlite_concurrency_hardening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("openprogram.operations.mesh.p2p_nat.discover_lan_ipv4", lambda: "127.0.0.1")
    monkeypatch.setattr("openprogram.operations.mesh.p2p_nat.discover_global_ipv6_addresses", lambda: [])
    monkeypatch.setattr("openprogram.operations.mesh.p2p_udp.default_stun_servers", lambda: ())

    (st_a, _st_b, _st_c), (nid_a, nid_b, nid_c), (rpc_a, _rpc_b, _rpc_c), (p2p_a, p2p_b, p2p_c), _rec = _setup_three_nodes(
        tmp_path, mesh_id="mesh-rest", auto_dcutr=False
    )
    coord_a = MeshCoordinator(store=st_a)
    coord_a.set_relay_rpc(rpc_a)

    app_a = FastAPI()
    _routes_mesh_fabric.register(app_a, coordinator=coord_a)
    auth_a = _auth_state(18100)
    hdrs_a = _owner_headers(auth_a, 18100)
    scoped_tok, _ = get_api_key_store().issue_key(name="scoped", scopes=["mesh:admin"], workspace_id="ws-1")
    scoped_hdrs = {"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {scoped_tok}"}

    async def _prep() -> None:
        pa = await p2p_a.start(host="127.0.0.1", port=0)
        pb = await p2p_b.start(host="127.0.0.1", port=0)
        pc = await p2p_c.start(host="127.0.0.1", port=0)
        try:
            p2p_a.register_peer_candidates(nid_c, [("127.0.0.1", pc)])
            p2p_c.register_peer_candidates(nid_a, [("127.0.0.1", pa)])
            p2p_b.register_peer_candidates(nid_c, [("127.0.0.1", pc)])
            p2p_c.register_peer_candidates(nid_b, [("127.0.0.1", pb)])
            assert await p2p_a.punch_peer(nid_c, timeout_s=2.0) is not None
            assert await p2p_b.punch_peer(nid_c, timeout_s=2.0) is not None

            transport = httpx.ASGITransport(app=OwnerAuthMiddleware(app_a, auth_a))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18100") as cli:
                r_forbidden = await cli.post("/api/mesh/p2p/upgrade", json={"node_id": nid_b}, headers=scoped_hdrs)
                assert r_forbidden.status_code == 403
                r_bad = await cli.post("/api/mesh/p2p/upgrade", json={"node_id": "../bad"}, headers=hdrs_a)
                assert r_bad.status_code == 400

                probe_r = await cli.post("/api/mesh/p2p/probe", headers=hdrs_a)
                assert probe_r.status_code == 200
                probe_body = probe_r.json()
                assert "endpoint_changed" in probe_body and "notified_peers" in probe_body

                up_r = await cli.post(
                    "/api/mesh/p2p/upgrade",
                    json={"node_id": nid_b, "via_node_id": nid_c},
                    headers=hdrs_a,
                )
                assert up_r.status_code == 200
                up_body = up_r.json()
                assert up_body["upgraded"] is True
                assert up_body["transport_mode"] == "p2p_udp"
                assert up_body["direct_route"]["port"] == pb
        finally:
            await p2p_a.stop()
            await p2p_b.stop()
            await p2p_c.stop()

    asyncio.run(_prep())
    _test_sqlite_hardening(tmp_path)


def _test_sqlite_hardening(tmp_path: Path) -> None:
    db_file = tmp_path / "hardened.db"
    c0 = sqlite3.connect(str(db_file))
    c0.execute("PRAGMA journal_mode=WAL")
    c0.execute("CREATE TABLE t (k TEXT PRIMARY KEY)")
    c0.execute("INSERT INTO t (k) VALUES ('a'), ('b')")
    c0.commit()
    c0.close()

    conn = _workspace_purge_mod._connect_sqlite(db_file)
    try:
        bt = conn.execute("PRAGMA busy_timeout").fetchone()
        assert bt is not None and int(bt[0]) >= 10000
    finally:
        conn.close()

    assert _compliance_mod._safe_count(db_file, "SELECT COUNT(*) FROM t") == 2

    emb_cache = _DiskEmbeddingCache(tmp_path / "emb.db")
    with emb_cache._connect() as ec:
        jm = ec.execute("PRAGMA journal_mode").fetchone()
        ebt = ec.execute("PRAGMA busy_timeout").fetchone()
        assert str(jm[0]).lower() == "wal"
        assert int(ebt[0]) >= 10000

    def _writer(idx: int) -> None:
        emb_cache.put_many([(f"k{idx}_{i}", "m1", 2, b"\x00" * 8) for i in range(10)])

    for idx in range(6):
        _writer(idx)
    got = emb_cache.get_many([f"k{w}_0" for w in range(6)])
    assert len(got) == 6

    # Concurrent WAL snapshot isolation check: open write txn on a separate connection does not block _safe_count
    c_write = sqlite3.connect(str(db_file), timeout=10.0)
    try:
        c_write.execute("BEGIN")
        c_write.execute("INSERT INTO t (k) VALUES ('c')")
        assert _compliance_mod._safe_count(db_file, "SELECT COUNT(*) FROM t") == 2
        c_write.commit()
    finally:
        c_write.close()
    assert _compliance_mod._safe_count(db_file, "SELECT COUNT(*) FROM t") == 3
