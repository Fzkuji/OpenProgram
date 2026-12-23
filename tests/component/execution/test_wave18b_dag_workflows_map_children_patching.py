"""Wave 18B unit & integration tests: Conditional DAGs, map_step, child workflows, patched, step cache & control API."""
from __future__ import annotations

import asyncio
from collections import Counter
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.execution import workflows as _routes_workflows
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.recovery.effects import EffectStore
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.workflow_engine import (
    WorkflowDefinition,
    WorkflowEngine,
    WorkflowRegistry,
    get_workflow_engine,
    reset_workflow_engine,
)
from openprogram.runtime.execution.workflows import (
    DurableWorkflowRuntime,
    StepDefinition,
)
from openprogram.state.org_hierarchy import reset_org_hierarchy_store
from openprogram.state.step_cache import (
    get_workflow_step_cache_store,
    reset_workflow_step_cache_store,
)


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=frozenset({"http://127.0.0.1:18100"}),
    )


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(home / ".openprogram"))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    return state


@pytest.fixture(autouse=True)
def _clean_wave18b_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_workflow_engine()
    reset_workflow_step_cache_store()
    reset_api_key_store()
    reset_org_hierarchy_store()
    yield
    reset_workflow_engine()
    reset_workflow_step_cache_store()
    reset_api_key_store()
    reset_org_hierarchy_store()


def test_wave18b_conditional_dag_diamond_cycle_guard_and_mermaid(tmp_path: Path):
    exec_store = ExecutionStore(tmp_path / "exec.db")
    reg = WorkflowRegistry()
    now_box = [100.0]
    engine = WorkflowEngine(
        registry=reg,
        execution_store=exec_store,
        clock=lambda: now_box[0],
    )
    executed: list[str] = []

    def _steps(_inp: dict[str, Any]):
        return [
            StepDefinition(
                name="fetch",
                fn=lambda inp: (executed.append("fetch"), {"route": inp.get("route", "fast"), "val": 10})[1],
            ),
            StepDefinition(
                name="fast_path",
                depends_on=("fetch",),
                when=lambda outs: outs["fetch"]["route"] == "fast",
                fn=lambda ctx: (executed.append("fast_path"), ctx["deps"]["fetch"]["val"] * 2)[1],
            ),
            StepDefinition(
                name="slow_path",
                depends_on=("fetch",),
                when=lambda outs: outs["fetch"]["route"] == "slow",
                fn=lambda ctx: (executed.append("slow_path"), ctx["deps"]["fetch"]["val"] * 10)[1],
            ),
            StepDefinition(
                name="audit",
                depends_on=("fetch",),
                fn=lambda _ctx: (executed.append("audit"), "audited")[1],
            ),
            StepDefinition(
                name="finalize",
                depends_on=("fast_path", "slow_path", "audit"),
                fn=lambda ctx: (
                    executed.append("finalize"),
                    {
                        "score": ctx["deps"]["fast_path"] or ctx["deps"]["slow_path"],
                        "audit": ctx["deps"]["audit"],
                    },
                )[1],
            ),
        ]

    reg.register(
        WorkflowDefinition(
            name="diamond_dag",
            mode="dag",
            steps_factory=_steps,
            default_max_concurrency=4,
        )
    )

    rec = asyncio.run(engine.start("diamond_dag", {"route": "fast"}, execution_id="dag-1"))
    assert rec.status == "completed"
    assert rec.outputs["fast_path"] == 20
    assert rec.outputs["slow_path"] is None
    assert rec.outputs["audit"] == "audited"
    assert rec.outputs["finalize"] == {"score": 20, "audit": "audited"}
    assert "slow_path" not in executed
    assert executed[0] == "fetch" and executed[-1] == "finalize"

    diag = engine.export_diagram("diamond_dag", run_id="dag-1")
    assert diag["mode"] == "dag"
    assert "-->|when|" in diag["mermaid"]
    nodes_by_name = {n["name"]: n for n in diag["nodes"]}
    assert nodes_by_name["finalize"]["depends_on"] == ["fast_path", "slow_path", "audit"]
    assert nodes_by_name["fast_path"]["conditional"] is True
    assert nodes_by_name["fetch"]["status"] == "committed"

    # Fork from "finalize" clones DAG ancestor checkpoints without re-executing "fetch"/"fast_path"/"audit"
    executed.clear()
    fork_rec = asyncio.run(engine.fork_from_step("dag-1", from_step="finalize", new_execution_id="dag-1-fork"))
    assert fork_rec.status == "completed"
    assert executed == ["finalize"]

    # Cycle detection rejects invalid cyclic DAG cleanly
    reg.register(
        WorkflowDefinition(
            name="cyclic_dag",
            mode="dag",
            max_retries=0,
            steps_factory=lambda _i: [
                StepDefinition(name="a", depends_on=("b",), fn=lambda _x: 1),
                StepDefinition(name="b", depends_on=("a",), fn=lambda _x: 2),
            ],
        )
    )
    cyc = asyncio.run(engine.start("cyclic_dag", {}, execution_id="dag-cyc"))
    assert cyc.status == "dead_lettered"
    assert "cycle" in (cyc.last_error or "").lower()
    engine.close()


