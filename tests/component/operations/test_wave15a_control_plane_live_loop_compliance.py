"""Wave 15A tests: non-blocking ControlPlaneDaemons, swarm context, live prompt rollout & guardrails loop, failure clustering & Postgres HA compliance parity."""
from __future__ import annotations

import asyncio
import base64
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import time
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.server.routes import openai_compatible as oai_routes
from openprogram.interfaces.server.routes.settings import analytics as analytics_routes
from openprogram.operations import compliance as compliance_mod
from openprogram.operations.compliance import ComplianceEvidenceBuilder, verify_evidence_bundle
from openprogram.operations.telemetry.prompt_rollouts import PromptRolloutManager
from openprogram.operations.telemetry.recorder import TelemetryRecorder
from openprogram.operations.telemetry.trace_store import TraceAnalyticsStore
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
from openprogram.operations.worker.fleet import reset_worker_registry
from openprogram.operations.worker.runner import (
    _install_prompt_rollout_port,
    execute_swarm_task_with_context,
)
from openprogram.runtime.context.prompt_assembly.rollout_port import (
    reset_prompt_rollout_port,
    resolve_active_prompt_variant,
)
from openprogram.runtime.conversation.peer_agents.swarm_orchestrator import (
    DistributedSwarmOrchestrator,
    SwarmTaskOutcome,
    SwarmTaskSpec,
)
from openprogram.runtime.evals.clustering import cluster_failed_traces
from openprogram.runtime.evals.live_hook import (
    get_live_guardrail_registry,
    reset_live_guardrail_registry,
)
from openprogram.runtime.evals.online_guardrails import GuardrailPipeline
from openprogram.runtime.events import Event
from openprogram.runtime.execution import ExecutionStore
from openprogram.runtime.execution.workflow_engine import (
    WorkflowDefinition,
    WorkflowEngine,
    WorkflowRegistry,
    WorkflowStateStore,
    reset_workflow_engine,
)
from openprogram.runtime.execution.workflows import StepDefinition
from openprogram.state.audit_chain import AuditChainStore
from openprogram.state.backend_adapter import (
    LocalSQLiteStateAdapter,
    reset_state_backend_adapter,
)
from openprogram.state.org_hierarchy import OrgHierarchyStore
from openprogram.state.relational import open_relational_store
from openprogram.state.secrets.vault import SecretVaultStore
from openprogram.state.worktree.manager import Worktree


