"""Two event loops use one mesh transport: the Worker's server and its control-plane daemon."""
from __future__ import annotations

import asyncio
import contextlib
import socket
import struct
import threading
from types import SimpleNamespace

import pytest

from openprogram.operations.mesh import p2p_nat, p2p_tcp, p2p_udp


@pytest.fixture
def server_loop():
    """A running event loop in a thread of its own; ``call`` awaits a coroutine there."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield SimpleNamespace(
        loop=loop, thread=thread,
        call=lambda coroutine: asyncio.run_coroutine_threadsafe(coroutine, loop).result(30))
    loop.call_soon_threadsafe(loop.stop)
    thread.join(10)
    loop.close()


@pytest.fixture
def stun():
    """A loopback STUN server that says every sender comes from 203.0.113.9."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))

    def serve() -> None:
        with contextlib.suppress(OSError):
            while True:
                packet, sender = sock.recvfrom(2048)
                if not packet:
                    return
                cookie = struct.unpack("!I", packet[4:8])[0]
                address = struct.unpack("!I", socket.inet_aton("203.0.113.9"))[0] ^ cookie
                attribute = struct.pack("!HHBBHI", 0x0020, 8, 0, 1, sender[1] ^ (cookie >> 16), address)
                sock.sendto(struct.pack("!HHI12s", 0x0101, len(attribute), cookie, packet[8:20]) + attribute, sender)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield sock.getsockname()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as end:
        end.sendto(b"", sock.getsockname())
    thread.join(10)
    sock.close()


@pytest.fixture(autouse=True)
def without_a_network(monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_P2P_DISABLE_UPNP", "1")
    monkeypatch.setenv("OPENPROGRAM_DISABLE_P2P_UPNP", "1")
    monkeypatch.setattr(p2p_nat, "discover_lan_ipv4", lambda *a, **k: "127.0.0.1")
    monkeypatch.setattr(p2p_nat, "discover_global_ipv6_addresses", lambda *a, **k: ())


def test_a_probe_from_another_loop_sends_on_the_transports_own(server_loop, stun) -> None:
    udp = p2p_udp.P2PUDPTransport(SimpleNamespace(node_id="a", mesh_id="m"), enable_ipv6=False)
    port = server_loop.call(udp.start(host="127.0.0.1"))
    transport, senders = udp._transport4, []

    class Watched:
        is_closing = staticmethod(transport.is_closing)
        close = staticmethod(transport.close)

        @staticmethod
        def sendto(data, address):
            senders.append(threading.current_thread())
            transport.sendto(data, address)

    udp._transport4 = Watched()
    try:
        for _ in range(3):
            profile = asyncio.run(udp.probe_nat_on_socket(stun_servers=[stun], timeout_s=5.0))
            assert (profile.mapped_ip, profile.mapped_port) == ("203.0.113.9", port)
        assert set(senders) == {server_loop.thread}
        assert udp.local_port == port and not transport.is_closing()
    finally:
        server_loop.call(udp.stop())


def test_a_start_from_another_loop_keeps_the_open_socket_and_its_peers(server_loop) -> None:
    udp = p2p_udp.P2PUDPTransport(SimpleNamespace(node_id="a", mesh_id="m"), enable_ipv6=False)
    port = server_loop.call(udp.start(host="127.0.0.1"))
    transport = udp._transport4
    try:
        udp._direct_peers["b"] = SimpleNamespace(node_id="b", addr=("127.0.0.1", 9))
        assert asyncio.run(udp.start(host="127.0.0.1")) == port
        assert udp._transport4 is transport and not transport.is_closing()
        assert udp.has_direct_peer("b") and udp._loop is server_loop.loop
    finally:
        server_loop.call(udp.stop())


def test_two_loops_that_start_a_transport_at_once_share_its_socket(server_loop, monkeypatch) -> None:
    udp = p2p_udp.P2PUDPTransport(SimpleNamespace(node_id="a", mesh_id="m"), enable_ipv6=False)
    lock_of, ports = udp._get_start_lock, []

    def started_first_by_the_server(loop):
        if loop is not server_loop.loop and not ports:
            ports.append(server_loop.call(udp.start(host="127.0.0.1")))
        return lock_of(loop)

    monkeypatch.setattr(udp, "_get_start_lock", started_first_by_the_server)
    try:
        assert [asyncio.run(udp.start(host="127.0.0.1"))] == ports
        assert udp._loop is server_loop.loop and udp.local_port == ports[0]
    finally:
        server_loop.call(udp.stop())


def test_a_transport_is_bound_again_once_its_loop_has_ended(server_loop) -> None:
    udp = p2p_udp.P2PUDPTransport(SimpleNamespace(node_id="a", mesh_id="m"), enable_ipv6=False)
    asyncio.run(udp.start(host="127.0.0.1"))
    port = server_loop.call(udp.start(host="127.0.0.1"))
    try:
        assert port > 0 and udp.local_port == port and udp._loop is server_loop.loop
        assert not udp._transport4.is_closing()
    finally:
        server_loop.call(udp.stop())


def test_a_closed_socket_counts_as_unbound_and_is_bound_again(server_loop, stun) -> None:
    udp = p2p_udp.P2PUDPTransport(SimpleNamespace(node_id="a", mesh_id="m"), enable_ipv6=False)
    server_loop.call(udp.start(host="127.0.0.1"))
    try:
        server_loop.loop.call_soon_threadsafe(udp._transport4.abort)
        server_loop.call(asyncio.sleep(0.05))
        assert (udp.local_port, udp.local_ipv4_port) == (0, 0)
        port = server_loop.call(udp.start(host="127.0.0.1"))
        assert port > 0 and udp.local_port == port
        profile = asyncio.run(udp.probe_nat_on_socket(stun_servers=[stun], timeout_s=5.0))
        assert profile.mapped_port == port
    finally:
        server_loop.call(udp.stop())


def test_a_peer_connection_is_written_on_the_loop_that_serves_it(server_loop, monkeypatch) -> None:
    monkeypatch.setattr(p2p_tcp, "discover_lan_ipv4", lambda *a, **k: "")
    tcp = p2p_tcp.P2PTCPTransport(SimpleNamespace(
        node_id="a", mesh_id="m", store=lambda: SimpleNamespace(is_revoked=lambda _node: False)), use_tls=False)
    server_loop.call(tcp.start(host="127.0.0.1"))
    used = []

    async def dial(self, *_args, **_options):
        used.append(threading.current_thread())

    monkeypatch.setattr(tcp, "dial_peer", dial.__get__(tcp))
    try:
        assert asyncio.run(tcp.send_envelope({"to_node_id": "b"})) is False
        assert used == [server_loop.thread]
    finally:
        asyncio.run(tcp.stop())
    assert tcp.local_port == 0
