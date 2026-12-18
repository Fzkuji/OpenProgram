"""The Worker mounts the MCP endpoints without the MCP SDK and answers as the transport does."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from openprogram.interfaces.mcp_server import http_transport, lazy_routes


def _routes(app: FastAPI) -> set[tuple[str, str, tuple[str, ...]]]:
    out = set()
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        params = tuple(sorted(p.name for p in route.dependant.query_params))
        out.update((route.path, method, params) for method in route.methods)
    return out


def test_the_lazy_routes_are_the_transports_paths_methods_and_parameters():
    assert lazy_routes.MCP_HTTP_PATHS == http_transport._MCP_HTTP_PATHS
    lazy, real = FastAPI(), FastAPI()
    lazy_routes.register(lazy)
    http_transport.register_mcp_http_routes(real)
    assert _routes(lazy) == _routes(real)


def test_the_first_request_builds_the_transport_and_is_answered_by_it(monkeypatch):
    monkeypatch.setattr(http_transport, "_authenticate_mcp_request", lambda request: (None, 401))
    app = FastAPI()
    lazy_routes.register(app)
    assert not hasattr(app.state, "mcp_http_sessions")
    with TestClient(app) as client:
        for path in lazy_routes.MCP_HTTP_PATHS:
            response = client.post(path, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            assert response.status_code == 401
            assert "WWW-Authenticate" in response.headers
            assert client.get(path, params={"once": "true"}).status_code == 401
            assert client.delete(path).status_code == 401
    assert isinstance(app.state.mcp_http_sessions, http_transport.MCPHttpSessionManager)


def test_the_first_request_imports_the_transport_off_the_event_loop(monkeypatch):
    import threading

    threads: dict[str, list[threading.Thread]] = {"build": [], "answer": []}
    real = http_transport.register_mcp_http_routes

    def register(app, **kwargs):
        threads["build"].append(threading.current_thread())
        manager = real(app, **kwargs)
        kept = dict(app.handlers)

        async def post(request):
            threads["answer"].append(threading.current_thread())
            return await kept["POST"](request)

        app.handlers["POST"] = post
        return manager

    monkeypatch.setattr(http_transport, "register_mcp_http_routes", register)
    monkeypatch.setattr(http_transport, "_authenticate_mcp_request", lambda request: (None, 401))
    app = FastAPI()
    lazy_routes.register(app)
    with TestClient(app) as client:
        assert client.post("/v1/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401
        assert client.post("/v1/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "ping"}).status_code == 401
    assert len(threads["build"]) == 1 and len(threads["answer"]) == 2
    # The requests are answered on the loop's thread; the transport was built on another.
    assert threads["build"][0] is not threads["answer"][0]
