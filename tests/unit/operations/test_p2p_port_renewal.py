"""The keepalive loop goes on after it renewed the router's port mapping."""
from __future__ import annotations

import asyncio
import time

import pytest

from openprogram.operations.mesh import p2p_nat
from openprogram.operations.mesh.p2p_udp import P2PUDPTransport
from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel
from openprogram.operations.mesh.relay_tunnel import MeshRelayBroker
from openprogram.state.mesh_state import MeshStateStore


@pytest.fixture
def transport(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENPROGRAM_P2P_DISABLE_UPNP", raising=False)
    store = MeshStateStore(db_path=tmp_path / "mesh.db")
    node = store.update_identity(display_name="Mac", mesh_id="mesh-renew").node_id
    channel = MeshRelayRpcChannel(node_id=node, mesh_id="mesh-renew", broker=MeshRelayBroker(), store=store)
    p2p = P2PUDPTransport(channel)
    p2p._port4 = 40000
    p2p._last_nat_renewal_at = time.monotonic() - 10_000
    p2p._last_nat_profile = p2p_nat.NatProfile(
        local_port=40000, lan_ipv4="192.168.10.50", upnp_external_ip="203.0.113.7", upnp_external_port=40000,
    )
    return p2p


def test_a_renewed_mapping_is_kept_and_told_to_the_peers(transport, monkeypatch):
    async def renewed(*_args, **_kwargs):
        return {"ok": True, "external_port": 41000, "external_ip": ""}

    told = []

    async def notify(profile, **_kwargs):
        told.append((profile.upnp_external_ip, profile.upnp_external_port))

    monkeypatch.setattr(p2p_nat, "renew_port_mapping_async", renewed)
    monkeypatch.setattr(transport, "notify_endpoint_change", notify)

    asyncio.run(transport._maybe_renew_nat_mapping())

    assert told == [("203.0.113.7", 41000)]
    assert transport._last_nat_profile.upnp_external_port == 41000


def test_a_failed_renewal_does_not_end_the_keepalive(transport, monkeypatch):
    rounds = []

    async def unchanged():
        rounds.append(None)
        return False

    async def fail():
        raise RuntimeError("no router")

    monkeypatch.setattr(transport, "_keepalive_interval_s", 0)
    monkeypatch.setattr(transport, "check_network_roam", unchanged)
    monkeypatch.setattr(transport, "_maybe_renew_nat_mapping", fail)

    async def run():
        keepalive = asyncio.create_task(transport._keepalive_loop())
        for _ in range(100):
            await asyncio.sleep(0)
        ended = keepalive.done()
        keepalive.cancel()
        await asyncio.gather(keepalive, return_exceptions=True)
        return ended

    assert asyncio.run(run()) is False
    assert len(rounds) >= 3
