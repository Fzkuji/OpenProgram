"""Wave 27C Tests: Serverless E2EE UDP endpoint gossip, NAT-change roaming fix & multipath probe daemon."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI
import httpx
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.identity import mesh_fabric as _routes_mesh_fabric
from openprogram.operations.mesh.approval_bridge import reset_mesh_approval_bridge
from openprogram.operations.mesh.coordinator import MeshCoordinator, reset_mesh_coordinator
from openprogram.operations.mesh.lan_discovery import reset_mesh_lan_discovery
from openprogram.operations.mesh.p2p_udp import (
    P2PUDPTransport,
    _DirectPeerRoute,
    _filter_gossip_candidates,
)
from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel, build_local_mesh_relay_dispatch
from openprogram.operations.mesh.relay_tunnel import MeshRelayBroker
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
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
def _isolated_wave27c_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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
    reset_mesh_approval_bridge()
    reset_api_key_store()
    yield
    reset_mesh_lan_discovery()
    reset_mesh_coordinator()
    reset_mesh_state_store()
    reset_mesh_approval_bridge()
    reset_api_key_store()


def _make_node(
    tmp_path: Path,
    name: str,
    mesh_id: str,
    *,
    gossip_cooldown_s: float = 0.0,
    multipath_probe_cooldown_s: float = 30.0,
) -> dict[str, Any]:
    st = MeshStateStore(db_path=tmp_path / f"{mesh_id}_{name}.db")
    nid = st.update_identity(display_name=name, mesh_id=mesh_id).node_id
    coord = MeshCoordinator(store=st)
    rpc = MeshRelayRpcChannel(
        node_id=nid,
        mesh_id=mesh_id,
        broker=MeshRelayBroker(),
        store=st,
        local_dispatch=build_local_mesh_relay_dispatch(coord),
    )
    coord.set_relay_rpc(rpc)
    p2p = P2PUDPTransport(
        rpc,
        auto_dcutr=False,
        gossip_cooldown_s=gossip_cooldown_s,
        multipath_probe_cooldown_s=multipath_probe_cooldown_s,
    )
    rpc.attach_p2p_transport(p2p)
    return {"st": st, "nid": nid, "coord": coord, "rpc": rpc, "p2p": p2p}


def _pair_mutually(a: dict[str, Any], b: dict[str, Any], *, mesh_id: str) -> None:
    a["st"].upsert_peer(
        node_id=b["nid"],
        mesh_id=mesh_id,
        display_name=b["nid"],
        routes=(),
        permissions=tuple(ALL_PEER_PERMISSIONS),
        status="online",
    )
    b["st"].upsert_peer(
        node_id=a["nid"],
        mesh_id=mesh_id,
        display_name=a["nid"],
        routes=(),
        permissions=tuple(ALL_PEER_PERMISSIONS),
        status="online",
    )
    a["rpc"].register_peer_key(b["nid"], b["rpc"].crypto.public_key_b64)
    b["rpc"].register_peer_key(a["nid"], a["rpc"].crypto.public_key_b64)


def test_wave27c_probe_nat_then_notify_endpoint_change_roaming_fix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """probe_nat_on_socket -> notify_endpoint_change detects mapped IP change & gossips update."""
    import openprogram.operations.mesh.p2p_nat as p2p_nat

    mapped_ip_box = {"ip": "198.51.100.10", "port": 44010}

    def _fake_stun(host: str, port: int, *, local_port: int = 0, timeout_s: float = 1.5):
        return (mapped_ip_box["ip"], mapped_ip_box["port"], 12.5)

    monkeypatch.setattr(p2p_nat, "_stun_query_once_sync", _fake_stun)
    monkeypatch.setattr(p2p_nat, "discover_lan_ipv4", lambda: "127.0.0.1")
    monkeypatch.setattr(p2p_nat, "discover_global_ipv6_addresses", lambda: [])

    async def _run() -> None:
        a = _make_node(tmp_path, "a", "m27c-roam")
        b = _make_node(tmp_path, "b", "m27c-roam")
        _pair_mutually(a, b, mesh_id="m27c-roam")
        pa = await a["p2p"].start(host="127.0.0.1", port=0)
        pb = await b["p2p"].start(host="127.0.0.1", port=0)
        try:
            a["p2p"].register_peer_candidates(b["nid"], [("127.0.0.1", pb)])
            b["p2p"].register_peer_candidates(a["nid"], [("127.0.0.1", pa)])
            assert await a["p2p"].punch_peer(b["nid"], timeout_s=2.0) is not None

            # First probe + publish sets baseline _last_published_nat_sig; changed is False.
            nat1 = await a["p2p"].probe_nat_on_socket(stun_servers=[("203.0.113.1", 3478)], timeout_s=1.0)
            res1 = await a["p2p"].notify_endpoint_change(nat1)
            assert res1["changed"] is False
            assert res1["notified_peers"] == 0
            assert a["p2p"].stats()["endpoint_changes"] == 0

            # Second probe observes roaming to a new public IP:port. Previously probe_nat_on_socket
            # overwrote _last_nat_profile before notify_endpoint_change ran, making changed always False!
            mapped_ip_box["ip"] = "198.51.100.20"
            mapped_ip_box["port"] = 44020
            nat2 = await a["p2p"].probe_nat_on_socket(stun_servers=[("203.0.113.1", 3478)], timeout_s=1.0)
            res2 = await a["p2p"].notify_endpoint_change(nat2)
            assert res2["changed"] is True
            assert res2["notified_peers"] >= 1
            assert res2["gossip_sent"] >= 1
            assert a["p2p"].stats()["endpoint_changes"] == 1
            assert b["p2p"].stats()["gossip_received"] >= 1
        finally:
            await a["p2p"].stop()
            await b["p2p"].stop()

    asyncio.run(_run())


def test_wave27c_three_node_e2ee_udp_gossip_discovery_and_security_guards(tmp_path: Path) -> None:
    """B gossips C's verified endpoint to A over E2EE UDP so A can punch C serverless; unauthorized/loopback hints rejected."""
    # Security helper unit check: non-loopback origin must strip loopback injection candidates.
    stripped = _filter_gossip_candidates(
        [("127.0.0.1", 18100), ("::1", 18100), ("198.51.100.44", 51820), ("169.254.169.254", 80)],
        allow_loopback=False,
    )
    assert stripped == [("198.51.100.44", 51820)]

    async def _run() -> None:
        a = _make_node(tmp_path, "a", "m27c-gossip", gossip_cooldown_s=10.0)
        b = _make_node(tmp_path, "b", "m27c-gossip", gossip_cooldown_s=10.0)
        c = _make_node(tmp_path, "c", "m27c-gossip", gossip_cooldown_s=10.0)
        _pair_mutually(a, b, mesh_id="m27c-gossip")
        _pair_mutually(b, c, mesh_id="m27c-gossip")
        _pair_mutually(a, c, mesh_id="m27c-gossip")

        pa = await a["p2p"].start(host="127.0.0.1", port=0)
        pb = await b["p2p"].start(host="127.0.0.1", port=0)
        pc = await c["p2p"].start(host="127.0.0.1", port=0)
        try:
            # Punch A<->B and B<->C ONLY; A has zero candidates registered for C initially.
            a["p2p"].register_peer_candidates(b["nid"], [("127.0.0.1", pb)])
            b["p2p"].register_peer_candidates(a["nid"], [("127.0.0.1", pa)])
            b["p2p"].register_peer_candidates(c["nid"], [("127.0.0.1", pc)])
            c["p2p"].register_peer_candidates(b["nid"], [("127.0.0.1", pb)])
            assert await a["p2p"].punch_peer(b["nid"], timeout_s=2.0) is not None
            assert await b["p2p"].punch_peer(c["nid"], timeout_s=2.0) is not None
            assert c["nid"] not in a["p2p"]._candidates

            # B gossips its known peers over E2EE UDP -> A learns C's endpoint!
            gs = await b["p2p"].gossip_endpoints_to_peers(timeout_s=1.5)
            assert gs["sent"] >= 2
            assert a["p2p"].stats()["gossip_received"] == 1
            assert a["p2p"].stats()["gossip_candidates_merged"] >= 1
            assert ("127.0.0.1", pc) in a["p2p"]._candidates.get(c["nid"], [])

            # Now A can directly punch C using only gossip-learned candidates!
            c["p2p"].register_peer_candidates(a["nid"], [("127.0.0.1", pa)])
            direct_ac = await a["p2p"].punch_peer(c["nid"], timeout_s=2.0)
            assert direct_ac is not None
            assert direct_ac.addr == ("127.0.0.1", pc)

            # Throttling check: immediate repeat gossip from B hits per-origin cooldown.
            await b["p2p"].gossip_endpoints_to_peers(peer_node_ids=[a["nid"]], timeout_s=1.5)
            assert a["p2p"].stats()["gossip_throttled"] == 1

            # Forged/unauthorized peer injection check inside _handle_gossip_envelope:
            a["p2p"]._gossip_inbound_last.clear()
            revoked_nid = "node-revoked-w27c"
            a["st"].upsert_peer(
                node_id=revoked_nid,
                mesh_id="m27c-gossip",
                display_name="Revoked",
                routes=(),
                permissions=("read_projects",),
                status="online",
            )
            a["st"].revoke_peer(revoked_nid)
            forged_payload = json.dumps({
                "op": "gossip.endpoints",
                "ts": round(__import__("time").time(), 3),
                "candidates": [["198.51.100.1", 40000]],
                "peers": {
                    "node-stranger-w27c": [["198.51.100.99", 40001]],
                    revoked_nid: [["198.51.100.100", 40002]],
                },
            }).encode("utf-8")
            env = b["rpc"].crypto.encrypt_envelope(a["nid"], forged_payload, kind="gossip.endpoints")
            await a["p2p"]._handle_gossip_envelope(
                origin=b["nid"],
                allow_loopback=True,
                env=env,
            )
            assert "node-stranger-w27c" not in a["p2p"]._candidates
            assert revoked_nid not in a["p2p"]._candidates
        finally:
            await a["p2p"].stop()
            await b["p2p"].stop()
            await c["p2p"].stop()

    asyncio.run(_run())


