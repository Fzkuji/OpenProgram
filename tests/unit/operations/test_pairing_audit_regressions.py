"""Regression tests for P2P pairing, key pinning, expiry, and revocation teardown."""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
import pytest

from openprogram.operations.mesh.coordinator import MeshCoordinator, reset_mesh_coordinator
from openprogram.operations.mesh.p2p_nat import NatProfile
from openprogram.operations.mesh.p2p_pairing import (
    INVITE_PREFIX,
    accept_serverless_p2p_invite,
    build_pair_hello_envelope,
    create_serverless_p2p_invite,
    parse_serverless_p2p_invite,
)
from openprogram.operations.mesh.p2p_tcp import P2PTCPTransport
from openprogram.operations.mesh.p2p_udp import P2PUDPTransport
from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel
from openprogram.operations.mesh.relay_tunnel import MeshRelayBroker
from openprogram.state.mesh_state import MESH_TOKEN_PREFIX, MeshStateStore, reset_mesh_state_store


@pytest.fixture(autouse=True)
def _isolated_pairing_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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
    monkeypatch.setattr("openprogram.operations.mesh.p2p_nat.discover_lan_ipv4", lambda: "")
    monkeypatch.setattr("openprogram.operations.mesh.p2p_nat.discover_global_ipv6_addresses", lambda: [])
    reset_mesh_coordinator()
    reset_mesh_state_store()
    yield
    reset_mesh_coordinator()
    reset_mesh_state_store()


def _make_node(tmp_path: Path, name: str, mesh_id: str = "mesh-reg"):
    st = MeshStateStore(db_path=tmp_path / f"{name}.db")
    nid = st.update_identity(display_name=name, mesh_id=mesh_id).node_id
    coord = MeshCoordinator(store=st)
    rpc = MeshRelayRpcChannel(node_id=nid, mesh_id=mesh_id, broker=MeshRelayBroker(), store=st)
    p2p = P2PUDPTransport(rpc)
    p2p_tcp = P2PTCPTransport(rpc, use_tls=False, framing_mode="plain")
    rpc.attach_p2p_transport(p2p)
    rpc.attach_p2p_tcp_transport(p2p_tcp)
    coord.set_relay_rpc(rpc)
    return st, nid, coord, rpc, p2p, p2p_tcp


@pytest.mark.parametrize(
    "bad_ip",
    ["::ffff:169.254.169.254", "::ffff:0.0.0.0", "::ffff:224.0.0.1"],
)
def test_parse_invite_rejects_ipv4_mapped_ipv6_unsafe_candidates(tmp_path: Path, bad_ip: str) -> None:
    st_a, nid_a, _coord_a, rpc_a, _p2p_a, _tcp_a = _make_node(tmp_path, "a")
    code, exp = st_a.create_pairing_code(label="op2p")
    doc = {
        "v": 1,
        "node_id": nid_a,
        "mesh_id": "mesh-reg",
        "pubkey_b64": rpc_a.crypto.public_key_b64,
        "pairing_token": code,
        "routes": [],
        "candidates": [{"ip": bad_ip, "port": 18100}],
        "expires_at": exp,
    }
    tok = base64.urlsafe_b64encode(json.dumps(doc).encode("utf-8")).decode("ascii").rstrip("=")
    with pytest.raises(ValueError, match="unsafe P2P candidate"):
        parse_serverless_p2p_invite(INVITE_PREFIX + tok)


def test_oversized_invite_consumes_unused_pairing_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    st_a, _nid_a, coord_a, _rpc_a, p2p_a, _tcp_a = _make_node(tmp_path, "oversize")
    nat = NatProfile(local_port=18101, lan_ipv4="127.0.0.1", nat_type="cone")
    # Force oversized routes so even the trimmed invite (routes[:2]) exceeds _MAX_INVITE_URI_CHARS
    monkeypatch.setattr(
        coord_a,
        "local_routes",
        lambda: [f"http://127.0.0.1:{18000 + i}/{'x' * 4000}" for i in range(6)],
    )
    with pytest.raises(ValueError, match="exceeds maximum size"):
        create_serverless_p2p_invite(coord_a, p2p_a, nat_profile=nat)
    row = st_a._store.fetchone("SELECT COUNT(*) AS cnt FROM mesh_pairings WHERE used_at IS NULL")
    assert int(row["cnt"]) == 0


