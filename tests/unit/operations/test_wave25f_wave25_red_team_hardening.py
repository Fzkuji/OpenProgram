"""Wave 25F Tests: Adversarial Red-Team Hardening of Waves 25A-25D & Continuity Presence Fix."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
from pathlib import Path
import time
from typing import Any

import pytest

from openprogram.operations.mesh.approval_bridge import reset_mesh_approval_bridge
from openprogram.operations.mesh.continuity import MeshContinuityHub
from openprogram.operations.mesh.coordinator import MeshCoordinator, reset_mesh_coordinator
from openprogram.operations.mesh.lan_discovery import reset_mesh_lan_discovery
from openprogram.operations.mesh.p2p_nat import NatProfile
from openprogram.operations.mesh.p2p_udp import (
    _MAX_DCUTR_CANDIDATES,
    _PKT_DATA,
    _PKT_KEEPALIVE,
    P2PUDPTransport,
    _encode_packet,
)
from openprogram.operations.mesh.port_tunnel import MeshPortTunnelManager
from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel, build_local_mesh_relay_dispatch
from openprogram.operations.mesh.relay_tunnel import MeshRelayBroker
from openprogram.state.mesh_state import ALL_PEER_PERMISSIONS, MeshStateStore, reset_mesh_state_store


@pytest.fixture(autouse=True)
def _isolated_wave25f_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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
    yield
    reset_mesh_lan_discovery()
    reset_mesh_coordinator()
    reset_mesh_state_store()
    reset_mesh_approval_bridge()


async def _drain_tasks(transport: P2PUDPTransport, timeout_s: float = 2.0) -> None:
    for _ in range(4):
        pending = [t for t in list(transport._tasks) if not t.done()]
        if not pending:
            break
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=timeout_s)


# ---------------------------------------------------------------------------
# 1. Anti-Replay Route-Hijack Guard (_PKT_KEEPALIVE & _PKT_DATA)
# ---------------------------------------------------------------------------


def test_wave25f_pkt_data_and_keepalive_replay_cannot_hijack_direct_route(tmp_path: Path) -> None:
    """Captured signed packets with ts <= last_auth_ts or stale skew must never migrate direct routes."""
    st_a = MeshStateStore(db_path=tmp_path / "rep_a.db")
    st_b = MeshStateStore(db_path=tmp_path / "rep_b.db")
    nid_a = st_a.update_identity(display_name="NodeA", mesh_id="mesh-rep").node_id
    nid_b = st_b.update_identity(display_name="NodeB", mesh_id="mesh-rep").node_id
    st_a.upsert_peer(node_id=nid_b, mesh_id="mesh-rep", display_name="NodeB", routes=(), permissions=("read_projects",), status="online")
    st_b.upsert_peer(node_id=nid_a, mesh_id="mesh-rep", display_name="NodeA", routes=(), permissions=("read_projects",), status="online")

    rpc_a = MeshRelayRpcChannel(node_id=nid_a, mesh_id="mesh-rep", broker=MeshRelayBroker(), store=st_a)
    rpc_b = MeshRelayRpcChannel(node_id=nid_b, mesh_id="mesh-rep", broker=MeshRelayBroker(), store=st_b)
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

            now = time.time()
            # Establish legitimate baseline watermark ts = now + 2.0 on A
            rx0 = p2p_a.stats()["packets_received"]
            assert p2p_b._raw_send(
                _encode_packet(
                    _PKT_KEEPALIVE,
                    p2p_b._sign_packet_body(nid_a, _PKT_KEEPALIVE, {"from_node_id": nid_b, "mesh_id": "mesh-rep", "ts": now + 2.0}),
                ),
                ("127.0.0.1", port_a),
            )
            dl = loop.time() + 1.5
            while loop.time() < dl:
                await asyncio.sleep(0)
                await _drain_tasks(p2p_a)
                if p2p_a.stats()["packets_received"] >= rx0 + 1:
                    break

            # Attacker replays validly signed packets with older ts (now - 5.0) & stale skew (now - 120.0)
            rx_atk = p2p_a.stats()["packets_received"]
            replayed_ka = _encode_packet(
                _PKT_KEEPALIVE,
                p2p_b._sign_packet_body(nid_a, _PKT_KEEPALIVE, {"from_node_id": nid_b, "mesh_id": "mesh-rep", "ts": now - 5.0}),
            )
            replayed_data = _encode_packet(
                _PKT_DATA,
                p2p_b._sign_packet_body(
                    nid_a,
                    _PKT_DATA,
                    {
                        "from_node_id": nid_b,
                        "to_node_id": nid_a,
                        "mesh_id": "mesh-rep",
                        "msg_id": "old_data",
                        "chunk_idx": 0,
                        "total_chunks": 1,
                        "chunk_b64": "e30=",
                        "ts": now - 5.0,
                    },
                ),
            )
            stale_data = _encode_packet(
                _PKT_DATA,
                p2p_b._sign_packet_body(
                    nid_a,
                    _PKT_DATA,
                    {
                        "from_node_id": nid_b,
                        "to_node_id": nid_a,
                        "mesh_id": "mesh-rep",
                        "msg_id": "stale_data",
                        "chunk_idx": 0,
                        "total_chunks": 1,
                        "chunk_b64": "e30=",
                        "ts": now - 120.0,
                    },
                ),
            )
            for pkt in (replayed_ka, replayed_data, stale_data):
                atk_t.sendto(pkt, ("127.0.0.1", port_a))

            dl2 = loop.time() + 1.5
            while loop.time() < dl2:
                await asyncio.sleep(0)
                await _drain_tasks(p2p_a)
                if p2p_a.stats()["packets_received"] >= rx_atk + 3:
                    break
            await _drain_tasks(p2p_a)
            assert p2p_a.stats()["packets_received"] >= rx_atk + 3
            assert p2p_a.stats()["direct_peers"][nid_b]["port"] == port_b
            assert p2p_a.stats()["route_migrations"] == 0

            # Legitimate strictly newer authenticated KEEPALIVE from a roamed port DOES migrate
            await p2p_b.stop()
            port_b_new = await p2p_b.start(host="127.0.0.1", port=0)
            p2p_b._raw_send(
                _encode_packet(
                    _PKT_KEEPALIVE,
                    p2p_b._sign_packet_body(nid_a, _PKT_KEEPALIVE, {"from_node_id": nid_b, "mesh_id": "mesh-rep", "ts": now + 5.0}),
                ),
                ("127.0.0.1", port_a),
            )
            dl3 = loop.time() + 1.5
            while loop.time() < dl3:
                await asyncio.sleep(0)
                await _drain_tasks(p2p_a)
                if p2p_a.stats()["route_migrations"] >= 1:
                    break
            assert p2p_a.stats()["direct_peers"][nid_b]["port"] == port_b_new
            assert p2p_a.stats()["route_migrations"] == 1
        finally:
            atk_t.close()
            await p2p_a.stop()
            await p2p_b.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Inbound DCUtR Amplification Throttle & Candidate Cap
# ---------------------------------------------------------------------------


def test_wave25f_inbound_dcutr_amplification_throttled(tmp_path: Path) -> None:
    """Inbound dcutr.connect caps candidate fan-out at _MAX_DCUTR_CANDIDATES and throttles floods."""
    st_b = MeshStateStore(db_path=tmp_path / "dc_b.db")
    nid_a = "node-a-flood"
    nid_b = st_b.update_identity(display_name="NodeB", mesh_id="mesh-dcutr-lim").node_id
    st_b.upsert_peer(node_id=nid_a, mesh_id="mesh-dcutr-lim", display_name="NodeA", routes=(), permissions=("read_projects",), status="online")

    rpc_a = MeshRelayRpcChannel(node_id=nid_a, mesh_id="mesh-dcutr-lim", broker=MeshRelayBroker(), store=st_b)
    rpc_b = MeshRelayRpcChannel(node_id=nid_b, mesh_id="mesh-dcutr-lim", broker=MeshRelayBroker(), store=st_b)
    rpc_a.register_peer_key(nid_b, rpc_b.crypto.public_key_b64)
    rpc_b.register_peer_key(nid_a, rpc_a.crypto.public_key_b64)

    p2p_b = P2PUDPTransport(rpc_b, dcutr_cooldown_s=30.0)
    p2p_b._last_nat_profile = NatProfile(local_port=39000, lan_ipv4="127.0.0.1", nat_type="cone")

    seen_punch_lens: list[int] = []

    async def _fake_punch(peer_id: str, cands: list[tuple[str, int]] | None = None, **_kw: Any):
        del peer_id
        seen_punch_lens.append(len(cands or []))
        return None

    p2p_b.punch_peer = _fake_punch  # type: ignore[method-assign]

    async def _run() -> None:
        flood_cands = [["127.0.0.1", 40000 + i] for i in range(20)]
        for idx in range(2):
            env = rpc_a.crypto.encrypt_envelope(
                nid_b,
                json.dumps(
                    {
                        "op": "dcutr.connect",
                        "coord_id": f"cid_{idx}",
                        "ts": round(time.time(), 3),
                        "candidates": flood_cands,
                    }
                ).encode("utf-8"),
                kind="dcutr.connect",
            )
            await p2p_b._handle_dcutr_envelope(origin=nid_a, via_node_id="node-c", env=env, kind="dcutr.connect")
        assert seen_punch_lens == [_MAX_DCUTR_CANDIDATES]
        assert p2p_b.stats()["dcutr_throttled"] == 1

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Tunnel rpc-proxy Pivot/Owner ACL & Response CRLF/Status Hardening
# ---------------------------------------------------------------------------


def test_wave25f_tunnel_rpc_proxy_blocks_transitive_pivot_wrong_owner_and_crlf(tmp_path: Path) -> None:
    """rpc-proxy enforces owner & local-target bounds; proxy_http strips CRLF headers & invalid status."""
    st_b = MeshStateStore(db_path=tmp_path / "tun_b.db")
    nid_b = st_b.update_identity(display_name="NodeB", mesh_id="mesh-tunsec").node_id
    nid_a = "node-a-owner"
    nid_c = "node-c-other"
    for pid in (nid_a, nid_c):
        st_b.upsert_peer(
            node_id=pid,
            mesh_id="mesh-tunsec",
            display_name=pid,
            routes=(),
            permissions=tuple(ALL_PEER_PERMISSIONS),
            status="online",
        )

    tok_hash = hmac.new(b"secret", b"tok", hashlib.sha256).hexdigest()
    st_b.create_port_tunnel(
        "tun-foreign",
        owner_node_id=nid_c,
        target_node_id=nid_b,
        target_port=3456,
        protocol="http",
        signed_token_hash=tok_hash,
        expires_at=time.time() + 300,
    )
    st_b.create_port_tunnel(
        "tun-transitive",
        owner_node_id=nid_a,
        target_node_id="node-third",
        target_port=3456,
        protocol="http",
        signed_token_hash=tok_hash,
        expires_at=time.time() + 300,
    )
    st_b.create_port_tunnel(
        "tun-owned",
        owner_node_id=nid_a,
        target_node_id=nid_b,
        target_port=3456,
        protocol="http",
        signed_token_hash=tok_hash,
        expires_at=time.time() + 300,
    )

    coord_b = MeshCoordinator(store=st_b)
    dispatch = build_local_mesh_relay_dispatch(coord_b)
    peer_a = st_b.get_peer(nid_a)
    assert peer_a is not None

    async def _run() -> None:
        st1, _ = await dispatch(peer_a, "POST", "/api/mesh/tunnels/tun-foreign/rpc-proxy", {"method": "GET"})
        assert st1 == 403

        st2, b2 = await dispatch(peer_a, "POST", "/api/mesh/tunnels/tun-transitive/rpc-proxy", {"method": "GET"})
        assert st2 == 403 and b2["error"] == "transitive_tunnel_proxy_forbidden"

        st3, _ = await dispatch(peer_a, "POST", "/api/mesh/tunnels/tun-owned/rpc-proxy", {"method": "TRACE"})
        assert st3 == 400

        # Proxy HTTP CRLF injection & invalid status code from malicious peer RPC response
        st_a = MeshStateStore(db_path=tmp_path / "tun_a.db")
        nid_client = st_a.update_identity(display_name="NodeClient", mesh_id="mesh-tunsec").node_id
        st_a.upsert_peer(node_id=nid_b, mesh_id="mesh-tunsec", display_name="NodeB", routes=(), permissions=("port_tunnel",))
        st_a.create_port_tunnel(
            "tun-cli",
            owner_node_id=nid_client,
            target_node_id=nid_b,
            target_port=3456,
            protocol="http",
            signed_token_hash=hashlib.sha256(b"tok-secret").hexdigest(),
            expires_at=time.time() + 300,
        )

        class _MockRpc:
            responses: list[tuple[int, dict[str, Any]]] = [
                (200, {"status_code": 999, "headers": {}, "body_b64": ""}),
                (
                    200,
                    {
                        "status_code": 200,
                        "headers": {
                            "X-Safe": "good",
                            "X-Bad\r\nSet-Cookie": "evil=1",
                            "X-Val": "ok\nevil",
                        },
                        "body_b64": base64.b64encode(b"ok").decode("ascii"),
                    },
                ),
            ]

            async def call_peer(self, *_args: Any, **_kw: Any) -> tuple[int, dict[str, Any]]:
                return self.responses.pop(0)

        coord_a = MeshCoordinator(store=st_a)
        coord_a.set_relay_rpc(_MockRpc())  # type: ignore[arg-type]
        mgr = MeshPortTunnelManager()

        s_bad, _h1, b_bad = await mgr.proxy_http(coord_a, tunnel_id="tun-cli", token="tok-secret", method="GET")
        assert s_bad == 502 and b"invalid_tunnel_rpc_status" in b_bad

        s_ok, h_ok, b_ok = await mgr.proxy_http(coord_a, tunnel_id="tun-cli", token="tok-secret", method="GET")
        assert s_ok == 200 and b_ok == b"ok"
        assert h_ok["X-Safe"] == "good"
        assert "X-Val" not in h_ok
        assert all("\r" not in k and "\n" not in k for k in h_ok)
        assert h_ok["X-Content-Type-Options"] == "nosniff"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. rpc.stream Full-Queue Final Sentinel, PTY Param Guards & Continuity Fix
# ---------------------------------------------------------------------------


def test_wave25f_rpc_stream_full_queue_still_delivers_final_sentinel_and_pty_param_guards(tmp_path: Path) -> None:
    """Full stream_q still enqueues final None sentinel; PTY rejects NaN/bool timeouts; continuity stores first presence."""
    st_a = MeshStateStore(db_path=tmp_path / "str_a.db")
    st_b = MeshStateStore(db_path=tmp_path / "str_b.db")
    nid_a = st_a.update_identity(display_name="A", mesh_id="mesh-s").node_id
    nid_b = st_b.update_identity(display_name="B", mesh_id="mesh-s").node_id
    st_a.upsert_peer(node_id=nid_b, mesh_id="mesh-s", display_name="B", routes=(), permissions=tuple(ALL_PEER_PERMISSIONS))
    st_b.upsert_peer(node_id=nid_a, mesh_id="mesh-s", display_name="A", routes=(), permissions=tuple(ALL_PEER_PERMISSIONS))

    coord_b = MeshCoordinator(store=st_b)
    rpc_a = MeshRelayRpcChannel(node_id=nid_a, mesh_id="mesh-s", broker=MeshRelayBroker(), store=st_a)
    rpc_b = MeshRelayRpcChannel(node_id=nid_b, mesh_id="mesh-s", broker=MeshRelayBroker(), store=st_b)
    rpc_a.register_peer_key(nid_b, rpc_b.crypto.public_key_b64)
    rpc_b.register_peer_key(nid_a, rpc_a.crypto.public_key_b64)

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=4)
        for i in range(4):
            q.put_nowait({"idx": i})
        rpc_a._stream_pending["rpc_full"] = (nid_b, loop, q)
        env = rpc_b.crypto.encrypt_envelope(
            nid_a,
            json.dumps({"rpc_id": "rpc_full", "frame": {"idx": 4}, "final": True}).encode("utf-8"),
            kind="rpc.stream",
        )
        await rpc_a.handle_incoming_envelope(env)
        drained = []
        while not q.empty():
            drained.append(q.get_nowait())
        assert drained[-1] is None

        # PTY stream timeout validation
        proj_dir = tmp_path / "pty_proj"
        proj_dir.mkdir(parents=True, exist_ok=True)
        st_b.upsert_projects(nid_b, [{"project_id": "p1", "name": "P1", "workdir": str(proj_dir)}])
        st_b.create_pty_session(
            "pty-fake-1",
            owner_node_id=nid_b,
            project_id="p1",
            command=["/bin/sh"],
            cols=80,
            rows=24,
            created_by_node_id=nid_a,
        )
        coord_b.set_relay_rpc(rpc_b)
        disp = build_local_mesh_relay_dispatch(coord_b)
        peer_a = st_b.get_peer(nid_a)
        assert peer_a is not None
        for bad_idle in (float("nan"), float("inf"), True, "bad"):
            code, _ = await disp(
                peer_a,
                "POST",
                f"/api/mesh/nodes/{nid_b}/pty/pty-fake-1/stream",
                {"stream_rpc_id": "rpc_x", "idle_timeout_s": bad_idle},
            )
            assert code == 400

    asyncio.run(_run())

    # Continuity presence persistence without explicit store (Wave 21A regression fix)
    hub = MeshContinuityHub(store=None)
    devs = hub.update_presence("sess-1", node_id="node-a", active_file="main.py", follow_mode=True)
    assert len(devs) == 1 and devs[0]["node_id"] == "node-a"
    listed = hub.list_presence("sess-1")
    assert len(listed) == 1 and listed[0]["node_id"] == "node-a"
