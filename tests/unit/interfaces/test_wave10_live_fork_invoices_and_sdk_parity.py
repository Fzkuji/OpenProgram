"""Wave 10E tests: live checkpoint fork API, invoice reconciliation, diagnostics & SDK/CLI parity."""
from __future__ import annotations

import asyncio

from fastapi import FastAPI, Request
import httpx
import pytest

from openprogram.interfaces.cli.commands.conversations import execution as cli_exec
from openprogram.interfaces.cli.parser import build_parser
from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.server.routes.execution import lifecycle as lifecycle_routes
from openprogram.interfaces.server.routes.settings import system as system_routes
from openprogram.interfaces.server.routes.settings import usage as usage_routes
from openprogram.models.usage.event import UsageEvent
from openprogram.models.usage.ledger import UsageLedger
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.permissions.authority import owner_authority
from tests.support.state_backend import own_state_backend  # noqa: F401


@pytest.mark.usefixtures("own_state_backend")
def test_live_fork_invoices_diagnostics_and_sdk_cli_parity(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))

    # 1) Setup ExecutionStore + UsageLedger
    exec_store = ExecutionStore(tmp_path / "exec.sqlite")
    exec_store.create_revision(manifest={"name": "wf-fork"}, revision_id="rev-1")
    baseline = exec_store.create_execution(session_id="sess-fork", revision_id="rev-1")
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: exec_store)

    ledger = UsageLedger(tmp_path / "usage.db")
    ledger.append(UsageEvent(
        ts=100.0, tokens_known=True, input_tokens=100, output_tokens=50, total_tokens=150,
        provider="anthropic", model_id="claude-sonnet", call_kind="chat",
        cost_total=0.015, cost_source="table", workspace_id="ws-bill", tenant_id="ws-bill",
    ))
    ledger.append(UsageEvent(
        ts=200.0, tokens_known=False, input_tokens=20, output_tokens=10, total_tokens=30,
        provider="openai", model_id="gpt-4o", call_kind="subagent",
        cost_total=0.0, cost_source="unknown", workspace_id="ws-bill", tenant_id="ws-bill",
    ))
    monkeypatch.setattr(usage_routes, "_ledger", lambda: ledger)

    # 2) Build FastAPI app with lifecycle, usage & system routes and RBAC authority middleware
    app = FastAPI()
    current_auth: dict = {"val": {
        "speaker_kind": "api_key",
        "speaker_id": "api_key/k1",
        "speaker_display": "Viewer",
        "principal_id": "viewer-1",
        "authority_tier": "paired",
        "interaction": "non-interactive",
        "role": "viewer",
        "scopes": ["usage:read"],
        "workspace_id": "ws-bill",
    }}

    @app.middleware("http")
    async def _inject(request: Request, call_next):
        request.scope.setdefault("state", {})["authority"] = current_auth["val"]
        return await call_next(request)

    lifecycle_routes.register(app)
    usage_routes.register(app)
    system_routes.register(app)

    async def _run_http():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # Denied without executions:write
            r403 = await client.post(f"/api/executions/{baseline.execution_id}/fork-live", json={"fork_at_step": 0})
            assert r403.status_code == 403

            # Owner can fork live -> creates branched child execution
            current_auth["val"] = owner_authority("owner/install/0123456789abcdef")
            r404 = await client.post("/api/executions/missing-exec/fork-live", json={})
            assert r404.status_code == 404

            r200 = await client.post(
                f"/api/executions/{baseline.execution_id}/fork-live",
                json={"fork_at_step": 0, "override_model": "gpt-4o", "override_tool_results": {"0": "v2"}},
            )
            assert r200.status_code == 200
            fork_data = r200.json()
            assert fork_data["ok"] is True
            assert fork_data["baseline_execution_id"] == baseline.execution_id
            child = exec_store.get_execution(fork_data["branch_execution_id"])
            assert child is not None and child.parent_execution_id == baseline.execution_id

            # Invoice reconciliation flags unknown_cost_events accurately
            inv = await client.get("/api/usage/invoices?workspace_id=ws-bill")
            assert inv.status_code == 200
            inv_json = inv.json()
            assert inv_json["workspace_id"] == "ws-bill"
            assert inv_json["total_events"] == 2
            assert inv_json["unknown_cost_events"] == 1
            assert inv_json["reconciled"] is False
            assert abs(inv_json["total_cost_usd"] - 0.015) < 1e-9

            inv_post = await client.post(
                "/api/usage/invoices/reconcile",
                json={"workspace_id": "ws-bill", "period_start": 50.0, "period_end": 150.0},
            )
            assert inv_post.status_code == 200
            assert inv_post.json()["total_events"] == 1
            assert inv_post.json()["reconciled"] is True

            # /api/diagnostics includes state_backend, webhook_worker, otel
            diag = await client.get("/api/diagnostics")
            assert diag.status_code == 200
            dj = diag.json()
            assert dj["state_backend"]["ok"] is True, dj["state_backend"]
            assert dj["state_backend"]["path"] == str(tmp_path / "state" / "state_adapter.db")
            assert "webhook_worker" in dj and "otel" in dj

    asyncio.run(_run_http())

    # 3) SDK AsyncOpenProgram parity over ASGI/MockTransport-backed connection shim
    seen_calls: list[tuple[str, str, dict | None]] = []

    class _FakeConn:
        async def http(self, method: str, path: str, body=None, **_kw):
            seen_calls.append((method, path, body))
            return {"ok": True, "path": path}

    sdk_client = AsyncOpenProgram(url="http://test")
    monkeypatch.setattr(sdk_client, "_connected", lambda: asyncio.sleep(0, result=_FakeConn()))

    async def _run_sdk():
        await sdk_client.executions.fork_live("ex-1", fork_at_step=2)
        await sdk_client.processes.resize_pty("proc-1", 40, 120)
        await sdk_client.workspaces.purge("ws-1", dry_run=True)
        await sdk_client.usage.get_cache_health(workspace_id="ws-1")
        await sdk_client.usage.list_invoices(workspace_id="ws-1")
        await sdk_client.usage.reconcile_invoice("ws-1", period_start=1.0, period_end=2.0)

    asyncio.run(_run_sdk())
    paths = [p for _, p, _ in seen_calls]
    assert "/api/executions/ex-1/fork-live" in paths
    assert "/api/process/proc-1/resize" in paths
    assert "/api/workspaces/ws-1/purge" in paths
    assert "/api/usage/cache-health?workspace_id=ws-1" in paths
    assert "/api/usage/invoices?workspace_id=ws-1" in paths
    assert "/api/usage/invoices/reconcile" in paths

    # 4) CLI parser & execution helper parity
    parser = build_parser()
    assert parser.parse_args(["execution", "fork-live", "ex-1", "--fork-at-step", "1"]).execution_verb == "fork-live"
    assert parser.parse_args(["execution", "cache-health", "--workspace-id", "ws-1"]).execution_verb == "cache-health"
    assert parser.parse_args(["execution", "invoices", "--workspace-id", "ws-1"]).execution_verb == "invoices"
    assert parser.parse_args(["execution", "workspace-purge", "ws-1", "--dry-run"]).execution_verb == "workspace-purge"

    cli_reqs: list[tuple[str, str, dict | None]] = []
    monkeypatch.setattr(cli_exec, "_worker_request", lambda m, p, b=None: (cli_reqs.append((m, p, b)) or (200, {"ok": True})))
    assert cli_exec._cmd_execution_fork_live("ex-1", fork_at_step=1) == 0
    assert cli_exec._cmd_execution_cache_health(workspace_id="ws-1") == 0
    assert cli_exec._cmd_execution_invoices(workspace_id="ws-1") == 0
    assert cli_exec._cmd_execution_workspace_purge("ws-1", dry_run=True) == 0
    assert len(cli_reqs) == 4
    ledger.close()
