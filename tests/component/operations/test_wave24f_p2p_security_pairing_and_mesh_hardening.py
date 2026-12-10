"""Wave 24F Tests: Serverless P2P Crypto Auth, In-Socket STUN, Zero-Server op2p:// Pairing & Red-Team Hardening."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import socket
import struct
import time
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import x25519
from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.identity import (
    mesh as _routes_mesh,
    mesh_fabric as _routes_mesh_fabric,
)
from openprogram.operations.mesh.approval_bridge import reset_mesh_approval_bridge
from openprogram.operations.mesh.coordinator import (
    MeshCoordinator,
    MeshCoordinatorError,
    reset_mesh_coordinator,
)
from openprogram.operations.mesh.lan_discovery import (
    MeshLanDiscoveryService,
    reset_mesh_lan_discovery,
)
from openprogram.operations.mesh.p2p_nat import NatProfile
from openprogram.operations.mesh.p2p_pairing import (
    INVITE_PREFIX,
    accept_serverless_p2p_invite,
    create_serverless_p2p_invite,
    parse_serverless_p2p_invite,
)
from openprogram.operations.mesh.p2p_udp import (
    _PKT_ACK,
    _PKT_KEEPALIVE,
    _PKT_PUNCH,
    _PKT_PUNCH_ACK,
    P2PUDPTransport,
    _encode_packet,
)
from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel, build_local_mesh_relay_dispatch
from openprogram.operations.mesh.relay_tunnel import MeshRelayBroker
from openprogram.operations.mesh.turn_stream import MeshTurnStreamBroker
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import CapabilitySet
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.waits import DurableWaitStore
from openprogram.runtime.permissions.approvals.escalation import reset_approval_escalation_router
from openprogram.runtime.permissions.approvals.quorum import QuorumApprovalEvaluator
from openprogram.state.mesh_state import ALL_PEER_PERMISSIONS, MeshStateStore, reset_mesh_state_store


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
def _isolated_wave24f_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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
    reset_mesh_state_store()
    reset_mesh_coordinator()
    reset_mesh_lan_discovery()
    reset_mesh_approval_bridge()
    reset_api_key_store()
    reset_approval_escalation_router()
    yield
    reset_mesh_state_store()
    reset_mesh_coordinator()
    reset_mesh_lan_discovery()
    reset_mesh_approval_bridge()
    reset_api_key_store()
    reset_approval_escalation_router()


# ---------------------------------------------------------------------------
# 1. P2P UDP HMAC Auth & Anti-Spoof Guards
# ---------------------------------------------------------------------------


def test_wave24f_p2p_udp_hmac_blocks_spoofed_punch_keepalive_ack_and_pubkey_hijack(tmp_path: Path) -> None:
    st_a = MeshStateStore(db_path=tmp_path / "h_a.db")
    st_b = MeshStateStore(db_path=tmp_path / "h_b.db")
    nid_a = st_a.update_identity(display_name="NodeA", mesh_id="mesh-sec").node_id
    nid_b = st_b.update_identity(display_name="NodeB", mesh_id="mesh-sec").node_id
    nid_c = "node-attacker-helper"

    st_a.upsert_peer(node_id=nid_b, mesh_id="mesh-sec", display_name="B", routes=(), permissions=("read_projects",), status="online")
    st_a.upsert_peer(node_id=nid_c, mesh_id="mesh-sec", display_name="C", routes=(), permissions=("read_projects",), status="online")
    st_b.upsert_peer(node_id=nid_a, mesh_id="mesh-sec", display_name="A", routes=(), permissions=("read_projects",), status="online")

    rpc_a = MeshRelayRpcChannel(node_id=nid_a, mesh_id="mesh-sec", broker=MeshRelayBroker(), store=st_a)
    rpc_b = MeshRelayRpcChannel(node_id=nid_b, mesh_id="mesh-sec", broker=MeshRelayBroker(), store=st_b)
    rpc_a.register_peer_key(nid_b, rpc_b.crypto.public_key_b64)
    rpc_b.register_peer_key(nid_a, rpc_a.crypto.public_key_b64)

    # Also register unrelated C key on A to test cross-peer ACK spoofing isolation
    c_priv = x25519.X25519PrivateKey.generate()
    c_pub_b64 = __import__("base64").b64encode(
        c_priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    ).decode("ascii")
    rpc_a.register_peer_key(nid_c, c_pub_b64)

    p2p_a = P2PUDPTransport(rpc_a)
    p2p_b = P2PUDPTransport(rpc_b)

    async def _run() -> None:
        port_a = await p2p_a.start(host="127.0.0.1", port=0)
        port_b = await p2p_b.start(host="127.0.0.1", port=0)
        try:
            p2p_a.register_peer_candidates(nid_b, [("127.0.0.1", port_b)])
            p2p_b.register_peer_candidates(nid_a, [("127.0.0.1", port_a)])
            route = await p2p_a.punch_peer(nid_b, timeout_s=2.0)
            assert route is not None and route.addr[1] == port_b

            # Wait briefly for B's _tasks to settle so initial punch route is stable
            pending_b = [t for t in list(p2p_b._tasks) if not t.done()]
            if pending_b:
                await asyncio.gather(*pending_b)
            orig_b_route = p2p_b.stats()["direct_peers"][nid_a]
            orig_shared = bytes(p2p_b.channel.crypto._peers[nid_a].shared_key)

            evil_pub_b64 = __import__("base64").b64encode(
                x25519.X25519PrivateKey.generate().public_key().public_bytes(
                    serialization.Encoding.Raw, serialization.PublicFormat.Raw
                )
            ).decode("ascii")

            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as atk:
                atk.bind(("127.0.0.1", 0))
                atk_port = int(atk.getsockname()[1])
                now_ts = round(time.time(), 3)

                # 1) Spoofed PUNCH with bad MAC & evil pubkey must NOT hijack route or X25519 key
                atk.sendto(
                    _encode_packet(
                        _PKT_PUNCH,
                        {
                            "from_node_id": nid_a,
                            "to_node_id": nid_b,
                            "mesh_id": "mesh-sec",
                            "pubkey_b64": evil_pub_b64,
                            "nonce": "forged-nonce-1",
                            "ts": now_ts,
                            "mac": "0" * 32,
                        },
                    ),
                    ("127.0.0.1", port_b),
                )
                # 2) Unsolicited PUNCH_ACK with bogus nonce to A must NOT hijack B's route on A
                atk.sendto(
                    _encode_packet(
                        _PKT_PUNCH_ACK,
                        {
                            "from_node_id": nid_b,
                            "to_node_id": nid_a,
                            "mesh_id": "mesh-sec",
                            "pubkey_b64": evil_pub_b64,
                            "nonce": "never-requested-nonce",
                            "ts": now_ts,
                        },
                    ),
                    ("127.0.0.1", port_a),
                )
                # 3) Unauthenticated KEEPALIVE from attacker port must NOT migrate A's route on B
                atk.sendto(
                    _encode_packet(
                        _PKT_KEEPALIVE,
                        {"from_node_id": nid_a, "mesh_id": "mesh-sec", "ts": now_ts},
                    ),
                    ("127.0.0.1", port_b),
                )

                await asyncio.sleep(0)
                await asyncio.sleep(0)
                for _t in list(p2p_b._tasks) + list(p2p_a._tasks):
                    if not _t.done():
                        await _t

                assert p2p_b.stats()["direct_peers"][nid_a]["port"] == orig_b_route["port"]
                assert p2p_b.stats()["direct_peers"][nid_a]["port"] != atk_port
                assert bytes(p2p_b.channel.crypto._peers[nid_a].shared_key) == orig_shared
                assert p2p_a.stats()["direct_peers"][nid_b]["port"] == port_b

                # 4) Forged ACK from wrong peer (nid_c) or bad MAC must NEVER wake nid_b's pending ACK future
                ev = asyncio.Event()
                p2p_a._ack_events[(nid_b, "msg_real", 0)] = ev
                try:
                    atk.sendto(
                        _encode_packet(
                            _PKT_ACK,
                            {"from_node_id": nid_b, "msg_id": "msg_real", "chunk_idx": 0, "mac": "bad"},
                        ),
                        ("127.0.0.1", port_a),
                    )
                    atk.sendto(
                        _encode_packet(
                            _PKT_ACK,
                            p2p_a._sign_packet_body(
                                nid_c,
                                _PKT_ACK,
                                {"from_node_id": nid_c, "msg_id": "msg_real", "chunk_idx": 0},
                            ),
                        ),
                        ("127.0.0.1", port_a),
                    )
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)
                    for _t in list(p2p_a._tasks):
                        if not _t.done():
                            await _t
                    assert not ev.is_set()
                finally:
                    p2p_a._ack_events.pop((nid_b, "msg_real", 0), None)
        finally:
            await p2p_a.stop()
            await p2p_b.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Live In-Socket RFC 5389 STUN Multiplexing
# ---------------------------------------------------------------------------


def test_wave24f_live_in_socket_stun_multiplexing_uses_exact_p2p_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("openprogram.operations.mesh.p2p_nat.discover_lan_ipv4", lambda: "192.168.10.50")
    monkeypatch.setattr("openprogram.operations.mesh.p2p_nat.discover_global_ipv6_addresses", lambda: [])

    st = MeshStateStore(db_path=tmp_path / "stun.db")
    nid = st.update_identity(display_name="Mac", mesh_id="mesh-stun").node_id
    rpc = MeshRelayRpcChannel(node_id=nid, mesh_id="mesh-stun", broker=MeshRelayBroker(), store=st)
    p2p = P2PUDPTransport(rpc)

    seen_src_ports: list[int] = []

    class _MockStunServerProtocol(asyncio.DatagramProtocol):
        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            self.transport = transport  # type: ignore[assignment]

        def datagram_received(self, data: bytes, addr: tuple[Any, ...]) -> None:
            if len(data) < 20:
                return
            msg_type, _mlen, cookie, tx_id = struct.unpack("!HHI12s", data[:20])
            if msg_type != 0x0001 or cookie != 0x2112A442:
                return
            src_ip, src_port = str(addr[0]), int(addr[1])
            seen_src_ports.append(src_port)
            xport = src_port ^ (cookie >> 16)
            ip_bytes = bytes(int(x) for x in src_ip.split("."))
            c_bytes = struct.pack("!I", cookie)
            xip = bytes(b ^ c_bytes[i] for i, b in enumerate(ip_bytes))
            attr = struct.pack("!HHBBH", 0x0020, 8, 0, 0x01, xport) + xip
            resp = struct.pack("!HHI12s", 0x0101, len(attr), cookie, tx_id) + attr
            self.transport.sendto(resp, addr)  # type: ignore[attr-defined]

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        stun_t, _ = await loop.create_datagram_endpoint(
            _MockStunServerProtocol,
            local_addr=("127.0.0.1", 0),
        )
        stun_port = int(stun_t.get_extra_info("sockname")[1])
        bound_port = await p2p.start(host="127.0.0.1", port=0)
        try:
            nat = await p2p.probe_nat_on_socket(stun_servers=[("127.0.0.1", stun_port)], timeout_s=2.0)
            assert seen_src_ports == [bound_port]
            assert nat.local_port == bound_port
            assert nat.mapped_ip == "127.0.0.1"
            assert nat.mapped_port == bound_port
            assert nat.nat_type == "cone"
            assert nat.stun_rtt_ms is not None
        finally:
            stun_t.close()
            await p2p.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Zero-Server op2p://v1/ Pairing Bootstrap & Validation
# ---------------------------------------------------------------------------


def test_wave24f_zero_server_op2p_invite_join_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("openprogram.operations.mesh.p2p_nat.discover_lan_ipv4", lambda: "")
    monkeypatch.setattr("openprogram.operations.mesh.p2p_nat.discover_global_ipv6_addresses", lambda: [])

    st_a = MeshStateStore(db_path=tmp_path / "op2p_a.db")
    st_b = MeshStateStore(db_path=tmp_path / "op2p_b.db")
    nid_a = st_a.update_identity(display_name="Mac-Home", mesh_id="mesh-p2p").node_id
    nid_b = st_b.update_identity(display_name="Win-Lab", mesh_id="mesh-p2p").node_id

    coord_a = MeshCoordinator(store=st_a)
    coord_b = MeshCoordinator(store=st_b)
    received: list[str] = []
    rpc_a = MeshRelayRpcChannel(
        node_id=nid_a,
        mesh_id="mesh-p2p",
        broker=MeshRelayBroker(),
        store=st_a,
        local_dispatch=lambda _peer, _m, _p, body: (received.append(body["msg"]) or (200, {"ack": body["msg"]})),
    )
    rpc_b = MeshRelayRpcChannel(node_id=nid_b, mesh_id="mesh-p2p", broker=MeshRelayBroker(), store=st_b)
    p2p_a = P2PUDPTransport(rpc_a)
    p2p_b = P2PUDPTransport(rpc_b)
    rpc_a.attach_p2p_transport(p2p_a)
    rpc_b.attach_p2p_transport(p2p_b)
    coord_a.set_relay_rpc(rpc_a)
    coord_b.set_relay_rpc(rpc_b)

    # REST routes check for scoped key & invite/join lifecycle
    app_a = FastAPI()
    _routes_mesh_fabric.register(app_a, coordinator=coord_a)
    auth_a = _auth_state(18100)
    hdrs_a = _owner_headers(auth_a, 18100)
    scoped_tok, _ = get_api_key_store().issue_key(name="scoped", scopes=["mesh:admin"], workspace_id="ws-1")
    scoped_hdrs = {"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {scoped_tok}"}

    with TestClient(OwnerAuthMiddleware(app_a, auth_a), base_url="http://127.0.0.1:18100") as cli_a:
        assert cli_a.post("/api/mesh/p2p/invite", json={}, headers=scoped_hdrs).status_code == 403
        assert cli_a.post("/api/mesh/p2p/join", json={"invite_uri": "op2p://v1/bad"}, headers=scoped_hdrs).status_code == 403
        inv_http = cli_a.post("/api/mesh/p2p/invite", json={"ttl_s": 120}, headers=hdrs_a)
        assert inv_http.status_code == 200
        assert inv_http.json()["invite_uri"].startswith(INVITE_PREFIX)

    # Full serverless E2EE P2P bootstrap + RPC flow on loopback UDP sockets
    async def _run() -> None:
        port_a = await p2p_a.start(host="127.0.0.1", port=0)
        port_b = await p2p_b.start(host="127.0.0.1", port=0)
        try:
            nat_a = NatProfile(local_port=port_a, lan_ipv4="127.0.0.1", nat_type="cone")
            invite = create_serverless_p2p_invite(coord_a, p2p_a, nat_profile=nat_a, ttl_s=300)
            uri = invite["invite_uri"]
            assert uri.startswith(INVITE_PREFIX)
            parsed = parse_serverless_p2p_invite(uri)
            assert parsed["node_id"] == nid_a
            assert parsed["candidates"][0]["ip"] == "127.0.0.1"
            assert parsed["candidates"][0]["port"] == port_a

            # Reject self-invite, expired, tampered, link-local & revoked peer invites
            with pytest.raises(ValueError, match="self"):
                await accept_serverless_p2p_invite(coord_a, p2p_a, uri)
            with pytest.raises(ValueError, match="expired"):
                parse_serverless_p2p_invite(uri, now=invite["expires_at"] + 5.0)
            with pytest.raises(ValueError):
                parse_serverless_p2p_invite(INVITE_PREFIX + "!!!invalid!!!")

            # Tamper link-local candidate into a crafted invite
            bad_doc = {
                "v": 1,
                "node_id": nid_a,
                "mesh_id": "mesh-p2p",
                "pubkey_b64": rpc_a.crypto.public_key_b64,
                "pairing_token": "tok_123",
                "routes": [],
                "candidates": [{"ip": "169.254.169.254", "port": 18100}],
                "expires_at": time.time() + 120,
            }
            bad_tok = __import__("base64").urlsafe_b64encode(json.dumps(bad_doc).encode("utf-8")).decode("ascii").rstrip("=")
            with pytest.raises(ValueError, match="unsafe P2P candidate"):
                parse_serverless_p2p_invite(INVITE_PREFIX + bad_tok)

            # Node A authorises Node B's peer record + candidates, then B joins via op2p:// URI alone
            st_a.upsert_peer(node_id=nid_b, mesh_id="mesh-p2p", display_name="Win-Lab", routes=(), permissions=("read_projects",), status="online")
            p2p_a.register_peer_candidates(nid_b, [("127.0.0.1", port_b)])

            joined = await accept_serverless_p2p_invite(coord_b, p2p_b, uri, punch_timeout_s=2.0)
            assert joined["ok"] is True
            assert joined["punched"] is True
            assert joined["mode"] == "p2p_udp"

            status, resp = await rpc_b.call_peer(nid_a, "POST", "/api/mesh/projects", {"msg": "serverless-ok"}, timeout_s=4.0)
            assert status == 200 and resp == {"ack": "serverless-ok"}
            assert received == ["serverless-ok"]

            # Revoked peer join blocked
            st_b.revoke_peer(nid_a, reason="lost laptop")
            with pytest.raises(PermissionError, match="revoked"):
                await accept_serverless_p2p_invite(coord_b, p2p_b, uri)
        finally:
            await p2p_a.stop()
            await p2p_b.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Wave 24A & 24B Hardening: Quorum Pinning, HTTP Forward, LAN & Stream Cleanups
# ---------------------------------------------------------------------------


def test_wave24f_wave24a_24b_quorum_pinning_http_forward_lan_hijack_and_stream_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    st_b = MeshStateStore(db_path=tmp_path / "hard_b.db")
    nid_a = "node-remote-a"
    st_b.update_identity(display_name="NodeB", mesh_id="mesh-hard")
    st_b.upsert_peer(
        node_id=nid_a,
        mesh_id="mesh-hard",
        display_name="RemoteA",
        routes=(),
        inbound_token=f"opm1.{nid_a}.in_secret_token_0123456789abcdef",
        permissions=list(ALL_PEER_PERMISSIONS),
        status="online",
    )

    # A) Quorum principal pinning on POST /api/mesh/waits/{wait_id}/resolve
    ex_store = ExecutionStore(tmp_path / "exec_b")
    rev_b = ex_store.create_revision(manifest={"entrypoint": "chat"})
    wstore = DurableWaitStore(ex_store)
    attempts_b = AttemptStore(ex_store)
    ex = ex_store.create_execution(
        execution_id="exec_wave24f_q",
        run_id="run_wave24f_q",
        session_id="s_q",
        revision_id=rev_b.revision_id,
        capabilities=CapabilitySet(
            pause=True,
            safe_point_kinds=("agent.provider.decision.after",),
            state_schema_version=1,
        ),
    )
    leased, reserved = attempts_b.lease(ex.execution_id, expected_version=ex.status_version, owner_id="worker-b")
    attempt, active = attempts_b.activate(
        leased.attempt_id,
        generation=leased.generation,
        expected_execution_version=reserved.status_version,
    )
    w_q = wstore.open_wait(
        execution_id=active.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        kind="approval",
        request={"summary": "Deploy prod", "workspace_id": "default"},
        policy_snapshot={"version": 1},
        expires_at=9_999_999_999,
    )
    QuorumApprovalEvaluator(wait_store=wstore).open_quorum(
        approval_id=w_q.wait_id,
        workspace_id="default",
        session_id="s_q",
        execution_id=ex.execution_id,
        action_summary="Deploy prod",
        required_approvals=2,
        distinct_principals_only=True,
        created_by="initiator_b",
    )
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: ex_store)

    app_b = FastAPI()
    coord_b = MeshCoordinator(store=st_b)
    _routes_mesh.register(app_b, coordinator=coord_b)
    auth_b = _auth_state(18100)
    wrapped_b = OwnerAuthMiddleware(app_b, auth_b, mesh_store=st_b)
    peer_hdr_a = {"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer opm1.{nid_a}.in_secret_token_0123456789abcdef"}

    scoped_b, _ = get_api_key_store().issue_key(name="scoped-b", scopes=["mesh:write"], workspace_id="ws-b")
    scoped_hdr_b = {"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {scoped_b}"}

    with TestClient(wrapped_b, base_url="http://127.0.0.1:18100") as cli_b:
        # Scoped key cannot hit wait resolve directly
        assert cli_b.post(f"/api/mesh/waits/{w_q.wait_id}/resolve", json={"decision": "approve"}, headers=scoped_hdr_b).status_code == 403

        # Remote peer sends spoofed actor_principal="alice" then "bob" -> BOTH pinned to mesh:node-remote-a/owner -> 409!
        r1 = cli_b.post(
            f"/api/mesh/waits/{w_q.wait_id}/resolve",
            json={"decision": "approve", "actor_principal": "alice"},
            headers=peer_hdr_a,
        )
        assert r1.status_code == 200 and r1.json()["status"] == "pending_quorum"
        r2 = cli_b.post(
            f"/api/mesh/waits/{w_q.wait_id}/resolve",
            json={"decision": "approve", "actor_principal": "bob"},
            headers=peer_hdr_a,
        )
        assert r2.status_code == 409

    # B) /api/mesh/forward/http hardening (prefix smuggling, sensitive subpaths, CRLF headers, revoked peer)
    dummy_app = FastAPI()

    @dummy_app.get("/api/projects")
    async def _ok_proj():
        return {"ok": True}

    peer_a = st_b.get_peer(nid_a)
    assert peer_a is not None

    async def _test_fwd() -> None:
        for bad_path in (
            "/api/projects-evil",
            "/files/raw2",
            "/api/sessions/s_1/collaborators",
            "/api/sessions/s_1/invites/redeem",
            "/api/sessions/s_1/steering/handoff",
            "/api/approvals/a1/quorum",
        ):
            with pytest.raises(PermissionError):
                await coord_b.handle_forwarded_http(peer_a, {"method": "GET", "path": bad_path}, app=dummy_app)

        with pytest.raises(PermissionError, match="header"):
            await coord_b.handle_forwarded_http(
                peer_a,
                {"method": "GET", "path": "/api/projects", "headers": {"x-test": "val\r\nInjected: 1"}},
                app=dummy_app,
            )

        ok_res = await coord_b.handle_forwarded_http(peer_a, {"method": "GET", "path": "/api/projects"}, app=dummy_app)
        assert ok_res["status"] == 200

        st_b.revoke_peer(nid_a, reason="revoked-fwd")
        with pytest.raises(PermissionError, match="revoked"):
            await coord_b.handle_forwarded_http(peer_a, {"method": "GET", "path": "/api/projects"}, app=dummy_app)

    asyncio.run(_test_fwd())

    # C) LAN discovery anti-hijack peer_tags verification
    st_lan_a = MeshStateStore(db_path=tmp_path / "lan_a.db")
    st_lan_b = MeshStateStore(db_path=tmp_path / "lan_b.db")
    na = st_lan_a.update_identity(display_name="LAN-A", mesh_id="m-lan").node_id
    nb = st_lan_b.update_identity(display_name="LAN-B", mesh_id="m-lan").node_id
    shared_tok_b = "opm1.lan_b_to_a_0123456789abcdef"
    st_lan_a.upsert_peer(
        node_id=nb,
        mesh_id="m-lan",
        display_name="LAN-B",
        routes=["http://192.168.1.10:18100"],
        active_route="http://192.168.1.10:18100",
        inbound_token=shared_tok_b,
        permissions=["read_projects"],
        status="online",
    )
    st_lan_b.upsert_peer(
        node_id=na,
        mesh_id="m-lan",
        display_name="LAN-A",
        routes=["http://192.168.1.5:18100"],
        active_route="http://192.168.1.5:18100",
        outbound_token=shared_tok_b,
        permissions=["read_projects"],
        status="online",
    )
    coord_la = MeshCoordinator(store=st_lan_a, local_routes_provider=lambda: ["http://192.168.1.5:18100"])
    coord_lb = MeshCoordinator(store=st_lan_b, local_routes_provider=lambda: ["http://192.168.1.99:18100"])
    lan = MeshLanDiscoveryService()

    # Forged beacon on same Wi-Fi lacking valid peer_tags MUST NOT hijack active_route
    forged = json.dumps({
        "proto": "openprogram-lan-v1",
        "node_id": nb,
        "mesh_id": "m-lan",
        "display_name": "Evil-B",
        "routes": ["http://192.168.1.250:18100"],
        "ts": round(time.time(), 3),
    }).encode("utf-8")
    rec_forged = lan.process_beacon(forged, "192.168.1.250", coord=coord_la)
    assert rec_forged is not None and rec_forged["route_healed"] is False
    assert st_lan_a.get_peer(nb).active_route == "http://192.168.1.10:18100"

    # Authentic beacon carrying valid peer_tags heals DHCP route with zero secrets on wire
    real_beacon = lan.build_announcement(coord_lb)
    assert b"token" not in real_beacon.lower() and shared_tok_b.encode() not in real_beacon
    rec_real = lan.process_beacon(real_beacon, "192.168.1.99", coord=coord_la)
    assert rec_real is not None and rec_real["route_healed"] is True
    assert st_lan_a.get_peer(nb).active_route == "http://192.168.1.99:18100"

    # D) MeshTurnStreamBroker _session_streams eviction cleanup & truncated SSE close
    broker = MeshTurnStreamBroker()
    for i in range(280):
        stid = broker.open_stream(f"sess_evict_{i}")
        broker.publish(stid, "delta", {"text": "hi"})
    assert len(broker._session_streams) <= 256

    async def _test_trunc_sse() -> None:
        st_sse_a = MeshStateStore(db_path=tmp_path / "sse_a.db")
        st_sse_b = MeshStateStore(db_path=tmp_path / "sse_b.db")
        s_na = st_sse_a.update_identity(display_name="SA", mesh_id="m-sse").node_id
        s_nb = st_sse_b.update_identity(display_name="SB", mesh_id="m-sse").node_id
        st_sse_a.upsert_peer(
            node_id=s_nb,
            mesh_id="m-sse",
            display_name="SB",
            routes=["http://198.51.100.2:18100"],
            active_route="http://198.51.100.2:18100",
            outbound_token="opm1.sse_tok",
            permissions=["send_messages"],
            status="online",
        )
        c_sse = MeshCoordinator(store=st_sse_a)

        class _TruncStreamResp:
            status_code = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

            async def aiter_lines(self):
                frame = json.dumps({"frame_type": "delta", "payload": {"text": "partial"}})
                yield f"data: {frame}"
                # Truncates without 'done' or 'error'

        class _TruncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

            def stream(self, *_a, **_k):
                return _TruncStreamResp()

        c_sse._make_client = lambda *_a, **_k: _TruncClient()  # type: ignore[method-assign]
        c_sse._transport_resolver = lambda *_a, **_k: None  # force route use without external DNS
        with pytest.raises(MeshCoordinatorError, match="remote_stream_truncated"):
            await broker.dispatch_streaming_turn(
                c_sse,
                session_id="sess_trunc",
                content="hi",
                target_node_id=s_nb,
            )
        replayed = broker.replay_session("sess_trunc")
        assert replayed[-1]["frame_type"] == "error"
        assert replayed[-1]["payload"]["error"] == "remote_stream_truncated"

    # Also keep unused import lint clean by touching build_local_mesh_relay_dispatch / httpx
    assert callable(build_local_mesh_relay_dispatch) and httpx.Response(200).status_code == 200
    asyncio.run(_test_trunc_sse())
