from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_doctor_route_contract(monkeypatch):
    from openprogram.operations.diagnostics import checks as doctor
    from openprogram.interfaces.server.routes.settings import system as system_routes

    results = [
        {"ok": True, "label": "python", "detail": "3.14"},
        {"ok": False, "label": "worker", "detail": "not running"},
    ]
    monkeypatch.setattr(doctor, "run_checks", lambda: results)
    app = FastAPI()
    system_routes.register(app)

    response = TestClient(app).get("/api/doctor")

    assert response.status_code == 200
    assert response.json() == {"results": results, "all_ok": False}


def test_mcp_list_route_contract(monkeypatch):
    from openprogram.interfaces.server.routes.catalog import mcp

    status = {
        "name": "local-tools",
        "type": "local",
        "enabled": True,
        "timeout_seconds": 30,
        "always_load": False,
        "ready": True,
        "error": None,
        "error_kind": None,
        "source_catalog_url": None,
        "source_entry_hash": None,
        "tool_count": 1,
        "tools": ["lookup"],
        "registered_tool_names": ["mcp_local-tools_lookup"],
        "command": ["python", "server.py"],
        "env": {},
    }
    monkeypatch.setattr(mcp, "server_status", lambda: [status])
    app = FastAPI()
    mcp.register(app)

    response = TestClient(app).get("/api/mcp/servers")

    assert response.status_code == 200
    assert response.json() == {"servers": [status]}


def test_mcp_detail_route_contract_and_missing_status(monkeypatch):
    from openprogram.interfaces.server.routes.catalog import mcp

    detail = {
        "name": "remote-tools",
        "type": "http",
        "enabled": True,
        "timeout_seconds": 20,
        "always_load": False,
        "ready": True,
        "error": None,
        "error_kind": None,
        "source_catalog_url": None,
        "source_entry_hash": None,
        "tool_count": 1,
        "tools": ["search"],
        "registered_tool_names": ["mcp_remote-tools_search"],
        "url": "https://mcp.example.test",
        "headers": {},
        "auth": {"kind": "none", "authenticated": False},
        "tool_schemas": [
            {
                "name": "search",
                "title": None,
                "description": "Search",
                "input_schema": {"type": "object"},
            }
        ],
    }
    monkeypatch.setattr(
        mcp,
        "get_server",
        lambda name: detail if name == "remote-tools" else None,
    )
    app = FastAPI()
    mcp.register(app)
    client = TestClient(app)

    response = client.get("/api/mcp/servers/remote-tools")
    missing = client.get("/api/mcp/servers/missing")

    assert response.status_code == 200
    assert response.json() == detail
    assert missing.status_code == 404
    assert missing.json() == {"detail": "server 'missing' not loaded"}


def test_mcp_catalog_suggested_includes_floo_quick_install():
    from openprogram.extensions.mcp.config import parse_entry
    from openprogram.interfaces.server.routes.catalog import mcp

    app = FastAPI()
    mcp.register(app)

    response = TestClient(app).get("/api/mcp/catalog/suggested")

    assert response.status_code == 200
    entries = {entry["name"]: entry for entry in response.json()["quick_install"]}
    floo = entries["floo"]
    assert floo["type"] == "http"
    assert floo["url"] == "https://api.getfloo.com/mcp"
    assert floo["auth"] == {"kind": "oauth", "client_name": "OpenProgram"}
    # The quick-install entry must round-trip through both parse_entry and
    # _parse_body, the exact parser POST /api/mcp/servers uses on Install.
    for cfg in (parse_entry("floo", floo), mcp._parse_body(floo)):
        assert cfg is not None
        assert cfg.type == "http"
        assert cfg.url == "https://api.getfloo.com/mcp"
        assert cfg.auth_kind == "oauth"
        assert cfg.oauth is not None
        assert cfg.oauth.client_name == "OpenProgram"


def test_python_reference_servers_are_started_from_their_python_packages():
    from openprogram.interfaces.server.routes.catalog import mcp

    app = FastAPI()
    mcp.register(app)
    suggested = TestClient(app).get("/api/mcp/catalog/suggested").json()["quick_install"]

    # npm has no server-git, server-fetch or server-time.
    for entries in (suggested, mcp._bundled_catalog()["servers"]):
        commands = {entry["name"]: entry.get("command") for entry in entries}
        for name in {"git", "fetch", "time"} & commands.keys():
            assert commands[name] == ["uvx", f"mcp-server-{name}"]


def test_the_server_list_is_answered_without_the_mcp_sdk() -> None:
    """No server is loaded before the registry is imported; asking must not import it."""
    import subprocess
    import sys

    code = (
        "import sys\n"
        "from openprogram.extensions import mcp\n"
        "assert mcp.server_status() == []\n"
        "assert not {'mcp', 'openprogram.extensions.mcp.registry'} & set(sys.modules)\n"
        "from openprogram.extensions.mcp import registry\n"
        "registry.server_status = lambda: ['loaded']\n"
        "assert mcp.server_status() == ['loaded']\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
