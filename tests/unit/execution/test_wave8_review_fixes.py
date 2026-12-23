"""Targeted regression tests verifying all Commit 8F fixes for Wave-8 review findings."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
import urllib.request

from fastapi import FastAPI
import pytest

from openprogram.host.backend.docker import DockerBackend, reap_idle_containers
from openprogram.interfaces.cli import worker_client
from openprogram.interfaces.server.rate_limit import (
    TenantQuotaPolicy,
    forward_usage_to_default_limiter,
    get_default_rate_limiter,
    reset_default_rate_limiter,
)
from openprogram.interfaces.server.routes.execution import evals as eval_routes
from openprogram.models.providers.streaming.budget import (
    SpendCircuitBreaker,
    forward_usage_to_spend_breaker,
    get_spend_circuit_breaker,
    reset_spend_circuit_breaker,
)
from openprogram.models.usage.event import UsageEvent
from openprogram.runtime.conversation.peer_agents.team_coordinator import TeamCoordinator
from openprogram.runtime.conversation.turn_runtime import install_pre_finish_verification_gate
from openprogram.runtime.evals import (
    EvalAssertion,
    reset_eval_store,
    score_bundle,
)
from openprogram.runtime.events import EventBus
from openprogram.runtime.execution.recovery.effects import EffectClassification
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.trajectory import TrajectoryBundle
from openprogram.runtime.execution.workflow_engine import (
    WorkflowDefinition,
    WorkflowEngine,
    WorkflowRegistry,
    WorkflowStateStore,
)
from openprogram.runtime.execution.workflows import StepDefinition
from openprogram.runtime.permissions.authority import local_owner_authority, owner_authority
from openprogram.runtime.scheduler import service as sched_service
from openprogram.runtime.scheduler import store as sched_store
from openprogram.runtime.verification.gates import lsp_diagnostics_verifier
from openprogram.state.store.project.work_board import ProjectWorkBoard


def test_spend_breaker_reads_usage_event_cost_total_dedups_and_guards_nan():
    reset_spend_circuit_breaker()
    try:
        ev = UsageEvent(
            event_id="ev-cost-1",
            session_id="sess-cost",
            cost_total=0.25,
            reservation_id="res-1",
        )
        forward_usage_to_spend_breaker(ev)
        # Re-forwarding same event_id/reservation_id does not double-count.
        forward_usage_to_spend_breaker(ev)
        sb = get_spend_circuit_breaker()
        assert sb.snapshot()["global_spend_usd"] == pytest.approx(0.25)

        sb.record_spend(float("nan"))
        sb.record_spend(float("inf"))
        sb.record_spend(True)  # type: ignore[arg-type]
        assert sb.snapshot()["global_spend_usd"] == pytest.approx(0.25)
    finally:
        reset_spend_circuit_breaker()


def test_rate_limiter_forwards_total_and_cached_tokens(monkeypatch):
    reset_default_rate_limiter()
    try:
        limiter = get_default_rate_limiter()
        limiter.set_policy("p-1", TenantQuotaPolicy(rpm=100, burst=100, tpm=500))
        ev = SimpleNamespace(
            principal_id="p-1",
            input_tokens=100,
            output_tokens=50,
            cache_read_tokens=200,
            cache_write_tokens=150,
            total_tokens=0,
        )
        forward_usage_to_default_limiter(ev)
        blocked = limiter.acquire("p-1")
        assert blocked.allowed is False
        assert blocked.reason == "tpm_exceeded"
    finally:
        reset_default_rate_limiter()


def test_install_pre_finish_verification_gate_env_var(monkeypatch):
    bus = EventBus()
    monkeypatch.setenv("OPENPROGRAM_PRE_FINISH_VERIFY", "1")
    unreg = install_pre_finish_verification_gate(bus=bus)
    assert callable(unreg)
    unreg()


def test_workflow_engine_compensated_retry_atomic_dlq_replay_and_factory_error(tmp_path):
    exec_store = ExecutionStore(tmp_path / "exec.sqlite")
    state_store = WorkflowStateStore(tmp_path / "wf.sqlite")
    registry = WorkflowRegistry()

    attempts = {"count": 0, "compensated": 0}

    def _build_comp_steps(_inp):
        def s1(x):
            return {"ok": True}

        def comp1(_inp, _out):
            attempts["compensated"] += 1

        def s2(x):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise RuntimeError("boom_once")
            return {"final": 42}

        return [
            StepDefinition(
                name="reserve",
                fn=s1,
                compensate=comp1,
                classification=EffectClassification.IDEMPOTENT,
            ),
            StepDefinition(name="charge", fn=s2),
        ]

    def _build_crash_steps(_inp):
        raise ValueError("bad factory input")

    registry.register(WorkflowDefinition(name="comp-retry", steps_factory=_build_comp_steps, max_retries=1))
    registry.register(WorkflowDefinition(name="crash-factory", steps_factory=_build_crash_steps, max_retries=1))
    engine = WorkflowEngine(registry=registry, state_store=state_store, execution_store=exec_store)

    async def _run():
        # Retry after saga compensation succeeds instead of raising EffectConflict.
        res = await engine.start("comp-retry", {})
        assert res.status == "completed"
        assert attempts["compensated"] == 1
        assert attempts["count"] == 2 and res.retry_count == 1
        assert res.outputs["charge"]["final"] == 42

        # steps_factory exception transitions run cleanly to dead_lettered with session_id preserved.
        crashed = await engine.start("crash-factory", {"x": 1}, session_id="sess-crash")
        assert crashed.status == "dead_lettered"
        dlq = engine.list_dlq(session_id="sess-crash")
        assert len(dlq) == 1
        dlq_id = dlq[0].dlq_id

        # Concurrent replay_dlq allows exactly one winner.
        r1, r2 = await asyncio.gather(
            engine.replay_dlq(dlq_id),
            engine.replay_dlq(dlq_id),
            return_exceptions=True,
        )
        successes = [r for r in (r1, r2) if not isinstance(r, BaseException)]
        errors = [r for r in (r1, r2) if isinstance(r, BaseException)]
        assert len(successes) == 1 and len(errors) == 1

    asyncio.run(_run())


def test_compensation_alone_does_not_authorize_another_reservation(tmp_path):
    registry = WorkflowRegistry()
    calls = []

    def reserve(_):
        calls.append("reserve")
        return "confirmed"

    def charge(_):
        calls.append("charge")
        raise RuntimeError("charge failed")

    registry.register(WorkflowDefinition(
        name="reserve-once", max_retries=1,
        steps_factory=lambda _: [
            StepDefinition("reserve", reserve, compensate=lambda *_: calls.append("undo"),
                           classification=EffectClassification.COMPENSATABLE),
            StepDefinition("charge", charge),
        ],
    ))
    engine = WorkflowEngine(registry=registry, state_store=WorkflowStateStore(tmp_path / "wf.sqlite"),
                            execution_store=ExecutionStore(tmp_path / "exec.sqlite"))
    result = asyncio.run(engine.start("reserve-once", {}))
    assert result.status == "dead_lettered" and result.retry_count == 0
    assert calls == ["reserve", "charge", "undo"]


def test_workflow_engine_atomic_resume_claim(tmp_path):
    exec_store = ExecutionStore(tmp_path / "exec.sqlite")
    state_store = WorkflowStateStore(tmp_path / "wf.sqlite")
    registry = WorkflowRegistry()

    def _steps(_inp, rt):
        async def _wait(data):
            val = await rt.wait_for_signal("go")
            return {"resumed": val}

        return [StepDefinition(name="wait", fn=_wait)]

    registry.register(WorkflowDefinition(name="sig-wf", steps_factory=_steps, max_retries=0))
    engine = WorkflowEngine(registry=registry, state_store=state_store, execution_store=exec_store)

    async def _run():
        suspended = await engine.start("sig-wf", {}, session_id="s-sig")
        assert suspended.status == "suspended"
        r1, r2 = await asyncio.gather(
            engine.resume_from_signal(suspended.execution_id, "go", payload={"v": 1}),
            engine.resume_from_signal(suspended.execution_id, "go", payload={"v": 2}),
            return_exceptions=True,
        )
        ok = [r for r in (r1, r2) if not isinstance(r, BaseException)]
        errs = [r for r in (r1, r2) if isinstance(r, BaseException)]
        assert len(ok) == 1 and len(errs) == 1

    asyncio.run(_run())


def test_scheduler_workflow_spec_creation(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("OPENPROGRAM_SCHEDULER_PATH", raising=False)
    auth = local_owner_authority()
    entry = sched_service.create_task(
        title="Run nightly eval",
        task_type="recurring",
        workflow="nightly-eval",
        input_data={"suite": "smoke"},
        cron="0 2 * * *",
        cwd=str(tmp_path),
        authority=auth,
    )
    verified, err = sched_store._verify_execution_spec(entry["execution"])
    assert err is None and verified is not None
    assert verified["kind"] == "workflow"
    assert verified["workflow"] == "nightly-eval"
    assert verified["input_data"] == {"suite": "smoke"}


def test_cli_worker_client_handles_ndjson(monkeypatch):
    class _FakeResp:
        status = 200
        headers = {"Content-Type": "application/x-ndjson; charset=utf-8"}

        def read(self) -> bytes:
            return b'{"a":1}\n{"b":2}\n'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeOpener:
        def open(self, _req, timeout=120):
            return _FakeResp()

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_a, **_kw: _FakeOpener())
    ep = SimpleNamespace(base_url="http://127.0.0.1:18100", authorization_header="Bearer tok", host="127.0.0.1:18100", scheme="http")
    st, payload = worker_client.request(ep, "GET", "/api/execution/e1/trajectory?format=jsonl")
    assert st == 200
    assert isinstance(payload, str)
    assert len(payload.splitlines()) == 2


def test_team_coordinator_hydrates_newest_messages_and_live_count(tmp_path):
    board = ProjectWorkBoard(tmp_path / "board.sqlite")
    coord = TeamCoordinator("proj", board, max_messages=3)
    for i in range(6):
        coord.post_message("coder", f"msg-{i}")
    reloaded = TeamCoordinator("proj", board, max_messages=3)
    status = reloaded.team_status()
    assert status["message_count"] == 6
    assert [m.body for m in reloaded._messages] == ["msg-3", "msg-4", "msg-5"]


def test_eval_scorer_weight_zero_nan_and_route_409_400(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    reset_eval_store()
    try:
        bundle = TrajectoryBundle(
            execution_id="e1",
            session_id="s1",
            status="completed",
            created_at=1.0,
            steps=(),
            total_cost_usd=0.01,
        )
        ok, score, _ = score_bundle(
            bundle,
            [
                EvalAssertion(kind="cost_under_usd", value=1.0, weight=0.0),
                EvalAssertion(kind="latency_under_ms", value=float("nan"), weight=1.0),
            ],
        )
        assert ok is False and score == pytest.approx(0.0)

        app = FastAPI()
        eval_routes.register(app)
        auth = owner_authority("owner/install/0123456789abcdef")

        async def _call(method: str, path: str, body: dict | None = None):
            raw = json.dumps(body).encode("utf-8") if body is not None else b""
            sent: list[dict] = []
            calls = 0

            async def _recv():
                nonlocal calls
                calls += 1
                return {"type": "http.request", "body": raw, "more_body": False} if calls == 1 else {"type": "http.disconnect"}

            async def _send(msg: dict):
                sent.append(msg)

            await app(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "method": method,
                    "scheme": "http",
                    "path": path,
                    "raw_path": path.encode("ascii"),
                    "query_string": b"",
                    "headers": [(b"content-type", b"application/json")] if body is not None else [],
                    "state": {"authority": auth},
                    "client": ("127.0.0.1", 18100),
                    "server": ("127.0.0.1", 18100),
                },
                _recv,
                _send,
            )
            return sent[0]["status"], json.loads(b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8"))

        async def _run():
            payload = {"suite_id": "dup-suite", "name": "s", "cases": [{"execution_id": "e1", "assertions": [{"kind": "no_tool_errors"}]}]}
            s1, _ = await _call("POST", "/api/evals/suites", payload)
            s2, _ = await _call("POST", "/api/evals/suites", payload)
            assert s1 == 201 and s2 == 409

            bad, _ = await _call(
                "POST",
                "/api/evals/suites",
                {"name": "bad", "cases": [{"execution_id": "e1", "counterfactual": {"fork_at_step": -1}}]},
            )
            assert bad == 400

        asyncio.run(_run())
    finally:
        reset_eval_store()


def test_docker_finite_cpus_and_unnamed_container_reap():
    backend = DockerBackend(cpus=float("inf"))
    flags = backend._resource_flags()
    assert "--cpus" not in flags

    calls: list[list[str]] = []

    def _fake_runner(argv, **_kw):
        calls.append(list(argv))
        if argv[:2] == ["docker", "ps"]:
            return SimpleNamespace(returncode=0, stdout="cid-anon\t\t2020-01-01 00:00:00 +0000 UTC\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    reaped = reap_idle_containers(idle_seconds=60.0, runner=_fake_runner, now=1577840000.0)
    assert reaped == ["cid-anon"]


def test_lsp_diagnostics_verifier_defaults_safely(tmp_path):
    p = tmp_path / "sample.py"
    p.write_text("x = 1\n", encoding="utf-8")
    report = lsp_diagnostics_verifier([str(p)])
    assert report.passed is True
