"""An edit of a server sends back what the page shows: hidden parts of an
address stand for the stored ones, and a call limit is a number of seconds."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.extensions.mcp.config import MCPServerConfig, load_configs, save_configs
from openprogram.interfaces.server.routes.catalog import mcp

ADDRESS = "https://mcp.example/mcp?token=address-secret-value"


@pytest.fixture
def routes(tmp_path, monkeypatch):
    from openprogram.state import paths

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path)
    save_configs([
        MCPServerConfig(name="remote", type="http", url=ADDRESS, headers={"X-Key": "header-secret-value"}),
        MCPServerConfig(name="local", command=["true"])])

    async def restart(name, new_cfg=None):
        return {"name": name}

    registry = SimpleNamespace(server_detail=lambda name: {"name": name}, server_status=lambda: [])

    async def loaded():
        return registry

    monkeypatch.setattr(mcp, "restart_server", restart)
    monkeypatch.setattr(mcp, "_loaded_registry", loaded)
    app = FastAPI()
    mcp.register(app)
    yield SimpleNamespace(
        http=TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1)),
        stored=lambda name="remote": next(c for c in load_configs(include_disabled=True) if c.name == name))


def _patch(routes, name="remote", **body):
    return routes.http.patch(f"/api/mcp/servers/{name}", json=body)


def test_an_address_sent_back_as_shown_is_the_stored_one(routes):
    from openprogram.extensions.mcp.disclosure import shown_address

    shown = shown_address(ADDRESS)
    assert shown != ADDRESS
    assert _patch(routes, url=shown, timeout_seconds=40).status_code == 200
    assert routes.stored().url == ADDRESS and routes.stored().timeout_seconds == 40

    changed = _patch(routes, url=shown.replace("/mcp?", "/v2?"))
    assert changed.status_code == 400 and "whole address" in changed.text
    assert routes.stored().url == ADDRESS
    assert _patch(routes, url="https://new.example/mcp").status_code == 200
    assert routes.stored().url == "https://new.example/mcp"
    assert _patch(routes, name="local", url="https://new.example/mcp").status_code == 400


def test_a_command_sent_back_as_shown_keeps_the_address_it_holds(routes):
    from openprogram.extensions.mcp.disclosure import shown_argument

    stored = ["npx", "mcp-remote", ADDRESS]
    assert _patch(routes, name="local", command=stored).status_code == 200
    shown = [shown_argument(part) for part in stored]
    assert "secret" not in str(shown)
    assert _patch(routes, name="local", command=[*shown, "--debug"]).status_code == 200
    assert routes.stored("local").command == [*stored, "--debug"]
    changed = _patch(routes, name="local", command=["npx", "mcp-remote", shown[2].replace("/mcp?", "/v2?")])
    assert changed.status_code == 400 and "whole address" in changed.text
    assert routes.http.post("/api/mcp/servers", json={"name": "new", "command": shown}).status_code == 400
    assert routes.stored("local").command == [*stored, "--debug"]


def test_a_catalog_is_compared_by_the_address_the_status_shows(routes, monkeypatch):
    from openprogram.extensions.mcp.disclosure import shown_address

    catalog = "https://catalog.example/c.json?token=address-secret-value"
    save_configs([MCPServerConfig(name="local", command=["true"], source_catalog_url=catalog)])
    read = []

    async def fetch(url):
        read.append(url)
        return {"servers": []}

    monkeypatch.setattr(mcp, "_fetch_catalog_json", fetch)
    diff = lambda url: routes.http.get("/api/mcp/catalog/diff", params={"url": url})
    assert diff(shown_address(catalog)).json()["removed"] == ["local"]
    assert read == [catalog]
    assert diff("https://other.example/c.json?token=***").status_code == 404 and read == [catalog]


def test_a_call_limit_is_a_number_of_seconds_or_the_default(routes):
    assert _patch(routes, tool_timeout_seconds=900).status_code == 200
    assert routes.stored().tool_timeout_seconds == 900
    for wrong in (0, -1, "soon", True):
        assert _patch(routes, tool_timeout_seconds=wrong).status_code == 400
    assert routes.stored().tool_timeout_seconds == 900
    assert _patch(routes, tool_timeout_seconds=None).status_code == 200
    assert routes.stored().tool_timeout_seconds is None


def test_an_edit_is_tested_with_the_credentials_it_keeps(routes, monkeypatch):
    from openprogram.extensions.mcp import client as client_module
    from openprogram.extensions.mcp.disclosure import shown_address

    tested = []

    class Refused:
        def __init__(self, config, **_options):
            tested.append(config)
            self.error, self.is_ready, self.tools = "mcp_server_unavailable", False, []
            self.error_detail = "HTTP 503 Service Unavailable (https://mcp.example)"

        async def start(self):
            return False

        async def stop(self):
            return None

    monkeypatch.setattr(client_module, "MCPClient", Refused)
    monkeypatch.setattr(mcp, "MCPClient", Refused, raising=False)
    answer = routes.http.post("/api/mcp/test", json={
        "stored": "remote", "name": "remote", "type": "http", "url": shown_address(ADDRESS), "tool_timeout_seconds": None})
    assert answer.status_code == 200, answer.text
    assert answer.json()["ok"] is False
    assert answer.json()["error_detail"] == "HTTP 503 Service Unavailable (https://mcp.example)"
    [config] = tested
    assert config.url == ADDRESS and config.headers == {"X-Key": "header-secret-value"}
    assert "secret-value" not in answer.text
    assert routes.http.post("/api/mcp/test", json={"stored": "gone"}).status_code == 404
    assert routes.http.post("/api/mcp/test", json={
        "name": "new", "type": "http", "url": shown_address(ADDRESS)}).status_code == 400
