"""Unit tests for Wave 8A: Active WorkflowEngine, DLQ replay, startup reconciliation, and REST routes."""
from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI

from openprogram.interfaces.server.routes.execution import lifecycle as lifecycle_routes
from openprogram.interfaces.server.routes.execution import workflows as workflow_routes
from openprogram.runtime.execution.recovery.startup import StartupRecoveryResult
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.workflow_engine import (
    WorkflowDefinition,
    WorkflowEngine,
    WorkflowRegistry,
    WorkflowRunRecord,
    WorkflowStateStore,
    get_workflow_engine,
    reset_workflow_engine,
)
from openprogram.runtime.execution.workflows import RetryPolicy, StepDefinition
from openprogram.runtime.permissions.authority import owner_authority


async def _asgi_call(
    app: FastAPI,
    method: str,
    path: str,
    *,
    body: dict | None = None,
    authority: dict | None = None,
    query: str = "",
) -> tuple[int, str]:
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    sent: list[dict] = []
    calls = 0

    async def _recv():
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"type": "http.request", "body": raw, "more_body": False}
        await asyncio.get_running_loop().create_future()
        return {"type": "http.disconnect"}

    async def _send(msg: dict) -> None:
        sent.append(msg)

    state = {"authority": authority} if authority is not None else {}
    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query.encode("ascii"),
            "headers": [(b"content-type", b"application/json")] if body is not None else [],
            "state": state,
            "client": ("127.0.0.1", 18100),
            "server": ("127.0.0.1", 18100),
        },
        _recv,
        _send,
    )
    status = sent[0]["status"]
    resp = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8")
    return status, resp


def test_workflow_engine_signal_resume_retry_dlq_and_startup_reconcile(tmp_path, monkeypatch):
    import openprogram.runtime.execution as exec_pkg

    exec_store = ExecutionStore(tmp_path / "execution.sqlite")
    wf_store = WorkflowStateStore(tmp_path / "workflows.sqlite")
    registry = WorkflowRegistry()
    engine = WorkflowEngine(registry=registry, state_store=wf_store, execution_store=exec_store)
    monkeypatch.setattr(exec_pkg, "default_store", lambda: exec_store)
    monkeypatch.setattr("openprogram.runtime.execution.workflow_engine._ENGINE", engine)

    step_calls: dict[str, int] = {"prep": 0, "flaky": 0, "finish": 0}

    def _approval_steps(inp: dict, rt):
        async def prep(payload):
            step_calls["prep"] += 1
            return {"item": payload.get("item", "x")}

        async def wait_gate(_payload):
            return await rt.wait_for_signal("human_ok", step_name="wait_gate")

        async def finish(_payload):
            step_calls["finish"] += 1
            return {"approved": await rt.wait_for_signal("human_ok")}

        return [
            StepDefinition(name="prep", fn=prep),
            StepDefinition(name="wait_gate", fn=wait_gate),
            StepDefinition(name="finish", fn=finish),
        ]

    def _flaky_steps(_inp: dict):
        async def explode(payload):
            step_calls["flaky"] += 1
            if payload.get("should_fail", True):
                raise RuntimeError("boom")
            return {"ok": True}

        return [
            StepDefinition(
                name="explode",
                fn=explode,
                retry=RetryPolicy(max_attempts=1, initial_delay_s=0.0),
            )
        ]

    registry.register(WorkflowDefinition(name="approval_flow", steps_factory=_approval_steps, max_retries=1))
    registry.register(WorkflowDefinition(name="flaky_flow", steps_factory=_flaky_steps, max_retries=1))

    app = FastAPI()
    lifecycle_routes.register(app)
    workflow_routes.register(app)
    monkeypatch.setattr(lifecycle_routes, "emit_ws_frame", lambda _f: None)
    auth = owner_authority("owner/install/0123456789abcdef")

    async def _run():
        # Unauthenticated REST call rejected 401.
        st_unauth, _ = await _asgi_call(app, "GET", "/api/workflows")
        assert st_unauth == 401

        st_list, body_list = await _asgi_call(app, "GET", "/api/workflows", authority=auth)
        assert st_list == 200
        names = [w["name"] for w in json.loads(body_list)["workflows"]]
        assert names == ["approval_flow", "flaky_flow"]

        # Start workflow -> suspends at wait_gate.
        st_start, body_start = await _asgi_call(
            app,
            "POST",
            "/api/workflows/approval_flow/run",
            body={"input_data": {"item": "deploy"}},
            authority=auth,
        )
        assert st_start == 201
        run1 = json.loads(body_start)["run"]
        assert run1["status"] == "suspended"
        assert run1["suspended_signal"] == "human_ok"
        assert step_calls["prep"] == 1

        # Deliver signal via canonical /signal route -> auto-resumes workflow without re-running `prep`!
        st_sig, body_sig = await _asgi_call(
            app,
            "POST",
            f"/api/execution/{run1['execution_id']}/signal",
            body={"signal_key": "human_ok", "payload": {"approver": "alice"}},
            authority=auth,
        )
        assert st_sig == 200
        assert json.loads(body_sig)["workflow_resume"] == "scheduled"
        await engine.drain_resumes()

        completed = engine.get_run(run1["execution_id"])
        assert completed is not None and completed.status == "completed"
        assert completed.outputs["finish"] == {"approved": {"approver": "alice"}}
        assert step_calls["prep"] == 1
        assert step_calls["finish"] == 1

        # Flaky workflow retries once (max_retries=1 -> 2 runs) and dead-letters to DLQ.
        st_fail, body_fail = await _asgi_call(
            app,
            "POST",
            "/api/workflows/flaky_flow/run",
            body={"input_data": {"should_fail": True}},
            authority=auth,
        )
        assert st_fail == 201
        dead_run = json.loads(body_fail)["run"]
        assert dead_run["status"] == "dead_lettered"
        assert step_calls["flaky"] == 2

        st_dlq, body_dlq = await _asgi_call(app, "GET", "/api/workflows/dlq", authority=auth)
        assert st_dlq == 200
        dlq_items = json.loads(body_dlq)["dlq"]
        assert len(dlq_items) == 1
        dlq_id = dlq_items[0]["dlq_id"]

        # Replay DLQ entry with fixed input!
        st_rep, body_rep = await _asgi_call(
            app,
            "POST",
            f"/api/workflows/dlq/{dlq_id}/replay",
            body={"override_input": {"should_fail": False}},
            authority=auth,
        )
        assert st_rep == 200
        replayed_run = json.loads(body_rep)["run"]
        assert replayed_run["status"] == "completed"
        assert replayed_run["outputs"]["explode"] == {"ok": True}
        assert wf_store.get_dlq(dlq_id).status == "replayed"

    asyncio.run(_run())

    # Simulate interrupted in-flight run across worker restart -> reconcile_startup dead-letters it.
    wf_store.upsert_run(
        WorkflowRunRecord(
            execution_id="exec-crash-1",
            attempt_id="att-crash-1",
            workflow_name="approval_flow",
            session_id="sess-crash",
            status="running",
            input_data={"item": "crash"},
        )
    )
    reconciled = engine.reconcile_startup()
    assert reconciled == 1
    crashed = wf_store.get_run("exec-crash-1")
    assert crashed is not None and crashed.status == "dead_lettered"
    assert any(d.execution_id == "exec-crash-1" for d in wf_store.list_dlq(status="pending"))
    assert StartupRecoveryResult(canonical=(), workflows_reconciled=1).workflows_reconciled == 1

    # Singleton reset works cleanly.
    reset_workflow_engine()
    assert get_workflow_engine() is not engine
    reset_workflow_engine()
    wf_store.close()


