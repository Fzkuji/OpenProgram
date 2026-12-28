"""Unit tests for Wave 8E: /readyz & drain middleware, OpenAPI schemas, team messages, SDK v2 & CLI parity."""
from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI
from fastapi.responses import JSONResponse
import pytest

from openprogram.interfaces.cli.parser import build_parser
from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.connection import Endpoint
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.routes import projects as project_routes
from openprogram.interfaces.server.routes.execution import (
    evals as eval_routes,
    lifecycle as lifecycle_routes,
    workflows as workflow_routes,
)
from openprogram.interfaces.server.routes.settings import system as system_routes
from openprogram.interfaces.server.routes.settings.system import (
    InflightDrainMiddleware,
    get_drain_state,
    reset_drain_state,
)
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

    async def _run():
        st1, _, b1 = await _call_asgi(wrapped, "GET", "/readyz")
        assert st1 == 200 and b1["status"] == "ready"
        assert b1["checks"]["state_dir"] is True and b1["checks"]["draining"] is False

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
        lifecycle_routes.register(app)
        workflow_routes.register(app)
        eval_routes.register(app)
        system_routes.register(app)

        # Verify OpenAPI spec carries typed JSON Schemas for Wave 6-8 endpoints!
        spec = app.openapi()
        paths = spec["paths"]
        assert "schema" in paths["/api/projects/{project_id}/work-board/items"]["post"]["requestBody"]["content"]["application/json"]
        assert "schema" in paths["/api/projects/{project_id}/team/messages"]["post"]["requestBody"]["content"]["application/json"]
        assert "schema" in paths["/api/execution/{execution_id}/counterfactual"]["post"]["requestBody"]["content"]["application/json"]
        assert "schema" in paths["/api/workflows/{name}/run"]["post"]["requestBody"]["content"]["application/json"]
        assert "schema" in paths["/api/evals/suites"]["post"]["requestBody"]["content"]["application/json"]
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


def test_sdk_v2_and_cli_wave8_parity():
    calls: list[tuple[str, str, dict | None]] = []

    class _FakeConn:
        async def http(self, method: str, path: str, body: dict | None = None):
            calls.append((method, path, body))
            if path == "/api/workflows":
                return {"workflows": [{"name": "deploy"}]}
            if path == "/api/workflows/dlq?limit=100":
                return {"dlq": [{"dlq_id": "dlq_1"}]}
            if path.startswith("/api/evals/suites"):
                return {"suites": [{"suite_id": "s1"}]}
            if path.startswith("/api/projects/") and path.endswith("/team/messages?after_seq=0"):
                return {"messages": [{"seq": 1, "body": "hi"}]}
            return {"ok": True}

    async_client = AsyncOpenProgram(url="http://127.0.0.1:18100", token="tok", start=False)

    async def _fake_connected():
        return _FakeConn()

    async_client._connected = _fake_connected  # type: ignore[method-assign]

    async def _check_async():
        assert await async_client.workflows.list() == [{"name": "deploy"}]
        await async_client.workflows.run("deploy", input_data={"env": "staging"})
        assert await async_client.workflows.dlq.list() == [{"dlq_id": "dlq_1"}]
        await async_client.workflows.dlq.replay("dlq_1", override_input={"retry": True})
        await async_client.evals.suites.create("reg", [{"execution_id": "e1"}])
        assert await async_client.evals.suites.list() == [{"suite_id": "s1"}]
        await async_client.evals.run("s1")
        await async_client.evals.runs.get("eval_1")
        await async_client.team.post("p1", sender_id="a", body="hello")
        assert await async_client.team.list("p1") == [{"seq": 1, "body": "hi"}]

    asyncio.run(_check_async())
    assert any(c[:2] == ("POST", "/api/workflows/deploy/run") for c in calls)
    assert any(c[:2] == ("POST", "/api/evals/run") for c in calls)

    # Sync wrapper shares same API surface cleanly.
    sync_client = OpenProgram.__new__(OpenProgram)
    assert hasattr(sync_client, "list_workflows")
    assert hasattr(sync_client, "run_eval")
    assert hasattr(sync_client, "post_team_message")
    assert isinstance(Endpoint(origin="http://127.0.0.1:18100", token="tok"), Endpoint)

    # CLI parser parity for execution trajectory|counterfactual|signal and evals list|run.
    parser = build_parser()
    a1 = parser.parse_args(["execution", "trajectory", "exec-1", "--format", "jsonl", "--include-audit"])
    assert a1.execution_verb == "trajectory" and a1.format == "jsonl" and a1.include_audit is True
    a2 = parser.parse_args(["execution", "counterfactual", "exec-1", "--fork-at-step", "2"])
    assert a2.execution_verb == "counterfactual" and a2.fork_at_step == 2
    a3 = parser.parse_args(["execution", "signal", "exec-1", "--signal-key", "go"])
    assert a3.execution_verb == "signal" and a3.signal_key == "go"
    a4 = parser.parse_args(["evals", "list", "--limit", "25"])
    assert a4.command == "evals" and a4.evals_verb == "list" and a4.limit == 25
    a5 = parser.parse_args(["evals", "run", "suite-9"])
    assert a5.command == "evals" and a5.evals_verb == "run" and a5.suite_id == "suite-9"
