"""Tests for active_work reporting in GET /api/diagnostics."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi import FastAPI, Request
import httpx

from openprogram.interfaces.server.routes.settings import system as system_routes
from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.runtime.permissions.authority import owner_authority


def _build_client(monkeypatch, *, tmp_path):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    app = FastAPI()

    @app.middleware("http")
    async def _inject(request: Request, call_next):
        request.scope.setdefault("state", {})["authority"] = owner_authority("owner/install/0123456789abcdef")
        return await call_next(request)

    system_routes.register(app)
    return app


def test_diagnostics_active_work_reports_idle_and_running_states(tmp_path, monkeypatch):
    app = _build_client(monkeypatch, tmp_path=tmp_path)

    class _FakeExecStore:
        def __init__(self, items):
            self._items = items

        def list_nonterminal(self):
            return list(self._items)

    class _FakeGovernor:
        def __init__(self, _ledger):
            pass

        def has_live_jobs(self):
            return state["live_jobs"]

    state = {"turns": 0, "items": [], "live_jobs": False}

    monkeypatch.setattr("openprogram.runtime.conversation.run_control.active_turn_count", lambda: state["turns"])
    monkeypatch.setattr("openprogram.runtime.execution.store.default_store", lambda: _FakeExecStore(state["items"]))
    monkeypatch.setattr("openprogram.runtime.jobs.resource_governance.ResourceGovernor", _FakeGovernor)

    async def _fetch():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            idle_resp = await client.get("/api/diagnostics")
            assert idle_resp.status_code == 200
            assert idle_resp.json()["active_work"] == {
                "running": False,
                "turns": 0,
                "executions": 0,
                "live_jobs": False,
            }

            state["turns"] = 2
            turn_resp = await client.get("/api/diagnostics")
            assert turn_resp.status_code == 200
            assert turn_resp.json()["active_work"] == {
                "running": True,
                "turns": 2,
                "executions": 0,
                "live_jobs": False,
            }

            state["turns"] = 0
            state["items"] = [
                SimpleNamespace(current_attempt_id=None, status=ExecutionStatus.PAUSED),
                SimpleNamespace(current_attempt_id="att-1", status=ExecutionStatus.RUNNING),
            ]
            exec_resp = await client.get("/api/diagnostics")
            assert exec_resp.status_code == 200
            assert exec_resp.json()["active_work"] == {
                "running": True,
                "turns": 0,
                "executions": 1,
                "live_jobs": False,
            }

            state["items"] = []
            state["live_jobs"] = True
            job_resp = await client.get("/api/diagnostics")
            assert job_resp.status_code == 200
            assert job_resp.json()["active_work"] == {
                "running": True,
                "turns": 0,
                "executions": 0,
                "live_jobs": True,
            }

    asyncio.run(_fetch())
