"""Unit tests for Wave 9A: Multi-tenant RBAC, scoped opk_ API keys, and E2E usage attribution."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import pytest

from openprogram.host.security.backend_endpoint import _base64url_no_pad
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rate_limit import (
    TenantQuotaPolicy,
    forward_usage_to_default_limiter,
    get_default_rate_limiter,
    reset_default_rate_limiter,
)
from openprogram.interfaces.server.rbac import reset_api_key_store
from openprogram.interfaces.server.routes import projects as project_routes
from openprogram.interfaces.server.routes.execution import evals as eval_routes
from openprogram.interfaces.server.routes.identity import api_keys as api_keys_routes
from openprogram.models.providers.streaming.budget import (
    forward_usage_to_spend_breaker,
    get_spend_circuit_breaker,
    reset_spend_circuit_breaker,
)
from openprogram.models.usage.context import current_usage_context, usage_scope
from openprogram.models.usage.ledger import UsageLedger
from openprogram.models.usage.recorder import build_message_event
from openprogram.state.store.project.work_board import close_work_boards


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


def test_scoped_api_key_lifecycle_rbac_and_owner_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    reset_api_key_store()
    close_work_boards()
    raw_owner_token = b"a" * 32
    auth_state = OwnerAuthState.from_raw_token(
        raw_owner_token,
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=("http://127.0.0.1:18100",),
    )
    owner_bearer = _base64url_no_pad(raw_owner_token)

    app2 = FastAPI()
    api_keys_routes.register(app2)
    project_routes.register(app2)
    eval_routes.register(app2)

    @app2.get("/api/projects/ws-alpha/whoami")
    async def _whoami2(request: Request):
        return JSONResponse({
            "authority": request.scope["state"]["authority"],
            "ctx_principal": current_usage_context().principal_id,
            "ctx_workspace": current_usage_context().workspace_id,
        })

    wrapped = OwnerAuthMiddleware(app2, auth_state)

    async def _run():
        # Owner mints a viewer-only key scoped to workspace "ws-alpha".
        st, issued = await _call_asgi(
            wrapped,
            "POST",
            "/api/auth/keys",
            bearer=owner_bearer,
            body={"name": "ci-viewer", "workspace_id": "ws-alpha", "role": "viewer"},
        )
        assert st == 201
        raw_key = issued["key"]
        key_id = issued["record"]["key_id"]
        assert raw_key.startswith("opk_")
        # Plaintext is not stored on disk; only hashed digest is kept.
        saved_db = (tmp_path / "api_keys.db").read_bytes()
        assert raw_key.encode("utf-8") not in saved_db

        # Viewer key can read ws-alpha work board and carries workspace/principal attribution.
        st_who, who = await _call_asgi(wrapped, "GET", "/api/projects/ws-alpha/whoami", bearer=raw_key)
        assert st_who == 200
        assert who["authority"]["role"] == "viewer"
        assert who["authority"]["workspace_id"] == "ws-alpha"
        assert who["ctx_workspace"] == "ws-alpha"

        st_read, _ = await _call_asgi(wrapped, "GET", "/api/projects/ws-alpha/work-board", bearer=raw_key)
        assert st_read == 200

        # Cross-workspace access denied (403).
        st_other_ws, _ = await _call_asgi(wrapped, "GET", "/api/projects/ws-beta/work-board", bearer=raw_key)
        assert st_other_ws == 403

        # Write action with viewer role denied (403).
        st_write, _ = await _call_asgi(
            wrapped,
            "POST",
            "/api/projects/ws-alpha/work-board/items",
            bearer=raw_key,
            body={"title": "blocked"},
        )
        assert st_write == 403

        # Workspace-bound admin key can manage keys in its workspace, not other workspaces.
        st_admin, adm_issued = await _call_asgi(
            wrapped,
            "POST",
            "/api/auth/keys",
            bearer=owner_bearer,
            body={"name": "ws-alpha-admin", "workspace_id": "ws-alpha", "role": "admin"},
        )
        assert st_admin == 201
        admin_key = adm_issued["key"]
        st_cross_create, _ = await _call_asgi(
            wrapped,
            "POST",
            "/api/auth/keys",
            bearer=admin_key,
            body={"name": "bad", "workspace_id": "ws-beta", "role": "viewer"},
        )
        assert st_cross_create == 403

        # Revoke key -> subsequent request immediately rejected (401).
        st_rev, _ = await _call_asgi(wrapped, "DELETE", f"/api/auth/keys/{key_id}", bearer=owner_bearer)
        assert st_rev == 200
        st_after, _ = await _call_asgi(wrapped, "GET", "/api/projects/ws-alpha/whoami", bearer=raw_key)
        assert st_after == 401

    try:
        asyncio.run(_run())
    finally:
        reset_api_key_store()
        close_work_boards()


def test_usage_context_to_ledger_and_limiters_attribution(tmp_path):
    reset_default_rate_limiter()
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
            principal_id="apikey/ws-prod/key_1",
            tenant_id="ws-prod",
            workspace_id="ws-prod",
        ):
            ev = build_message_event(model, msg)
        assert ev is not None
        assert ev.principal_id == "apikey/ws-prod/key_1"
        assert ev.tenant_id == "ws-prod"
        assert ev.workspace_id == "ws-prod"

        ledger.append(ev)
        grouped = ledger.query(group_by=["workspace_id", "principal_id"])
        assert len(grouped) == 1
        assert grouped[0].keys == {"workspace_id": "ws-prod", "principal_id": "apikey/ws-prod/key_1"}
        assert grouped[0].cost_total == pytest.approx(0.35)

        rows = ledger.query_events(workspace_id="ws-prod")
        assert len(rows) == 1 and rows[0]["principal_id"] == "apikey/ws-prod/key_1"

        # Verify TPM limiter and SpendCircuitBreaker receive principal/tenant attribution!
        # Tokens are charged to the event's tenant (the workspace); the middleware limits a
        # workspace-bound key under "ws:<workspace>", which resolves to that same bucket.
        limiter = get_default_rate_limiter()
        limiter.set_policy("ws-prod", TenantQuotaPolicy(rpm=100, burst=100, tpm=1000))
        forward_usage_to_default_limiter(ev)
        verdict = limiter.acquire("ws:ws-prod")
        assert verdict.allowed is False and verdict.reason == "tpm_exceeded"

        sb = get_spend_circuit_breaker()
        sb.set_caps(tenant_cap_usd=0.25)
        forward_usage_to_spend_breaker(ev)
        # Spend is charged back to the event's workspace.
        snap = sb.snapshot(tenant_id="ws-prod")
        assert snap["tenant_spend_usd"] == pytest.approx(0.35)
    finally:
        reset_default_rate_limiter()
        reset_spend_circuit_breaker()
