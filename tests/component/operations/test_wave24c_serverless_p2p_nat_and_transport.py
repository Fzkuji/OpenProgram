"""Wave 24C Tests: Serverless P2P NAT Traversal, Global IPv6, E2EE UDP Hole-Punching, Peer-Hop Bounce & Resilient Transport."""
from __future__ import annotations

import asyncio
import ipaddress
from pathlib import Path
import struct
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.host.security import http_proxy, remote_access as ways
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.remote_machines import links
from openprogram.interfaces.server.routes.identity import mesh_fabric as _routes_mesh_fabric
from openprogram.operations.mesh.coordinator import MeshCoordinator, reset_mesh_coordinator
from openprogram.operations.mesh.p2p_nat import (
    DEFAULT_CN_STUN_SERVERS,
    DEFAULT_GLOBAL_STUN_SERVERS,
    NatProfile,
    build_nat_pmp_request,
    build_stun_binding_request,
    build_upnp_add_port_mapping_xml,
    is_global_unicast_ipv6,
    map_nat_pmp,
    parse_nat_pmp_response,
    parse_stun_binding_response,
    parse_upnp_location,
    probe_nat_profile,
)
from openprogram.operations.mesh.p2p_udp import MAX_CHUNK_BYTES, P2PUDPTransport
from openprogram.operations.mesh.relay_client import OutboundMeshRelayClient
from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel
from openprogram.operations.mesh.relay_tunnel import MeshRelayBroker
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
def _isolated_wave24c_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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

    reset_mesh_coordinator()
    reset_mesh_state_store()
    reset_api_key_store()
    yield
    reset_mesh_coordinator()
    reset_mesh_state_store()
    reset_api_key_store()
    for mid in list(links._sessions) + list(links._projects):
        links._sessions.pop(mid, None)
        links._projects.pop(mid, None)
    links._owner.clear()
    links._route.clear()


def _make_stun_xor_response(tx_id: bytes, ip_str: str, port: int) -> bytes:
    cookie = 0x2112A442
    cookie_bytes = struct.pack("!I", cookie)
    xport = port ^ (cookie >> 16)
    ip_obj = ipaddress.ip_address(ip_str)
    if ip_obj.version == 4:
        xip = bytes(b ^ cookie_bytes[i] for i, b in enumerate(ip_obj.packed))
        attr_val = struct.pack("!BBH4s", 0, 0x01, xport, xip)
    else:
        mask = cookie_bytes + tx_id
        xip = bytes(b ^ mask[i] for i, b in enumerate(ip_obj.packed))
        attr_val = struct.pack("!BBH16s", 0, 0x02, xport, xip)
    attr = struct.pack("!HH", 0x0020, len(attr_val)) + attr_val
    return struct.pack("!HHI12s", 0x0101, len(attr), cookie, tx_id) + attr


# ---------------------------------------------------------------------------
# 1. RFC 5389 STUN, Global IPv6, NAT-PMP & UPnP SSRF Hardening
# ---------------------------------------------------------------------------


