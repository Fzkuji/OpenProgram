"""The mesh costs nothing until a computer is paired, runs from then on, and ends with the last one."""
from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import subprocess
import threading
import time

import pytest

from openprogram.host._platform import changes
from openprogram.operations.mesh import continuity, coordinator, lan_discovery, p2p_tcp, p2p_udp, transport, use
from openprogram.operations.worker import control_plane_daemons
from openprogram.state import mesh_state, mesh_use
from openprogram.state.paths import get_state_dir

PEER = {"mesh_id": "default", "display_name": "B", "routes": ["http://192.0.2.7:18100"]}


@pytest.fixture(autouse=True)
def own_home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    for name in ("OPENPROGRAM_DISABLE_P2P_AUTOSTART", "OPENPROGRAM_MESH_RELAY_URLS"):
        monkeypatch.delenv(name, raising=False)

    def reset():
        coordinator.reset_mesh_coordinator()
        mesh_state.reset_mesh_state_store()
        lan_discovery.reset_mesh_lan_discovery()
        continuity.reset_mesh_continuity_hub()
        use.not_asked()

    reset()
    yield
    reset()


@pytest.fixture
def network(monkeypatch):
    """What the mesh would do outside this process, counted."""
    did: dict[str, int] = {}

    def count(name, result=None):
        def did_it(*_args, **_kwargs):
            did[name] = did.get(name, 0) + 1
            return result
        return did_it

    async def probe(self, **_kwargs):
        count("stun")()
        raise OSError("no network in this test")

    # The port of its own keeps the beacons of the network this test runs in out.
    monkeypatch.setattr(lan_discovery, "_DEFAULT_LAN_DISCOVERY", lan_discovery.MeshLanDiscoveryService(port=0))
    monkeypatch.setattr(lan_discovery.MeshLanDiscoveryService, "announce_once", count("announcement", True))
    monkeypatch.setattr(p2p_udp.P2PUDPTransport, "probe_nat_on_socket", probe)
    monkeypatch.setattr(p2p_tcp.P2PTCPTransport, "probe_nat_on_socket", probe)
    def run(command, **_kwargs):
        # On Windows this computer's address is read from ``ipconfig``, which is not counted.
        name = "address" if command[0] == "ipconfig" else "process"
        return count(name, subprocess.CompletedProcess(command, 0, stdout="", stderr=""))()

    monkeypatch.setattr(continuity.subprocess, "run", run)
    return did


@contextlib.asynccontextmanager
async def worker(**settings):
    """The mesh's two parts of a Worker: the server's connections and the control plane's synchronisation."""
    daemons = control_plane_daemons.ControlPlaneDaemons(**settings)
    synchronised = threading.Event()
    held = transport.MeshTransport(synchronise=lambda running: (
        synchronised.set() if running else daemons.leave_mesh()))
    held.synchronised = synchronised
    transport.install(held)
    loop_task = asyncio.create_task(held.run())
    try:
        yield held, daemons
    finally:
        loop_task.cancel()
        await asyncio.gather(loop_task, return_exceptions=True)
        transport.install(None)
        await daemons._leave_mesh()
        await held.stop()


async def until(condition, seconds=5.0):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.01)


def database():
    return get_state_dir() / "agents" / "mesh_federation.db"


def test_a_computer_that_was_never_paired_does_nothing_of_the_mesh(network):
    now = [0.0]

    async def five_minutes():
        async with worker(clock=lambda: now[0]) as (held, daemons):
            await asyncio.sleep(0.05)
            for _ in range(30):
                assert await daemons._sync_mesh_if_due() == (0, 0, 0, 0, 0, [])
                now[0] += 10.0
            assert not held.running

    asyncio.run(five_minutes())
    assert network == {} and not database().exists()
    assert coordinator._DEFAULT_COORD is None or coordinator._DEFAULT_COORD.get_relay_rpc() is None