def test_wave27c_probe_all_better_routes_daemon_and_http_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """probe_all_better_routes upgrades slow routes, ControlPlaneDaemons drives P2P probe tick, and POST /api/mesh/p2p/probe-paths works."""
    import openprogram.operations.mesh.p2p_nat as p2p_nat

    monkeypatch.setattr(p2p_nat, "discover_lan_ipv4", lambda: "127.0.0.1")
    monkeypatch.setattr(p2p_nat, "discover_global_ipv6_addresses", lambda: [])

    async def _run() -> None:
        a = _make_node(tmp_path, "a", "m27c-mp", multipath_probe_cooldown_s=60.0)
        b = _make_node(tmp_path, "b", "m27c-mp", multipath_probe_cooldown_s=60.0)
        _pair_mutually(a, b, mesh_id="m27c-mp")

        pa = await a["p2p"].start(host="127.0.0.1", port=0)
        pb = await b["p2p"].start(host="127.0.0.1", port=0)
        try:
            # Seed B with a slow primary blackhole route on A and its fast endpoint in _candidates.
            with a["p2p"]._lock:
                a["p2p"]._direct_peers[b["nid"]] = _DirectPeerRoute(
                    node_id=b["nid"],
                    addr=("127.0.0.1", 1),
                    rtt_ms=260.0,
                    rttvar_ms=20.0,
                    rtt_samples=3,
                    last_seen_at=0.0,
                    last_auth_ts=1.0,
                )
            a["p2p"].register_peer_candidates(b["nid"], [("127.0.0.1", pb)])
            b["p2p"].register_peer_candidates(a["nid"], [("127.0.0.1", pa)])

            # 1) probe_all_better_routes promotes fast loopback path and respects cooldown on next call.
            res1 = await a["p2p"].probe_all_better_routes(timeout_s=1.0, force=False)
            assert res1["probed"] == 1
            assert res1["upgraded"] == 1
            assert a["p2p"].stats()["multipath_upgrades"] == 1
            res2 = await a["p2p"].probe_all_better_routes(timeout_s=1.0, force=False)
            assert res2["probed"] == 0

            # 2) REST endpoint POST /api/mesh/p2p/probe-paths (RBAC + all-peers + targeted node_id)
            app = FastAPI()
            _routes_mesh_fabric.register(app, coordinator=a["coord"])
            auth = _auth_state(18100)
            hdrs = _owner_headers(auth, 18100)
            scoped_tok, _ = get_api_key_store().issue_key(name="scoped", scopes=["mesh:admin"], workspace_id="ws-1")
            scoped_hdrs = {"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {scoped_tok}"}
            transport = httpx.ASGITransport(app=OwnerAuthMiddleware(app, auth))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18100") as cli:
                r_forbid = await cli.post("/api/mesh/p2p/probe-paths", json={}, headers=scoped_hdrs)
                assert r_forbid.status_code == 403
                r_bad_nid = await cli.post("/api/mesh/p2p/probe-paths", json={"node_id": "../bad"}, headers=hdrs)
                assert r_bad_nid.status_code == 400
                r_all = await cli.post("/api/mesh/p2p/probe-paths", json={"timeout_s": 0.5, "force": False}, headers=hdrs)
                assert r_all.status_code == 200
                assert r_all.json()["ok"] is True

                # Demote route again and verify targeted node_id probe upgrades it via REST.
                with a["p2p"]._lock:
                    a["p2p"]._direct_peers[b["nid"]].addr = ("127.0.0.1", 1)
                    a["p2p"]._direct_peers[b["nid"]].rtt_ms = 260.0
                r_one = await cli.post(
                    "/api/mesh/p2p/probe-paths",
                    json={"node_id": b["nid"], "candidates": [["127.0.0.1", pb]], "timeout_s": 1.0},
                    headers=hdrs,
                )
                assert r_one.status_code == 200
                one_body = r_one.json()
                assert one_body["ok"] is True
                assert one_body["upgraded"] is True
                assert one_body["direct_addr"]["port"] == pb

            # 3) ControlPlaneDaemons._sync_mesh_if_due triggers gossip + multipath probes on due interval.
            calls: list[str] = []
            orig_gossip = a["p2p"].gossip_endpoints_to_peers
            orig_probe_all = a["p2p"].probe_all_better_routes

            async def _spy_gossip(**kwargs):
                calls.append("gossip")
                return await orig_gossip(**kwargs)

            async def _spy_probe_all(**kwargs):
                calls.append("probe_all")
                return await orig_probe_all(**kwargs)

            monkeypatch.setattr(a["p2p"], "gossip_endpoints_to_peers", _spy_gossip)
            monkeypatch.setattr(a["p2p"], "probe_all_better_routes", _spy_probe_all)
            monkeypatch.setenv("OPENPROGRAM_DISABLE_P2P_AUTOSTART", "0")

            async def _noop_sync_all():
                return {}

            monkeypatch.setattr(a["coord"], "sync_all_peers", _noop_sync_all)
            daemon = ControlPlaneDaemons(
                mesh_coordinator=a["coord"],
                mesh_sync_interval_s=0.0,
                p2p_probe_interval_s=0.0,
            )
            await daemon._sync_mesh_if_due()
            assert "gossip" in calls and "probe_all" in calls
        finally:
            await a["p2p"].stop()
            await b["p2p"].stop()

    asyncio.run(_run())
