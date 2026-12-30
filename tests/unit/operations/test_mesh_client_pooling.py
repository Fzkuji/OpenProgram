"""Unit tests for MeshExecutionBackend HTTP client LRU pooling and shared route-racing executor."""
from __future__ import annotations

import httpx
import pytest

from openprogram.host.backend import mesh as mesh_mod
from openprogram.host.backend.mesh import MeshExecutionBackend, close_mesh_http_clients


@pytest.fixture(autouse=True)
def _clean_mesh_pool():
    close_mesh_http_clients(wait=True)
    with mesh_mod._ROUTE_HEALTH_LOCK:
        mesh_mod._ROUTE_HEALTH.clear()
    yield
    close_mesh_http_clients(wait=True)
    with mesh_mod._ROUTE_HEALTH_LOCK:
        mesh_mod._ROUTE_HEALTH.clear()


class _FakeHttpClient:
    def __init__(self, route: str, log: list[dict]) -> None:
        self.route = route
        self.log = log
        self.is_closed = False
        self.close_calls = 0
        self.requests: list[dict] = []

    def request(self, method: str, path: str, *, json=None, headers=None, timeout=None):
        if self.is_closed:
            raise RuntimeError("Cannot send a request, as the client has been closed.")
        entry = {
            "route": self.route,
            "method": method,
            "path": path,
            "json": json,
            "headers": dict(headers or {}),
            "timeout": timeout,
        }
        self.requests.append(entry)
        self.log.append(entry)
        return httpx.Response(200, json={"ok": True, "route": self.route})

    def close(self) -> None:
        self.is_closed = True
        self.close_calls += 1


def test_mesh_http_clients_are_reused_per_route_and_token_with_per_request_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[_FakeHttpClient] = []
    requests: list[dict] = []

    def _factory(route: str) -> _FakeHttpClient:
        c = _FakeHttpClient(route, requests)
        created.append(c)
        return c

    monkeypatch.setattr(mesh_mod, "_make_pooled_mesh_client", _factory)

    backend = MeshExecutionBackend(
        "node-a",
        "proj",
        route="https://198.51.100.10:18100",
        token="tok-alpha",
    )
    status1, _ = backend._request_json("POST", "/api/mesh/ping", {"n": 1}, timeout_s=5.0)
    status2, _ = backend._request_json("POST", "/api/mesh/ping", {"n": 2}, timeout_s=45.0)

    # Second call reuses the exact same pooled client even with a different timeout.
    assert status1 == 200 and status2 == 200
    assert len(created) == 1
    assert len(requests) == 2
    assert requests[0]["timeout"] == 5.0
    assert requests[1]["timeout"] == 45.0
    assert requests[0]["headers"]["Authorization"] == "Bearer tok-alpha"
    assert requests[0]["headers"]["X-Mesh-Idempotency-Key"] != requests[1]["headers"]["X-Mesh-Idempotency-Key"]

    # A separate backend instance for the same (route, token) shares the pool entry.
    backend_same = MeshExecutionBackend(
        "node-a",
        "proj",
        route="https://198.51.100.10:18100",
        token="tok-alpha",
    )
    backend_same._request_json("GET", "/api/mesh/status")
    assert len(created) == 1

    # Rotating token allocates a separate pooled client.
    backend_rotated = MeshExecutionBackend(
        "node-a",
        "proj",
        route="https://198.51.100.10:18100",
        token="tok-beta",
    )
    backend_rotated._request_json("GET", "/api/mesh/status")
    assert len(created) == 2


def test_mesh_http_client_pool_lru_eviction_and_shutdown_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[_FakeHttpClient] = []
    requests: list[dict] = []

    def _factory(route: str) -> _FakeHttpClient:
        c = _FakeHttpClient(route, requests)
        created.append(c)
        return c

    monkeypatch.setattr(mesh_mod, "_make_pooled_mesh_client", _factory)
    monkeypatch.setattr(mesh_mod, "_MAX_POOLED_CLIENTS", 2)

    r1 = "https://198.51.100.1:18100"
    r2 = "https://198.51.100.2:18100"
    r3 = "https://198.51.100.3:18100"

    MeshExecutionBackend("n1", route=r1, token="t")._request_json("GET", "/a")
    MeshExecutionBackend("n2", route=r2, token="t")._request_json("GET", "/b")
    # Touch r1 so r2 becomes the least-recently-used entry.
    MeshExecutionBackend("n1", route=r1, token="t")._request_json("GET", "/a2")
    assert len(created) == 2
    assert all(not c.is_closed for c in created)

    # Inserting r3 evicts and closes r2 (index 1), keeping r1 and r3 open.
    MeshExecutionBackend("n3", route=r3, token="t")._request_json("GET", "/c")
    assert len(created) == 3
    assert created[0].is_closed is False
    assert created[1].is_closed is True
    assert created[2].is_closed is False

    # Explicit shutdown closes remaining pooled clients.
    close_mesh_http_clients(wait=True)
    assert created[0].is_closed is True
    assert created[2].is_closed is True
    assert len(mesh_mod._POOLED_CLIENTS) == 0