def test_signal_route_delivers_to_current_compensation_epoch(tmp_path, monkeypatch):
    import openprogram.runtime.execution as exec_pkg

    store = ExecutionStore(tmp_path / "workflow.db")
    registry = WorkflowRegistry()
    engine = WorkflowEngine(registry=registry, execution_store=store)
    monkeypatch.setattr(exec_pkg, "default_store", lambda: store)
    monkeypatch.setattr("openprogram.runtime.execution.workflow_engine._ENGINE", engine)
    monkeypatch.setattr(lifecycle_routes, "emit_ws_frame", lambda _f: None)
    app = FastAPI()
    lifecycle_routes.register(app)
    calls = []

    async def prepare(_):
        calls.append("prepare")
        return "prepared"

    async def undo(*_):
        calls.append("undo")

    def steps(_, runtime):
        async def await_signal(_):
            if len(calls) == 1:
                raise ValueError("retry")
            return await runtime.wait_for_signal("approved")

        return [StepDefinition("prepare", prepare, compensate=undo), StepDefinition("await", await_signal)]

    async def drive():
        registry.register(WorkflowDefinition(name="gated", steps_factory=steps))
        run = await engine.start("gated", {}, execution_id="gated-1")
        assert run.status == "suspended" and run.retry_count == 1
        status, body = await _asgi_call(
            app, "POST", f"/api/execution/{run.execution_id}/signal",
            body={"signal_key": "approved", "payload": {"accepted": True}},
            authority=owner_authority("owner/install/0123456789abcdef"),
        )
        assert status == 200 and json.loads(body)["workflow_resume"] == "scheduled"
        await engine.drain_resumes()
        result = engine.get_run(run.execution_id)
        assert result.status == "completed", result.last_error
        assert result.outputs["await"] == {"accepted": True}
        assert calls == ["prepare", "undo", "prepare"]

    asyncio.run(drive())
    engine.close()
