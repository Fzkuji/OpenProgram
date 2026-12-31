"""Unit tests for Wave 9A: Roles of limited callers, and E2E usage attribution."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import pytest

from openprogram.interfaces.server.routes import projects as project_routes
from openprogram.models.providers.streaming.budget import (
    forward_usage_to_spend_breaker,
    get_spend_circuit_breaker,
    reset_spend_circuit_breaker,
)
from openprogram.models.usage.context import current_usage_context, usage_scope
from openprogram.models.usage.ledger import UsageLedger
from openprogram.models.usage.recorder import build_message_event
from openprogram.state.store.project.work_board import close_work_boards
from tests.support.limited_callers import LimitedCallers, limited_authority


async def _call_asgi(app, method: str, path: str, *, bearer: str | None = None, body: dict | None = None):
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    headers = [(b"host", b"127.0.0.1:18100")]
    if bearer:
        headers.append((b"authorization", f"Bearer {bearer}".encode("utf-8")))
    if body is not None:
        headers.append((b"content-type", b"application/json"))
    sent: list[dict] = []
    calls = 0

    async def _recv():
        nonlocal calls
        calls += 1
        return {"type": "http.request", "body": raw, "more_body": False} if calls == 1 else {"type": "http.disconnect"}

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
            "query_string": b"",
            "headers": headers,
            "state": {},
            "client": ("127.0.0.1", 18100),
            "server": ("127.0.0.1", 18100),
        },
        _recv,
        _send,
    )
    status = sent[0]["status"]
    text = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8")
    return status, (json.loads(text) if text else {})


def test_a_viewer_reads_the_board_of_its_own_workspace_only(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    close_work_boards()

    app = FastAPI()
    project_routes.register(app)

    @app.get("/api/projects/ws-alpha/whoami")
    async def _whoami(request: Request):
        return JSONResponse({
            "authority": request.scope["state"]["authority"],
            "ctx_principal": current_usage_context().principal_id,
            "ctx_workspace": current_usage_context().workspace_id,
        })

    viewer = limited_authority("viewer", workspace_id="ws-alpha")
    callers = LimitedCallers(app, app, {"viewer": viewer})

    async def _run():
        # The viewer carries workspace/principal attribution.
        st_who, who = await _call_asgi(callers, "GET", "/api/projects/ws-alpha/whoami", bearer="viewer")
        assert st_who == 200
        assert who["authority"]["role"] == "viewer"
        assert (who["ctx_principal"], who["ctx_workspace"]) == (viewer["principal_id"], "ws-alpha")

        st_read, _ = await _call_asgi(callers, "GET", "/api/projects/ws-alpha/work-board", bearer="viewer")
        assert st_read == 200

        # Cross-workspace access denied (403).
        st_other_ws, _ = await _call_asgi(callers, "GET", "/api/projects/ws-beta/work-board", bearer="viewer")
        assert st_other_ws == 403

        # Write action with viewer role denied (403).
        st_write, _ = await _call_asgi(
            callers,
            "POST",
            "/api/projects/ws-alpha/work-board/items",
            bearer="viewer",
            body={"title": "blocked"},
        )
        assert st_write == 403

    try:
        asyncio.run(_run())
    finally:
        close_work_boards()


def test_usage_context_to_ledger_and_spend_attribution(tmp_path):
    reset_spend_circuit_breaker()
    try:
        ledger = UsageLedger(tmp_path / "usage.db")
        model = SimpleNamespace(
            provider="openai",
            api="openai-responses",
            id="gpt-4.1",
            cost=SimpleNamespace(is_known=lambda: True, source="model_catalog", input=2.0, output=8.0, cache_read=0.5, cache_write=0.0),
        )
        msg = SimpleNamespace(
            credential_id="cred-1",
            usage=SimpleNamespace(
                input=1000,
                output=500,
                cache_read=0,
                cache_write=0,
                total_tokens=1500,
                tokens_reported=True,
                provider_cost_usd=0.35,
            ),
        )
        with usage_scope(
            call_kind="chat",
            session_id="sess-9a",
            principal_id="user/key_1",
            tenant_id="ws-prod",
            workspace_id="ws-prod",
        ):
            ev = build_message_event(model, msg)
        assert ev is not None
        assert ev.principal_id == "user/key_1"
        assert ev.tenant_id == "ws-prod"
        assert ev.workspace_id == "ws-prod"

        ledger.append(ev)
        grouped = ledger.query(group_by=["workspace_id", "principal_id"])
        assert len(grouped) == 1
        assert grouped[0].keys == {"workspace_id": "ws-prod", "principal_id": "user/key_1"}
        assert grouped[0].cost_total == pytest.approx(0.35)

        rows = ledger.query_events(workspace_id="ws-prod")
        assert len(rows) == 1 and rows[0]["principal_id"] == "user/key_1"

        sb = get_spend_circuit_breaker()
        sb.set_caps(tenant_cap_usd=0.25)
        forward_usage_to_spend_breaker(ev)
        # Spend is charged back to the event's workspace.
        snap = sb.snapshot(tenant_id="ws-prod")
        assert snap["tenant_spend_usd"] == pytest.approx(0.35)
    finally:
        reset_spend_circuit_breaker()
