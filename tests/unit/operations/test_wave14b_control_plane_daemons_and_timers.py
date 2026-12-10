"""Wave 14B tests: ControlPlaneDaemons, durable workflow timers, concurrent batch drainer, sandbox reaper & CAS router sync."""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

from openprogram.models.providers.streaming.routing import AdaptiveModelRouter
from openprogram.operations import sandbox_manager
from openprogram.operations.sandbox_manager import SandboxManager
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
from openprogram.operations.worker.fleet import WorkerRegistry
from openprogram.operations.worker.idle_reaper import IdleResourceReaper
from openprogram.runtime.conversation.peer_agents.swarm_orchestrator import (
    DistributedSwarmOrchestrator,
    SwarmTaskOutcome,
    SwarmTaskSpec,
)
from openprogram.runtime.execution import ExecutionStore
from openprogram.runtime.execution.workflow_engine import (
    WorkflowDefinition,
    WorkflowEngine,
    WorkflowRegistry,
    WorkflowStateStore,
    get_workflow_engine,
    reset_workflow_engine,
)
from openprogram.runtime.execution.workflows import StepDefinition
from openprogram.runtime.permissions.authority import local_owner_authority
from openprogram.runtime.scheduler import service as sched_service
from openprogram.runtime.scheduler import worker as sched_worker
from openprogram.state.api_batches import BatchJobStore
from openprogram.state.api_files import ApiFileStore
from openprogram.state.backend_adapter import (
    LocalSQLiteStateAdapter,
    reset_state_backend_adapter,
)


