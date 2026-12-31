"""Firewall and MCP routes wait for their stores in threads.

Every request runs under ``tests/support/loop_guard.py`` without a baseline,
with each store opened anew by the first request that needs it.
"""
from __future__ import annotations

import asyncio
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.interfaces.server.routes.catalog import mcp
from openprogram.interfaces.server.routes.identity import security
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.state import paths
from openprogram.state.audit_chain import reset_audit_chain_store
from openprogram.state.safeguards.mcp_supply_chain import reset_mcp_supply_chain_store
from openprogram.state.safeguards.taint_ledger import reset_taint_ledger
from tests.support import loop_guard

OWNER = owner_authority("owner/install/0123456789abcdef")
_RESETS = (reset_taint_ledger, reset_mcp_supply_chain_store, reset_audit_chain_store)


@pytest.fixture
def call(tmp_path, monkeypatch):
    """``call(method, path, body)`` answers the owner with (status, JSON)."""
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    for reset in _RESETS:
        reset()
    routes = FastAPI()
    mcp.register(routes)
    routes.include_router(security.router)

    async def app(scope, receive, send):
        if scope["type"] == "http":
            scope["state"] = {"authority": OWNER}
        await routes(scope, receive, send)

    with TestClient(app) as client:
        def ask(method: str, path: str, body=None):
            answer = client.request(method, path, json=body)
            return answer.status_code, answer.json()

        ask.app = app
        yield ask
    for reset in _RESETS:
        reset()


def test_no_route_waits_for_a_store_on_the_loop(call):
    with loop_guard.watching() as reached:
        assert call("GET", "/api/security/taint/sessions")[0] == 200
        assert call("GET", "/api/security/taint/sessions/none")[0] == 404
        assert call("PUT", "/api/security/taint/policy", {})[0] == 200
        assert call("GET", "/api/security/taint/policy")[0] == 200
        assert call("GET", "/api/mcp/pins")[0] == 200
        assert call("PUT", "/api/mcp/pins/policy", {"mode": "tofu"})[0] == 200
        assert call("POST", "/api/mcp/pins/server/tool/approve", {})[0] == 404

        assert call("PUT", "/api/mcp/roots", {"roots": ["file:///tmp/a"]})[1]["roots"]
        server = {"name": "s", "type": "local", "command": ["none"], "enabled": False}
        assert call("POST", "/api/mcp/servers", server)[0] == 201
        assert call("POST", "/api/mcp/servers", server)[0] == 409
        assert call("PATCH", "/api/mcp/servers/s", {"timeout_seconds": 5})[0] == 200
        assert call("GET", "/api/mcp/catalog/diff")[0] == 200
        assert call("POST", "/api/mcp/servers/s/auth/clear")[0] == 200
        assert call("POST", "/api/mcp/apps/resource", {"session_id": "none", "server": "s", "uri": "ui://a"})[0] == 404
        assert call("DELETE", "/api/mcp/servers/s")[0] == 200
    assert not (found := loop_guard.waits(reached)), "\n".join(map(str, found))


def test_two_servers_added_at_once_are_both_saved(call, monkeypatch):
    """The loop ran one read and write after the other; in threads they overlap."""
    load = mcp.load_configs_with_revision

    def slow_load(**named):
        loaded = load(**named)
        time.sleep(0.05)
        return loaded

    async def started(cfg, **_named):
        return {"name": cfg.name}

    monkeypatch.setattr(mcp, "load_configs_with_revision", slow_load)
    monkeypatch.setattr(mcp, "add_server", started)

    async def both():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(call.app), base_url="http://test") as client:
            return await asyncio.gather(*(client.post("/api/mcp/servers", json={
                "name": name, "type": "local", "command": ["none"]}) for name in ("a", "b", "c")))

    assert [answer.status_code for answer in asyncio.run(both())] == [201] * 3
    assert {cfg.name for cfg in load(include_disabled=True)[0]} == {"a", "b", "c"}


def test_nothing_comes_between_a_servers_file_and_its_start(call, monkeypatch):
    """With an import between them, a deletion found nothing to stop, and the deleted server was started."""
    from openprogram.extensions.mcp import registry

    with pytest.raises(StopIteration) as answered:
        mcp._loaded_registry().send(None)  # a loaded module is answered without giving up the loop
    assert answered.value.value is registry

    order = []
    load, change = mcp._loaded_registry, mcp._change_config

    async def loading():
        order.append("registry")
        return await load()

    monkeypatch.setattr(mcp, "_loaded_registry", loading)
    monkeypatch.setattr(mcp, "_change_config", lambda made: order.append("file") or change(made))
    server = {"name": "s", "type": "local", "command": ["none"], "enabled": False}
    assert call("POST", "/api/mcp/servers", server)[0] == 201
    assert order[:2] == ["registry", "file"]
    order.clear()
    assert call("DELETE", "/api/mcp/servers/s")[0] == 200
    assert order[:2] == ["registry", "file"]
    assert registry.get_client("s") is None


@pytest.mark.parametrize("other", ["roots", "patch"])
def test_a_server_is_added_while_another_request_changes_the_file(call, monkeypatch, other):
    """The other request wrote between the read and the write, and the addition was refused as a conflict."""
    server = {"type": "local", "command": ["none"], "enabled": False}
    assert call("POST", "/api/mcp/servers", {"name": "old", **server})[0] == 201
    load, reading = mcp.load_configs_with_revision, []

    def slow_load(**named):
        loaded = load(**named)
        if mcp._config_change.locked() and not reading:
            reading.append(True)
            time.sleep(0.3)
        return loaded

    monkeypatch.setattr(mcp, "load_configs_with_revision", slow_load)

    async def both():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(call.app), base_url="http://test") as client:
            added = asyncio.create_task(client.post("/api/mcp/servers", json={"name": "new", **server}))
            while not reading:
                await asyncio.sleep(0.001)
            if other == "roots":
                await client.put("/api/mcp/roots", json={"roots": ["file:///tmp/a"]})
            else:
                await client.patch("/api/mcp/servers/old", json={"timeout_seconds": 5})
            return (await added).status_code

    assert asyncio.run(both()) == 201
    assert "new" in {cfg.name for cfg in load(include_disabled=True)[0]}