def test_mesh_injected_transport_bypasses_client_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    def _must_not_pool(route: str):
        raise AssertionError(f"pool factory should not be called when transport is injected ({route})")

    monkeypatch.setattr(mesh_mod, "_make_pooled_mesh_client", _must_not_pool)
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"echo": req.url.path}))
    backend = MeshExecutionBackend(
        "node-mock",
        route="https://198.51.100.99:18100",
        token="tok",
        transport=transport,
    )
    status, data = backend._request_json("GET", "/api/mesh/ping")
    assert status == 200
    assert data == {"echo": "/api/mesh/ping"}
    assert len(mesh_mod._POOLED_CLIENTS) == 0


def test_mesh_route_race_reuses_single_shared_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[_FakeHttpClient] = []
    requests: list[dict] = []

    def _factory(route: str) -> _FakeHttpClient:
        c = _FakeHttpClient(route, requests)
        created.append(c)
        return c

    monkeypatch.setattr(mesh_mod, "_make_pooled_mesh_client", _factory)

    # Provide both a direct route and a relay hook so len(attempts) == 2 triggers Happy-Eyeballs race.
    backend = MeshExecutionBackend(
        "node-race",
        route="https://198.51.100.20:18100",
        token="tok",
        rpc_fallback=lambda *_a: (200, {"via": "relay"}),
    )
    assert mesh_mod._RACE_EXECUTOR is None
    status1, _ = backend._request_json("GET", "/api/mesh/r1")
    first_pool = mesh_mod._RACE_EXECUTOR
    assert status1 == 200 and first_pool is not None

    status2, _ = backend._request_json("GET", "/api/mesh/r2")
    assert status2 == 200
    assert mesh_mod._RACE_EXECUTOR is first_pool
    assert getattr(first_pool, "_shutdown", False) is False

    close_mesh_http_clients(wait=True)
    assert mesh_mod._RACE_EXECUTOR is None
    assert getattr(first_pool, "_shutdown", False) is True


def test_mesh_lru_eviction_and_shutdown_wait_for_in_flight_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[_FakeHttpClient] = []
    requests: list[dict] = []
    observed: list[str] = []

    r1 = "https://198.51.100.31:18100"
    r2 = "https://198.51.100.32:18100"

    class _ReenteringClient(_FakeHttpClient):
        def request(self, method: str, path: str, *, json=None, headers=None, timeout=None):
            if path == "/api/mesh/outer":
                # A second concurrent lease on the same pooled client raises in_use to 2.
                inner_status, _ = MeshExecutionBackend("n1", route=r1, token="t")._request_json(
                    "POST", "/api/mesh/inner"
                )
                assert inner_status == 200
                # Inner lease exited (in_use dropped 2 -> 1), outer lease still active: must stay open.
                assert self.is_closed is False
                assert self.close_calls == 0
                observed.append("outer_after_inner")
            elif path == "/api/mesh/inner":
                # Evict r1 by issuing a request on r2 while r1 has two active leases.
                status2, _ = MeshExecutionBackend("n2", route=r2, token="t")._request_json(
                    "GET", "/api/mesh/fast"
                )
                assert status2 == 200
                assert len(created) == 2
                # r1 was evicted while in_use == 2: must stay open.
                assert self.is_closed is False
                assert self.close_calls == 0
                # Explicit shutdown closes idle r2 immediately, still leaves active r1 open.
                close_mesh_http_clients(wait=True)
                assert created[1].is_closed is True
                assert self.is_closed is False
                observed.append("inner_after_evict_and_shutdown")
            return super().request(method, path, json=json, headers=headers, timeout=timeout)

    def _factory(route: str) -> _ReenteringClient:
        c = _ReenteringClient(route, requests)
        created.append(c)
        return c

    monkeypatch.setattr(mesh_mod, "_make_pooled_mesh_client", _factory)
    monkeypatch.setattr(mesh_mod, "_MAX_POOLED_CLIENTS", 1)

    status, data = MeshExecutionBackend("n1", route=r1, token="t")._request_json("POST", "/api/mesh/outer")
    assert status == 200
    assert data == {"ok": True, "route": r1}
    assert observed == ["inner_after_evict_and_shutdown", "outer_after_inner"]
    assert len(created) == 2
    # Final outer lease exited -> retired r1 client closed exactly once.
    assert created[0].is_closed is True
    assert created[0].close_calls == 1
    assert created[1].is_closed is True
    assert created[1].close_calls == 1


def test_mesh_single_client_helper_disables_redirects_for_both_modes() -> None:
    pooled = mesh_mod._build_mesh_http_client("https://198.51.100.40:18100")
    try:
        assert pooled.follow_redirects is False
    finally:
        pooled.close()

    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True}))
    borrowed = mesh_mod._build_mesh_http_client(
        "https://198.51.100.40:18100",
        transport=transport,
        headers={"Authorization": "Bearer tok"},
        timeout=5.0,
    )
    try:
        assert borrowed.follow_redirects is False
        resp = borrowed.get("/ping")
        assert resp.status_code == 200
    finally:
        borrowed.close()
