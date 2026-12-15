"""Wave 13A tests: RelationalStore Postgres parity, WorkerRegistry fleet drain, WorkflowEngine queues & DistributedSwarmOrchestrator."""
from __future__ import annotations

import asyncio
from pathlib import Path
import re
import sqlite3
import subprocess

from fastapi import FastAPI
import pytest
from starlette.testclient import TestClient

from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import (
    get_api_key_store,
    reset_api_key_store,
)
from openprogram.interfaces.server.routes.execution import swarms as _routes_swarms
from openprogram.interfaces.server.routes.settings import system as _routes_system
from openprogram.models.usage.event import UsageEvent
from openprogram.models.usage.ledger import UsageLedger
from openprogram.operations.billing import BillingPeriodStore
from openprogram.operations.worker.fleet import (
    WorkerRegistry,
    get_worker_registry,
    reset_worker_registry,
)
from openprogram.runtime.conversation.peer_agents.swarm_orchestrator import (
    DistributedSwarmOrchestrator,
    SwarmTaskOutcome,
    SwarmTaskSpec,
    reset_swarm_orchestrator,
)
from openprogram.runtime.execution import ExecutionStore
from openprogram.runtime.execution.workflow_engine import (
    WorkflowDefinition,
    WorkflowEngine,
    WorkflowRegistry,
    WorkflowRunRecord,
    WorkflowStateStore,
)
from openprogram.runtime.execution.workflows import StepDefinition
from openprogram.state.backend_adapter import (
    LocalSQLiteStateAdapter,
    reset_state_backend_adapter,
)
from openprogram.state.org_hierarchy import OrgHierarchyStore, PolicySpec
from openprogram.state.relational import RelationalStore, SchemaMigration
from openprogram.state.store.project.work_board import close_work_boards


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=frozenset({"http://127.0.0.1:18100"}),
    )


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now


class _FakePGConn:
    """In-memory SQLite connection asserting Postgres-translated SQL executes cleanly."""

    def __init__(self) -> None:
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.row_factory = None
        self.seen_sql: list[str] = []

    def execute(self, sql: str, params=()):
        self.seen_sql.append(sql)
        assert "?" not in sql, f"untranslated placeholder in Postgres SQL: {sql}"
        if re.fullmatch(r"\s*ALTER TABLE \w+ DROP CONSTRAINT IF EXISTS \w+;?\s*", sql):
            # SQLite has no named constraints to drop: Postgres's default
            # <table>_<column>_key names nothing here.
            return self.db.execute("SELECT 1")
        local = (
            sql.replace("DOUBLE PRECISION", "REAL")
            .replace("BYTEA", "BLOB")
            .replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
            .replace("ADD COLUMN IF NOT EXISTS", "ADD COLUMN")
            .replace("%s", "?")
        )
        return self.db.execute(local, params)

    def commit(self) -> None:
        self.db.commit()

    def rollback(self) -> None:
        self.db.rollback()

    def close(self) -> None:
        self.db.close()


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state_dir))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(state_dir))
    monkeypatch.delenv("OPENPROGRAM_RELATIONAL_BACKEND", raising=False)
    monkeypatch.delenv("OPENPROGRAM_POSTGRES_DSN", raising=False)
    reset_worker_registry()
    reset_swarm_orchestrator()
    reset_state_backend_adapter()
    reset_api_key_store()
    yield
    close_work_boards()
    reset_api_key_store()
    reset_swarm_orchestrator()
    reset_worker_registry()
    reset_state_backend_adapter()