def test_accept_invite_rejects_mismatched_mesh_id_without_persisting_peer(tmp_path: Path) -> None:
    _st_a, nid_a, coord_a, _rpc_a, p2p_a, _tcp_a = _make_node(tmp_path, "a", mesh_id="mesh-alpha")
    st_b, _nid_b, coord_b, _rpc_b, p2p_b, _tcp_b = _make_node(tmp_path, "b", mesh_id="mesh-beta")

    async def _run() -> None:
        port_a = await p2p_a.start(host="127.0.0.1", port=0)
        try:
            invite = create_serverless_p2p_invite(
                coord_a, p2p_a, nat_profile=NatProfile(local_port=port_a, lan_ipv4="127.0.0.1")
            )
            with pytest.raises(ValueError, match="different mesh"):
                await accept_serverless_p2p_invite(coord_b, p2p_b, invite["invite_uri"])
            assert st_b.get_peer(nid_a) is None
        finally:
            await p2p_a.stop()
            await p2p_b.stop()

    asyncio.run(_run())


def test_p2p_pair_hello_key_mismatch_does_not_burn_pairing_code(tmp_path: Path) -> None:
    st_a, nid_a, coord_a, rpc_a, p2p_a, _tcp_a = _make_node(tmp_path, "a")
    _st_b, nid_b, coord_b, rpc_b, p2p_b, _tcp_b = _make_node(tmp_path, "b")

    real_b_static = ed25519.Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    evil_b_static = ed25519.Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    real_b_static_b64 = base64.b64encode(real_b_static).decode("ascii")
    evil_b_static_b64 = base64.b64encode(evil_b_static).decode("ascii")

    # Node A already pins B's static Ed25519 public key.
    st_a.upsert_peer(node_id=nid_b, mesh_id="mesh-reg", display_name="B", routes=(), status="online")
    st_a.update_peer_crypto_keys(nid_b, static_ed25519_pub_b64=real_b_static_b64, key_epoch=1)

    async def _run() -> None:
        port_a = await p2p_a.start(host="127.0.0.1", port=0)
        await p2p_b.start(host="127.0.0.1", port=0)
        try:
            invite = create_serverless_p2p_invite(
                coord_a, p2p_a, nat_profile=NatProfile(local_port=port_a, lan_ipv4="127.0.0.1")
            )
            parsed = parse_serverless_p2p_invite(invite["invite_uri"])
            # Send a PAIR_HELLO claiming a different static Ed25519 key.
            inner_bytes = json.dumps({
                "pairing_token": parsed["pairing_token"],
                "node_id": nid_b,
                "mesh_id": "mesh-reg",
                "display_name": "EvilB",
                "pubkey_b64": rpc_b.crypto.public_key_b64,
                "static_ed25519_pub_b64": evil_b_static_b64,
                "key_epoch": 2,
                "peer_token": f"{MESH_TOKEN_PREFIX}{nid_b}.{'x' * 32}",
                "routes": [],
                "nonce": "mismatch-nonce",
                "ts": round(time.time(), 3),
            }).encode("utf-8")
            enc = rpc_b.crypto.encrypt_pairing_packet(
                nid_a, rpc_a.crypto.public_key_b64, inner_bytes, kind="pair.hello"
            )
            await p2p_a._handle_pair_hello(
                {
                    "from_node_id": nid_b,
                    "to_node_id": nid_a,
                    "mesh_id": "mesh-reg",
                    "pubkey_b64": rpc_b.crypto.public_key_b64,
                    "nonce": "mismatch-nonce",
                    "enc": enc,
                },
                ("127.0.0.1", p2p_b.local_port),
            )
            # Pairing code must NOT have been consumed!
            row = st_a._store.fetchone("SELECT used_at FROM mesh_pairings WHERE used_at IS NULL")
            assert row is not None

            # Legitimate PAIR_HELLO with matching pinned static key still succeeds.
            rpc_b.crypto.static_public_key_b64 = real_b_static_b64  # type: ignore[attr-defined]
            hello_body = build_pair_hello_envelope(
                rpc_b,
                local_node_id=nid_b,
                local_mesh_id="mesh-reg",
                target_node_id=nid_a,
                target_pubkey_b64=rpc_a.crypto.public_key_b64,
                pairing_token=parsed["pairing_token"],
                peer_token_for_target=f"{MESH_TOKEN_PREFIX}{nid_b}.{'y' * 32}",
                display_name="GoodB",
                routes=[],
                nonce="good-nonce",
            )
            res = await p2p_a._handle_pair_hello(hello_body, ("127.0.0.1", p2p_b.local_port))
            assert res is None  # _handle_pair_hello returns None; verify peer was updated & code consumed
            row_after = st_a._store.fetchone("SELECT used_at FROM mesh_pairings WHERE used_at IS NULL")
            assert row_after is None
            assert st_a.get_peer(nid_b).static_ed25519_pub_b64 == real_b_static_b64
        finally:
            await p2p_a.stop()
            await p2p_b.stop()

    asyncio.run(_run())