def test_a_pairing_opens_the_connections_and_the_last_revocation_closes_them(network):
    async def paired_and_revoked():
        async with worker() as (held, daemons):
            await asyncio.sleep(0.05)
            assert not held.running
            store = await asyncio.to_thread(mesh_state.get_mesh_state_store)
            await asyncio.to_thread(store.create_pairing_code, ttl_s=60)
            started = time.monotonic()
            await until(lambda: held.synchronised.is_set())
            assert time.monotonic() - started < 3.0  # The signal starts it, not the look every five minutes.
            channel = coordinator.get_mesh_coordinator().get_relay_rpc()
            udp, tcp = channel.get_p2p_transport(), channel.get_p2p_tcp_transport()
            assert udp.local_port > 0 and tcp.local_port > 0
            await asyncio.to_thread(store.upsert_peer, node_id="node-b", **PEER)
            synced = await daemons._sync_mesh_if_due()
            assert [e for e in synced[-1] if not e.startswith("mesh_sync(node-b):")] == []
            assert any(e.startswith("mesh_sync(node-b):") for e in synced[-1])
            assert network["announcement"] >= 1 and network["stun"] >= 1
            assert "process" not in network, "a synchronisation asks no helper process for the listening ports"

            await asyncio.to_thread(store.revoke_peer, "node-b")
            assert held.running, "the pairing that waits keeps the connections"
            await asyncio.to_thread(store._store.execute, "DELETE FROM mesh_pairings")
            await asyncio.to_thread(mesh_use.use_changed)
            await until(lambda: not held.running)
            await until(lambda: udp.local_port == 0 and tcp.local_port == 0)  # They close after that.
            assert coordinator.get_mesh_coordinator().get_relay_rpc() is None
            before = dict(network)
            daemons._last_mesh_sync = -1e9
            assert await daemons._sync_mesh_if_due() == (0, 0, 0, 0, 0, [])
            assert network == before

            await asyncio.to_thread(store.create_pairing_code, ttl_s=60)
            await until(lambda: held.running)
            assert coordinator.get_mesh_coordinator().get_relay_rpc() is not channel

    asyncio.run(paired_and_revoked())


def test_a_synchronisation_in_progress_opens_nothing_after_the_last_revocation(network, monkeypatch):
    """It asks every computer, which takes a while, and then sees to the local network's listener."""
    asking = asyncio.Event()

    async def slow(self, **_kwargs):
        asking.set()
        await asyncio.sleep(0.5)
        return {}

    async def revoked_meanwhile():
        monkeypatch.setattr(coordinator.MeshCoordinator, "sync_all_peers", slow)
        async with worker() as (held, daemons):
            store = await asyncio.to_thread(mesh_state.get_mesh_state_store)
            await asyncio.to_thread(store.upsert_peer, node_id="node-b", **PEER)
            await until(held.synchronised.is_set)
            daemons._loop = asyncio.get_running_loop()
            passing = asyncio.create_task(daemons._pass_over_mesh())
            await until(asking.is_set)
            await asyncio.to_thread(store.revoke_peer, "node-b")
            await until(lambda: not held.running)
            await asyncio.wait_for(passing, 5)
            await asyncio.sleep(0.6)
            assert not daemons._mesh_entered
            assert lan_discovery.get_mesh_lan_discovery()._transport is None
            assert coordinator.get_mesh_coordinator().get_relay_rpc() is None

    asyncio.run(revoked_meanwhile())


def test_a_database_that_cannot_be_read_for_a_moment_closes_nothing(network, monkeypatch):
    """Another process may hold it: the paired computers stay connected."""
    monkeypatch.setattr(transport, "RETRY_SECONDS", 0.05)
    refused = []

    def locked(_self):
        refused.append(1)
        raise sqlite3.OperationalError("database is locked")

    async def locked_for_a_moment():
        async with worker() as (held, _daemons):
            store = await asyncio.to_thread(mesh_state.get_mesh_state_store)
            await asyncio.to_thread(store.upsert_peer, node_id="node-b", **PEER)
            await until(held.synchronised.is_set)
            with monkeypatch.context() as patched:
                patched.setattr(mesh_state.MeshStateStore, "use", locked)
                mesh_use.use_changed()
                await until(lambda: len(refused) >= 3)  # It asks again soon, not in five minutes.
                assert held.running
                assert mesh_use.mesh_in_use(), "a request is told what the database said last"
            await asyncio.to_thread(store.revoke_peer, "node-b")
            await until(lambda: not held.running)

    asyncio.run(locked_for_a_moment())


def test_an_opening_that_is_cancelled_leaves_no_connection(network, monkeypatch):
    opening = asyncio.Event()

    async def never(_self, _coord):
        opening.set()
        await asyncio.Event().wait()

    async def cancelled():
        monkeypatch.setattr(lan_discovery.MeshLanDiscoveryService, "start", never)
        held = transport.MeshTransport()
        starting = asyncio.create_task(held.start())
        await until(opening.is_set)
        channel = coordinator.get_mesh_coordinator().get_relay_rpc()
        assert channel.get_p2p_transport().local_port > 0
        starting.cancel()
        await asyncio.gather(starting, return_exceptions=True)
        assert not held.running
        await held.stop()
        assert channel.get_p2p_transport().local_port == 0 and channel.get_p2p_tcp_transport().local_port == 0
        assert channel._task is None and coordinator.get_mesh_coordinator().get_relay_rpc() is None

    asyncio.run(cancelled())


