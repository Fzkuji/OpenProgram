"""Focused tests for passage unreachable circuit breaker and probe route connect timeouts."""
from __future__ import annotations

import asyncio
import json

import httpx

from openprogram.interfaces.server.remote_machines import passage


def _scope(path: str, method: str = "GET", token: str = "owner-tok") -> dict:
    return {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [(b"authorization", f"Bearer {token}".encode("latin-1"))],
    }


def _run_passage(scope: dict) -> tuple[int, dict]:
    messages: list[dict] = []

    async def receive():
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(msg):
        messages.append(msg)

    asyncio.run(passage.passage(scope, receive, send))
    status = next(m["status"] for m in messages if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return status, json.loads(body.decode("utf-8"))


def test_unreachable_circuit_breaker_trips_and_clears(monkeypatch) -> None:
    monkeypatch.setattr(passage, "_unreachable_strikes", {})
    monkeypatch.setattr(passage, "_unreachable_until", {})
    monkeypatch.setattr(passage, "_clients", {})
    monkeypatch.setattr(passage, "_paired", lambda _mid: (["https://omen.example.ts.net"], "opd1.tok"))
    monkeypatch.setattr(
        "openprogram.interfaces.server.rbac.limited_access",
        lambda _scope: False,
    )

    attempts: list[float | None] = []

    def failing_trusted(route: str, token: str, *, timeout: float | None = None) -> bool:
        attempts.append(timeout)
        raise httpx.ConnectTimeout("timed out")

    monkeypatch.setattr(passage, "_trusted", failing_trusted)

    # First two probe requests fail with tight 3.0s timeout and trip the circuit breaker.
    assert _run_passage(_scope("/via/omen/api/auth/session")) == (503, {"error": "machine_unreachable"})
    assert _run_passage(_scope("/via/omen/api/auth/session")) == (503, {"error": "machine_unreachable"})
    assert attempts == [passage.PROBE_CONNECT_TIMEOUT_SECONDS, passage.PROBE_CONNECT_TIMEOUT_SECONDS]
    assert passage.PROBE_CONNECT_TIMEOUT_SECONDS == 3.0

    # Third request fast-fails with 503 without attempting any network call.
    assert _run_passage(_scope("/via/omen/api/auth/session")) == (503, {"error": "machine_unreachable"})
    assert len(attempts) == 2

    # Clearing unreachable (as links.py does on reconnect) re-enables immediately.
    passage.clear_unreachable("omen")
    assert _run_passage(_scope("/via/omen/api/auth/session")) == (503, {"error": "machine_unreachable"})
    assert len(attempts) == 3


def test_unreachable_circuit_breaker_expires_after_ttl(monkeypatch) -> None:
    monkeypatch.setattr(passage, "_unreachable_strikes", {})
    monkeypatch.setattr(passage, "_unreachable_until", {})
    base = 100.0
    passage._note_unreachable("omen", "https://omen.example.ts.net", now=base)
    assert not passage._is_unreachable("omen", "https://omen.example.ts.net", now=base)
    passage._note_unreachable("omen", "https://omen.example.ts.net", now=base + 1.0)
    assert passage._is_unreachable("omen", "https://omen.example.ts.net", now=base + 2.0)
    assert not passage._is_unreachable(
        "omen",
        "https://omen.example.ts.net",
        now=base + 1.0 + passage.UNREACHABLE_COOLDOWN_SECONDS + 0.1,
    )


def test_probe_route_uses_tight_connect_timeout_on_client_request(monkeypatch) -> None:
    monkeypatch.setattr(passage, "_unreachable_strikes", {})
    monkeypatch.setattr(passage, "_unreachable_until", {})
    monkeypatch.setattr(passage, "_clients", {})
    monkeypatch.setattr(passage, "_paired", lambda _mid: (["https://omen.example.ts.net"], "opd1.tok"))
    monkeypatch.setattr("openprogram.interfaces.server.rbac.limited_access", lambda _scope: False)
    monkeypatch.setattr(passage, "_trusted", lambda route, token, *, timeout=None: True)

    seen_timeouts: list[dict] = []

    class FakeClient:
        async def send(self, request, stream=True):
            seen_timeouts.append(request.extensions.get("timeout"))
            raise httpx.ConnectError("refused")

        async def aclose(self):
            pass

    monkeypatch.setattr(passage, "_client", _fake_client_cm(FakeClient()))
    assert _run_passage(_scope("/via/omen/api/auth/session")) == (503, {"error": "machine_unreachable"})
    assert seen_timeouts and seen_timeouts[0]["connect"] == 3.0


def _fake_client_cm(client):
    import contextlib

    @contextlib.asynccontextmanager
    async def cm(_httpx, _route):
        yield client

    return cm