def test_wave18b_map_step_bounded_concurrency_and_partial_failure_recovery(tmp_path: Path):
    exec_store = ExecutionStore(tmp_path / "exec_map.db")
    reg = WorkflowRegistry()
    engine = WorkflowEngine(registry=reg, execution_store=exec_store)
    calls: Counter[int] = Counter()

    def _process_item(val: int) -> int:
        calls[val] += 1
        if val == 30 and calls[30] == 1:
            raise RuntimeError("transient shard failure")
        return val * 2

    async def _map_fn(ctx: dict[str, Any], rt: DurableWorkflowRuntime):
        async def _fan(inp: dict[str, Any]) -> list[int]:
            return await rt.map_step("shards", inp["items"], _process_item, max_concurrency=2)

        return [
            (
                StepDefinition(name="fanout", fn=_fan),
                ctx,
            )
        ]

    reg.register(
        WorkflowDefinition(
            name="map_wf",
            mode="sequence",
            max_retries=2,
            steps_factory=lambda inp, rt: [
                StepDefinition(
                    name="fanout",
                    fn=lambda x: rt.map_step("shards", x["items"], _process_item, max_concurrency=2),
                )
            ],
        )
    )
    rec = asyncio.run(engine.start("map_wf", {"items": [10, 20, 30, 40]}, execution_id="map-1"))
    assert rec.status == "completed"
    assert rec.outputs["fanout"] == [20, 40, 60, 80]
    # Already-committed shards 10, 20, 40 replayed without re-execution; only failing shard 30 ran twice!
    assert calls[10] == 1
    assert calls[20] == 1
    assert calls[30] == 2
    assert calls[40] == 1
    engine.close()


