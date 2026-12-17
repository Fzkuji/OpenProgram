"""Wave 13F-2 tests: Postgres RelationalStore, swarm/workflow/fleet HA, online PITR restore, router, DLP & metrics."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from openprogram.models.providers.streaming.routing import (
    AdaptiveModelRouter,
    ModelRouteCandidate,
)
from openprogram.models.usage.context import usage_scope
from openprogram.operations.backup import create_pitr_checkpoint, restore_pitr_checkpoint
from openprogram.operations.pr_watchdog import CICheckResult, PRWatchdogService
from openprogram.operations.telemetry.metrics_export import RuntimeMetricsRegistry
from openprogram.operations.worker.fleet import WorkerRegistry
from openprogram.runtime.tool_calls.screening import screen
from openprogram.runtime.conversation.peer_agents.swarm_orchestrator import (
    DistributedSwarmOrchestrator,
    SwarmTaskOutcome,
    SwarmTaskSpec,
)
from openprogram.runtime.execution import ExecutionStore
from openprogram.runtime.execution.workflow_engine import (
    StepDefinition,
    WorkflowDefinition,
    WorkflowEngine,
    WorkflowRegistry,
    WorkflowRunRecord,
    WorkflowStateStore,
)
from openprogram.state.backend_adapter import LocalSQLiteStateAdapter
from openprogram.state.safeguards.dlp import (
    DLPPolicy,
    get_anomaly_detector,
    get_dlp_engine,
    reset_dlp_engine,
)
from openprogram.state.relational import RelationalStore, SchemaMigration, _translate_sql_to_postgres
from openprogram.state.store.project.work_board import close_work_boards


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    return state


def test_relational_store_token_scanner_savepoints_and_pg_advisory_locks(tmp_path):
    # 1) Token-aware SQLite->Postgres translation preserves literals & comments
    sql = (
        "/* REAL BLOB ? 100% */ "
        "INSERT OR IGNORE INTO items (id, title, score, raw) "
        "VALUES (?, 'REAL BLOB 50%?', ?, ?) -- trailing ? comment"
    )
    translated = _translate_sql_to_postgres(sql)
    assert "'REAL BLOB 50%?'" in translated
    assert "/* REAL BLOB ? 100% */" in translated
    assert "-- trailing ? comment" in translated
    assert "ON CONFLICT DO NOTHING" in translated
    assert translated.count("%s") == 3

    ddl = "CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, r REAL, b BLOB, name TEXT);"
    pg_ddl = _translate_sql_to_postgres(ddl)
    assert "BIGSERIAL PRIMARY KEY" in pg_ddl
    assert "DOUBLE PRECISION" in pg_ddl
    assert "BYTEA" in pg_ddl

    like_sql = "SELECT 10 % 3 = ? WHERE title LIKE '%'"
    assert _translate_sql_to_postgres(like_sql) == "SELECT 10 %% 3 = %s WHERE title LIKE '%'"

    # 2) Nested SAVEPOINT rollback inside SQLite RelationalStore
    store = RelationalStore(dialect="sqlite", db_path=tmp_path / "rel.sqlite", store_name="rel")
    try:
        store.apply_migrations(
            "rel",
            [SchemaMigration(version=1, description="init", sql_sqlite="CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")],
        )
        with store.transaction():
            store.execute("INSERT INTO kv (k, v) VALUES (?, ?)", ("outer", "1"))
            with pytest.raises(RuntimeError), store.transaction():
                store.execute("INSERT INTO kv (k, v) VALUES (?, ?)", ("inner", "2"))
                raise RuntimeError("abort inner only")
        rows = store.fetchall("SELECT k FROM kv ORDER BY k")
        assert [r["k"] for r in rows] == ["outer"]
    finally:
        store.close()

    # 3) Postgres advisory lock, autocommit=True, & rollback recovery on execute error
    pg_calls: list[tuple[str, tuple[Any, ...]]] = []

    class _FakeCursor:
        description = None

        def fetchone(self):
            return None

        def fetchall(self):
            return []

    class _FakePGConn:
        autocommit = True

        def __init__(self) -> None:
            self.rollbacks = 0

        def execute(self, sql_str: str, params: tuple[Any, ...] = ()):
            pg_calls.append((sql_str, params))
            if "RAISE_ERR" in sql_str:
                raise RuntimeError("boom")
            return _FakeCursor()

        def rollback(self) -> None:
            self.rollbacks += 1

        def commit(self) -> None:
            pass

        def close(self) -> None:
            pass

    fake_conn = _FakePGConn()
    pg_store = RelationalStore(dialect="postgres", conn=fake_conn, store_name="pg_test")
    try:
        with pytest.raises(RuntimeError):
            pg_store.execute("SELECT RAISE_ERR")
        assert fake_conn.rollbacks == 1
        pg_store.apply_migrations(
            "pg_test",
            [
                SchemaMigration(
                    version=1,
                    description="m1",
                    sql_sqlite="CREATE TABLE t2 (id INTEGER PRIMARY KEY AUTOINCREMENT)",
                    sql_postgres="CREATE TABLE t2 (id BIGSERIAL PRIMARY KEY)",
                )
            ],
        )
        sql_log = [c[0] for c in pg_calls]
        assert any("pg_advisory_lock" in s for s in sql_log)
        assert any("pg_advisory_unlock" in s for s in sql_log)
    finally:
        pg_store.close()


def test_swarm_orchestrator_budgets_workboard_isolation_and_merge_offload(tmp_path):
    state = tmp_path / "state"
    adapter = LocalSQLiteStateAdapter(state / "kv.sqlite")
    orch = DistributedSwarmOrchestrator(adapter=adapter, state_dir=state)
    try:
        # 1) Workspace-isolated work boards (same project_id under different workspaces never collide)
        rec_a = orch.create_swarm(
            project_id="app",
            workspace_id="ws-a",
            tasks=[SwarmTaskSpec(task_id="t1", title="T1", prompt="p1")],
        )
        rec_b = orch.create_swarm(
            project_id="app",
            workspace_id="ws-b",
            tasks=[SwarmTaskSpec(task_id="t1", title="T1", prompt="p1")],
        )
        assert orch._board("app", workspace_id="ws-a").db_path != orch._board("app", workspace_id="ws-b").db_path

        # 2) Per-task max_budget_usd enforcement & DAG cascade
        cap_swarm = orch.create_swarm(
            project_id="cap",
            workspace_id="ws-a",
            tasks=[
                SwarmTaskSpec(task_id="step1", title="S1", prompt="p1", max_budget_usd=0.05),
                SwarmTaskSpec(task_id="step2", title="S2", prompt="p2", depends_on=("step1",)),
            ],
        )

        async def _run_over_task(spec: SwarmTaskSpec, _ctx: dict[str, Any]) -> SwarmTaskOutcome:
            return SwarmTaskOutcome(task_id=spec.task_id, status="completed", cost_usd=0.25)

        res1 = asyncio.run(orch.run_swarm(cap_swarm.swarm_id, executor=_run_over_task))
        assert res1.status == "failed"
        assert res1.tasks["step1"]["status"] == "failed"
        assert "task budget exceeded" in (res1.tasks["step1"]["error"] or "")
        assert res1.tasks["step2"]["status"] == "cancelled"

        # 3) Total budget_exceeded trips even when second task is already queued
        q_swarm = orch.create_swarm(
            project_id="qb",
            workspace_id="ws-a",
            total_budget_usd=0.10,
            max_concurrency=1,
            tasks=[
                SwarmTaskSpec(task_id="q1", title="Q1", prompt="p1"),
                SwarmTaskSpec(task_id="q2", title="Q2", prompt="p2"),
            ],
        )

        async def _run_q(spec: SwarmTaskSpec, _ctx: dict[str, Any]) -> SwarmTaskOutcome:
            return SwarmTaskOutcome(task_id=spec.task_id, status="completed", cost_usd=0.15)

        res2 = asyncio.run(orch.run_swarm(q_swarm.swarm_id, executor=_run_q))
        assert res2.status == "budget_exceeded"
        assert res2.tasks["q2"]["status"] == "cancelled"

        assert rec_a.swarm_id != rec_b.swarm_id
    finally:
        close_work_boards()
        adapter.close()


def test_pitr_restore_online_backup_keeps_live_handles_coherent(tmp_path):
    state = tmp_path / "state"
    db_file = state / "workflows.sqlite"
    db_file.parent.mkdir(parents=True, exist_ok=True)
    live_conn = sqlite3.connect(str(db_file), check_same_thread=False)
    live_conn.execute("PRAGMA journal_mode=WAL")
    live_conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
    live_conn.execute("INSERT INTO items (id, val) VALUES (1, 'v1')")
    live_conn.commit()

    try:
        ckpt = create_pitr_checkpoint(label="before-mutation", state_dir=state)
        live_conn.execute("UPDATE items SET val = 'corrupted' WHERE id = 1")
        live_conn.execute("INSERT INTO items (id, val) VALUES (2, 'extra')")
        live_conn.commit()

        restored = restore_pitr_checkpoint(str(ckpt["checkpoint_id"]), state_dir=state)
        assert "workflows.sqlite" in restored

        # Live open handle remains valid for both reads & subsequent writes
        rows = live_conn.execute("SELECT id, val FROM items ORDER BY id").fetchall()
        assert rows == [(1, "v1")]
        live_conn.execute("INSERT INTO items (id, val) VALUES (3, 'post-restore')")
        live_conn.commit()
        assert live_conn.execute("SELECT val FROM items WHERE id = 3").fetchone() == ("post-restore",)
    finally:
        live_conn.close()


def test_pr_watchdog_pending_ci_fleet_drain_and_router_merge(tmp_path, monkeypatch):
    state = _isolate_home(tmp_path, monkeypatch)

    # 1) PRWatchdogService treats queued/in_progress CI as pending (not passed)
    svc = PRWatchdogService(db_path=state / "wd.sqlite")
    try:
        repo = tmp_path / "repo"
        repo.mkdir(exist_ok=True)
        run = svc.create_run(repo_path=str(repo), branch="feat/ci")
        res = svc.evaluate_and_heal(
            run["run_id"],
            verifier_fn=lambda _r: {"passed": True, "checks": 2, "failures": []},
            ci_fetcher=lambda _r: [CICheckResult(name="tests", status="in_progress", conclusion="")],
        )
        assert res["status"] == "pending"
        assert res["ready_to_merge"] is False
    finally:
        svc.close()

    # 2) WorkerRegistry sticky drain survives concurrent heartbeat & clean stop_heartbeat_loop
    adapter = LocalSQLiteStateAdapter(state / "fleet_kv.sqlite")
    reg = WorkerRegistry(adapter=adapter)
    try:
        reg.register("w1", host="h1", pid=100, capabilities=("workflows",))
        reg.mark_draining("w1")
        hb = reg.heartbeat("w1", active_jobs=2)
        assert hb is not None and hb.draining is True
        reg.start_heartbeat_loop("w1", interval_s=0.5)
        reg.stop_heartbeat_loop()
    finally:
        adapter.close()

    # 3) AdaptiveModelRouter sample-weighted sync & cross-worker KV prefix affinity pin
    r_kv = LocalSQLiteStateAdapter(state / "router_kv.sqlite")
    try:
        now = [1000.0]
        r1 = AdaptiveModelRouter(adapter=r_kv, clock=lambda: now[0], wall_clock=lambda: now[0])
        r2 = AdaptiveModelRouter(adapter=r_kv, clock=lambda: now[0], wall_clock=lambda: now[0])

        for _ in range(50):
            r1.record_outcome("anthropic", "claude-sonnet", latency_ms=100.0, ok=True)
        now[0] += 5.0
        # Fresh peer r2 records only 1 slow sample: sync_from_shared must blend, not wipe r1's 50 samples
        r2.record_outcome("anthropic", "claude-sonnet", latency_ms=1000.0, ok=True)
        r1.sync_from_shared()
        snap = {(s["provider"], s["model_id"]): s for s in r1.snapshot()}
        assert snap[("anthropic", "claude-sonnet")]["ewma_latency_ms"] < 200.0

        # Cross-worker KV prefix pin influences r2 even though r1 recorded it
        r1.record_prefix_affinity("pref-1", "openai", "gpt-4o", ttl_s=60.0)
        cand_pinned = ModelRouteCandidate(provider="openai", model_id="gpt-4o")
        cand_other = ModelRouteCandidate(provider="google", model_id="gemini-2.5")
        assert r2.health_score(cand_pinned, prefix_key="pref-1") < r2.health_score(cand_other, prefix_key="pref-1")
    finally:
        r_kv.close()


def test_workflow_engine_lease_reconcile_dlq_resume_and_dlp_metrics(tmp_path, monkeypatch):
    state = _isolate_home(tmp_path, monkeypatch)
    reset_dlp_engine()

    exec_store = ExecutionStore(state / "exec.sqlite")
    wf_state = WorkflowStateStore(state / "wf_state.sqlite")
    adapter = LocalSQLiteStateAdapter(state / "wf_kv.sqlite")
    try:
        reg_wf = WorkflowRegistry()
        reg_wf.register(
            WorkflowDefinition(
                name="wf_ok",
                steps_factory=lambda data: [
                    StepDefinition(name="s1", fn=lambda _i: {"done": True}),
                ],
            )
        )
        eng = WorkflowEngine(
            registry=reg_wf,
            state_store=wf_state,
            execution_store=exec_store,
            lock_adapter=adapter,
            worker_id="w-reconcile",
        )
        # 1) reconcile_startup skips running workflows with an active distributed lease
        wf_state.upsert_run(
            WorkflowRunRecord(
                execution_id="wf-active-peer",
                attempt_id="att-1",
                workflow_name="wf_ok",
                session_id="sess-1",
                status="running",
                input_data={},
                outputs={},
                suspended_signal=None,
                retry_count=0,
                max_retries=0,
                last_error=None,
                created_at=100.0,
                updated_at=100.0,
            )
        )
        assert adapter.acquire("workflow:wf-active-peer", owner="peer-worker-2", ttl_s=60.0) is True
        assert eng.reconcile_startup() == 0
        assert wf_state.get_run("wf-active-peer").status == "running"

        # 2) process_next_queued_workflow immediately dead-letters missing workflows without retries
        adapter.enqueue("workflows", b'{"workflow_name":"does_not_exist","input_data":{},"session_id":"s"}')
        miss = asyncio.run(eng.process_next_queued_workflow(max_attempts=3, queue_adapter=adapter))
        assert miss is not None
        assert miss["status"] == "dead_lettered"
        assert miss["acked"] is True

        # 3) resume_from_signal restores "suspended" status if definition missing
        wf_state.upsert_run(
            WorkflowRunRecord(
                execution_id="wf-susp-missing",
                attempt_id="att-2",
                workflow_name="removed_wf",
                session_id="sess-2",
                status="suspended",
                input_data={},
                outputs={},
                suspended_signal="approval",
                retry_count=0,
                max_retries=0,
                last_error=None,
                created_at=100.0,
                updated_at=100.0,
            )
        )
        with pytest.raises(KeyError):
            asyncio.run(eng.resume_from_signal("wf-susp-missing", "approval"))
        assert wf_state.get_run("wf-susp-missing").status == "suspended"
        assert wf_state.get_run("wf-susp-missing").suspended_signal == "approval"

        # 4) Screening a result picks up workspace_id from usage_scope and bounds caches
        dlp = get_dlp_engine()
        dlp.set_policy(DLPPolicy(enabled=True, mode="redact"), workspace_id="ws-dlp")

        @dataclass
        class _FakeResult:
            content: list[Any]
            details: dict[str, Any]
            is_error: bool = False

            def model_copy(self, *, update: dict[str, Any]):
                data = {"content": self.content, "details": self.details, "is_error": self.is_error, **update}
                return _FakeResult(**data)

        class _TextPart(SimpleNamespace):
            def model_copy(self, *, update: dict[str, Any]):
                return _TextPart(type=self.type, text=update.get("text", self.text))

        call = SimpleNamespace(id="call-dlp", name="bash", arguments={})
        res = _FakeResult(
            content=[_TextPart(type="text", text="secret=sk-1234567890abcdefghijklmnop")],
            details={},
        )
        with usage_scope(workspace_id="ws-dlp"):
            scrubbed = screen(call, res)
        assert "sk-1234567890abcdefghijklmnop" not in scrubbed.content[0].text
        assert dlp._compiled_cache is not None
        assert get_anomaly_detector() is not None

        # 5) RuntimeMetricsRegistry rejects negative counters, evicts stale types, and validates histogram buckets
        reg = RuntimeMetricsRegistry(max_series=16)
        with pytest.raises(ValueError, match="non-negative"):
            reg.inc("bad_counter", -1.0)
        reg.observe_histogram("lat_ms", 12.0, buckets=(10.0, 50.0))
        with pytest.raises(ValueError, match="buckets mismatch"):
            reg.observe_histogram("lat_ms", 15.0, buckets=(5.0, 100.0))
        for i in range(20):
            reg.set_gauge(f"ephemeral_g_{i}", float(i))
        assert "ephemeral_g_0" not in reg._metric_types
    finally:
        reset_dlp_engine()
        adapter.close()
        wf_state.close()
        if hasattr(exec_store, "close"):
            exec_store.close()