def test_wave24c_stun_ipv6_nat_pmp_and_upnp_ssrf(monkeypatch: pytest.MonkeyPatch) -> None:
    """Validates RFC 5389 STUN encoding/classification, global IPv6 filtering, and local-only router mapping."""
    req, tid = build_stun_binding_request()
    assert len(req) == 20 and len(tid) == 12
    resp_v4 = _make_stun_xor_response(tid, "183.14.22.9", 45123)
    assert parse_stun_binding_response(resp_v4, tid) == ("183.14.22.9", 45123)
    resp_v6 = _make_stun_xor_response(tid, "2409:8a55:1::2", 54321)
    assert parse_stun_binding_response(resp_v6, tid) == ("2409:8a55:1::2", 54321)
    assert parse_stun_binding_response(resp_v4, b"0" * 12) is None

    # CN + Global STUN pools present
    assert any("qq.com" in h or "miwifi.com" in h for h, _ in DEFAULT_CN_STUN_SERVERS)
    assert any("cloudflare.com" in h for h, _ in DEFAULT_GLOBAL_STUN_SERVERS)

    # Global IPv6 strict filter
    assert is_global_unicast_ipv6("2409:8a55:10::5") is True
    assert is_global_unicast_ipv6("2606:4700:4700::1111") is True
    for bad_v6 in ("::1", "fe80::1", "fd12:3456::1", "2001::1", "2002:c000:0201::1", "::ffff:192.0.2.1", ""):
        assert is_global_unicast_ipv6(bad_v6) is False

    # NAT classification via injected probe_fn
    monkeypatch.setattr("openprogram.operations.mesh.p2p_nat.discover_lan_ipv4", lambda: "192.168.1.50")
    monkeypatch.setattr("openprogram.operations.mesh.p2p_nat.discover_global_ipv6_addresses", lambda: ["2409:8a55:1::5"])

    cone_prof = probe_nat_profile(
        local_port=39000,
        stun_servers=[("s1", 3478), ("s2", 3478)],
        probe_fn=lambda _h, _p, _lp, _to: ("120.77.1.2", 39111, 14.2),
    )
    assert cone_prof.nat_type == "cone"
    assert [c["kind"] for c in cone_prof.endpoint_candidates()] == ["lan_ipv4", "global_ipv6", "stun_ipv4"]

    ports_seen = {"s1": 39111, "s2": 39222}
    sym_prof = probe_nat_profile(
        local_port=39000,
        stun_servers=[("s1", 3478), ("s2", 3478)],
        probe_fn=lambda h, _p, _lp, _to: ("120.77.1.2", ports_seen[h], 18.0),
    )
    assert sym_prof.nat_type == "symmetric"

    v6_prof = probe_nat_profile(
        local_port=39000,
        stun_servers=[("s1", 3478)],
        probe_fn=lambda *_a: None,
    )
    assert v6_prof.nat_type == "ipv6_direct"

    # NAT-PMP & UPnP SSRF guards
    pmp_req = build_nat_pmp_request(39000, 39000, protocol="udp", lifetime_s=1800)
    assert len(pmp_req) == 12
    assert parse_nat_pmp_response(struct.pack("!BBHIHHI", 0, 129, 0, 100, 39000, 39000, 1800)) == {
        "internal_port": 39000,
        "external_port": 39000,
        "lifetime_s": 1800,
    }
    with pytest.raises(ValueError, match="RFC1918"):
        map_nat_pmp("8.8.8.8", 39000)

    assert parse_upnp_location(b"HTTP/1.1 200 OK\r\nLOCATION: http://192.168.1.1:5000/ctl\r\n\r\n") == "http://192.168.1.1:5000/ctl"
    with pytest.raises(PermissionError, match="RFC1918"):
        parse_upnp_location(b"HTTP/1.1 200 OK\r\nLOCATION: http://169.254.169.254/latest\r\n\r\n")
    soap = build_upnp_add_port_mapping_xml("192.168.1.50", 39000, 39000, description="Open<Prog>&Test")
    assert "Open&lt;Prog&gt;&amp;Test" in soap


# ---------------------------------------------------------------------------
# 2. Live Loopback UDP Hole-Punching & MTU-Chunked E2EE RPC (Zero Central Server)
# ---------------------------------------------------------------------------