def test_wave18b_child_workflow_execution_replay_and_cascading_cancel(tmp_path: Path):
    exec_store = ExecutionStore(tmp_path / "exec_child.db")
    reg = WorkflowRegistry()
    engine = WorkflowEngine(registry=reg, execution_store=exec_store)
    child_calls = [0]

    reg.register(
        WorkflowDefinition(
            name="leaf_child",
            mode="sequence",
            steps_factory=lambda inp: [
                StepDefinition(
                    name="compute",
                    fn=lambda x: (child_calls.__setitem__(0, child_calls[0] + 1), {"doubled": x["n"] * 2})[1],
                )
            ],
        )
    )
    reg.register(
        WorkflowDefinition(
            name="parent_wf",
            mode="sequence",
            steps_factory=lambda inp, rt: [
                StepDefinition(
                    name="invoke_child",
                    fn=lambda x: rt.run_child_workflow("leaf_child", {"n": x["n"]}, child_key="c1"),
                ),
                StepDefinition(
                    name="summarize",
                    fn=lambda x: {"done": True},
                ),
            ],
        )
    )

    rec = asyncio.run(engine.start("parent_wf", {"n": 7}, execution_id="parent-1"))
    assert rec.status == "completed"
    assert rec.outputs["invoke_child"]["compute"]["doubled"] == 14
    assert child_calls[0] == 1
    kids = engine.query_run("parent-1", "children")
    assert len(kids) == 1 and kids[0]["workflow_name"] == "leaf_child" and kids[0]["status"] == "completed"

    # Cascading parent -> child cancellation + pending timer cancellation
    reg.register(
        WorkflowDefinition(
            name="sleeping_child",
            mode="sequence",
            steps_factory=lambda _inp, rt: [
                StepDefinition(name="wait_timer", fn=lambda _x: rt.sleep(120.0, key="slp")),
            ],
        )
    )
    reg.register(
        WorkflowDefinition(
            name="parent_waiter",
            mode="sequence",
            steps_factory=lambda _inp, rt: [
                StepDefinition(
                    name="spawn_sleep",
                    fn=lambda _x: rt.run_child_workflow("sleeping_child", {}, child_key="slp1"),
                )
            ],
        )
    )

    susp = asyncio.run(engine.start("parent_waiter", {}, execution_id="parent-wait-1"))
    assert susp.status == "suspended"
    kids_wait = engine.query_run("parent-wait-1", "children")
    assert len(kids_wait) == 1 and kids_wait[0]["status"] == "suspended"
    child_eid = kids_wait[0]["execution_id"]

    cancelled_parent = asyncio.run(engine.cancel_run("parent-wait-1", reason="abort_tree"))
    assert cancelled_parent.status == "cancelled"
    child_after = engine.get_run(child_eid)
    assert child_after is not None and child_after.status == "cancelled"
    _, state_store = engine._stores()
    assert state_store.list_timers(status="pending") == []
    engine.close()


def test_wave18b_patched_replay_safe_versioning(tmp_path: Path):
    exec_store = ExecutionStore(tmp_path / "exec_patch.db")
    effects = EffectStore(exec_store)
    attempts = AttemptStore(exec_store)

    def _make_exec_with_attempt(eid: str, run_id: str, sid: str, rev_id: str, aid: str) -> str:
        ex = exec_store.create_execution(execution_id=eid, run_id=run_id, session_id=sid, revision_id=rev_id)
        leased, reserved = attempts.lease(eid, expected_version=ex.status_version, owner_id="test", attempt_id=aid)
        attempts.activate(leased.attempt_id, generation=leased.generation, expected_execution_version=reserved.status_version)
        return leased.attempt_id

    eid_new = "wf-patch-new"
    rev = exec_store.create_revision(manifest={"entrypoint": "wf:patch"})
    att_new = _make_exec_with_attempt(eid_new, "r1", "s1", rev.revision_id, "att-1")

    rt_new = DurableWorkflowRuntime(effects, execution_id=eid_new, attempt_id=att_new)
    assert rt_new.patched("v2_algo", before_step="post") is True
    asyncio.run(rt_new.run_step(StepDefinition(name="post", fn=lambda _x: "new_done"), {}))
    # Subsequent replay with new runtime still takes True because patch marker is committed
    rt_new_replay = DurableWorkflowRuntime(effects, execution_id=eid_new, attempt_id=att_new)
    assert rt_new_replay.patched("v2_algo", before_step="post") is True

    # Legacy execution that already ran step "post" BEFORE patch marker existed
    eid_legacy = "wf-patch-legacy"
    att_leg = _make_exec_with_attempt(eid_legacy, "r2", "s2", rev.revision_id, "att-l1")
    rt_legacy_v1 = DurableWorkflowRuntime(effects, execution_id=eid_legacy, attempt_id=att_leg)
    asyncio.run(rt_legacy_v1.run_step(StepDefinition(name="post", fn=lambda _x: "old_done"), {}))

    rt_legacy_v2 = DurableWorkflowRuntime(effects, execution_id=eid_legacy, attempt_id=att_leg)
    assert rt_legacy_v2.patched("v2_algo", before_step="post") is False
    # Replaying again keeps False deterministically
    assert DurableWorkflowRuntime(effects, execution_id=eid_legacy, attempt_id=att_leg).patched(
        "v2_algo", before_step="post"
    ) is False


