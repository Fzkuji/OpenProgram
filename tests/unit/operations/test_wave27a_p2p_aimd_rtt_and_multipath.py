"""Wave 27A Tests: Serverless P2P AIMD sliding-window UDP transport, RFC 6298 RTO & keepalive multipath."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from openprogram.operations.mesh.coordinator import MeshCoordinator, reset_mesh_coordinator
from openprogram.operations.mesh.lan_discovery import reset_mesh_lan_discovery
from openprogram.operations.mesh.p2p_udp import (
    _MAX_CWND,
    _MAX_RTO_S,
    _MIN_RTO_S,
    _PKT_DATA,
    _PKT_DATA_BIN,
    _PKT_KEEPALIVE_ACK,
    P2PUDPTransport,
    _DirectPeerRoute,
    _decode_packet,
    _encode_packet,
)
from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel, build_local_mesh_relay_dispatch
from openprogram.operations.mesh.relay_tunnel import MeshRelayBroker
from openprogram.state.mesh_state import ALL_PEER_PERMISSIONS, MeshStateStore, reset_mesh_state_store


@pytest.fixture(autouse=True)
def _isolated_wave27a_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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
    yield
    reset_mesh_lan_discovery()
    reset_mesh_coordinator()
    reset_mesh_state_store()


def test_rfc6298_rtt_ewma_and_adaptive_rto_bounds():
    lan = _DirectPeerRoute(node_id="lan", addr=("10.0.0.2", 5000), rtt_ms=1.0, last_seen_at=0.0)
    assert lan.compute_rto_s() == 0.25  # pre-sample default
    lan.update_rtt(2.0)
    assert lan.rtt_ms == 2.0
    assert lan.rtt_samples == 1
    assert lan.compute_rto_s() == _MIN_RTO_S

    wan = _DirectPeerRoute(node_id="wan", addr=("198.51.100.2", 5000), rtt_ms=1.0, last_seen_at=0.0)
    wan.update_rtt(220.0)
    wan.update_rtt(250.0)
    wan.update_rtt(210.0)
    assert 200.0 <= wan.rtt_ms <= 240.0
    rto_wan = wan.compute_rto_s()
    # China<->overseas ~220ms RTT yields adaptive RTO above RTT, preventing premature 150ms retransmits.
    assert rto_wan > 0.30 and rto_wan < _MAX_RTO_S


async def _make_p2p_pair(tmp_path: Path, mesh_id: str, *, punch: bool = True):
    loop = asyncio.get_running_loop()
    st_a = MeshStateStore(db_path=tmp_path / f"{mesh_id}_a.db")
    st_b = MeshStateStore(db_path=tmp_path / f"{mesh_id}_b.db")
    nid_a = st_a.update_identity(display_name="Node-A", mesh_id=mesh_id).node_id
    nid_b = st_b.update_identity(display_name="Node-B", mesh_id=mesh_id).node_id

    st_a.upsert_peer(
        node_id=nid_b, mesh_id=mesh_id, display_name="Node-B", routes=(),
        permissions=tuple(ALL_PEER_PERMISSIONS), status="online",
    )
    st_b.upsert_peer(
        node_id=nid_a, mesh_id=mesh_id, display_name="Node-A", routes=(),
        permissions=tuple(ALL_PEER_PERMISSIONS), status="online",
    )

    coord_a = MeshCoordinator(store=st_a)
    coord_b = MeshCoordinator(store=st_b)
    rpc_a = MeshRelayRpcChannel(
        node_id=nid_a, mesh_id=mesh_id, broker=MeshRelayBroker(),
        store=st_a, local_dispatch=build_local_mesh_relay_dispatch(coord_a),
    )
    rpc_b = MeshRelayRpcChannel(
        node_id=nid_b, mesh_id=mesh_id, broker=MeshRelayBroker(),
        store=st_b, local_dispatch=build_local_mesh_relay_dispatch(coord_b),
    )
    rpc_a.crypto.register_peer_pubkey(nid_b, rpc_b.crypto.public_key_b64)
    rpc_b.crypto.register_peer_pubkey(nid_a, rpc_a.crypto.public_key_b64)

    udp_a = P2PUDPTransport(rpc_a)
    udp_b = P2PUDPTransport(rpc_b)
    rpc_a.attach_p2p_transport(udp_a)
    rpc_b.attach_p2p_transport(udp_b)

    pa = await udp_a.start(host="127.0.0.1", port=0)
    pb = await udp_b.start(host="127.0.0.1", port=0)
    udp_a.register_peer_candidates(nid_b, [("127.0.0.1", pb)])
    udp_b.register_peer_candidates(nid_a, [("127.0.0.1", pa)])
    if punch:
        assert await udp_a.punch_peer(nid_b, timeout_s=2.0) is not None
    rpc_a.start(loop)
    rpc_b.start(loop)
    return {
        "st_a": st_a, "st_b": st_b, "nid_a": nid_a, "nid_b": nid_b,
        "rpc_a": rpc_a, "rpc_b": rpc_b, "udp_a": udp_a, "udp_b": udp_b,
        "pa": pa, "pb": pb,
    }


def test_wave27a_aimd_sliding_window_pacing_and_selective_loss_recovery(tmp_path: Path):
    async def _run():
        ctx = await _make_p2p_pair(tmp_path, "m27a-aimd")
        udp_a: P2PUDPTransport = ctx["udp_a"]
        udp_b: P2PUDPTransport = ctx["udp_b"]
        nid_a: str = ctx["nid_a"]
        nid_b: str = ctx["nid_b"]

        try:
            # Intercept outgoing DATA chunks: drop first transmission of 6 distinct chunks,
            # and record peak unacknowledged in-flight window to prove AIMD pacing.
            drop_once = {3, 17, 29, 44, 63, 81}
            dropped: set[int] = set()
            seen_total_chunks = 0
            orig_raw_send = udp_a._raw_send
            sent_chunks: set[int] = set()
            peak_outstanding = 0

            def _wrapped_send(payload: bytes, addr: tuple[str, int]) -> bool:
                nonlocal seen_total_chunks, peak_outstanding
                decoded = _decode_packet(payload)
                # A peer that advertised cap_bin gets binary data frames, others JSON ones.
                if decoded is not None and decoded[0] in (_PKT_DATA, _PKT_DATA_BIN):
                    idx = int(decoded[1]["chunk_idx"])
                    seen_total_chunks = max(seen_total_chunks, int(decoded[1]["total_chunks"]))
                    outstanding = sum(1 for k, ev in udp_a._ack_events.items() if not ev.is_set() and k[2] in sent_chunks)
                    peak_outstanding = max(peak_outstanding, outstanding)
                    sent_chunks.add(idx)
                    if idx in drop_once and idx not in dropped:
                        dropped.add(idx)
                        return True
                return orig_raw_send(payload, addr)

            udp_a._raw_send = _wrapped_send  # type: ignore[method-assign]

            # Capture decrypted envelope arriving on B over E2EE UDP.
            received_envs: list[dict[str, Any]] = []
            got_env = asyncio.Event()
            orig_inbound = ctx["rpc_b"].handle_incoming_envelope

            async def _capture_env(env: dict[str, Any]) -> None:
                received_envs.append(env)
                got_env.set()
                await orig_inbound(env)

            ctx["rpc_b"].handle_incoming_envelope = _capture_env  # type: ignore[method-assign]

            # Build ~110 KiB E2EE envelope (>100 chunks, well above _INITIAL_CWND=24).
            blob = ("AIMD-PACED-PAYLOAD-" * 6000).encode("utf-8")
            env = ctx["rpc_a"].crypto.encrypt_envelope(nid_b, blob, kind="p2p.test", compress=False)
            ok = await udp_a.send_envelope(env, timeout_s=8.0)
            assert ok is True
            await asyncio.wait_for(got_env.wait(), timeout=2.0)

            assert seen_total_chunks > 80
            assert dropped == drop_once
            # Crucially: peak in-flight unacked chunks stays bounded by AIMD max window (_MAX_CWND=64)
            # and strictly less than half the 150+ chunk burst (no unpaced blasting).
            assert peak_outstanding <= _MAX_CWND
            assert peak_outstanding < (seen_total_chunks // 2)
            st = udp_a.stats()
            assert st["retransmits"] >= len(drop_once)
            assert nid_b in st["direct_peers"]
            assert st["direct_peers"][nid_b]["cwnd"] >= 8
            assert received_envs[0]["from_node_id"] == nid_a
        finally:
            await ctx["rpc_a"].stop()
            await ctx["rpc_b"].stop()
            await udp_a.stop()
            await udp_b.stop()

    asyncio.run(_run())


def test_wave27a_keepalive_rtt_update_multipath_upgrade_and_anti_spoof(tmp_path: Path):
    async def _run():
        ctx = await _make_p2p_pair(tmp_path, "m27a-mp", punch=False)
        udp_a: P2PUDPTransport = ctx["udp_a"]
        udp_b: P2PUDPTransport = ctx["udp_b"]
        nid_b: str = ctx["nid_b"]

        try:
            # Seed a high-latency primary route on A pointing to an unreachable slow port,
            # while B actually listens on ("127.0.0.1", pb) (<5ms loopback).
            with udp_a._lock:
                udp_a._direct_peers[nid_b] = _DirectPeerRoute(
                    node_id=nid_b,
                    addr=("127.0.0.1", 1),  # blackhole slow path
                    rtt_ms=260.0,
                    rttvar_ms=30.0,
                    rtt_samples=3,
                    last_seen_at=0.0,
                    last_auth_ts=1.0,
                )

            # Register B's real fast loopback endpoint as an alternate candidate and probe!
            upgraded = await udp_a.probe_better_route(
                nid_b,
                candidates=[("127.0.0.1", ctx["pb"])],
                timeout_s=1.5,
            )
            assert upgraded is not None
            assert upgraded.addr == ("127.0.0.1", ctx["pb"])
            assert upgraded.rtt_ms < 100.0
            st = udp_a.stats()
            assert st["multipath_upgrades"] == 1
            assert st["route_migrations"] == 1

            # Forged KEEPALIVE_ACK with invalid HMAC / unknown nonce must never hijack the route.
            forged = _encode_packet(
                _PKT_KEEPALIVE_ACK,
                {
                    "from_node_id": nid_b,
                    "to_node_id": ctx["nid_a"],
                    "mesh_id": "m27a-mp",
                    "ka_nonce": "nonexistent-nonce",
                    "ts": 9999999999.0,
                    "mac": "0" * 64,
                },
            )
            udp_a._raw_send(forged, ("127.0.0.1", ctx["pa"]))
            # Drain datagram callback cleanly.
            for _ in range(5):
                await asyncio.sleep(0)
            with udp_a._lock:
                assert udp_a._direct_peers[nid_b].addr == ("127.0.0.1", ctx["pb"])
            assert json.dumps(udp_a.stats())
        finally:
            await ctx["rpc_a"].stop()
            await ctx["rpc_b"].stop()
            await udp_a.stop()
            await udp_b.stop()

    asyncio.run(_run())