def test_wave24c_serverless_p2p_udp_punch_chunked_rpc_and_crdt(tmp_path: Path) -> None:
    """Two nodes with zero shared broker & zero relay server hole-punch on UDP and exchange >3 KiB E2EE RPCs."""
    st_a = MeshStateStore(db_path=tmp_path / "mesh_a.db")
    st_b = MeshStateStore(db_path=tmp_path / "mesh_b.db")
    nid_a = st_a.update_identity(display_name="Node A", mesh_id="mesh-p2p").node_id
    nid_b = st_b.update_identity(display_name="Node B", mesh_id="mesh-p2p").node_id

    st_a.upsert_peer(node_id=nid_b, mesh_id="mesh-p2p", display_name="Node B", routes=(), permissions=("read_projects",), status="online")
    st_b.upsert_peer(node_id=nid_a, mesh_id="mesh-p2p", display_name="Node A", routes=(), permissions=("read_projects",), status="online")

    # Separate isolated brokers — nodes CANNOT talk via in-memory broker!
    received_on_b: list[str] = []
    rpc_a = MeshRelayRpcChannel(node_id=nid_a, mesh_id="mesh-p2p", broker=MeshRelayBroker(), store=st_a)
    rpc_b = MeshRelayRpcChannel(
        node_id=nid_b,
        mesh_id="mesh-p2p",
        broker=MeshRelayBroker(),
        store=st_b,
        local_dispatch=lambda peer, method, path, body: (
            received_on_b.append(f"{peer.node_id}:{method}:{path}:{len(str(body or ''))}") or (200, {"echo": "Y" * (MAX_CHUNK_BYTES * 3)})
        ),
    )

    p2p_a = P2PUDPTransport(rpc_a)
    p2p_b = P2PUDPTransport(rpc_b)
    rpc_a.attach_p2p_transport(p2p_a)
    rpc_b.attach_p2p_transport(p2p_b)

    async def _run() -> None:
        port_a = await p2p_a.start(host="127.0.0.1", port=0)
        port_b = await p2p_b.start(host="127.0.0.1", port=0)
        try:
            # Exchange endpoint descriptors via CRDT (no central server)
            doc_b = p2p_b.publish_local_endpoints_to_crdt(
                NatProfile(local_port=port_b, lan_ipv4="127.0.0.1", nat_type="cone")
            )
            st_a.put_crdt("p2p_endpoints", nid_b, doc_b)
            assert p2p_a.sync_peer_endpoints_from_crdt() == 1

            p2p_b.register_peer_candidates(nid_a, [("127.0.0.1", port_a)])
            punched = await p2p_a.punch_peer(nid_b, timeout_s=2.0)
            assert punched is not None and p2p_a.can_reach_peer(nid_b) == "p2p_udp"

            coord_a = MeshCoordinator(store=st_a)
            coord_a.set_relay_rpc(rpc_a)
            assert coord_a.transport_mode(nid_b) == "p2p_udp"

            big_payload = {"blob": "X" * (MAX_CHUNK_BYTES * 3 + 123)}
            status, resp = await rpc_a.call_peer(
                nid_b,
                "POST",
                "/api/mesh/projects",
                big_payload,
                timeout_s=5.0,
            )
            assert status == 200
            assert resp["echo"] == "Y" * (MAX_CHUNK_BYTES * 3)
            assert len(received_on_b) == 1
        finally:
            await p2p_a.stop()
            await p2p_b.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. 3-Node Zero-Knowledge Peer-Hop E2EE Bounce & Revocation Enforcement
# ---------------------------------------------------------------------------