def test_wave18b_cross_run_step_memoization_ttl_and_isolation(tmp_path: Path):
    exec_store = ExecutionStore(tmp_path / "exec_cache.db")
    reg = WorkflowRegistry()
    now_box = [1000.0]
    engine = WorkflowEngine(registry=reg, execution_store=exec_store, clock=lambda: now_box[0])
    calls = [0]

    def _expensive(inp: dict[str, Any]) -> dict[str, Any]:
        calls[0] += 1
        return {"squared": int(inp["n"]) ** 2, "call": calls[0]}

    reg.register(
        WorkflowDefinition(
            name="memo_wf",
            mode="sequence",
            steps_factory=lambda _i: [
                StepDefinition(name="square", fn=_expensive, cache_ttl_s=60.0),
            ],
        )
    )

    r1 = asyncio.run(engine.start("memo_wf", {"n": 9}, execution_id="memo-1", workspace_id="ws-a"))
    assert r1.status == "completed" and r1.outputs["square"] == {"squared": 81, "call": 1}

    # Same workspace, same input within TTL -> cache hit!
    r2 = asyncio.run(engine.start("memo_wf", {"n": 9}, execution_id="memo-2", workspace_id="ws-a"))
    assert r2.outputs["square"] == {"squared": 81, "call": 1}
    assert calls[0] == 1

    # Different workspace -> isolated cache miss!
    r3 = asyncio.run(engine.start("memo_wf", {"n": 9}, execution_id="memo-3", workspace_id="ws-b"))
    assert r3.outputs["square"] == {"squared": 81, "call": 2}

    # Expired TTL in ws-a -> recomputes cleanly!
    now_box[0] = 1070.0
    r4 = asyncio.run(engine.start("memo_wf", {"n": 9}, execution_id="memo-4", workspace_id="ws-a"))
    assert r4.outputs["square"] == {"squared": 81, "call": 3}
    engine.close()


