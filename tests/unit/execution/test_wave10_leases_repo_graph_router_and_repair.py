"""Wave 10B tests: Distributed leases, repo_code_graph tool, cache-health API, spill headroom, EWMA router & JSON repair."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
from types import SimpleNamespace

from fastapi import FastAPI, Request
import httpx
import pytest

from openprogram.interfaces.server.routes.settings import usage as usage_routes
from openprogram.models.providers.streaming.routing import (
    AdaptiveModelRouter,
    ModelRouteCandidate,
)
from openprogram.models.providers.structured_output import (
    JsonSchemaOutput,
    parse_and_validate_json_with_repair,
    repair_json_candidate,
)
from openprogram.models.usage.event import UsageEvent
from openprogram.models.usage.ledger import UsageLedger
from openprogram.programs.tools.code import repo_graph
from openprogram.programs.tools.code.semble.shared import clear_repo_code_index_cache
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.workflow_engine import (
    WorkflowDefinition,
    WorkflowEngine,
    WorkflowRegistry,
    WorkflowStateStore,
)
from openprogram.runtime.execution.workflows import StepDefinition
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.runtime.scheduler import worker as sched_worker
from openprogram.state.backend_adapter import LocalSQLiteStateAdapter
from openprogram.state.store.session.files import spill


def test_distributed_leases_for_workflow_engine_and_scheduler(tmp_path, monkeypatch):
    lock_adp = LocalSQLiteStateAdapter(tmp_path / "locks.db")
    exec_store = ExecutionStore(tmp_path / "exec.sqlite")
    state_store = WorkflowStateStore(tmp_path / "wf.sqlite")
    reg = WorkflowRegistry()
    reg.register(WorkflowDefinition(
        name="wf-lease",
        steps_factory=lambda _inp: [StepDefinition(name="s1", fn=lambda _i: {"ok": True})],
    ))
    eng_a = WorkflowEngine(registry=reg, state_store=state_store, execution_store=exec_store, lock_adapter=lock_adp, worker_id="wA")
    eng_b = WorkflowEngine(registry=reg, state_store=state_store, execution_store=exec_store, lock_adapter=lock_adp, worker_id="wB")

    # Pre-hold lease as wA -> wB rejected with ExecutionConflict, then released -> wB succeeds
    assert lock_adp.acquire("workflow:wf-busy", owner="wA", ttl_s=60.0) is True
    with pytest.raises(Exception, match="already leased"):
        asyncio.run(eng_b.start("wf-lease", execution_id="wf-busy"))
    assert lock_adp.release("workflow:wf-busy", owner="wA") is True
    res = asyncio.run(eng_b.start("wf-lease", execution_id="wf-busy"))
    assert res.status == "completed"
    # Clean run via eng_a also releases its lease
    res2 = asyncio.run(eng_a.start("wf-lease", execution_id="wf-free"))
    assert res2.status == "completed"
    assert lock_adp.acquire("workflow:wf-free", owner="wB", ttl_s=10.0) is True

    # Scheduler _tick with shared lock_adapter runs entry once across two worker replicas
    monkeypatch.setattr(sched_worker, "_load", lambda _p: [{"id": "cron_1", "cron": "* * * * *", "execution": {"kind": "prompt", "prompt": "hi", "cwd": str(tmp_path)}}])
    monkeypatch.setattr(sched_worker, "_stop_overdue_commands", lambda _ts: None)
    monkeypatch.setattr(sched_worker, "_record_missed", lambda *a: False)
    monkeypatch.setattr(sched_worker, "_entry_due", lambda *a, **kw: True)
    claims: list[str] = []
    monkeypatch.setattr(sched_worker, "_claim_entry", lambda e, now, **kw: (claims.append(e["id"]) or ("tok", False, None, {"status": "running"})))
    monkeypatch.setattr(sched_worker, "_spawn", lambda e, log_dir: SimpleNamespace(pid=1234))
    monkeypatch.setattr(sched_worker, "_complete_claim", lambda eid, tok: {"status": "done"})
    monkeypatch.setattr(sched_worker, "_logs_dir", lambda: str(tmp_path / "logs"))

    fixed_now = dt.datetime(2026, 12, 8, 12, 0)
    assert sched_worker._tick({}, now=fixed_now, lock_adapter=lock_adp, worker_id="wA") == 1
    assert sched_worker._tick({}, now=fixed_now, lock_adapter=lock_adp, worker_id="wB") == 0
    assert claims == ["cron_1"]
    lock_adp.close()


def test_repo_code_graph_tool_cache_health_spill_router_and_json_repair(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    clear_repo_code_index_cache()

    # 1) repo_code_graph tool search + call graph + workspace boundary validation
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod.py").write_text(
        "def leaf():\n    return 1\n\ndef entry():\n    return leaf()\n",
        encoding="utf-8",
    )
    tool_res = asyncio.run(repo_graph.repo_code_graph.execute("call-1", {"action": "search_symbols", "query": "leaf", "root": str(repo)}, None, None))
    assert tool_res.is_error is False
    assert json.loads(tool_res.content[0].text)["count"] == 1
    cg_res = repo_graph._repo_code_graph_impl("call_graph", "entry", root=str(repo))
    assert any(e["callee"] == "leaf" for e in cg_res["edges"])
    with pytest.raises(ValueError, match="escapes"):
        repo_graph._repo_code_graph_impl("search_symbols", "x", root=str(tmp_path), allowed_root=repo)
    clear_repo_code_index_cache()

    # 2) UsageLedger.cache_health_summary + GET /api/usage/cache-health
    ledger = UsageLedger(tmp_path / "usage.db")
    ledger.append(UsageEvent(
        ts=100.0, tokens_known=True, input_tokens=100, output_tokens=20,
        cache_read_tokens=800, cache_write_tokens=100, cost_source="table",
        workspace_id="ws-cache", tenant_id="ws-cache",
    ))
    summary = ledger.cache_health_summary(workspace_id="ws-cache")
    assert summary["cache_hit_ratio"] == 0.8 and summary["total_requests"] == 1

    app = FastAPI()
    auth = owner_authority("owner/install/0123456789abcdef")

    @app.middleware("http")
    async def _inject(request: Request, call_next):
        request.scope.setdefault("state", {})["authority"] = auth
        return await call_next(request)

    monkeypatch.setattr(usage_routes, "_ledger", lambda: ledger)
    usage_routes.register(app)

    async def _call():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r = await client.get("/api/usage/cache-health?workspace_id=ws-cache")
            assert r.status_code == 200
            assert r.json()["cache_hit_ratio"] == 0.8

    asyncio.run(_call())
    ledger.close()

    # 3) Dynamic context-headroom spill budgeting
    tok = spill.set_window(100_000, output_weight=10_000, occupancy_ratio=0.0)
    try:
        assert spill.result_cap() == 10_000
        assert spill.result_cap(occupancy_ratio=0.75) == 6_000
        assert spill.result_cap(occupancy_ratio=0.90) == 3_500
    finally:
        spill.reset_window(tok)

    # 4) AdaptiveModelRouter EWMA ranking & cooldown
    clk = {"t": 10.0}
    router = AdaptiveModelRouter(alpha=0.5, error_cooldown_s=30.0, clock=lambda: clk["t"])
    c_fast = ModelRouteCandidate("anthropic", "claude-sonnet", cost_per_1k=0.003)
    c_slow = ModelRouteCandidate("openai", "gpt-4o", cost_per_1k=0.005)
    router.record_outcome("anthropic", "claude-sonnet", latency_ms=120.0, ok=True)
    router.record_outcome("openai", "gpt-4o", latency_ms=900.0, ok=False)
    assert router.select_best([c_slow, c_fast]) == c_fast

    # 5) Zero-cost deterministic JSON repair
    messy = 'Here is the JSON:\n```json\n{"status": "ok", "items": [1, 2,],}\n```\nDone.'
    repaired = repair_json_candidate(messy)
    assert json.loads(repaired) == {"status": "ok", "items": [1, 2]}
    out_spec = JsonSchemaOutput(schema={
        "type": "object",
        "properties": {"status": {"type": "string"}, "items": {"type": "array"}},
        "required": ["status", "items"],
        "additionalProperties": False,
    })
    assert parse_and_validate_json_with_repair(messy, out_spec) == {"status": "ok", "items": [1, 2]}