def test_revoke_node_evicts_p2p_tcp_connections_pins_and_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENPROGRAM_P2P_ALLOW_LOOPBACK", "1")
    st_a, nid_a, coord_a, _rpc_a, p2p_a, tcp_a = _make_node(tmp_path, "a")
    _st_b, nid_b, coord_b, _rpc_b, p2p_b, tcp_b = _make_node(tmp_path, "b")

    async def _run() -> None:
        tcp_port_a = await tcp_a.start(host="127.0.0.1", port=0)
        await tcp_b.start(host="127.0.0.1", port=0)
        try:
            nat_a = NatProfile(local_port=0, lan_ipv4="127.0.0.1", tcp_local_port=tcp_port_a)
            invite = create_serverless_p2p_invite(coord_a, p2p_a, p2p_tcp=tcp_a, nat_profile=nat_a)
            joined = await accept_serverless_p2p_invite(
                coord_b, p2p_b, invite["invite_uri"], p2p_tcp=tcp_b, punch_timeout_s=2.0
            )
            assert joined["mutually_paired"] is True
            assert joined["mode"] == "p2p_tcp"
            assert nid_b in tcp_a.stats()["active_peers"]

            tcp_a.register_peer_cert_pin(nid_b, "ab" * 32)
            await coord_a.revoke_node(nid_b, reason="unpaired")

            assert st_a.get_peer(nid_b) is None
            assert st_a.is_revoked(nid_b) is True
            assert nid_b not in tcp_a.stats()["active_peers"]
            assert nid_b not in tcp_a.stats()["registered_candidates"]
            assert nid_b not in tcp_a._peer_cert_pins
        finally:
            await tcp_a.stop()
            await tcp_b.stop()
            await p2p_a.stop()
            await p2p_b.stop()

    asyncio.run(_run())


def test_mesh_pairing_code_handles_nan_ttl_and_cleans_expired_rows(tmp_path: Path) -> None:
    st = MeshStateStore(db_path=tmp_path / "ttl.db")
    code, exp = st.create_pairing_code(ttl_s=float("nan"))
    assert exp > time.time()
    assert st.consume_pairing_code(code) is not None

    expired_code, _ = st.create_pairing_code(ttl_s=30.0)
    st._store.execute("UPDATE mesh_pairings SET expires_at = ? WHERE used_at IS NULL", (time.time() - 10.0,))
    assert st.consume_pairing_code(expired_code) is None
    rem = st._store.fetchone("SELECT COUNT(*) AS cnt FROM mesh_pairings WHERE used_at IS NULL")
    assert int(rem["cnt"]) == 0