def test_wave18b_workflow_control_rest_api_rbac_and_sdk_parity():
    engine = get_workflow_engine()
    cache_calls = [0]

    engine.registry.register(
        WorkflowDefinition(
            name="ctrl_wf",
            mode="sequence",
            steps_factory=lambda inp, rt: [
                StepDefinition(name="prep", fn=lambda _x: {"stage": "ready"}),
                StepDefinition(name="await_go", fn=lambda _x: rt.wait_for_signal("go", step_name="await_go")),
                StepDefinition(
                    name="finish",
                    fn=lambda _x: (cache_calls.__setitem__(0, cache_calls[0] + 1), {"done": True, "c": cache_calls[0]})[1],
                    cache_ttl_s=300.0,
                ),
            ],
            query_handlers={
                "progress": lambda rec, args: {"stage": rec.outputs.get("prep"), "echo": args.get("q")},
            },
        )
    )

    tok_a = get_api_key_store().issue_key(
        "wf-a",
        scopes=("workflows:read", "workflows:run", "workflows:replay"),
        workspace_id="ws-wf-a",
    )[0]
    tok_b = get_api_key_store().issue_key(
        "wf-b",
        scopes=("workflows:read", "workflows:run"),
        workspace_id="ws-wf-b",
    )[0]

    raw_app = FastAPI()
    _routes_workflows.register(raw_app)
    app = OwnerAuthMiddleware(raw_app, auth_state=_auth_state())

    with TestClient(app, base_url="http://127.0.0.1:18100") as client:
        hdr_a = {"Authorization": f"Bearer {tok_a}"}
        hdr_b = {"Authorization": f"Bearer {tok_b}"}

        start_r = client.post("/api/workflows/ctrl_wf/run", headers=hdr_a, json={"input_data": {"k": 1}})
        assert start_r.status_code == 201
        run1 = start_r.json()["run"]
        eid1 = run1["execution_id"]
        assert run1["status"] == "suspended"

        # Cross-tenant ACL blocked on query / signal / cancel / cache
        assert client.post(
            f"/api/workflows/runs/{eid1}/query",
            headers=hdr_b,
            json={"query_name": "status"},
        ).status_code == 403
        assert client.post(
            f"/api/workflows/runs/{eid1}/signal",
            headers=hdr_b,
            json={"signal_key": "go"},
        ).status_code == 403
        assert client.post(
            f"/api/workflows/runs/{eid1}/cancel",
            headers=hdr_b,
            json={},
        ).status_code == 403

        # Query built-in & custom handlers
        q_res = client.post(
            f"/api/workflows/runs/{eid1}/query",
            headers=hdr_a,
            json={"query_name": "progress", "args": {"q": "hi"}},
        )
        assert q_res.status_code == 200
        assert q_res.json()["result"] == {"stage": {"stage": "ready"}, "echo": "hi"}
        assert (
            client.post(f"/api/workflows/runs/{eid1}/query", headers=hdr_a, json={"query_name": "missing"}).status_code
            == 404
        )

        # Signal resumes to completion and populates cache
        sig_res = client.post(
            f"/api/workflows/runs/{eid1}/signal",
            headers=hdr_a,
            json={"signal_key": "go", "payload": {"approved": True}},
        )
        assert sig_res.status_code == 200
        assert sig_res.json()["run"]["status"] == "completed"
        assert cache_calls[0] == 1

        # Second suspended run cancelled cleanly + cache delete
        start_r2 = client.post("/api/workflows/ctrl_wf/run", headers=hdr_a, json={"input_data": {"k": 1}})
        eid2 = start_r2.json()["run"]["execution_id"]
        can_res = client.post(f"/api/workflows/runs/{eid2}/cancel", headers=hdr_a, json={"reason": "test_cancel"})
        assert can_res.status_code == 200
        assert can_res.json()["run"]["status"] == "cancelled"

        assert get_workflow_step_cache_store().stats(workspace_id="ws-wf-a", workflow_name="ctrl_wf")["entries"] == 1
        del_cache = client.delete("/api/workflows/ctrl_wf/cache", headers=hdr_a)
        assert del_cache.status_code == 200
        assert del_cache.json()["invalidated"] == 1

    # Async & Sync SDK v2 parity
    class _ASGINativeConn:
        def __init__(self, token: str) -> None:
            self._token = token

        async def close(self) -> None:
            return None

        async def http(self, method: str, path: str, body: dict | None = None) -> Any:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18100",
            ) as cli:
                resp = await cli.request(
                    method,
                    path,
                    json=body,
                    headers={"Authorization": f"Bearer {self._token}"},
                )
                if resp.status_code >= 400:
                    from openprogram.interfaces.sdk.errors import RequestError

                    payload = resp.json() if "json" in (resp.headers.get("content-type") or "") else {"error": resp.text}
                    raise RequestError(str(payload.get("error") or resp.text), status=resp.status_code, payload=payload)
                ctype = (resp.headers.get("content-type") or "").lower()
                return resp.json() if "json" in ctype else resp.text

    async def _sdk_async():
        sdk = AsyncOpenProgram(url="http://127.0.0.1:18100", token=tok_a, start=False)
        sdk._connection = _ASGINativeConn(tok_a)  # type: ignore[assignment]
        r = await sdk.workflows.run("ctrl_wf", input_data={"k": 2})
        eid = r["run"]["execution_id"]
        qr = await sdk.workflows.runs.query(eid, "status")
        assert qr["result"]["status"] == "suspended"
        sr = await sdk.workflows.runs.signal(eid, "go", payload={"via": "sdk"})
        assert sr["run"]["status"] == "completed"
        inv = await sdk.workflows.invalidate_cache("ctrl_wf", step_name="finish")
        assert inv["invalidated"] == 1

    asyncio.run(_sdk_async())

    cli = OpenProgram(url="http://127.0.0.1:18100", token=tok_a, start=False)
    cli._client._connection = _ASGINativeConn(tok_a)  # type: ignore[assignment]
    with cli:
        r_sync = cli.workflows.run("ctrl_wf", input_data={"k": 3})
        eid_sync = r_sync["run"]["execution_id"]
        assert cli.workflows.runs.query(eid_sync, "status")["result"]["status"] == "suspended"
        c_sync = cli.workflows.runs.cancel(eid_sync, reason="sync_abort")
        assert c_sync["run"]["status"] == "cancelled"


