"""Component tests for Wave B remote machine HTTP REST proxying."""
from __future__ import annotations

import os
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from openprogram.host import machines
from openprogram.host.machines import peer
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.remote_machines import links
from openprogram.interfaces.server.remote_machines.http_proxy import (
    REMOTE_HOP_HEADER,
    RemoteMachineHttpProxyMiddleware,
)


@pytest.fixture
def clean_state(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text("{}", encoding="utf-8")
    os.chmod(cfg, 0o600)
    monkeypatch.setattr("openprogram.state.paths.get_config_path", lambda: cfg)
    monkeypatch.setattr("openprogram.state.user.config.get_config_path", lambda: cfg)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(machines, "_remove_instances_later", lambda _machine_id: None)
    monkeypatch.setattr(links, "_projects_changed", lambda: None)
    yield
    for machine_id in list(links._sessions) + list(links._projects):
        links._sessions.pop(machine_id, None)
        links._projects.pop(machine_id, None)
    links._owner.clear()
    links._route.clear()


def _build_app(auth_state: OwnerAuthState) -> FastAPI:
    app = FastAPI()

    @app.get("/api/sessions/{session_id}/export")
    async def local_export(session_id: str):
        return JSONResponse({"local": True, "session_id": session_id})

    @app.post("/api/chat/branch")
    async def local_chat_branch(request: Request):
        body = await request.json()
        return JSONResponse({"local": True, "body": body})

    app.add_middleware(RemoteMachineHttpProxyMiddleware)
    app.add_middleware(OwnerAuthMiddleware, auth_state=auth_state)
    return app


@pytest.mark.anyio
async def test_remote_http_proxy_auth_forward_and_loop_guard(clean_state, monkeypatch):
    machine = machines.save_machine(
        {
            "name": "Studio",
            "connection": {
                "kind": "openprogram",
                "url": "http://192.168.1.50:18100",
                "routes": ["https://studio.example.ts.net"],
                "token": "opd1.0123456789abcdef.peer-secret",
                "device_id": "0123456789abcdef",
            },
        }
    )
    assert machine.id == "studio"
    links._store("studio", "sessions", [{"id": "s-remote", "title": "On Studio"}])

    auth_state = OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )
    app = _build_app(auth_state)

    forwarded: list[dict] = []

    class _FakeAsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def request(self, method, url, headers=None, content=b""):
            forwarded.append({"method": method, "url": url, "headers": dict(headers or {}), "content": content})
            if url.startswith("http://192.168.1.50"):
                raise httpx.ConnectError("lan down")
            return httpx.Response(200, json={"proxied": True, "url": url})

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr(peer, "_trust_env", lambda _route: False)

    transport = httpx.ASGITransport(app=app)
    owner_headers = {"Authorization": f"Bearer {auth_state.token}"}

    async with real_async_client(transport=transport, base_url="http://localhost:18100") as client:
        # 1. Unauthenticated requests MUST be blocked by OwnerAuthMiddleware (never proxied).
        unauth = await client.get("/api/sessions/s-remote/export")
        assert unauth.status_code == 401
        assert forwarded == []

        # 2. Authenticated request for remote session falls back to second route and injects peer Bearer token.
        resp = await client.get("/api/sessions/s-remote/export?format=html", headers=owner_headers)
        assert resp.status_code == 200
        assert resp.json()["proxied"] is True
        assert len(forwarded) == 2
        sent_headers = {k.lower(): v for k, v in forwarded[-1]["headers"].items()}
        assert sent_headers["authorization"] == "Bearer opd1.0123456789abcdef.peer-secret"
        assert sent_headers[REMOTE_HOP_HEADER] == "1"

        # 3. @machine/project path strips @studio/ before reaching peer.
        forwarded.clear()
        proj_resp = await client.get("/api/projects/@studio/p1/logo", headers=owner_headers)
        assert proj_resp.status_code == 200
        assert forwarded[-1]["url"].endswith("/api/projects/p1/logo")

        # 4. Hop header stops proxy loops cleanly and hits local handler instead.
        forwarded.clear()
        hop_resp = await client.get(
            "/api/sessions/s-remote/export",
            headers={**owner_headers, REMOTE_HOP_HEADER: "1"},
        )
        assert hop_resp.status_code == 200
        assert hop_resp.json()["local"] is True
        assert forwarded == []

        # 5. Local POST /api/chat/branch still receives full buffered JSON body after body peek.
        local_post = await client.post(
            "/api/chat/branch",
            json={"session_id": "s-local", "project_id": "local-proj"},
            headers=owner_headers,
        )
        assert local_post.status_code == 200
        assert local_post.json() == {"local": True, "body": {"session_id": "s-local", "project_id": "local-proj"}}

        # 6. All routes failing returns 502; disabled machine returns 503.
        async def _always_fail(self, *_args, **_kwargs):
            raise httpx.ConnectError("offline")

        monkeypatch.setattr(_FakeAsyncClient, "request", _always_fail)
        down_resp = await client.get("/api/sessions/s-remote/export", headers=owner_headers)
        assert down_resp.status_code == 502

        monkeypatch.setattr("openprogram.host.machines.get_machine", lambda _mid: None)
        unavail = await client.get("/api/sessions/s-remote/export", headers=owner_headers)
        assert unavail.status_code == 503
