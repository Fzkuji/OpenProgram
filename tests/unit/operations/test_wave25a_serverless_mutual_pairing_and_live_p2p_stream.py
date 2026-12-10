"""Wave 25A Tests: True One-Scan Zero-Server Mutual UDP Pairing & Real-Time Token-by-Token E2EE P2P Streaming Push."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from openprogram.operations.mesh.coordinator import MeshCoordinator, reset_mesh_coordinator
from openprogram.operations.mesh.p2p_nat import NatProfile
from openprogram.operations.mesh.p2p_pairing import (
    INVITE_PREFIX,
    accept_serverless_p2p_invite,
    create_serverless_p2p_invite,
)
from openprogram.operations.mesh.p2p_udp import _PKT_PAIR_HELLO, P2PUDPTransport, _encode_packet
from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel, build_local_mesh_relay_dispatch
from openprogram.operations.mesh.relay_tunnel import MeshRelayBroker
from openprogram.operations.mesh.turn_stream import MeshTurnStreamBroker
from openprogram.state.mesh_state import MeshStateStore, reset_mesh_state_store


@pytest.fixture(autouse=True)
def _isolated_wave25a_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(state))
    monkeypatch.setenv("OPENPROGRAM_DISABLE_P2P_AUTOSTART", "1")
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    reset_mesh_coordinator()
    reset_mesh_state_store()
    yield
    reset_mesh_coordinator()
    reset_mesh_state_store()


# ---------------------------------------------------------------------------
# 1. True One-Scan Zero-Server Mutual UDP Pairing (op2p:// + AEAD Handshake)
# ---------------------------------------------------------------------------


def test_wave25a_one_scan_zero_server_mutual_udp_pairing_and_replay_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B scans A's op2p:// URI with ZERO prior A->B state; A consumes one-time code, pairs mutually, and blocks C replay."""
    monkeypatch.setattr("openprogram.operations.mesh.p2p_nat.discover_lan_ipv4", lambda: "")
    monkeypatch.setattr("openprogram.operations.mesh.p2p_nat.discover_global_ipv6_addresses", lambda: [])

    st_a = MeshStateStore(db_path=tmp_path / "pair_a.db")
    st_b = MeshStateStore(db_path=tmp_path / "pair_b.db")
    st_c = MeshStateStore(db_path=tmp_path / "pair_c.db")
    nid_a = st_a.update_identity(display_name="Mac-Studio", mesh_id="mesh-one-scan").node_id
    nid_b = st_b.update_identity(display_name="Laptop-CN", mesh_id="mesh-one-scan").node_id
    nid_c = st_c.update_identity(display_name="Replay-Node-C", mesh_id="mesh-one-scan").node_id

    coord_a = MeshCoordinator(store=st_a)
    coord_b = MeshCoordinator(store=st_b)
    coord_c = MeshCoordinator(store=st_c)

    seen_on_a: list[str] = []
    rpc_a = MeshRelayRpcChannel(
        node_id=nid_a,
        mesh_id="mesh-one-scan",
        broker=MeshRelayBroker(),
        store=st_a,
        local_dispatch=lambda peer, _m, _p, body: (seen_on_a.append(f"{peer.node_id}:{body['hello']}") or (200, {"ok": True})),
    )
    rpc_b = MeshRelayRpcChannel(node_id=nid_b, mesh_id="mesh-one-scan", broker=MeshRelayBroker(), store=st_b)
    rpc_c = MeshRelayRpcChannel(node_id=nid_c, mesh_id="mesh-one-scan", broker=MeshRelayBroker(), store=st_c)

    p2p_a = P2PUDPTransport(rpc_a)
    p2p_b = P2PUDPTransport(rpc_b)
    p2p_c = P2PUDPTransport(rpc_c)
    rpc_a.attach_p2p_transport(p2p_a)
    rpc_b.attach_p2p_transport(p2p_b)
    rpc_c.attach_p2p_transport(p2p_c)
    coord_a.set_relay_rpc(rpc_a)
    coord_b.set_relay_rpc(rpc_b)
    coord_c.set_relay_rpc(rpc_c)

    # Node A has ZERO prior record of Node B!
    assert st_a.get_peer(nid_b) is None
    assert st_b.get_peer(nid_a) is None

    async def _run() -> None:
        port_a = await p2p_a.start(host="127.0.0.1", port=0)
        await p2p_b.start(host="127.0.0.1", port=0)
        await p2p_c.start(host="127.0.0.1", port=0)
        try:
            nat_a = NatProfile(local_port=port_a, lan_ipv4="127.0.0.1", nat_type="cone")
            invite = create_serverless_p2p_invite(coord_a, p2p_a, nat_profile=nat_a, ttl_s=300)
            uri = invite["invite_uri"]
            assert uri.startswith(INVITE_PREFIX)

            # Node B joins using ONLY the op2p:// URI (no central server, no prior A->B state!)
            joined_b = await accept_serverless_p2p_invite(coord_b, p2p_b, uri, punch_timeout_s=2.0)
            assert joined_b["ok"] is True
            assert joined_b["mutually_paired"] is True
            assert joined_b["punched"] is True
            assert joined_b["mode"] == "p2p_udp"

            # Verify MUTUAL persistence & cross-verifying tokens on both A and B!
            peer_b_on_a = st_a.get_peer(nid_b)
            peer_a_on_b = st_b.get_peer(nid_a)
            assert peer_b_on_a is not None and peer_b_on_a.outbound_token and peer_b_on_a.inbound_token_hash
            assert peer_a_on_b is not None and peer_a_on_b.outbound_token and peer_a_on_b.inbound_token_hash
            assert st_a.verify_peer_token(peer_a_on_b.outbound_token).node_id == nid_b
            assert st_b.verify_peer_token(peer_b_on_a.outbound_token).node_id == nid_a

            # Verify direct E2EE P2P RPC B -> A immediately succeeds
            status, resp = await rpc_b.call_peer(nid_a, "POST", "/api/mesh/projects", {"hello": "one-scan"}, timeout_s=4.0)
            assert status == 200 and resp == {"ok": True}
            assert seen_on_a == [f"{nid_b}:one-scan"]

            # 3rd attacker Node C replaying the exact same URI must be REJECTED (pairing code already consumed)
            joined_c = await accept_serverless_p2p_invite(coord_c, p2p_c, uri, punch_timeout_s=0.5)
            assert joined_c["mutually_paired"] is False
            assert st_a.get_peer(nid_c) is None

            # Tampered PAIR_HELLO ciphertext on another fresh invite must also never pair
            invite2 = create_serverless_p2p_invite(coord_a, p2p_a, nat_profile=nat_a, ttl_s=300)
            enc_bad = rpc_c.crypto.encrypt_pairing_packet(
                nid_a,
                rpc_a.crypto.public_key_b64,
                b'{"node_id":"' + nid_c.encode() + b'"}',
                kind="pair.hello",
            )
            enc_bad["ciphertext_b64"] = "AAAA" + enc_bad["ciphertext_b64"][4:]
            p2p_c._raw_send(
                _encode_packet(
                    _PKT_PAIR_HELLO,
                    {
                        "from_node_id": nid_c,
                        "to_node_id": nid_a,
                        "mesh_id": "mesh-one-scan",
                        "pubkey_b64": rpc_c.crypto.public_key_b64,
                        "nonce": "tamper-n",
                        "enc": enc_bad,
                    },
                ),
                ("127.0.0.1", port_a),
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert st_a.get_peer(nid_c) is None
            assert invite2["invite_uri"].startswith(INVITE_PREFIX)
        finally:
            await p2p_a.stop()
            await p2p_b.stop()
            await p2p_c.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Live Token-by-Token E2EE P2P Streaming Push (Proves Pre-Done Arrival!)
# ---------------------------------------------------------------------------


def test_wave25a_live_token_by_token_p2p_udp_streaming_and_sender_spoof_guard(tmp_path: Path) -> None:
    """Proves delta token 1 arrives live on A over E2EE UDP BEFORE B emits token 2, and blocks C stream spoofing."""
    st_a = MeshStateStore(db_path=tmp_path / "str_a.db")
    st_b = MeshStateStore(db_path=tmp_path / "str_b.db")
    st_c = MeshStateStore(db_path=tmp_path / "str_c.db")
    nid_a = st_a.update_identity(display_name="StreamA", mesh_id="mesh-str").node_id
    nid_b = st_b.update_identity(display_name="StreamB", mesh_id="mesh-str").node_id
    nid_c = st_c.update_identity(display_name="SpoofC", mesh_id="mesh-str").node_id

    for s, pid in ((st_a, nid_b), (st_a, nid_c), (st_b, nid_a), (st_c, nid_a)):
        s.upsert_peer(node_id=pid, mesh_id="mesh-str", display_name=pid, routes=(), permissions=("read_projects", "send_messages"), status="online")

    coord_a = MeshCoordinator(store=st_a)
    coord_b = MeshCoordinator(store=st_b)

    # Separate isolated brokers so Node A <-> Node B CANNOT communicate except over P2P UDP!
    rpc_a = MeshRelayRpcChannel(node_id=nid_a, mesh_id="mesh-str", broker=MeshRelayBroker(), store=st_a)
    rpc_b = MeshRelayRpcChannel(
        node_id=nid_b,
        mesh_id="mesh-str",
        broker=MeshRelayBroker(),
        store=st_b,
        local_dispatch=build_local_mesh_relay_dispatch(coord_b),
    )
    rpc_c = MeshRelayRpcChannel(node_id=nid_c, mesh_id="mesh-str", broker=MeshRelayBroker(), store=st_c)

    p2p_a = P2PUDPTransport(rpc_a)
    p2p_b = P2PUDPTransport(rpc_b)
    p2p_c = P2PUDPTransport(rpc_c)
    rpc_a.attach_p2p_transport(p2p_a)
    rpc_b.attach_p2p_transport(p2p_b)
    rpc_c.attach_p2p_transport(p2p_c)
    coord_a.set_relay_rpc(rpc_a)
    coord_b.set_relay_rpc(rpc_b)

    rpc_a.register_peer_key(nid_b, rpc_b.crypto.public_key_b64)
    rpc_b.register_peer_key(nid_a, rpc_a.crypto.public_key_b64)
    rpc_a.register_peer_key(nid_c, rpc_c.crypto.public_key_b64)
    rpc_c.register_peer_key(nid_a, rpc_a.crypto.public_key_b64)

    async def _run() -> None:
        port_a = await p2p_a.start(host="127.0.0.1", port=0)
        port_b = await p2p_b.start(host="127.0.0.1", port=0)
        port_c = await p2p_c.start(host="127.0.0.1", port=0)
        try:
            p2p_a.register_peer_candidates(nid_b, [("127.0.0.1", port_b)])
            p2p_b.register_peer_candidates(nid_a, [("127.0.0.1", port_a)])
            p2p_a.register_peer_candidates(nid_c, [("127.0.0.1", port_c)])
            p2p_c.register_peer_candidates(nid_a, [("127.0.0.1", port_a)])
            assert await p2p_a.punch_peer(nid_b, timeout_s=2.0) is not None
            assert await p2p_a.punch_peer(nid_c, timeout_s=2.0) is not None

            chunk1_seen_on_a = asyncio.Event()
            observed_on_a: list[tuple[str, str]] = []

            async def _b_stream_handler(_sid: str, content: str, _pid: str | None, emit) -> str:
                await emit("delta", {"text": "Hel"})
                # Node B intentionally blocks until Node A confirms LIVE arrival of chunk 1!
                await asyncio.wait_for(chunk1_seen_on_a.wait(), timeout=3.0)
                # While streaming is active, Peer C attempts to spoof an injected frame into A's active stream!
                for active_rpc_id in list(rpc_a._stream_pending):
                    await rpc_c.push_stream_frame(
                        nid_a,
                        active_rpc_id,
                        {"frame_type": "delta", "payload": {"text": "EVIL_SPOOF"}},
                        final=False,
                    )
                await emit("delta", {"text": f"lo:{content}"})
                return f"Hello:{content}"

            coord_b.set_local_stream_handler(_b_stream_handler)

            async def _on_frame_a(frame: dict[str, Any]) -> None:
                ft = str(frame.get("frame_type") or "")
                txt = str((frame.get("payload") or {}).get("text") or "")
                observed_on_a.append((ft, txt))
                if ft == "delta" and txt == "Hel":
                    chunk1_seen_on_a.set()

            broker_a = MeshTurnStreamBroker()
            result = await broker_a.dispatch_streaming_turn(
                coord_a,
                session_id="sess_live_p2p",
                content="P2P",
                target_node_id=nid_b,
                on_frame=_on_frame_a,
            )

            assert result["reply_text"] == "Hello:P2P"
            deltas = [txt for ft, txt in observed_on_a if ft == "delta"]
            assert deltas == ["Hel", "lo:P2P"]
            assert all("EVIL_SPOOF" not in t for t in deltas)
        finally:
            await p2p_a.stop()
            await p2p_b.stop()
            await p2p_c.stop()

    asyncio.run(_run())