def test_relational_store_migrations_and_postgres_dialect_stores(tmp_path: Path) -> None:
    # 1. SQLite RelationalStore idempotent versioned migrations
    rel_sql = RelationalStore(dialect="sqlite", db_path=tmp_path / "migs.sqlite", store_name="test")
    try:
        migs = [
            SchemaMigration(version=1, description="init", sql_sqlite="CREATE TABLE items (id TEXT PRIMARY KEY, val REAL);"),
            SchemaMigration(version=2, description="add_tag", sql_sqlite="ALTER TABLE items ADD COLUMN tag TEXT DEFAULT '';"),
        ]
        assert rel_sql.apply_migrations("test", migs) == [1, 2]
        assert rel_sql.apply_migrations("test", migs) == []
        assert rel_sql.applied_versions("test") == (1, 2)
        assert rel_sql.health_check()["ok"] is True
    finally:
        rel_sql.close()

    # 2. Postgres-dialect RelationalStore powers OrgHierarchyStore, BillingPeriodStore & WorkflowStateStore
    pg_org_rel = RelationalStore(dialect="postgres", conn=_FakePGConn(), store_name="org")
    org_store = OrgHierarchyStore(relational=pg_org_rel)
    pg_bill_rel = RelationalStore(dialect="postgres", conn=_FakePGConn(), store_name="billing")
    bill_store = BillingPeriodStore(relational=pg_bill_rel)
    pg_wf_rel = RelationalStore(dialect="postgres", conn=_FakePGConn(), store_name="wf")
    wf_store = WorkflowStateStore(relational=pg_wf_rel)
    ledger = UsageLedger(tmp_path / "usage.sqlite")
    try:
        org_store.create_org("org_pg", "PG Org", policy=PolicySpec(spend_cap_usd=10.0))
        org_store.create_workspace("ws_pg", "org_pg", "PG WS")
        eff = org_store.resolve_policy(org_id="org_pg", workspace_id="ws_pg")
        assert eff.spend_cap_usd == 10.0

        ledger.append(
            UsageEvent(
                ts=1_700_000_100.0,
                workspace_id="ws_pg",
                provider="anthropic",
                model_id="claude-sonnet-4",
                call_kind="turn",
                input_tokens=50,
                output_tokens=20,
                total_tokens=70,
                cost_total=0.04,
                cost_source="catalog",
            )
        )
        p = bill_store.finalize_period("ws_pg", 1_700_000_000.0, 1_700_001_000.0, ledger=ledger)
        assert bill_store.verify_integrity(p.period_id) is True

        wf_store.upsert_run(
            WorkflowRunRecord(
                execution_id="ex_pg_1",
                attempt_id="att_pg_1",
                workflow_name="demo",
                session_id="s1",
                status="completed",
                input_data={"x": 1},
                outputs={"y": 2},
            )
        )
        loaded = wf_store.get_run("ex_pg_1")
        assert loaded is not None and loaded.outputs == {"y": 2}
    finally:
        ledger.close()
        wf_store.close()
        bill_store.close()
        org_store.close()


def test_worker_fleet_registry_drain_and_system_routes(tmp_path: Path) -> None:
    clock = _FakeClock(1000.0)
    adapter = LocalSQLiteStateAdapter(tmp_path / "fleet.db", clock=clock)
    try:
        reg = WorkerRegistry(adapter=adapter, clock=clock)
        reg.register("w_busy", capabilities=("workflows", "swarms"), max_concurrency=4, ttl_s=30.0)
        reg.register("w_idle", capabilities=("workflows", "swarms"), max_concurrency=4, ttl_s=30.0)
        reg.heartbeat("w_busy", active_jobs=3)
        reg.heartbeat("w_idle", active_jobs=0)

        picked = reg.select_worker(capability="swarms")
        assert picked is not None and picked.worker_id == "w_idle"

        # Draining excludes w_idle cleanly
        drained = reg.mark_draining("w_idle")
        assert drained is not None and drained.draining is True
        assert reg.select_worker(capability="swarms").worker_id == "w_busy"  # type: ignore[union-attr]

        # Advancing clock past TTL drops stale nodes
        clock.now += 40.0
        assert reg.list_workers(include_stale=False) == []
        adapter.enqueue("workflows", b"{}")
        summary = reg.cluster_summary()
        assert summary["healthy"] == 0
        assert summary["queues"]["workflows"]["ready"] == 1
    finally:
        adapter.close()

    # REST routes + auth
    app = FastAPI()
    _routes_system.register(app)
    fleet_reg = get_worker_registry()
    fleet_reg.register("worker-http-1", capabilities=("workflows", "swarms"))
    keys = get_api_key_store()
    raw_read, _ = keys.issue_key("ops-reader", scopes=("read:*",))
    raw_admin, _ = keys.issue_key("ops-admin", scopes=("read:*", "system:reload"))
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    assert client.get("/api/system/workers").status_code == 401
    list_res = client.get("/api/system/workers", headers={"Authorization": f"Bearer {raw_read}"})
    assert list_res.status_code == 200
    assert any(w["worker_id"] == "worker-http-1" for w in list_res.json()["workers"])

    assert (
        client.post(
            "/api/system/workers/worker-http-1/drain",
            headers={"Authorization": f"Bearer {raw_read}"},
        ).status_code
        == 403
    )
    drain_res = client.post(
        "/api/system/workers/worker-http-1/drain",
        headers={"Authorization": f"Bearer {raw_admin}"},
    )
    assert drain_res.status_code == 200
    assert drain_res.json()["worker"]["draining"] is True


