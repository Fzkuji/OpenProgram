"""Wave 24B Tests: Outbound WS E2EE NAT Relay Client, LAN Auto-Discovery & Direct<->Relay Failover."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes.identity import mesh as _routes_mesh
from openprogram.interfaces.server.routes.identity import mesh_fabric as _routes_mesh_fabric
from openprogram.operations.mesh.coordinator import (
    MeshCoordinator,
    reset_mesh_coordinator,
)
from openprogram.operations.mesh.lan_discovery import (
    MeshLanDiscoveryService,
    get_mesh_lan_discovery,
    reset_mesh_lan_discovery,
)
from openprogram.operations.mesh.relay_client import OutboundMeshRelayClient
from openprogram.operations.mesh.relay_rpc import (
    build_local_mesh_relay_dispatch,
    register_mesh_relay_rpc_hook,
)
from openprogram.operations.mesh.relay_tunnel import (
    MeshRelayBroker,
    reset_mesh_relay_broker,
)
from openprogram.operations.mesh.turn_stream import reset_mesh_turn_stream_broker
from openprogram.state.mesh_state import (
    ALL_PEER_PERMISSIONS,
    MeshStateStore,
    reset_mesh_state_store,
)


def _auth_state(port: int = 18100) -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=port,
        allowed_origins=frozenset({f"http://127.0.0.1:{port}"}),
    )


@pytest.fixture(autouse=True)
def _clean_wave24b(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import openprogram.state.paths as paths
    from openprogram.state.store.session.session_store import shared as _ss_shared

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    monkeypatch.setattr(_ss_shared, "_default_store", None)
    register_mesh_relay_rpc_hook(None)
    reset_mesh_lan_discovery()
    reset_mesh_turn_stream_broker()
    reset_mesh_coordinator()
    reset_mesh_relay_broker()
    reset_mesh_state_store()
    yield
    register_mesh_relay_rpc_hook(None)
    reset_mesh_lan_discovery()
    reset_mesh_turn_stream_broker()
    reset_mesh_coordinator()
    reset_mesh_relay_broker()
    reset_mesh_state_store()


class _RemoteRelayServerPipe:
    """In-memory duplex async WebSocket pipe connected to a separate remote ``MeshRelayBroker``."""

    def __init__(self, broker: MeshRelayBroker, recorded_wire: list[dict[str, Any]]) -> None:
        self.broker = broker
        self.recorded_wire = recorded_wire

    def connector(self, *, node_id_hint: str = ""):
        broker = self.broker
        wire = self.recorded_wire

        @asynccontextmanager
        async def _connect(ws_url: str, headers: dict[str, str]):
            del headers
            from urllib.parse import parse_qs, urlsplit

            qs = parse_qs(urlsplit(ws_url).query)
            nid = (qs.get("node_id") or [node_id_hint])[0]
            pub = (qs.get("pubkey_b64") or [""])[0]
            mesh_id = "mesh_wan"
            srv_q = broker.register_node(nid, mesh_id=mesh_id, pubkey_b64=pub)
            cli_in_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
            await cli_in_q.put({
                "type": "relay.ready",
                "node_id": nid,
                "mesh_id": mesh_id,
                "peers": broker.list_mesh_peers(mesh_id),
            })

            async def _pump_to_client() -> None:
                while True:
                    ev = await srv_q.get()
                    await cli_in_q.put(ev)
                    if ev.get("type") == "relay.disconnected":
                        break

            pump_task = asyncio.create_task(_pump_to_client())

            class _FakeSocket:
                async def send_json(self, obj: dict[str, Any]) -> None:
                    wire.append(json.loads(json.dumps(obj)))
                    if obj.get("type") == "peers.list":
                        await cli_in_q.put({"type": "relay.peers", "peers": broker.list_mesh_peers(mesh_id)})
                        return
                    env = obj.get("envelope") if isinstance(obj.get("envelope"), dict) else obj
                    broker.forward_frame(nid, env)

                async def receive_json(self) -> dict[str, Any]:
                    return await cli_in_q.get()

                async def close(self) -> None:
                    broker.disconnect_node(nid, queue=srv_q)

            try:
                yield _FakeSocket()
            finally:
                pump_task.cancel()
                broker.disconnect_node(nid, queue=srv_q)

        return _connect


def test_wave24b_nat_isolated_nodes_communicate_e2ee_over_outbound_ws_relay_and_fanout(tmp_path: Path):
    # Three completely isolated state stores/brokers: Node A, Node B (no direct HTTP!), and Remote Blind Relay R
    st_a = MeshStateStore(tmp_path / "node_a.db")
    st_b = MeshStateStore(tmp_path / "node_b.db")
    nid_a = st_a.get_identity().node_id
    nid_b = st_b.get_identity().node_id
    mesh_id = "mesh_wan"

    st_a.update_identity(display_name="Laptop-Home")
    st_b.update_identity(display_name="Workstation-Office")
    st_a.upsert_peer(
        node_id=nid_b,
        mesh_id=mesh_id,
        display_name="Workstation-Office",
        routes=[],
        status="online",
        permissions=list(ALL_PEER_PERMISSIONS),
    )
    st_b.upsert_peer(
        node_id=nid_a,
        mesh_id=mesh_id,
        display_name="Laptop-Home",
        routes=[],
        status="online",
        permissions=list(ALL_PEER_PERMISSIONS),
    )

    coord_a = MeshCoordinator(store=st_a)
    coord_b = MeshCoordinator(store=st_b)

    async def _run() -> None:
        from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel

        # Separate local brokers so Node A and Node B CANNOT pass frames in-process without the remote relay!
        local_broker_a = MeshRelayBroker()
        local_broker_b = MeshRelayBroker()
        remote_relay_broker = MeshRelayBroker()
        wire_transcript: list[dict[str, Any]] = []
        pipe = _RemoteRelayServerPipe(remote_relay_broker, wire_transcript)

        rpc_a = MeshRelayRpcChannel(
            node_id=nid_a,
            mesh_id=mesh_id,
            broker=local_broker_a,
            store=st_a,
            local_dispatch=build_local_mesh_relay_dispatch(coord_a),
        )
        rpc_b = MeshRelayRpcChannel(
            node_id=nid_b,
            mesh_id=mesh_id,
            broker=local_broker_b,
            store=st_b,
            local_dispatch=build_local_mesh_relay_dispatch(coord_b),
        )
        coord_a.set_relay_rpc(rpc_a)
        coord_b.set_relay_rpc(rpc_b)
        rpc_a.start()
        rpc_b.start()

        async def _b_stream(session_id: str, content: str, project_id: str | None, emit) -> str:
            await emit("delta", {"text": "NAT-"})
            await emit("delta", {"text": f"encrypted:{content}"})
            return f"NAT-encrypted:{content}"

        coord_b.set_local_stream_handler(_b_stream)

        cli_a = OutboundMeshRelayClient(
            relay_url="https://relay.openprogram.example:8443",
            channel=rpc_a,
            ws_connector=pipe.connector(),
        )
        cli_b = OutboundMeshRelayClient(
            relay_url="https://relay.openprogram.example:8443",
            channel=rpc_b,
            ws_connector=pipe.connector(),
        )
        rpc_a.attach_outbound_relay(cli_a)
        rpc_b.attach_outbound_relay(cli_b)

        cli_a.start()
        assert await cli_a.wait_ready(timeout_s=3.0)
        cli_b.start()
        assert await cli_b.wait_ready(timeout_s=3.0)
        # Node A queries peer directory via outbound relay to discover Node B's X25519 key
        await cli_a.request_peers()
        # The answer passes through threads (the stores), so a number of turns of the loop is no measure.
        async with asyncio.timeout(30.0):
            while not cli_a.peer_is_online(nid_b):
                await asyncio.sleep(0.005)
        assert coord_a.transport_mode(nid_b) == "relay"

        # 1. Encrypted RPC call over remote WS relay streams frames back with ZERO plaintext on wire
        secret_msg = "SUPER_SECRET_PROMPT_42"
        status, res = await rpc_a.call_peer(
            nid_b,
            "POST",
            "/api/mesh/messages/stream",
            {"session_id": "sess_nat_1", "content": secret_msg},
            timeout_s=5.0,
        )
        assert status == 200
        assert res["reply_text"] == f"NAT-encrypted:{secret_msg}"
        wire_blob = json.dumps(wire_transcript)
        assert secret_msg not in wire_blob
        assert "ciphertext_b64" in wire_blob

        # 2. Event fanout falls back over E2EE relay RPC when direct HTTP routes are absent
        ev_q = coord_b.subscribe_events()
        await coord_a.broadcast_event_to_peers({
            "type": "mesh.crdt_updated",
            "entry": {
                "namespace": "workspace",
                "key": "status",
                "value": {"ok": True},
                "origin_node_id": nid_a,
                "lamport_ts": 5,
            },
        })
        ev_b = await asyncio.wait_for(ev_q.get(), timeout=3.0)
        assert ev_b["type"] == "mesh.crdt_updated"
        assert st_b.list_crdt(namespace="workspace")[0].value == {"ok": True}

        await cli_a.stop()
        await cli_b.stop()
        await rpc_a.stop()
        await rpc_b.stop()

    asyncio.run(_run())


def test_wave24b_ws_tunnel_peers_endpoint_and_zero_config_lan_discovery_healing(tmp_path: Path):
    # Verify real FastAPI WS endpoint includes peers directory and responds to peers.list
    st_a = MeshStateStore(tmp_path / "lan_a.db")
    st_b = MeshStateStore(tmp_path / "lan_b.db")
    st_c = MeshStateStore(tmp_path / "lan_unpaired.db")
    st_a.update_identity(display_name="Node-A")
    st_b.update_identity(display_name="Laptop-DHCP")
    st_c.update_identity(display_name="Nearby-Unpaired")
    nid_a = st_a.get_identity().node_id
    nid_b = st_b.get_identity().node_id
    nid_c = st_c.get_identity().node_id

    coord_a = MeshCoordinator(store=st_a, local_routes_provider=lambda: ["http://127.0.0.1:18100"])
    coord_b = MeshCoordinator(store=st_b, local_routes_provider=lambda: ["http://192.168.1.44:18200"])
    coord_c = MeshCoordinator(store=st_c, local_routes_provider=lambda: ["http://192.168.1.77:18300"])

    # Initially Node B has old stale route 192.168.1.10 and relay-only connectivity.
    # Paired both ways: B presents b_to_a to A, so B's beacon carries a tag A checks
    # before it heals B's route (an untagged beacon heals nothing).
    b_to_a = "opm1.a.tok_fedcba9876543210fedcba9876543210"
    st_a.upsert_peer(
        node_id=nid_b,
        mesh_id=st_a.get_identity().mesh_id,
        display_name="Laptop-DHCP",
        routes=[],
        active_route=None,
        outbound_token="opm1.b.tok_0123456789abcdef0123456789abcd",
        inbound_token=b_to_a,
        permissions=list(ALL_PEER_PERMISSIONS),
        status="offline",
    )
    st_b.upsert_peer(
        node_id=nid_a,
        mesh_id=st_b.get_identity().mesh_id,
        display_name="Node-A",
        routes=["http://127.0.0.1:18100"],
        outbound_token=b_to_a,
    )
    # Pair B's incoming pubkey on broker via ws_mesh_tunnel_connect
    app = FastAPI()
    auth = _auth_state(18100)
    app.add_middleware(OwnerAuthMiddleware, auth_state=auth, mesh_store=st_a)
    _routes_mesh.register(app, coordinator=coord_a)
    _routes_mesh_fabric.register(app, coordinator=coord_a)
    client = TestClient(app, base_url="http://127.0.0.1:18100")
    owner_hdr = {"Authorization": f"Bearer {auth.token}", "Origin": "http://127.0.0.1:18100"}

    with client.websocket_connect(
        f"ws://127.0.0.1:18100/api/mesh/tunnel/connect?node_id={nid_a}&pubkey_b64=pk_a",
        headers=owner_hdr,
    ) as ws:
        ready = ws.receive_json()
        assert ready["type"] == "relay.ready"
        assert isinstance(ready["peers"], list)
        ws.send_json({"type": "peers.list"})
        plist = ws.receive_json()
        assert plist["type"] == "relay.peers"
        assert any(p["node_id"] == nid_a and p["pubkey_b64"] == "pk_a" for p in plist["peers"])

    # LAN Beacon contains ZERO tokens/secrets
    lan = get_mesh_lan_discovery()
    beacon_b = lan.build_announcement(coord_b)
    assert b"opm1." not in beacon_b and b"token" not in beacon_b.lower()
    beacon_c = lan.build_announcement(coord_c)

    # Rejects spoofed source_ip != route host & rejects stale timestamp
    assert lan.process_beacon(beacon_b, "192.168.1.99", coord=coord_a) is None
    stale_doc = json.loads(beacon_c.decode("utf-8"))
    stale_doc["ts"] = 1000.0
    assert lan.process_beacon(json.dumps(stale_doc).encode("utf-8"), "192.168.1.77", coord=coord_a) is None

    # Valid beacons discover nearby unpaired Node C and HEAL paired Node B's changed DHCP IP route!
    rec_c = lan.process_beacon(beacon_c, "192.168.1.77", coord=coord_a)
    assert rec_c is not None and rec_c["paired"] is False and rec_c["route_healed"] is False
    rec_b = lan.process_beacon(beacon_b, "192.168.1.44", coord=coord_a)
    assert rec_b is not None and rec_b["paired"] is True and rec_b["route_healed"] is True

    healed_peer = st_a.get_peer(nid_b)
    assert healed_peer is not None
    assert healed_peer.active_route == "http://192.168.1.44:18200"
    assert healed_peer.status == "online"
    assert coord_a.transport_mode(nid_b) == "direct"

    # GET /api/mesh/discovery/lan exposes both nearby machines cleanly
    r_lan = client.get("/api/mesh/discovery/lan", headers=owner_hdr)
    assert r_lan.status_code == 200
    disc_ids = {d["node_id"] for d in r_lan.json()["discovered"]}
    assert {nid_b, nid_c} <= disc_ids

    # Revoked peer's beacons are ignored cleanly
    st_a.revoke_peer(nid_c, reason="untrusted")
    assert MeshLanDiscoveryService().process_beacon(beacon_c, "192.168.1.77", coord=coord_a) is None
    assert httpx.Response(200).status_code == 200
