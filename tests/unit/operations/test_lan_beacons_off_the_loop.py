"""A beacon is recorded beside the event loop, and a flood of them is dropped."""
import threading

import pytest

from openprogram.operations.mesh import lan_discovery


class _Service:
    def __init__(self):
        self.go = threading.Event()
        self.recorded = []
        self.done = threading.Semaphore(0)

    def process_beacon(self, data, source_ip, *, coord):
        self.go.wait(5)
        self.recorded.append((threading.current_thread().name, data, source_ip))
        self.done.release()
        if data == b"bad":
            raise ValueError("not a beacon")


@pytest.fixture
def service():
    return _Service()


@pytest.fixture
def protocol(service):
    listener = lan_discovery._LanBeaconProtocol(service, coord=None)
    yield listener
    service.go.set()
    listener.connection_lost(None)


def test_a_beacon_does_not_wait_for_its_record(protocol, service):
    protocol.datagram_received(b"beacon", ("192.0.2.1", 1))
    assert service.recorded == []  # Returned while the record still waits.
    service.go.set()
    assert service.done.acquire(timeout=5)
    (thread, data, source), = service.recorded
    assert thread.startswith("lan-beacons") and (data, source) == (b"beacon", "192.0.2.1")


def test_a_flood_is_dropped_and_room_is_given_back(protocol, service):
    for _ in range(200):
        protocol.datagram_received(b"bad", ("192.0.2.1", 1))
    service.go.set()
    protocol._worker.submit(lambda: None).result(timeout=5)
    assert len(service.recorded) == lan_discovery._MAX_WAITING_BEACONS
    protocol.datagram_received(b"next", ("192.0.2.1", 1))
    protocol._worker.submit(lambda: None).result(timeout=5)
    assert service.recorded[-1][1] == b"next"


def test_a_beacon_after_the_listener_closed_is_ignored(protocol, service):
    protocol.connection_lost(None)
    protocol.datagram_received(b"late", ("192.0.2.1", 1))
    assert service.recorded == []