def test_workflow_engine_distributed_queue_retry_and_dlq(tmp_path: Path) -> None:
    exec_store = ExecutionStore(tmp_path / "exec.sqlite")
    state_store = WorkflowStateStore(tmp_path / "wf.sqlite")
    adapter = LocalSQLiteStateAdapter(tmp_path / "wf_queue.db")
    reg = WorkflowRegistry()
    reg.register(
        WorkflowDefinition(
            name="ok_wf",
            steps_factory=lambda data: [StepDefinition(name="s1", fn=lambda ctx: {"doubled": int(ctx["n"]) * 2})],
        )
    )
    attempts_seen = {"n": 0}

    def _flaky_step(_ctx):
        attempts_seen["n"] += 1
        raise RuntimeError("boom")

    reg.register(
        WorkflowDefinition(
            name="fail_wf",
            max_retries=0,
            steps_factory=lambda _d: [StepDefinition(name="f1", fn=_flaky_step)],
        )
    )
    engine = WorkflowEngine(registry=reg, state_store=state_store, execution_store=exec_store)
    try:
        # Enqueue with dedupe_key
        jid1 = engine.enqueue_workflow("ok_wf", {"n": 7}, dedupe_key="dk_1", queue_adapter=adapter)
        jid2 = engine.enqueue_workflow("ok_wf", {"n": 7}, dedupe_key="dk_1", queue_adapter=adapter)
        assert jid1 == jid2
        assert engine.queue_depth(queue_adapter=adapter)["ready"] == 1

        res = asyncio.run(engine.process_next_queued_workflow(consumer="pod-1", queue_adapter=adapter))
        assert res is not None and res["status"] == "completed" and res["acked"] is True
        assert engine.queue_depth(queue_adapter=adapter)["total"] == 0

        # Failure schedules retry on attempt 1, dead-letters on attempt 2 (max_attempts=2)
        engine.enqueue_workflow("fail_wf", {}, queue_adapter=adapter)
        r1 = asyncio.run(
            engine.process_next_queued_workflow(consumer="pod-1", max_attempts=2, retry_delay_s=0.0, queue_adapter=adapter)
        )
        assert r1 is not None and r1["status"] == "retry_scheduled" and r1["acked"] is False
        r2 = asyncio.run(
            engine.process_next_queued_workflow(consumer="pod-1", max_attempts=2, retry_delay_s=0.0, queue_adapter=adapter)
        )
        assert r2 is not None and r2["status"] == "dead_lettered" and r2["acked"] is True
        assert attempts_seen["n"] == 2
        assert len(engine.list_dlq()) >= 1
    finally:
        state_store.close()
        adapter.close()