def test_wave24c_serverless_3node_zero_knowledge_peer_hop_and_revocation(tmp_path: Path) -> None:
    """Node A <-> Node C <-> Node B bounces opaque E2EE envelopes without C decrypting; blocks revoked peers."""
    st_a = MeshStateStore(db_path=tmp_path / "m3_a.db")
    st_b = MeshStateStore(db_path=tmp_path / "m3_b.db")
    st_c = MeshStateStore(db_path=tmp_path / "m3_c.db")
    nid_a = st_a.update_identity(display_name="A", mesh_id="mesh-hop").node_id
    nid_b = st_b.update_identity(display_name="B", mesh_id="mesh-hop").node_id
    nid_c = st_c.update_identity(display_name="C", mesh_id="mesh-hop").node_id

    for s, peers in (
        (st_a, (nid_b, nid_c)),
        (st_b, (nid_a, nid_c)),
        (st_c, (nid_a, nid_b)),
    ):
        for pid in peers:
            s.upsert_peer(node_id=pid, mesh_id="mesh-hop", display_name=pid, routes=(), permissions=("read_projects",), status="online")

    rpc_a = MeshRelayRpcChannel(node_id=nid_a, mesh_id="mesh-hop", broker=MeshRelayBroker(), store=st_a)
    rpc_b = MeshRelayRpcChannel(
        node_id=nid_b,
        mesh_id="mesh-hop",
        broker=MeshRelayBroker(),
        store=st_b,
        local_dispatch=lambda peer, _m, _p, body: (200, {"from": peer.node_id, "secret_seen": body["secret"]}),
    )
    # Intermediary C intentionally does NOT even register peer X25519 keys for A or B beyond punch,
    # proving it forwards opaque A<->B ciphertext without decrypting.
    rpc_c = MeshRelayRpcChannel(node_id=nid_c, mesh_id="mesh-hop", broker=MeshRelayBroker(), store=st_c)

    p2p_a = P2PUDPTransport(rpc_a)
    p2p_b = P2PUDPTransport(rpc_b)
    p2p_c = P2PUDPTransport(rpc_c)
    rpc_a.attach_p2p_transport(p2p_a)
    rpc_b.attach_p2p_transport(p2p_b)
    rpc_c.attach_p2p_transport(p2p_c)

    # Register A <-> B end-to-end X25519 keys directly on A & B ONLY
    rpc_a.register_peer_key(nid_b, rpc_b.crypto.public_key_b64)
    rpc_b.register_peer_key(nid_a, rpc_a.crypto.public_key_b64)

    async def _run() -> None:
        port_a = await p2p_a.start(host="127.0.0.1", port=0)
        port_b = await p2p_b.start(host="127.0.0.1", port=0)
        port_c = await p2p_c.start(host="127.0.0.1", port=0)
        try:
            # Punch ONLY A<->C and B<->C (NO direct A<->B UDP path!)
            p2p_a.register_peer_candidates(nid_c, [("127.0.0.1", port_c)])
            p2p_c.register_peer_candidates(nid_a, [("127.0.0.1", port_a)])
            p2p_b.register_peer_candidates(nid_c, [("127.0.0.1", port_c)])
            p2p_c.register_peer_candidates(nid_b, [("127.0.0.1", port_b)])

            assert await p2p_a.punch_peer(nid_c, timeout_s=2.0) is not None
            assert await p2p_b.punch_peer(nid_c, timeout_s=2.0) is not None

            # Wrap C's decrypt_envelope to verify C NEVER decrypts forwarded A<->B traffic
            # and prove C cannot decrypt A<->B ciphertext even while holding hop transport keys.
            decrypt_calls: list[str] = []
            orig_decrypt = rpc_c.crypto.decrypt_envelope

            def _spy_decrypt(env: dict[str, Any]) -> bytes:
                decrypt_calls.append(str(env.get("from_node_id") or ""))
                return orig_decrypt(env)

            rpc_c.crypto.decrypt_envelope = _spy_decrypt  # type: ignore[method-assign]
            sample_a_to_b = rpc_a.crypto.encrypt_envelope(nid_b, b"probe-secret")
            with pytest.raises(PermissionError):
                orig_decrypt(sample_a_to_b)
            forged_target_env = {**sample_a_to_b, "to_node_id": nid_c}
            with pytest.raises(Exception):
                orig_decrypt(forged_target_env)

            coord_a = MeshCoordinator(store=st_a)
            coord_a.set_relay_rpc(rpc_a)
            assert p2p_a.can_reach_peer(nid_b) == "peer_hop"
            assert coord_a.transport_mode(nid_b) == "peer_hop"

            status, resp = await rpc_a.call_peer(
                nid_b,
                "GET",
                "/api/mesh/projects",
                {"secret": "e2ee-payload-ok"},
                timeout_s=5.0,
            )
            assert status == 200
            assert resp == {"from": nid_a, "secret_seen": "e2ee-payload-ok"}
            assert decrypt_calls == []
            pending_c = [t for t in list(p2p_c._tasks) if not t.done()]
            if pending_c:
                await asyncio.wait_for(asyncio.gather(*pending_c), timeout=2.0)
            assert p2p_c.stats()["peer_hop_forwards"] >= 2

            # Loop guard: hops are bounded (max_hops, capped at 4) and a wrapper that
            # already passed through C is silently dropped by _relay_peer_hop
            before_hops = p2p_c.stats()["peer_hop_forwards"]
            for looping in (
                {"hop": 1, "visited": [nid_a, nid_c]},
                {"hop": 3, "max_hops": 3},
                {"hop": 4, "max_hops": 99},
            ):
                await p2p_c._relay_peer_hop(
                    sender=nid_a,
                    wrapper={"kind": "hop", "origin": nid_a, "target": nid_b, **looping},
                    env={"from_node_id": nid_a, "to_node_id": nid_b},
                )
            assert p2p_c.stats()["peer_hop_forwards"] == before_hops

            # Revocation evicts P2P transport state immediately
            st_a.revoke_peer(nid_b, reason="compromised")
            await coord_a.apply_local_peer_teardown(nid_b)
            assert await p2p_a.punch_peer(nid_b, candidates=[("127.0.0.1", port_b)], timeout_s=0.3) is None
        finally:
            await p2p_a.stop()
            await p2p_b.stop()
            await p2p_c.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Serverless P2P REST API Routes (/api/mesh/p2p/*)
# ---------------------------------------------------------------------------


def test_wave24c_p2p_rest_routes_probe_punch_signal_and_acl(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercises /api/mesh/p2p/{status,probe,punch,signal} with RBAC/scoped-key enforcement."""
    st = MeshStateStore()
    local_id = st.update_identity(display_name="Mac", mesh_id="mesh-api").node_id
    st.upsert_peer(node_id="remote-win", mesh_id="mesh-api", display_name="Win", routes=(), permissions=("read_projects",), status="online")
    coord = MeshCoordinator(store=st)

    app = FastAPI()
    _routes_mesh_fabric.register(app, coordinator=coord)
    auth = _auth_state()
    wrapped = OwnerAuthMiddleware(app, auth)
    hdrs = _owner_headers(auth)

    tok_scoped, _ = get_api_key_store().issue_key(name="scoped", scopes=["mesh:read", "mesh:admin"], workspace_id="ws-1")
    scoped_hdrs = {"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {tok_scoped}"}

    monkeypatch.setattr(
        "openprogram.operations.mesh.p2p_nat.discover_global_ipv6_addresses",
        lambda: ["2409:8a55:1::9"],
    )
    monkeypatch.setattr(
        "openprogram.operations.mesh.p2p_nat._stun_query_once_sync",
        lambda *_a, **_k: ("120.77.2.3", 41234, 11.5),
    )

    with TestClient(wrapped, base_url="http://127.0.0.1:18100") as client:
        st_res = client.get("/api/mesh/p2p/status", headers=hdrs)
        assert st_res.status_code == 200
        assert st_res.json()["serverless"] is True
        assert st_res.json()["global_ipv6"] == ["2409:8a55:1::9"]

        # Scoped key blocked from host P2P probe
        assert client.post("/api/mesh/p2p/probe", headers=scoped_hdrs).status_code == 403

        probe_res = client.post("/api/mesh/p2p/probe", headers=hdrs)
        assert probe_res.status_code == 200
        pbody = probe_res.json()
        assert pbody["nat_profile"]["mapped_ip"] == "120.77.2.3"
        assert pbody["crdt_record"]["node_id"] == local_id

        # Signal rejects invalid candidate
        assert client.post("/api/mesh/p2p/signal", json={"from_node_id": "remote-win", "candidates": [{"ip": "0.0.0.0", "port": 1000}]}, headers=hdrs).status_code == 400

        # Valid punch & signal
        punch_res = client.post("/api/mesh/p2p/punch/remote-win", json={"candidates": [{"ip": "127.0.0.1", "port": 49999}]}, headers=hdrs)
        assert punch_res.status_code == 200 and punch_res.json()["node_id"] == "remote-win"
        sig_res = client.post("/api/mesh/p2p/signal", json={"from_node_id": "remote-win", "candidates": [{"ip": "127.0.0.1", "port": 49999}]}, headers=hdrs)
        assert sig_res.status_code == 200 and sig_res.json()["ok"] is True

        rpc = coord.get_relay_rpc()
        if rpc is not None and rpc.get_p2p_transport() is not None:
            asyncio.run(rpc.get_p2p_transport().stop())


# ---------------------------------------------------------------------------
# 5. Cross-Border & Instability Fixes (links.py, relay_client.py, remote_access.py)
# ---------------------------------------------------------------------------


def test_wave24c_ws_proxy_happy_eyeballs_grace_window_and_proxy_debounce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifies proxy selection for public WS, parallel Happy Eyeballs bypassing stalled LAN, grace period & proxy debounce."""
    # 1. Proxy fix: public routes use system proxy; LAN/loopback routes bypass proxy
    monkeypatch.setattr(http_proxy, "proxy_for_url", lambda url: "http://127.0.0.1:7890" if "ts.net" in url else None)
    assert links._ws_proxy_for("https://node.tail1.ts.net") == "http://127.0.0.1:7890"
    assert links._ws_proxy_for("http://192.168.1.20:18100") is None
    assert links._ws_proxy_for("http://[::1]:18100") is None

    # RelayClient proxy_mode direct vs auto
    st = MeshStateStore(db_path=tmp_path / "rcli.db")
    nid1 = st.update_identity(display_name="N1", mesh_id="m1").node_id
    ch = MeshRelayRpcChannel(node_id=nid1, mesh_id="m1", broker=MeshRelayBroker(), store=st)
    rc_auto = OutboundMeshRelayClient(relay_url="https://node.tail1.ts.net", channel=ch, proxy_mode="auto")
    rc_direct = OutboundMeshRelayClient(relay_url="https://node.tail1.ts.net", channel=ch, proxy_mode="direct")
    assert rc_auto._resolve_ws_proxy() == "http://127.0.0.1:7890"
    assert rc_direct._resolve_ws_proxy() is None

    # 2. Happy Eyeballs parallel racing: hung dead LAN IP does NOT stall connection; loser sockets closed
    class _FakeSock:
        def __init__(self, name: str) -> None:
            self.name = name
            self.closed = False

        async def close(self) -> None:
            self.closed = True

    async def _test_race() -> None:
        hang_ev = asyncio.Event()
        closed_socks: list[_FakeSock] = []

        async def _fake_open_socket(route: str, _token: str) -> _FakeSock:
            if "192.168." in route:
                await hang_ev.wait()
            sock = _FakeSock(route)
            closed_socks.append(sock)
            return sock

        monkeypatch.setattr(links, "open_socket", _fake_open_socket)
        t0 = time.monotonic()
        win_route, win_sock = await links.open_best_socket(
            ["http://192.168.1.99:18100", "https://fast-direct.example:18100"],
            "tok",
            local_prefer_s=0.08,
        )
        elapsed = time.monotonic() - t0
        assert win_route == "https://fast-direct.example:18100"
        assert isinstance(win_sock, _FakeSock) and not win_sock.closed
        assert elapsed < 1.0  # did NOT stall 8 seconds on dead LAN route
        hang_ev.set()

        # Case B: when LAN responds within local_prefer_s (20ms < 300ms), LAN beats remote & closes remote loser!
        rem_sock = _FakeSock("https://slow.example")
        lan_sock = _FakeSock("http://192.168.1.20:18100")

        async def _fake_local_prefer(route: str, _token: str) -> _FakeSock:
            if route.startswith("https://"):
                return rem_sock
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return lan_sock

        monkeypatch.setattr(links, "open_socket", _fake_local_prefer)
        w2, s2 = await links.open_best_socket(
            ["https://slow.example", "http://192.168.1.20:18100"],
            "tok",
            local_prefer_s=0.25,
        )
        assert w2 == "http://192.168.1.20:18100" and s2 is lan_sock
        assert rem_sock.closed is True

    asyncio.run(_test_race())

    # 3. _watch_proxy debounce ignores single-tick transient proxy flap & restarts only on sustained change
    class _Proc:
        def __init__(self) -> None:
            self.returncode: int | None = None

        def poll(self):
            return self.returncode

    restarts: list[bool] = []
    mgr = ways.Anywhere()
    proc = _Proc()
    mgr._process = proc  # type: ignore[assignment]
    mgr._proxy = ()
    mgr._restart_for_proxy = lambda _p: restarts.append(True)  # type: ignore[method-assign]

    seq = [
        {"https": "http://127.0.0.1:7890"},  # transient flap tick 1
        {},                                  # reverts -> streak reset!
        {"https": "http://127.0.0.1:7891"},  # sustained tick 1
        {"https": "http://127.0.0.1:7891"},  # sustained tick 2 -> restart!
    ]
    idx = [0]

    def _next_env() -> dict[str, str]:
        i = idx[0]
        idx[0] += 1
        if i >= len(seq):
            proc.returncode = 0
            return {}
        val = seq[i]
        return {"HTTPS_PROXY": val["https"]} if "https" in val else {}

    monkeypatch.setattr(ways, "child_env", _next_env)
    monkeypatch.setattr(ways, "_PROXY_CHECK_SECONDS", 0.001)
    monkeypatch.setattr(ways, "_PROXY_DEBOUNCE_TICKS", 2)

    class _InstantEvent:
        def wait(self, _timeout: float) -> bool:
            return idx[0] >= len(seq)

    mgr._watch_proxy(proc, _InstantEvent())  # type: ignore[arg-type]
    assert restarts == [True]  # restarted ONCE (only on the 2-tick sustained change), NOT on tick 0 flap!

    # 4. _is_local_route properly separates RFC1918 IPv4 vs Global IPv6 vs Domains
    assert links._is_local_route("http://192.168.1.5:18100") is True
    assert links._is_local_route("http://[::1]:18100") is True
    assert links._is_local_route("http://[2409:8a55:1::5]:18100") is False
    assert links._is_local_route("https://studio.tail1.ts.net") is False