def test_looking_for_computers_opens_the_connections_for_a_while(network, monkeypatch):
    monkeypatch.setattr(use, "ASKED_SECONDS", 1.0)

    async def look():
        async with worker() as (held, _daemons):
            await asyncio.sleep(0.05)
            assert await transport.open_for_pairing() is True
            assert held.running and await transport.open_for_pairing() is False
            await until(lambda: not held.running)

    asyncio.run(look())


def test_a_pairing_that_runs_out_ends_the_need():
    store = mesh_state.get_mesh_state_store()
    _code, expires_at = store.create_pairing_code(ttl_s=60)
    need = use.need()
    assert need.needed and need.until == pytest.approx(expires_at)
    assert not mesh_use.mesh_use().in_use(expires_at + 1)


@pytest.mark.parametrize("needed_by", ["setting", "environment", "relay"])
def test_what_else_keeps_the_mesh_running(needed_by, monkeypatch):
    assert not use.need().needed
    if needed_by == "setting":
        monkeypatch.setattr(use, "discoverable", lambda: True)
    elif needed_by == "environment":
        monkeypatch.setenv("OPENPROGRAM_MESH_RELAY_URLS", "wss://relay.example")
    else:
        mesh_state.get_mesh_state_store().upsert_relay_endpoint(relay_id="r", relay_url="wss://relay.example")
    assert use.need() == use.Need(True)


def test_the_setting_is_read_from_the_configuration():
    from openprogram.state.settings import set_setting

    assert not use.discoverable()
    set_setting("mesh.discoverable", True)
    assert use.discoverable()


def test_whether_the_mesh_is_in_use_is_read_without_opening_the_store():
    store = mesh_state.get_mesh_state_store()
    store.upsert_peer(node_id="node-b", **PEER)
    mesh_state.reset_mesh_state_store()
    assert mesh_use.mesh_use().peers == 1
    assert mesh_state._DEFAULT_STORE is None
    other = mesh_state.MeshStateStore()  # as another process: the kept answer stands until a fresh look
    other._store.execute("DELETE FROM mesh_peers")
    assert mesh_use.mesh_in_use() and not mesh_use.mesh_use(fresh=True).in_use()
    assert not mesh_use.mesh_in_use()


def test_a_database_of_an_older_version_answers_for_the_tables_it_has():
    mesh_state.get_mesh_state_store().upsert_peer(node_id="node-b", **PEER)
    mesh_state.reset_mesh_state_store()
    with contextlib.closing(sqlite3.connect(database())) as connection:
        connection.execute("DROP TABLE mesh_relay_endpoints")
        connection.execute("DROP TABLE mesh_compute_leases")
        connection.commit()
    assert mesh_use.mesh_use(fresh=True) == mesh_use.MeshUse(peers=1)
    assert mesh_state._DEFAULT_STORE is None


def test_the_store_signals_after_its_commit():
    seen = []
    store = mesh_state.get_mesh_state_store()
    unsubscribe = changes.subscribe(mesh_use.USE_TOPIC, lambda _keys: seen.append(mesh_use.mesh_use().peers))
    try:
        store.upsert_peer(node_id="node-b", **PEER)
        store.upsert_peer(node_id="node-b", **PEER)  # known already: nothing about the use changed
        store.apply_revocation(node_id="node-b", revoked_by_node_id="node-c", reason="", lamport_ts=5)
    finally:
        unsubscribe()
    assert seen == [1, 0]


def test_the_lists_of_a_computer_go_with_it_and_those_of_none_at_the_next_start():
    store = mesh_state.get_mesh_state_store()
    me = store.get_identity().node_id
    store.upsert_peer(node_id="node-b", **PEER)
    for owner in (me, "node-b", "a-linked-machine"):
        store.upsert_sessions(owner, [{"id": f"s-{owner}", "title": "t"}])
        store.upsert_projects(owner, [{"id": f"p-{owner}", "name": "n", "path": "/n"}])

    def owners(table):
        return {row["owner_node_id"] for row in store._store.fetchall(f"SELECT owner_node_id FROM {table}")}

    assert owners("mesh_sessions") == {me, "node-b", "a-linked-machine"}
    store._store.execute(mesh_state._SQL_V9.split(";")[0])
    store._store.execute(mesh_state._SQL_V9.split(";")[1])
    assert owners("mesh_sessions") == owners("mesh_projects") == {me, "node-b"}
    store.revoke_peer("node-b")
    assert owners("mesh_sessions") == owners("mesh_projects") == {me}