def test_distributed_swarm_dag_budget_automerge_rest_and_sdk(tmp_path: Path) -> None:
    adapter = LocalSQLiteStateAdapter(tmp_path / "swarm.db")
    try:
        orch = DistributedSwarmOrchestrator(adapter=adapter, state_dir=tmp_path / "boards")

        # 1. Cycle detection
        with pytest.raises(ValueError, match="cycle"):
            orch.create_swarm(
                tasks=[
                    SwarmTaskSpec(task_id="a", title="A", prompt="a", depends_on=("b",)),
                    SwarmTaskSpec(task_id="b", title="B", prompt="b", depends_on=("a",)),
                ]
            )

        # 2. Fan-out/fan-in DAG + auto_merge over real temp git branches
        repo = tmp_path / "swarm_repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "dev@example.com")
        _git(repo, "config", "user.name", "Dev")
        (repo / "base.py").write_text("BASE = 1\n", encoding="utf-8")
        _git(repo, "add", "base.py")
        _git(repo, "commit", "-m", "base")

        _git(repo, "checkout", "-b", "swarm/b1")
        (repo / "mod_a.py").write_text("A = 10\n", encoding="utf-8")
        _git(repo, "add", "mod_a.py")
        _git(repo, "commit", "-m", "branch a")
        _git(repo, "checkout", "-")

        _git(repo, "checkout", "-b", "swarm/b2")
        (repo / "mod_b.py").write_text("B = 20\n", encoding="utf-8")
        _git(repo, "add", "mod_b.py")
        _git(repo, "commit", "-m", "branch b")
        _git(repo, "checkout", "-")

        rec = orch.create_swarm(
            project_id="proj_sw",
            workspace_id="ws_sw",
            tasks=[
                SwarmTaskSpec(task_id="t1", title="Root 1", prompt="build A", worktree_branch="swarm/b1"),
                SwarmTaskSpec(task_id="t2", title="Root 2", prompt="build B", worktree_branch="swarm/b2"),
                SwarmTaskSpec(task_id="t3", title="Synth", prompt="combine", depends_on=("t1", "t2")),
            ],
            max_concurrency=2,
            total_budget_usd=5.0,
            auto_merge=True,
            source_repo=str(repo),
            base_ref="HEAD",
            integration_branch="swarm/integrated",
        )

        async def _exec(spec: SwarmTaskSpec, ctx: dict) -> SwarmTaskOutcome:
            await asyncio.sleep(0)
            if spec.task_id == "t3":
                assert ctx["dependency_outputs"] == {"t1": {"val": 1}, "t2": {"val": 2}}
            return SwarmTaskOutcome(
                task_id=spec.task_id,
                status="completed",
                output={"val": 1 if spec.task_id == "t1" else (2 if spec.task_id == "t2" else 3)},
                cost_usd=0.25,
                tokens_used=100,
                worker_id=ctx["worker_id"],
            )

        done = asyncio.run(orch.run_swarm(rec.swarm_id, executor=_exec))
        assert done.status == "completed"
        assert done.spent_usd == pytest.approx(0.75)
        assert done.total_tokens == 300
        assert done.merge_result is not None
        assert done.merge_result["merged_branches"] == ["swarm/b1", "swarm/b2"]

        # 3. Budget guardrail stops downstream task
        bud = orch.create_swarm(
            project_id="proj_bud",
            tasks=[
                SwarmTaskSpec(task_id="r1", title="Expensive", prompt="go"),
                SwarmTaskSpec(task_id="r2", title="Child", prompt="wait", depends_on=("r1",)),
            ],
            total_budget_usd=0.10,
        )
        bud_done = asyncio.run(
            orch.run_swarm(
                bud.swarm_id,
                executor=lambda spec, ctx: SwarmTaskOutcome(
                    task_id=spec.task_id, status="completed", output="x", cost_usd=0.15, tokens_used=50
                ),
            )
        )
        assert bud_done.status == "budget_exceeded"
        assert bud_done.tasks["r2"]["status"] == "cancelled"

        # 4. REST routes & workspace isolation + SDK parity check
        app = FastAPI()
        _routes_swarms.register(app)
        keys = get_api_key_store()
        tok_a, _ = keys.issue_key("alpha-sw", workspace_id="ws_alpha", scopes=("read:*", "chat:write"))
        tok_b, _ = keys.issue_key("beta-sw", workspace_id="ws_beta", scopes=("read:*", "chat:write"))
        client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

        assert client.get("/api/swarms").status_code == 401
        created = client.post(
            "/api/swarms",
            headers={"Authorization": f"Bearer {tok_a}"},
            json={
                "project_id": "proj_api",
                "tasks": [{"task_id": "s1", "title": "API task", "prompt": "do work"}],
            },
        )
        assert created.status_code == 201
        sw_id = created.json()["swarm"]["swarm_id"]

        assert (
            client.get(f"/api/swarms/{sw_id}", headers={"Authorization": f"Bearer {tok_b}"}).status_code
            == 403
        )
        assert (
            client.post(f"/api/swarms/{sw_id}/cancel", headers={"Authorization": f"Bearer {tok_b}"}).status_code
            == 403
        )
        cancelled = client.post(
            f"/api/swarms/{sw_id}/cancel",
            headers={"Authorization": f"Bearer {tok_a}"},
        )
        assert cancelled.status_code == 200
        assert cancelled.json()["swarm"]["status"] == "cancelled"

        # SDK exposes all new Wave 13A sync methods
        sdk_client = OpenProgram(start=False)
        try:
            for m in ("create_swarm", "list_swarms", "get_swarm", "cancel_swarm", "list_workers", "drain_worker"):
                assert callable(getattr(sdk_client, m))
        finally:
            sdk_client.close()
    finally:
        adapter.close()
