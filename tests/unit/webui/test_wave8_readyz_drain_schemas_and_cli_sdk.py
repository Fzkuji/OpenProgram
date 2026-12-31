"""Unit tests for Wave 8E: /readyz & drain middleware, OpenAPI schemas, team messages & the trajectory command."""
from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI
from fastapi.responses import JSONResponse
import pytest

from openprogram.interfaces.cli.parser import build_parser
from openprogram.interfaces.server.routes import projects as project_routes
from openprogram.interfaces.server.routes.settings import system as system_routes
from openprogram.interfaces.server.routes.settings.system import (
    InflightDrainMiddleware,
    get_drain_state,
    reset_drain_state,
)
from openprogram.operations.worker.fleet import WorkerRegistry
from openprogram.runtime.conversation.peer_agents.team_coordinator import reset_team_coordinators
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.state.store.project.work_board import close_work_boards
from tests.support.state_backend import own_state_backend  # noqa: F401


async def _call_asgi(
    app,
    method: str,
    path: str,
    *,
    body: dict | None = None,
    query: str = "",
    authority: dict | None = None,
) -> tuple[int, dict[bytes, bytes], dict | str]:
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    sent: list[dict] = []
    calls = 0

    async def _recv():
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"type": "http.request", "body": raw, "more_body": False}
        await asyncio.get_running_loop().create_future()
        return {"type": "http.disconnect"}

    async def _send(msg: dict) -> None:
        sent.append(msg)

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query.encode("ascii"),
            "headers": [(b"content-type", b"application/json")] if body is not None else [],
            "state": {"authority": authority} if authority is not None else {},
            "client": ("127.0.0.1", 18100),
            "server": ("127.0.0.1", 18100),
        },
        _recv,
        _send,
    )
    status = sent[0]["status"]
    hdrs = {k.lower(): v for k, v in sent[0].get("headers", [])}
    text = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8")
    try:
        return status, hdrs, json.loads(text)
    except ValueError:
        return status, hdrs, text


@pytest.mark.usefixtures("own_state_backend")
def test_readyz_and_inflight_drain_middleware(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    reset_drain_state()
    app = FastAPI()
    system_routes.register(app)

    @app.get("/api/work")
    async def _work():
        return JSONResponse({"ok": True})

    wrapped = InflightDrainMiddleware(app, drain_state=get_drain_state())
    registry = WorkerRegistry()
    monkeypatch.setattr("openprogram.operations.worker.fleet.get_worker_registry", lambda: registry)

    async def _run():
        st1, _, b1 = await _call_asgi(wrapped, "GET", "/readyz")
        assert st1 == 200 and b1["status"] == "ready"
        assert b1["checks"]["state_dir"] is True and b1["checks"]["draining"] is False

        # The owner also sees how many Workers run.
        owner = owner_authority("owner/install/0123456789abcdef")
        for running in (0, 1):
            _, _, counted = await _call_asgi(wrapped, "GET", "/readyz", authority=owner)
            assert counted["checks"]["worker_fleet"]["active_workers"] == running
            registry.register("worker-1")

        st_ok, _, _ = await _call_asgi(wrapped, "GET", "/api/work")
        assert st_ok == 200

        # Begin graceful drain -> /readyz reports 503 draining and /api/work rejects 503 + Retry-After.
        get_drain_state().begin_drain()
        st2, _, b2 = await _call_asgi(wrapped, "GET", "/readyz")
        assert st2 == 503 and b2["status"] == "draining"

        st_rej, hdr_rej, b_rej = await _call_asgi(wrapped, "GET", "/api/work")
        assert st_rej == 503
        assert hdr_rej[b"retry-after"] == b"5"
        assert b_rej["error"] == "server_draining"

        assert await get_drain_state().wait_drained(timeout_s=1.0) is True

    asyncio.run(_run())
    reset_drain_state()


def test_team_messages_endpoints_and_typed_openapi_schemas(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    close_work_boards()
    reset_team_coordinators()
    try:
        app = FastAPI()
        project_routes.register(app)
        system_routes.register(app)

        # Verify OpenAPI spec carries typed JSON Schemas for the work board and team endpoints
        spec = app.openapi()
        paths = spec["paths"]
        assert "schema" in paths["/api/projects/{project_id}/work-board/items"]["post"]["requestBody"]["content"]["application/json"]
        assert "schema" in paths["/api/projects/{project_id}/team/messages"]["post"]["requestBody"]["content"]["application/json"]
        assert "/readyz" in paths

        auth = owner_authority("owner/install/0123456789abcdef")

        async def _run():
            st_unauth, _, _ = await _call_asgi(
                app,
                "POST",
                "/api/projects/demo-proj/team/messages",
                body={"sender_id": "coder", "recipient_id": "qa", "body": "Ready for verification"},
            )
            assert st_unauth == 401

            st_post, _, body_post = await _call_asgi(
                app,
                "POST",
                "/api/projects/demo-proj/team/messages",
                body={"sender_id": "coder", "recipient_id": "qa", "body": "Ready for verification"},
                authority=auth,
            )
            assert st_post == 201
            assert body_post["message"]["body"] == "Ready for verification"

            st_get, _, body_get = await _call_asgi(
                app,
                "GET",
                "/api/projects/demo-proj/team/messages",
                query="recipient_id=qa",
                authority=auth,
            )
            assert st_get == 200 and len(body_get["messages"]) == 1
            assert body_get["messages"][0]["sender_id"] == "coder"

        asyncio.run(_run())
    finally:
        close_work_boards()
        reset_team_coordinators()


def test_the_trajectory_command_takes_its_format():
    parsed = build_parser().parse_args(["execution", "trajectory", "exec-1", "--format", "jsonl", "--include-audit"])
    assert parsed.execution_verb == "trajectory" and parsed.format == "jsonl" and parsed.include_audit is True