@pytest.mark.parametrize("missing_receipt", [False, True])
def test_partial_compensation_cannot_repeat_external_effects(tmp_path, missing_receipt):
    from openprogram.runtime.execution.recovery.effects import EffectClassification

    store = ExecutionStore(tmp_path / "partial.db")
    registry = WorkflowRegistry()
    engine = WorkflowEngine(registry=registry, execution_store=store)
    sent = []

    async def send(value):
        sent.append(value["id"])
        if missing_receipt:
            raise TimeoutError("receipt unavailable")
        return "ok"

    async def fail(value):
        raise ValueError("workflow failed")

    registry.register(WorkflowDefinition(
        name="partial",
        steps_factory=lambda inp: [
            StepDefinition("reserve", lambda _input: True, compensate=lambda *_args: None),
            StepDefinition("send", send, classification=EffectClassification.NONREPEATABLE),
            StepDefinition("fail", fail),
        ],
    ))
    result = asyncio.run(engine.start("partial", {"id": 7}, execution_id="parent"))
    assert result.status == "dead_lettered"
    assert sent == [7]
    assert result.retry_count == 0


@pytest.mark.parametrize("classification,should_retry", [
    ("nonrepeatable", False), ("compensatable", False), ("unknown", False),
    ("pure", True), ("idempotent", True),
])
@pytest.mark.parametrize("compensation_succeeds", [True, False])
def test_compensation_does_not_make_a_step_repeatable(
    tmp_path, classification, should_retry, compensation_succeeds,
):
    from openprogram.runtime.execution.recovery.effects import EffectClassification

    registry = WorkflowRegistry()
    engine = WorkflowEngine(registry=registry, execution_store=ExecutionStore(tmp_path / "effects.db"))
    actions = []

    async def send(value):
        actions.append(value["id"])
        return value["id"]

    async def undo(value, output):
        actions.append("undo")
        if not compensation_succeeds:
            raise TimeoutError("refund receipt unavailable")

    async def fail(_):
        raise ValueError("delivery unavailable")

    registry.register(WorkflowDefinition(
        name="delivery", max_retries=2,
        steps_factory=lambda _: [
            StepDefinition("send", send, classification=EffectClassification(classification), compensate=undo),
            StepDefinition("fail", fail),
        ],
    ))
    result = asyncio.run(engine.start("delivery", {"id": 7}, execution_id="delivery-1"))
    assert result.status == "dead_lettered"
    retries = 2 if should_retry and compensation_succeeds else 0
    assert actions == [7, "undo"] * (1 + retries)
    assert result.retry_count == retries
    assert result.compensation_epoch == retries
    engine.close()


@pytest.mark.parametrize("ordinary_retry", [False, True])
def test_resume_after_compensation_reuses_the_current_step_and_signal_namespace(tmp_path, ordinary_retry):
    path = tmp_path / "resume.db"
    registry = WorkflowRegistry()
    actions = []
    failures = {"before": ordinary_retry, "after": True}

    async def once(where):
        if failures[where]:
            failures[where] = False
            raise ValueError("retry")

    async def reserve(_):
        actions.append("reserve")
        return "reserved"

    async def undo(*_):
        actions.append("undo")

    def steps(_, runtime):
        return [
            (StepDefinition("before", once), "before"),
            StepDefinition("reserve", reserve, compensate=undo),
            (StepDefinition("after", once), "after"),
            StepDefinition("wait", lambda _: runtime.wait_for_signal("go")),
        ]

    registry.register(WorkflowDefinition(name="booking", steps_factory=steps, max_retries=2))
    engine = WorkflowEngine(registry=registry, execution_store=ExecutionStore(path))
    run = asyncio.run(engine.start("booking", {}, execution_id="booking-1"))
    assert run.status == "suspended" and run.retry_count == 1 + ordinary_retry
    assert actions == ["reserve", "undo", "reserve"]
    engine.close()

    restarted = WorkflowEngine(registry=registry, execution_store=ExecutionStore(path))
    completed = asyncio.run(restarted.resume_from_signal(run.execution_id, "go", payload=True))
    assert completed.status == "completed", completed.last_error
    assert completed.outputs["reserve"] == "reserved" and completed.outputs["wait"] is True
    assert completed.retry_count == run.retry_count
    assert completed.compensation_epoch == run.compensation_epoch == 1
    assert actions == ["reserve", "undo", "reserve"]
    restarted.close()