def test_a_lease_of_this_computer_still_runs_out(network):
    store = mesh_state.get_mesh_state_store()
    me = store.get_identity().node_id
    store.acquire_compute_lease(node_id=me, owner_node_id=me, job_id="job", ttl_s=1.0)
    assert not use.need().needed
    store._store.execute("UPDATE mesh_compute_leases SET expires_at = ?", (time.time() - 1,))
    mesh_use.forget()

    async def once():
        async with worker() as (_held, daemons):
            return await daemons._sync_mesh_if_due()

    assert asyncio.run(once())[2] == 1


def test_a_snapshot_is_sent_when_it_differs_and_counts_while_its_computer_is_connected(monkeypatch):
    store = mesh_state.get_mesh_state_store()
    store.upsert_peer(node_id="node-b", **PEER)
    hub = continuity.get_mesh_continuity_hub()
    first = hub.publish_runtime_snapshot("node-b", detected_runtimes={"os": "linux"})
    assert hub.publish_runtime_snapshot("node-b", detected_runtimes={"os": "linux"}) is first
    later = time.time() + 10_000
    monkeypatch.setattr(continuity.time, "time", lambda: later)
    assert [snap.node_id for snap in hub.list_runtime_snapshots()] == ["node-b"]
    store.set_peer_status("node-b", "offline")
    assert hub.list_runtime_snapshots() == []
    assert hub.publish_runtime_snapshot("node-b", detected_runtimes={"os": "macos"}) is not first


def test_listening_ports_of_a_windows_computer(monkeypatch):
    monkeypatch.setattr(continuity.sys, "platform", "win32")
    monkeypatch.setattr(continuity, "windows_listening_programs",
                        lambda: [(3000, "node"), (445, "System"), (5432, "postgres"), (3000, "node"), (5173, "bun")])
    assert continuity.collect_listening_ports() == [
        {"port": 3000, "label": "node", "protocol": "http"}, {"port": 5173, "label": "bun", "protocol": "http"}]

    def refused():
        raise OSError
    monkeypatch.setattr(continuity, "windows_listening_programs", refused)
    assert continuity.collect_listening_ports() == []


def test_listening_ports_are_collected_when_somebody_asks(monkeypatch):
    listing = ("COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
               "node 1 me 1u IPv4 0x1 0t0 TCP 127.0.0.1:3000 (LISTEN)\n"
               "node 1 me 2u IPv6 0x1 0t0 TCP [::1]:3000 (LISTEN)\n"
               "postgres 2 me 1u IPv4 0x1 0t0 TCP *:5432 (LISTEN)\n")
    monkeypatch.setattr(continuity.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(continuity.sys, "platform", "darwin")
    monkeypatch.setattr(continuity.subprocess, "run",
                        lambda *_a, **_k: subprocess.CompletedProcess([], 1, stdout=listing, stderr=""))
    coord = coordinator.get_mesh_coordinator()
    store = coord.store()
    store.upsert_peer(node_id="node-b", **PEER)
    store.upsert_peer(node_id="node-c", **PEER)

    async def answer(peer, path, _body, *, visited):
        assert path == "/api/mesh/continuity/ports" and visited == ()
        if peer.node_id == "node-c":
            raise ConnectionError
        return {"ports": [{"port": 8080, "label": "vite", "protocol": "http"}, "nonsense"]}

    monkeypatch.setattr(coord, "_post_to_peer_or_relay", answer)
    from openprogram.operations.mesh.port_tunnel import discover_dev_ports

    rows = asyncio.run(discover_dev_ports(coord))
    assert [(row["node_id"], row["is_local"], row["port"], row["label"]) for row in rows] == [
        ("node-b", False, 8080, "vite"), (store.get_identity().node_id, True, 3000, "node")]


def test_a_computer_not_heard_of_before_is_answered_once(network):
    coord = coordinator.get_mesh_coordinator()
    other = coordinator.MeshCoordinator(store=mesh_state.MeshStateStore(get_state_dir() / "other.db"))
    other.local_routes = lambda: ["http://192.168.4.7:18100"]
    service = lan_discovery.MeshLanDiscoveryService(port=0)
    beacon = service.build_announcement(other)
    assert service.heard(beacon, "192.168.4.7", coord=coord)["node_id"] == other.store().get_identity().node_id
    service.heard(beacon, "192.168.4.7", coord=coord)
    assert network == {"announcement": 1}