class _Clock:
    def __init__(self, initial: float = 10_000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now


class _NoopSpan:
    def __init__(self) -> None:
        self.attributes: dict[str, Any] = {}
        self.ended = False

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value

    def set_attributes(self, attrs: dict[str, Any]) -> None:
        self.attributes.update(attrs)

    def add_event(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def record_exception(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def set_status(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def end(self, end_time: int | None = None) -> None:
        self.ended = True


class _NoopTracer:
    def start_span(self, *_args: Any, **_kwargs: Any) -> _NoopSpan:
        return _NoopSpan()


class _NoopCounter:
    def add(self, *_args: Any, **_kwargs: Any) -> None:
        return None


class _NoopHistogram:
    def record(self, *_args: Any, **_kwargs: Any) -> None:
        return None


class _NoopMeter:
    def create_counter(self, *_args: Any, **_kwargs: Any) -> _NoopCounter:
        return _NoopCounter()

    def create_histogram(self, *_args: Any, **_kwargs: Any) -> _NoopHistogram:
        return _NoopHistogram()


@pytest.fixture(autouse=True)
def _clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("OPENPROGRAM_RELATIONAL_BACKEND", raising=False)
    monkeypatch.delenv("OPENPROGRAM_POSTGRES_DSN", raising=False)
    reset_prompt_rollout_port()
    reset_live_guardrail_registry()
    reset_workflow_engine()
    reset_state_backend_adapter()
    # The daemons consult the process's worker fleet when one exists; these tests run one
    # standalone node, so a fleet an earlier test created must not decide its dispatch.
    reset_worker_registry()
    yield
    reset_prompt_rollout_port()
    reset_live_guardrail_registry()
    reset_workflow_engine()
    reset_state_backend_adapter()
    reset_worker_registry()


def test_control_plane_daemons_background_jobs_non_blocking(tmp_path: Path):
    async def _run() -> None:
        clock = _Clock(5_000.0)
        adapter = LocalSQLiteStateAdapter(tmp_path / "state.db")
        swarm_orch = DistributedSwarmOrchestrator(adapter=adapter)
        wf_reg = WorkflowRegistry()
        wf_state = WorkflowStateStore(tmp_path / "wf_state.db")
        exec_store = ExecutionStore(tmp_path / "exec")

        timer_fired = False

        def _build_steps(_in, rt):
            async def _wait(_prev):
                nonlocal timer_fired
                wake = await rt.sleep(1.0, key="wait_review", payload={"ok": True})
                timer_fired = True
                return {"resumed": wake}

            return [StepDefinition(name="wait_and_resume", fn=_wait)]

        wf_reg.register(WorkflowDefinition(name="resume-flow", steps_factory=_build_steps))
        wf_engine = WorkflowEngine(registry=wf_reg, state_store=wf_state, execution_store=exec_store, clock=clock)
        rec = await wf_engine.start("resume-flow", {})
        assert rec.status == "suspended"
        clock.now += 5.0

        swarm_started = asyncio.Event()
        release_swarm = asyncio.Event()

        async def _slow_swarm_executor(spec: SwarmTaskSpec, ctx: dict[str, Any]) -> SwarmTaskOutcome:
            swarm_started.set()
            await release_swarm.wait()
            return SwarmTaskOutcome(
                task_id=spec.task_id,
                status="completed",
                output="done",
                worker_id=ctx["worker_id"],
            )

        swarm_orch.create_swarm(
            project_id="proj-1",
            tasks=[SwarmTaskSpec(task_id="t1", title="Slow task", prompt="wait cleanly")],
            workspace_id="ws-1",
        )

        daemons = ControlPlaneDaemons(
            worker_id="worker-bg-1",
            background_jobs=True,
            max_concurrent_swarms=4,
            max_concurrent_batches=4,
            workflow_engine=wf_engine,
            swarm_orchestrator=swarm_orch,
            swarm_executor=_slow_swarm_executor,
            clock=clock,
        )

        try:
            t0 = time.monotonic()
            report = await daemons.run_once()
            elapsed = time.monotonic() - t0
            await asyncio.wait_for(swarm_started.wait(), timeout=1.0)
            # The task runs until ``release_swarm``, so a pass that waited for it
            # would not return at all. The bound is for the writes of one pass,
            # each flushed to the disk, which takes Windows several times as long.
            assert elapsed < (2.0 if sys.platform == "win32" else 0.25)
            assert report.swarms_dispatched == 1
            assert report.timers_fired >= 1
            assert timer_fired is True
            assert daemons.active_jobs_count() >= 1

            release_swarm.set()
            await daemons.drain_active_tasks(timeout_s=2.0)
            assert daemons.active_jobs_count() == 0
        finally:
            release_swarm.set()
            await daemons.drain_active_tasks(timeout_s=1.0)
            wf_engine.close()
            adapter.close()

    asyncio.run(_run())


def test_execute_swarm_task_with_context_worktree_budget_and_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async def _run() -> None:
        captured: dict[str, Any] = {}

        class _FakeWorktreeManager:
            def create_worktree(
                self,
                source_repo: str | Path,
                *,
                branch_name: str | None = None,
                base_ref: str = "HEAD",
                label: str | None = None,
                parent_session: str | None = None,
                **_kw: Any,
            ) -> Worktree:
                captured["source_repo"] = str(source_repo)
                captured["base_ref"] = base_ref
                captured["label"] = label
                captured["parent_session"] = parent_session
                return Worktree(
                    id="wt-1",
                    source_repo=str(source_repo),
                    worktree_path=str(tmp_path / "wt-1"),
                    branch_name=branch_name or "swarm/wt-1",
                    base_ref=base_ref,
                    parent_session=parent_session,
                )

        monkeypatch.setattr(
            "openprogram.state.worktree.manager.get_manager",
            lambda: _FakeWorktreeManager(),
        )

        fake_events: list[tuple[str, Any]] = []
        fake_usage = {"cost_usd": 0.12, "total_tokens": 250}
        kill_calls: list[str] = []

        class _FakeTurnRun:
            def __init__(self, session_id: str) -> None:
                self.session_id = session_id
                self.execution_id: str | None = None

            async def events(self):
                for item in fake_events:
                    yield item

            def leave(self) -> None:
                captured["left"] = True

        monkeypatch.setattr(oai_routes, "TurnRun", _FakeTurnRun)
        monkeypatch.setattr(oai_routes, "resolve_target", lambda m, c, actor=None: ("agent-default", "sess-wt-1"))
        monkeypatch.setattr(oai_routes, "_new_conversation", lambda agent_id, authority=None: "sess-wt-1")

        def _fake_start(run: Any, agent_id: str, prompt_text: str, auth: dict[str, Any]) -> str:
            captured["prompt_text"] = prompt_text
            captured["authority"] = dict(auth)
            return "exec-wt-1"

        monkeypatch.setattr(oai_routes, "_start", _fake_start)
        monkeypatch.setattr(oai_routes, "usage", lambda _res: dict(fake_usage))
        monkeypatch.setattr(
            "openprogram.runtime.conversation.run_control.active_runtimes.kill_active_runtime",
            lambda sid: kill_calls.append(sid),
        )

        spec = SwarmTaskSpec(
            task_id="task-arch",
            title="Design auth fix",
            prompt="Refactor token verification cleanly.",
            role="architect",
            required_skills=("security-audit", "python"),
            max_budget_usd=0.50,
        )

        # 1) Happy path with isolated worktree + attenuated member authority + enriched prompt
        fake_events[:] = [("done", SimpleNamespace(final_text="Patched cleanly", error=None))]
        outcome = await execute_swarm_task_with_context(
            spec,
            {
                "swarm_id": "sw-1",
                "worker_id": "worker-1",
                "workspace_id": "ws-alpha",
                "source_repo": str(tmp_path),
                "base_ref": "dev",
                "dependency_outputs": {"t0": "schema ready"},
                "is_cancelled": lambda: False,
            },
        )
        assert outcome.status == "completed"
        assert outcome.worktree_branch == "swarm/wt-1"
        assert outcome.cost_usd == pytest.approx(0.12)
        assert captured["source_repo"] == str(tmp_path)
        assert captured["base_ref"] == "dev"
        assert captured["authority"]["role"] == "member"
        assert "[Swarm Role: architect]" in captured["prompt_text"]
        assert "security-audit, python" in captured["prompt_text"]
        assert "swarm/wt-1" in captured["prompt_text"]

        # 2) Budget cap exceeded post-execution
        fake_usage["cost_usd"] = 1.25
        over_budget = await execute_swarm_task_with_context(
            spec,
            {"swarm_id": "sw-1", "worker_id": "worker-1", "workspace_id": "ws-alpha"},
        )
        assert over_budget.status == "failed"
        assert "budget exceeded" in (over_budget.error or "").lower()

        # 3) Mid-stream cancellation propagates to kill_active_runtime
        fake_usage["cost_usd"] = 0.05
        cancel_flag = False

        def _toggle_cancel() -> bool:
            return cancel_flag

        class _CancellingTurnRun(_FakeTurnRun):
            async def events(self):
                nonlocal cancel_flag
                cancel_flag = True
                yield ("token", "partial")

        monkeypatch.setattr(oai_routes, "TurnRun", _CancellingTurnRun)
        cancelled = await execute_swarm_task_with_context(
            spec,
            {
                "swarm_id": "sw-1",
                "worker_id": "worker-1",
                "workspace_id": "ws-alpha",
                "is_cancelled": _toggle_cancel,
            },
        )
        assert cancelled.status == "cancelled"
        assert kill_calls == ["sess-wt-1"]

    asyncio.run(_run())


def test_prompt_rollout_live_loop_triggers_auto_rollback(tmp_path: Path):
    mgr = PromptRolloutManager(db_path=tmp_path / "rollouts.db")
    try:
        mgr.set_rollout(
            "coder",
            workspace_id="ws-canary",
            baseline_version=1,
            canary_version=2,
            canary_percent=100,
            min_samples=3,
            max_error_rate=0.2,
            auto_rollback=True,
        )
        _install_prompt_rollout_port(mgr)
        selected = resolve_active_prompt_variant(
            "coder",
            workspace_id="ws-canary",
            sticky_key="sess-42",
        )
        assert selected is not None
        assert selected["status"] == "active"
        assert selected["version"] == 2
        assert selected["arm"] == "canary"

        recorder = TelemetryRecorder(_NoopTracer(), _NoopMeter())
        for idx in range(3):
            sid = f"sess-roll-{idx}"
            aid = f"msg-roll-{idx}"
            recorder._on_turn_start(
                Event(
                    id=f"ev-s-{idx}",
                    ts=100.0 + idx,
                    type="turn.start",
                    origin="system",
                    payload={
                        "session_id": sid,
                        "assistant_msg_id": aid,
                        "workspace_id": "ws-canary",
                        "prompt_name": "coder",
                        "prompt_version": f"v{selected['version']}",
                        "rollout_version_int": int(selected["version"]),
                    },
                )
            )
            recorder._on_turn_failed(
                Event(
                    id=f"ev-e-{idx}",
                    ts=100.2 + idx,
                    type="turn.failed",
                    origin="system",
                    payload={"session_id": sid, "assistant_msg_id": aid, "error_type": "provider_error"},
                )
            )

        state = mgr.get_rollout("coder", workspace_id="ws-canary")
        assert state is not None
        assert state["rollout"]["status"] == "rolled_back"
        assert state["rollout"]["canary_percent"] == 0
    finally:
        reset_prompt_rollout_port()
        mgr.close()


def test_live_guardrails_on_v1_and_trace_failure_clustering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    reg = get_live_guardrail_registry()
    pipeline = GuardrailPipeline()

    # 1) Block mode intercepts secret leak with 422 guardrail_blocked
    reg.set_pipeline("ws-block", pipeline, mode="enforce", rules={"secret_leak": True, "block_on_secret": True})
    out_text, err = asyncio.run(
        oai_routes.apply_v1_guardrails_async(
            "Here is secret sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456",
            authority={"workspace_id": "ws-block"},
        )
    )
    assert out_text == ""
    assert err is not None
    assert err.status == 422
    assert err.code == "guardrail_blocked"

    # 2) Sanitize mode redacts secret leak cleanly without raising HTTP error
    reg.set_pipeline(
        "ws-redact",
        pipeline,
        mode="enforce",
        rules={"secret_leak": True, "secret_mode": "redact", "block_on_secret": False},
    )
    sanitized, err2 = asyncio.run(
        oai_routes.apply_v1_guardrails_async(
            "Use token " + "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz carefully",
            authority={"workspace_id": "ws-redact"},
        )
    )
    assert err2 is None
    assert ("ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz") not in sanitized

    # 3) Trace failure clustering + analytics FastAPI route resolution
    clusters = cluster_failed_traces([
        {
            "trace_id": "tr-1",
            "status": "failed",
            "error_type": "rate_limit",
            "model": "gpt-5",
            "prompt_version": "v2",
            "cost_usd": 0.04,
            "latency_ms": 120.0,
            "spans": [{"name": "tool:bash", "status": "error"}],
        },
        {
            "trace_id": "tr-2",
            "status": "failed",
            "error_type": "rate_limit",
            "model": "gpt-5",
            "prompt_version": "v2",
            "cost_usd": 0.06,
            "latency_ms": 180.0,
            "spans": [{"name": "tool:bash", "status": "error"}],
        },
        {
            "trace_id": "tr-3",
            "status": "completed",
            "eval_score": 0.2,
            "model": "gpt-5",
            "prompt_version": "v1",
            "cost_usd": 0.01,
            "latency_ms": 90.0,
        },
    ])
    assert len(clusters) == 2
    assert clusters[0]["count"] == 2
    assert clusters[0]["failed_component"] == "tool:bash"
    assert clusters[0]["recommended_assertion"] == {"kind": "no_tool_errors"}

    tstore = TraceAnalyticsStore(db_path=tmp_path / "analytics.db")
    try:
        tstore.record_trace(
            trace_id="tr-live-1",
            workspace_id="default",
            model="claude-4",
            prompt_version="v3",
            status="failed",
            error_type="tool_timeout",
            latency_ms=400.0,
            cost_usd=0.05,
        )
        tstore.record_trace(
            trace_id="tr-live-2",
            workspace_id="default",
            model="claude-4",
            prompt_version="v3",
            status="failed",
            error_type="tool_timeout",
            latency_ms=600.0,
            cost_usd=0.07,
        )

        app = FastAPI()
        analytics_routes.register(app)
        monkeypatch.setattr(
            analytics_routes,
            "authorize_route_actor",
            lambda _req, _scope, workspace_id=None: (
                {"role": "member", "workspace_id": "default", "speaker_kind": "session"},
                None,
                None,
            ),
        )
        with patch("openprogram.operations.telemetry.trace_store.get_trace_analytics_store", return_value=tstore):
            client = TestClient(app)
            resp = client.get("/api/analytics/traces/failure-clusters")
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["clusters"]) == 1
        assert body["total_traces_scanned"] == 2
        assert body["clusters"][0]["error_type"] == "tool_timeout"
        assert body["clusters"][0]["count"] == 2
    finally:
        tstore.close()


def test_compliance_evidence_builder_postgres_ha_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    empty_state = tmp_path / "empty_ha_state"
    empty_state.mkdir(parents=True, exist_ok=True)
    ha_backing = tmp_path / "remote_backing"
    ha_backing.mkdir(parents=True, exist_ok=True)

    b64_key = base64.urlsafe_b64encode(b"k" * 32).decode("ascii")
    monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", b64_key)
    monkeypatch.setattr(compliance_mod, "configured_relational_dialect", lambda: "postgres")

    audit_store = AuditChainStore(ha_backing / "audit.db", state_dir=empty_state)
    org_store = OrgHierarchyStore(ha_backing / "org.db")
    secret_vault = SecretVaultStore(ha_backing / "secrets.db", state_dir=empty_state)
    trace_store = TraceAnalyticsStore(db_path=ha_backing / "traces.db")
    keys_rel = open_relational_store("api_keys", ha_backing / "api_keys.db")

    try:
        audit_store.append(category="security", action="login", workspace_id="ws-ha")
        org = org_store.create_org("org-1", "Acme Corp")
        ws = org_store.create_workspace("ws-ha", org.org_id, "Prod WS")
        org_store.create_project("proj-1", ws.workspace_id, "Core API")
        secret_vault.set_secret("workspace", "ws-ha", "OPENAI_API_KEY", "sk-secret-value")
        trace_store.record_trace(trace_id="tr-ha-1", workspace_id="ws-ha", status="completed")
        keys_rel.execute(
            "CREATE TABLE IF NOT EXISTS api_keys (id TEXT PRIMARY KEY, revoked_at REAL)"
        )
        keys_rel.execute("INSERT INTO api_keys (id, revoked_at) VALUES (?, ?)", ("k-active", None))
        keys_rel.execute("INSERT INTO api_keys (id, revoked_at) VALUES (?, ?)", ("k-revoked", 1234.0))

        # Confirm zero SQLite .db files exist under the HA node's local state_dir
        assert list(empty_state.rglob("*.db")) == []

        bundle = ComplianceEvidenceBuilder(
            state_dir=empty_state,
            audit_store=audit_store,
            api_keys_relational=keys_rel,
            org_store=org_store,
            secret_vault=secret_vault,
            trace_store=trace_store,
        ).build_bundle(framework="all")

        ev = bundle["evidence"]
        assert ev["storage_dialect"] == "postgres"
        assert ev["audit"]["enabled"] is True
        assert ev["audit"]["chain_valid"] is True
        assert ev["access_control"]["active_keys"] == 1
        assert ev["access_control"]["revoked_keys"] == 1
        assert ev["access_control"]["hierarchy"] == {
            "organizations": 1,
            "workspaces": 1,
            "projects": 1,
        }
        crypto = dict(ev["cryptography"])
        kms_rotation = crypto.pop("kms_rotation")
        assert crypto == {
            "master_key_present": True,
            "encrypted_secrets_count": 1,
        }
        # The master key was just created: one key, no rotation due.
        assert kms_rotation["key_count"] == 1
        assert kms_rotation["rotation_due"] is False
        assert kms_rotation["active_kid"]
        assert ev["observability"]["recorded_traces"] == 1
        assert all(c["status"] == "pass" for c in ev["controls"])
        assert verify_evidence_bundle(bundle, state_dir=empty_state)["valid"] is True
    finally:
        audit_store.close()
        org_store.close()
        secret_vault.close()
        trace_store.close()
        keys_rel.close()