class _Clock:
    def __init__(self, initial: float = 10_000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _clean_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE", raising=False)
    monkeypatch.delenv("OPENPROGRAM_STATE_BACKEND", raising=False)
    monkeypatch.delenv("OPENPROGRAM_RELATIONAL_BACKEND", raising=False)
    monkeypatch.delenv("OPENPROGRAM_POSTGRES_DSN", raising=False)
    monkeypatch.delenv("OPENPROGRAM_SCHEDULER_PATH", raising=False)
    reset_workflow_engine()
    reset_state_backend_adapter()
    yield
    reset_workflow_engine()
    reset_state_backend_adapter()


def test_durable_workflow_sleep_timer_survives_restart(tmp_path) -> None:
    clock = _Clock(1000.0)
    exec_store = ExecutionStore(tmp_path / "exec")
    wf_path = tmp_path / "workflows.sqlite"
    before_calls = 0
    after_calls = 0

    def _build_steps(inputs: dict[str, Any], rt):
        async def step_before(_in):
            nonlocal before_calls
            before_calls += 1
            return {"prepared": True, "who": inputs.get("who", "world")}

        async def step_wait_and_finish(prev):
            nonlocal after_calls
            wake = await rt.sleep(60.0, key="wait_review", payload={"tag": "r1"})
            after_calls += 1
            return {"done": True, "prev": prev, "wake": wake}

        return [
            StepDefinition(name="before", fn=step_before),
            StepDefinition(name="wait_and_finish", fn=step_wait_and_finish),
        ]

    reg1 = WorkflowRegistry()
    reg1.register(WorkflowDefinition(name="timed_flow", steps_factory=_build_steps))
    eng1 = WorkflowEngine(
        registry=reg1,
        state_store=WorkflowStateStore(wf_path),
        execution_store=exec_store,
        clock=clock,
    )

    rec1 = asyncio.run(eng1.start("timed_flow", {"who": "alice"}))
    assert rec1.status == "suspended"
    assert rec1.suspended_signal == "timer:wait_review"
    assert before_calls == 1
    assert after_calls == 0
    timers = eng1._stores()[1].list_timers(rec1.execution_id)
    assert len(timers) == 1 and timers[0]["status"] == "pending" and timers[0]["wake_at"] == 1060.0
    eng1.close()

    # Simulate full worker restart with brand-new WorkflowEngine instance against persisted state
    reg2 = WorkflowRegistry()
    reg2.register(WorkflowDefinition(name="timed_flow", steps_factory=_build_steps))
    eng2 = WorkflowEngine(
        registry=reg2,
        state_store=WorkflowStateStore(wf_path),
        execution_store=ExecutionStore(tmp_path / "exec"),
        clock=clock,
    )
    try:
        clock.now = 1030.0
        early = asyncio.run(eng2.process_due_timers())
        assert early == []

        clock.now = 1065.0
        fired = asyncio.run(eng2.process_due_timers())
        assert len(fired) == 1
        assert fired[0]["status"] == "completed"
        assert before_calls == 1  # Replayed cleanly from EffectStore
        assert after_calls == 1

        final_rec = eng2.get_run(rec1.execution_id)
        assert final_rec is not None and final_rec.status == "completed"
        assert final_rec.outputs["wait_and_finish"]["wake"]["tag"] == "r1"
    finally:
        eng2.close()


def test_offline_notify_signal_enqueues_and_drains(tmp_path) -> None:
    exec_store = ExecutionStore(tmp_path / "exec")
    wf_store = WorkflowStateStore(tmp_path / "workflows.sqlite")
    adapter = LocalSQLiteStateAdapter(tmp_path / "queue.db")

    def _steps(_in, rt):
        async def _wait(_x):
            sig = await rt.wait_for_signal("approved")
            return {"approved": sig}

        return [StepDefinition(name="wait_sig", fn=_wait)]

    reg = WorkflowRegistry()
    reg.register(WorkflowDefinition(name="sig_flow", steps_factory=_steps))
    eng = WorkflowEngine(registry=reg, state_store=wf_store, execution_store=exec_store)
    try:
        rec = asyncio.run(eng.start("sig_flow", {}))
        assert rec.status == "suspended" and rec.suspended_signal == "approved"

        # Called synchronously outside any running event loop -> enqueues resume job
        status = eng.notify_signal(rec.execution_id, "approved", payload={"by": "alice"}, queue_adapter=adapter)
        assert status == "queued"

        res = asyncio.run(eng.process_next_queued_workflow(consumer="worker-1", queue_adapter=adapter))
        assert res is not None and res["status"] == "completed" and res["acked"] is True
        finished = eng.get_run(rec.execution_id)
        assert finished is not None and finished.outputs["wait_sig"] == {"approved": {"by": "alice"}}
    finally:
        eng.close()
        adapter.close()


def test_batch_claim_and_concurrent_ordered_execution(tmp_path) -> None:
    files = ApiFileStore(db_path=tmp_path / "files.db", blobs_dir=tmp_path / "blobs")
    batches = BatchJobStore(db_path=tmp_path / "batches.db")
    try:
        lines = [
            json.dumps({
                "custom_id": f"req-{i}",
                "method": "POST",
                "url": "/v1/responses",
                "body": {"input": f"hello {i}"},
            })
            for i in range(6)
        ]
        fmeta = files.create_file(
            "in.jsonl",
            ("\n".join(lines) + "\n").encode("utf-8"),
            purpose="batch",
            workspace_id="ws-b",
        )
        batch = batches.create_batch(
            input_file_id=fmeta["id"],
            endpoint="/v1/responses",
            workspace_id="ws-b",
            file_store=files,
        )
        c1 = batches.claim_next_pending_batch(worker_id="w1")
        c2 = batches.claim_next_pending_batch(worker_id="w2")
        assert c1 is not None and c1["id"] == batch["id"] and c1["status"] == "in_progress"
        assert c2 is None

        active = 0
        peak = 0

        async def _exec(item: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0)
                return 200, {"echo": item["custom_id"]}
            finally:
                active -= 1

        done = asyncio.run(
            batches.execute_batch_async(
                batch["id"],
                _exec,
                file_store=files,
                max_concurrency=3,
                already_claimed=True,
            )
        )
        assert done["status"] == "completed"
        assert done["request_counts"] == {"total": 6, "completed": 6, "failed": 0}
        loaded = files.read_content(done["output_file_id"], workspace_id="ws-b")
        assert loaded is not None
        out_rows = [json.loads(line) for line in loaded[1].decode("utf-8").splitlines() if line.strip()]
        assert [r["custom_id"] for r in out_rows] == [f"req-{i}" for i in range(6)]
    finally:
        batches.close()
        files.close()


def test_idle_reaper_invokes_sandbox_reap_expired(tmp_path) -> None:
    clock = _Clock(5000.0)
    mgr = SandboxManager(root_dir=tmp_path / "sbx-root", clock=clock)
    old_mgr = sandbox_manager._DEFAULT_MANAGER
    sandbox_manager._DEFAULT_MANAGER = mgr
    try:
        mgr.create_sandbox(workspace_id="ws1", driver="local_cow", ttl_s=60.0)
        clock.now = 5100.0
        reaper = IdleResourceReaper(
            lsp_reaper=lambda _idle: [],
            mcp_reaper=lambda _idle: [],
            docker_reaper=lambda **_kw: [],
            worktree_reaper=lambda **_kw: [],
            approval_escalator=lambda: 0,
            mcp_token_refresher=lambda: 0,
        )
        rep = reaper.run_once()
        assert rep.sandboxes_reaped == 1
        assert rep.errors == ()

        custom_reaper = IdleResourceReaper(
            lsp_reaper=lambda _idle: [],
            mcp_reaper=lambda _idle: [],
            docker_reaper=lambda **_kw: [],
            worktree_reaper=lambda **_kw: [],
            approval_escalator=lambda: 0,
            mcp_token_refresher=lambda: 0,
            sandbox_reaper=lambda: ["sb_1", "sb_2"],
        )
        assert custom_reaper.run_once().sandboxes_reaped == 2
    finally:
        sandbox_manager._DEFAULT_MANAGER = old_mgr
        mgr.close()


def test_adaptive_router_cas_publish_merges_concurrent_workers(tmp_path) -> None:
    clock = _Clock(2000.0)
    kv = LocalSQLiteStateAdapter(tmp_path / "router_kv.db", clock=clock)
    r1 = AdaptiveModelRouter(clock=clock, wall_clock=clock, adapter=kv)
    r2 = AdaptiveModelRouter(clock=clock, wall_clock=clock, adapter=kv)
    try:
        r1.record_outcome("openai", "gpt-5", latency_ms=100.0, ok=True, cache_read_tokens=10, input_tokens=100)
        clock.now += 1.0
        r2.record_outcome("openai", "gpt-5", latency_ms=300.0, ok=False, cache_read_tokens=20, input_tokens=100)
        clock.now += 1.0
        r1.record_outcome("openai", "gpt-5", latency_ms=200.0, ok=True, cache_read_tokens=30, input_tokens=100)

        r3 = AdaptiveModelRouter(clock=clock, wall_clock=clock, adapter=kv)
        synced = r3.sync_from_shared()
        assert synced == 1
        snap = next(r for r in r3.snapshot() if r["provider"] == "openai" and r["model_id"] == "gpt-5")
        assert snap["samples"] == 3
        assert snap["cache_read_tokens"] == 60
        assert snap["input_tokens"] == 300
        assert snap["p95_latency_ms"] >= 200.0
    finally:
        kv.close()


def test_control_plane_daemons_orchestrates_all_subsystems_and_respects_drain(tmp_path, monkeypatch) -> None:
    clock = _Clock(8000.0)
    adapter = LocalSQLiteStateAdapter(tmp_path / "cp_state.db", clock=clock)
    monkeypatch.setattr("openprogram.state.backend_adapter._DEFAULT_ADAPTER", adapter)
    exec_store = ExecutionStore(tmp_path / "exec")
    wf_store = WorkflowStateStore(tmp_path / "workflows.sqlite")

    def _wf_steps(inputs: dict[str, Any], rt):
        async def _s(_x):
            if inputs.get("sleep"):
                wake = await rt.sleep(10.0, key="nap", payload={"woken": True})
                return {"woken": wake}
            return {"ran": inputs.get("val", 1)}

        return [StepDefinition(name="run", fn=_s)]

    reg = WorkflowRegistry()
    reg.register(WorkflowDefinition(name="cp_wf", steps_factory=_wf_steps))
    wf_engine = WorkflowEngine(
        registry=reg,
        state_store=wf_store,
        execution_store=exec_store,
        lock_adapter=adapter,
        clock=clock,
    )

    fleet = WorkerRegistry(adapter=adapter, clock=clock)
    fleet.register(worker_id="w-main", capabilities=("workflows", "swarms", "batches"))

    files = ApiFileStore(db_path=tmp_path / "files.db", blobs_dir=tmp_path / "blobs")
    batches = BatchJobStore(db_path=tmp_path / "batches.db")
    orch = DistributedSwarmOrchestrator(
        state_dir=tmp_path / "swarm",
        adapter=adapter,
        clock=clock,
    )

    def _swarm_exec(task: SwarmTaskSpec, ctx: dict[str, Any]) -> SwarmTaskOutcome:
        return SwarmTaskOutcome(
            task_id=task.task_id,
            status="completed",
            output={"ok": True, "task_id": task.task_id},
            cost_usd=0.01,
            tokens_used=5,
            worker_id=str(ctx.get("worker_id") or ""),
        )

    peer_router = AdaptiveModelRouter(clock=clock, wall_clock=clock, adapter=adapter)
    peer_router.record_outcome("anthropic", "claude-4", latency_ms=150.0, ok=True)
    daemon_router = AdaptiveModelRouter(clock=clock, wall_clock=clock, adapter=adapter)

    try:
        # 1. Suspend a timer workflow and advance clock past wake_at
        timed = asyncio.run(wf_engine.start("cp_wf", {"sleep": True}))
        assert timed.status == "suspended"
        clock.now += 20.0

        # 2. Enqueue a normal workflow
        wf_engine.enqueue_workflow("cp_wf", {"val": 42}, queue_adapter=adapter)

        # 3. Create a queued swarm
        swm = orch.create_swarm(
            tasks=[SwarmTaskSpec(task_id="t1", title="Do work", prompt="Run", required_skills=())],
        )
        assert swm.status == "queued"

        # 4. Create a validating batch
        bf = files.create_file(
            "b.jsonl",
            (json.dumps({"custom_id": "b1", "method": "POST", "url": "/v1/responses", "body": {"input": "hi"}}) + "\n").encode("utf-8"),
            purpose="batch",
        )
        b_rec = batches.create_batch(input_file_id=bf["id"], endpoint="/v1/responses", file_store=files)

        async def _ok_batch(_item):
            return 200, {"done": True}

        daemons = ControlPlaneDaemons(
            worker_id="w-main",
            router_sync_interval_s=10.0,
            workflow_engine=wf_engine,
            swarm_orchestrator=orch,
            swarm_executor=_swarm_exec,
            batch_store=batches,
            file_store=files,
            batch_executor_factory=lambda _b: _ok_batch,
            fleet_registry=fleet,
            adaptive_router=daemon_router,
            clock=clock,
        )

        # Run 1 tick -> everything drains cleanly
        rep = asyncio.run(daemons.run_once())
        assert rep.errors == ()
        assert rep.timers_fired == 1
        assert rep.workflows_processed == 1
        assert rep.swarms_dispatched == 1
        assert rep.batches_executed == 1
        assert rep.router_routes_synced == 1
        assert daemons.active_jobs_count() == 0

        assert wf_engine.get_run(timed.execution_id).status == "completed"
        assert orch.get_swarm(swm.swarm_id).status == "completed"
        assert batches.get_batch(b_rec["id"])["status"] == "completed"

        # Draining worker stops claiming new workflows/swarms/batches
        fleet.mark_draining("w-main")
        wf_engine.enqueue_workflow("cp_wf", {"val": 99}, queue_adapter=adapter)
        orch.create_swarm(tasks=[SwarmTaskSpec(task_id="t2", title="Skipped", prompt="Skip")])
        batches.create_batch(input_file_id=bf["id"], endpoint="/v1/responses", file_store=files)
        clock.now += 20.0
        peer_router.record_outcome("anthropic", "claude-4", latency_ms=120.0, ok=True)

        rep2 = asyncio.run(daemons.run_once())
        assert rep2.timers_fired == 0
        assert rep2.workflows_processed == 0
        assert rep2.swarms_dispatched == 0
        assert rep2.batches_executed == 0
        assert rep2.router_routes_synced == 1
    finally:
        wf_engine.close()
        batches.close()
        files.close()
        adapter.close()


def test_scheduler_distributed_workflow_enqueues_without_blocking(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE", "1")
    adapter = LocalSQLiteStateAdapter(tmp_path / "sched_state.db")
    monkeypatch.setattr("openprogram.state.backend_adapter._DEFAULT_ADAPTER", adapter)

    eng = get_workflow_engine()
    eng.registry.register(
        WorkflowDefinition(
            name="nightly-eval",
            steps_factory=lambda _in: [StepDefinition(name="s1", fn=lambda _x: "ok")],
        )
    )
    called_sync_start = False

    async def _fail_sync_start(*_a, **_kw):
        nonlocal called_sync_start
        called_sync_start = True
        raise AssertionError("scheduler should enqueue instead of blocking on engine.start()")

    monkeypatch.setattr(eng, "start", _fail_sync_start)

    entry = sched_service.create_task(
        title="Nightly",
        task_type="recurring",
        workflow="nightly-eval",
        input_data={"suite": "smoke"},
        cron="0 2 * * *",
        cwd=str(tmp_path),
        authority=local_owner_authority(),
    )
    res = sched_worker._spawn(entry, str(tmp_path / "sched-logs"))
    assert res is not None
    assert called_sync_start is False
    assert eng.queue_depth(queue_adapter=adapter)["ready"] == 1
    adapter.close()
