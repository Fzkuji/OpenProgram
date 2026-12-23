"""Wave 5B unit tests: Typed Durable Workflows v2, Pydantic schemas, retries, Saga rollback, and idempotency."""
from __future__ import annotations

import asyncio

import pytest
from pydantic import BaseModel

from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import CapabilitySet
from openprogram.runtime.execution.recovery.effects import (
    EffectClassification,
    EffectConflict,
    EffectStatus,
    EffectStore,
)
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.workflows import (
    DurableWorkflowRuntime,
    RetryPolicy,
    StepDefinition,
)


def _setup(tmp_path):
    executions = ExecutionStore(tmp_path / "exec.db")
    rev = executions.create_revision(manifest={"entrypoint": "wf"})
    exec_rec = executions.create_execution(
        execution_id="exec_wf_1",
        run_id="run_wf_1",
        session_id="sess_wf_1",
        revision_id=rev.revision_id,
        capabilities=CapabilitySet(pause=True),
    )
    attempts = AttemptStore(executions)
    leased, reserved = attempts.lease(
        exec_rec.execution_id,
        expected_version=exec_rec.status_version,
        owner_id="worker_1",
        attempt_id="att_1",
    )
    attempts.activate(
        leased.attempt_id,
        generation=leased.generation,
        expected_execution_version=reserved.status_version,
    )
    return executions, EffectStore(executions), exec_rec.execution_id, leased.attempt_id


class OrderIn(BaseModel):
    item: str
    qty: int


class OrderOut(BaseModel):
    reserved_id: str
    total: int


def test_effect_store_cross_call_idempotency_and_compensate(tmp_path):
    _, effects, eid, aid = _setup(tmp_path)
    r1 = effects.register(
        effect_id="eff_a",
        execution_id=eid,
        attempt_id=aid,
        action_id="charge",
        classification=EffectClassification.IDEMPOTENT,
        idempotency_key="charge:order-1",
        metadata={"order": 1},
    )
    # Different effect_id with identical work + idempotency_key deduplicates to existing record
    r2 = effects.register(
        effect_id="eff_b",
        execution_id=eid,
        attempt_id=aid,
        action_id="charge",
        classification=EffectClassification.IDEMPOTENT,
        idempotency_key="charge:order-1",
        metadata={"order": 1},
    )
    assert r2.effect_id == r1.effect_id
    assert effects.find_by_idempotency_key(eid, "charge:order-1").effect_id == r1.effect_id

    # Different work under same idempotency_key fails with EffectConflict
    with pytest.raises(EffectConflict):
        effects.register(
            effect_id="eff_c",
            execution_id=eid,
            attempt_id=aid,
            action_id="refund",
            classification=EffectClassification.IDEMPOTENT,
            idempotency_key="charge:order-1",
            metadata={"order": 1},
        )

    disp = effects.mark_dispatched(r1.effect_id, expected_status=EffectStatus.PLANNED)
    comm = effects.resolve(
        disp.effect_id,
        expected_status=EffectStatus.DISPATCHED,
        outcome=EffectStatus.COMMITTED,
        receipt={"ok": True},
    )
    comp = effects.compensate(comm.effect_id, receipt={"reason": "rollback"})
    assert comp.status is EffectStatus.COMPENSATED
    assert comp.receipt["reason"] == "rollback"


def test_durable_workflow_pydantic_replay_retries_and_saga_compensation(tmp_path):
    executions, effects, eid, aid = _setup(tmp_path)
    sleep_delays: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    calls = {"reserve": 0, "comp_reserve": [], "comp_charge": []}

    def reserve(inp: OrderIn) -> OrderOut:
        calls["reserve"] += 1
        return OrderOut(reserved_id=f"res-{inp.item}", total=inp.qty * 10)

    def comp_reserve(inp: OrderIn, out: OrderOut) -> None:
        calls["comp_reserve"].append((inp.item, out.reserved_id))

    attempts = {"charge": 0}

    def flaky_charge(inp: dict) -> dict:
        attempts["charge"] += 1
        if attempts["charge"] < 2:
            raise RuntimeError("transient gateway error")
        return {"paid": True, "amount": inp["amount"]}

    async def comp_charge(_inp, out):
        calls["comp_charge"].append(out["amount"])

    def fail_ship(_inp) -> dict:
        raise ValueError("address unreachable")

    rt = DurableWorkflowRuntime(effects, execution_id=eid, attempt_id=aid, sleep_fn=_fake_sleep)
    s1 = StepDefinition("reserve", reserve, input_model=OrderIn, output_model=OrderOut, compensate=comp_reserve)
    s2 = StepDefinition(
        "charge",
        flaky_charge,
        retry=RetryPolicy(max_attempts=3, initial_delay_s=0.02),
        compensate=comp_charge,
    )
    s3 = StepDefinition("ship", fail_ship)

    # First run: s1 succeeds, s2 retries and succeeds, s3 fails -> reverse Saga compensates charge then reserve!
    res_fail = asyncio.run(rt.run_sequence([
        (s1, {"item": "book", "qty": 3}),
        (s2, {"amount": 30}),
        (s3, {}),
    ]))
    assert res_fail.status == "compensated"
    assert res_fail.compensated_steps == ("charge", "reserve")
    assert calls["comp_charge"] == [30]
    assert calls["comp_reserve"] == [("book", "res-book")]
    assert len(sleep_delays) == 1

    # Fresh runtime simulating crash/replay on committed step
    s_keep = StepDefinition("keep", reserve, input_model=OrderIn, output_model=OrderOut)
    out1 = asyncio.run(rt.run_step(s_keep, OrderIn(item="pen", qty=2)))
    calls_before = calls["reserve"]
    rt_restarted = DurableWorkflowRuntime(EffectStore(executions), execution_id=eid, attempt_id=aid, sleep_fn=_fake_sleep)
    out2 = asyncio.run(rt_restarted.run_step(s_keep, {"item": "pen", "qty": 2}))
    assert isinstance(out1, OrderOut) and isinstance(out2, OrderOut)
    assert out2 == out1
    assert calls["reserve"] == calls_before  # Replayed from committed receipt without re-running!


def test_durable_workflow_signals_and_parallel_fanout(tmp_path):
    executions, effects, eid, aid = _setup(tmp_path)
    rt = DurableWorkflowRuntime(effects, execution_id=eid, attempt_id=aid)

    # Parallel fan-out runs concurrently
    p1 = StepDefinition("p1", lambda x: {"v": x + 1})
    p2 = StepDefinition("p2", lambda x: {"v": x + 2})
    res_par = asyncio.run(rt.run_parallel([(p1, 10), (p2, 20)], max_concurrency=2))
    assert res_par.status == "completed"
    assert res_par.outputs == {"p1": {"v": 11}, "p2": {"v": 22}}

    # Signal suspend & resume
    wait_step = StepDefinition("await_approval", lambda _in: asyncio.run(rt.wait_for_signal("human_ok")))
    res_susp = asyncio.run(rt.run_sequence([(wait_step, None)]))
    assert res_susp.status == "suspended" and res_susp.suspended_signal == "human_ok"

    rt.deliver_signal("human_ok", {"approved": True})
    rt2 = DurableWorkflowRuntime(EffectStore(executions), execution_id=eid, attempt_id=aid)
    async_wait = StepDefinition("use_approval", lambda _in: rt2.wait_for_signal("human_ok"))
    res_done = asyncio.run(rt2.run_sequence([(async_wait, None)]))
    assert res_done.status == "completed"
    assert res_done.outputs["use_approval"] == {"approved": True}


def test_durable_workflow_review_fixes_retry_resume_comp_and_nonrepeatable(tmp_path):
    import pytest
    from openprogram.runtime.execution.recovery.effects import EffectClassification, EffectConflict

    executions, effects, eid, aid = _setup(tmp_path)
    rt = DurableWorkflowRuntime(effects, execution_id=eid, attempt_id=aid)

    # 1. Retry a failed (NOT_COMMITTED) step on recovery without EffectConflict
    comp_log: list[str] = []
    s1 = StepDefinition("s1", lambda _x: {"v": 1}, compensate=lambda _i, _o: comp_log.append("s1"))
    flaky = {"fail": True}
    s2 = StepDefinition(
        "s2",
        lambda _x: (_ for _ in ()).throw(RuntimeError("boom")) if flaky["fail"] else {"v": 2},
        compensate=lambda _i, _o: comp_log.append("s2"),
    )
    res_fail = asyncio.run(rt.run_sequence([(s1, None), (s2, None)]))
    assert res_fail.status == "compensated"
    assert res_fail.compensated_steps == ("s1",)

    flaky["fail"] = False
    # Re-running s1 is terminal COMPENSATED -> fails closed with EffectConflict
    with pytest.raises(EffectConflict):
        asyncio.run(rt.run_step(s1, None))
    # Re-running s2 (NOT_COMMITTED from prior run) succeeds cleanly
    assert asyncio.run(rt.run_step(s2, None)) == {"v": 2}

    # 2. Resumed workflow still compensates earlier COMMITTED steps & ignores faulty compensations cleanly
    (tmp_path / "sub2").mkdir()
    exec2, effects2, eid2, aid2 = _setup(tmp_path / "sub2")
    rt_a = DurableWorkflowRuntime(EffectStore(exec2), execution_id=eid2, attempt_id=aid2)
    resumed_comp: list[str] = []
    p1 = StepDefinition("p1", lambda _x: {"ok": 1}, compensate=lambda _i, _o: resumed_comp.append("p1"))
    p2_bad = StepDefinition(
        "p2_bad",
        lambda _x: {"ok": 2},
        compensate=lambda _i, _o: (_ for _ in ()).throw(RuntimeError("comp boom")),
    )
    asyncio.run(rt_a.run_step(p1, None))
    rt_b = DurableWorkflowRuntime(EffectStore(exec2), execution_id=eid2, attempt_id=aid2)
    p3_fail = StepDefinition("p3_fail", lambda _x: (_ for _ in ()).throw(RuntimeError("late fail")))
    res_comp = asyncio.run(rt_b.run_sequence([(p1, None), (p2_bad, None), (p3_fail, None)]))
    assert res_comp.status == "compensated"
    assert res_comp.compensated_steps == ("p1",)
    assert len(res_comp.compensation_errors) == 1 and "p2_bad" in res_comp.compensation_errors[0]

    # 3. NONREPEATABLE interrupted DISPATCHED step fails closed
    nr = StepDefinition("nr", lambda _x: {"x": 1}, classification=EffectClassification.NONREPEATABLE)
    rec = effects.register(
        effect_id="wf-nr-manual",
        execution_id=eid,
        attempt_id=aid,
        action_id="step:nr",
        classification=EffectClassification.NONREPEATABLE,
        idempotency_key=f"wf:{eid}:nr",
        metadata={"step": "nr", "key": "nr"},
    )
    effects.mark_dispatched(rec.effect_id, expected_status=EffectStatus.PLANNED)
    with pytest.raises(EffectConflict):
        asyncio.run(rt.run_step(nr, None))


@pytest.mark.parametrize("kind", [
    EffectClassification.NONREPEATABLE,
    EffectClassification.COMPENSATABLE,
    EffectClassification.UNKNOWN,
])
def test_lost_receipt_requires_resolution_before_retry(tmp_path, kind):
    executions, effects, eid, aid = _setup(tmp_path)
    calls = []

    async def send(value):
        calls.append(value)
        raise TimeoutError("receipt lost after external commit")

    step = StepDefinition("send", send, classification=kind, retry=RetryPolicy(max_attempts=3, initial_delay_s=0))
    runtime = DurableWorkflowRuntime(effects, execution_id=eid, attempt_id=aid)
    with pytest.raises(TimeoutError):
        asyncio.run(runtime.run_step(step, 42))
    assert calls == [42]
    rec = effects.find_by_idempotency_key(eid, f"wf:{eid}:send")
    assert rec.status is EffectStatus.UNCERTAIN
    restarted = DurableWorkflowRuntime(EffectStore(executions), execution_id=eid, attempt_id=aid)
    with pytest.raises(EffectConflict):
        asyncio.run(restarted.run_step(step, 42))
    with pytest.raises(EffectConflict):
        asyncio.run(restarted.run_step(StepDefinition("send", send), 42))
    effects.resolve(
        rec.effect_id, expected_status=EffectStatus.UNCERTAIN, outcome=EffectStatus.COMMITTED,
        receipt={"step": "send", "output": "confirmed"},
    )
    assert asyncio.run(restarted.run_step(step, 42)) == "confirmed"
    with pytest.raises(EffectConflict):
        asyncio.run(restarted.run_step(step, 43))
    assert calls == [42]


@pytest.mark.parametrize("boundary,expected_calls", [
    ("before_dispatch", 0), ("after_dispatch", 0), ("before_receipt", 1), ("after_receipt", 1),
])
def test_effect_recovery_across_durable_boundaries(tmp_path, monkeypatch, boundary, expected_calls):
    executions, effects, eid, aid = _setup(tmp_path)
    calls = []

    async def send(value):
        calls.append(value)
        return "confirmed"

    step = StepDefinition("send", send, classification=EffectClassification.NONREPEATABLE)
    runtime = DurableWorkflowRuntime(effects, execution_id=eid, attempt_id=aid)
    method = "mark_dispatched" if boundary.endswith("dispatch") else "resolve"
    original = getattr(effects, method)

    def interrupt(*args, **kwargs):
        if boundary.startswith("after"):
            original(*args, **kwargs)
        raise ConnectionError("worker disconnected")

    monkeypatch.setattr(effects, method, interrupt)
    with pytest.raises(ConnectionError):
        asyncio.run(runtime.run_step(step, 42))
    assert calls == [42] * expected_calls

    restarted = DurableWorkflowRuntime(EffectStore(executions), execution_id=eid, attempt_id=aid)
    if boundary in {"after_dispatch", "before_receipt"}:
        with pytest.raises(EffectConflict):
            asyncio.run(restarted.run_step(step, 42))
        assert calls == [42] * expected_calls
        if boundary == "before_receipt":
            return
        rec = effects.find_by_idempotency_key(eid, f"wf:{eid}:send")
        effects.resolve(rec.effect_id, expected_status=rec.status, outcome=EffectStatus.NOT_COMMITTED,
                        receipt={"evidence": "no external dispatch"})
    assert asyncio.run(restarted.run_step(step, 42)) == "confirmed"
    assert calls == [42]


def test_nonrepeatable_step_ignores_shared_cache_and_checks_atomic_registration(tmp_path, monkeypatch):
    executions, effects, eid, aid = _setup(tmp_path)
    calls = []

    async def send(value):
        calls.append(value)
        return "sent"

    class PoisonCache:
        def get(self, *args, **kwargs):
            return True, "other execution"

    step = StepDefinition("send", send, classification=EffectClassification.NONREPEATABLE, cache_ttl_s=30.0)
    runtime = DurableWorkflowRuntime(effects, execution_id=eid, attempt_id=aid, step_cache=PoisonCache())
    assert asyncio.run(runtime.run_step(step, 42)) == "sent"
    # A concurrent commit becomes visible only to the insert-or-return transaction.
    restarted = DurableWorkflowRuntime(EffectStore(executions), execution_id=eid, attempt_id=aid)
    monkeypatch.setattr(restarted.effects, "find_by_idempotency_key", lambda *args: None)
    assert asyncio.run(restarted.run_step(step, 42)) == "sent"
    assert calls == [42]


def test_cancelled_step_has_no_negative_receipt(tmp_path):
    executions, effects, eid, aid = _setup(tmp_path)
    calls = []

    async def send(value):
        calls.append(value)
        raise asyncio.CancelledError()

    step = StepDefinition("send", send, classification=EffectClassification.NONREPEATABLE)
    runtime = DurableWorkflowRuntime(effects, execution_id=eid, attempt_id=aid)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runtime.run_step(step, 42))
    restarted = DurableWorkflowRuntime(EffectStore(executions), execution_id=eid, attempt_id=aid)
    with pytest.raises(EffectConflict):
        asyncio.run(restarted.run_step(step, 42))
    assert calls == [42]


def test_child_receipt_must_match_parent_child_workflow_and_input(tmp_path):
    from types import SimpleNamespace

    _, effects, eid, aid = _setup(tmp_path)
    calls = []

    async def child(name, *, input_data, child_execution_id, parent_execution_id, **kwargs):
        calls.append(name)
        return SimpleNamespace(
            execution_id=child_execution_id if name == "lookup" else "other",
            parent_execution_id=parent_execution_id, workflow_name=name, input_data=input_data,
            status="completed", outputs={"result": "done"},
        )

    runtime = DurableWorkflowRuntime(effects, execution_id=eid, attempt_id=aid, child_runner=child)
    with pytest.raises(EffectConflict):
        asyncio.run(runtime.run_child_workflow("wrong", {}))
    for _ in range(2):
        assert asyncio.run(runtime.run_child_workflow("lookup", {"key": 1})) == {"result": "done"}
    with pytest.raises(EffectConflict):
        asyncio.run(runtime.run_child_workflow("lookup", {"key": 2}))
    assert calls == ["wrong", "lookup"]


def test_cancel_during_retry_delay_stops_the_next_dispatch(tmp_path):
    from openprogram.runtime.execution.workflows import WorkflowCancelled

    _, effects, eid, aid = _setup(tmp_path)
    stop = asyncio.Event()
    calls = []

    async def backoff(seconds):
        stop.set()

    async def operation(value):
        calls.append(value)
        raise TimeoutError()

    step = StepDefinition("fetch", operation, retry=RetryPolicy(max_attempts=3))
    runtime = DurableWorkflowRuntime(effects, execution_id=eid, attempt_id=aid,
                                     cancel_check=stop.is_set, sleep_fn=backoff)
    with pytest.raises(WorkflowCancelled):
        asyncio.run(runtime.run_step(step, 1))
    assert calls == [1]


def test_cancelled_parallel_step_drains_active_siblings(tmp_path):
    _, effects, eid, aid = _setup(tmp_path)

    async def drive():
        started, closed = asyncio.Event(), asyncio.Event()

        async def blocked(value):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        async def cancelled(value):
            await started.wait()
            raise asyncio.CancelledError()

        runtime = DurableWorkflowRuntime(effects, execution_id=eid, attempt_id=aid)
        with pytest.raises(asyncio.CancelledError):
            await runtime.run_parallel([
                (StepDefinition("wait", blocked), None), (StepDefinition("stop", cancelled), None),
            ])
        assert closed.is_set()

    asyncio.run(drive())


def test_lost_compensation_receipt_prevents_both_repeat_and_further_steps(tmp_path):
    executions, effects, eid, aid = _setup(tmp_path)
    actions = []

    async def debit(value):
        actions.append("debit")
        return value

    async def refund(value, output):
        actions.append("refund")
        raise TimeoutError("refund accepted but receipt missing")

    async def failure(value):
        actions.append("failure")
        raise RuntimeError("unavailable")

    steps = [
        (StepDefinition("debit", debit, compensate=refund), 7),
        (StepDefinition("failure", failure), None),
    ]
    runtime = DurableWorkflowRuntime(effects, execution_id=eid, attempt_id=aid)
    assert asyncio.run(runtime.run_sequence(steps)).compensation_errors
    restarted = DurableWorkflowRuntime(EffectStore(executions), execution_id=eid, attempt_id=aid)
    result = asyncio.run(restarted.run_sequence(steps))
    assert result.status == "failed"
    assert actions == ["debit", "failure", "refund"]
    unresolved = effects.list_unresolved(eid)
    assert any(item.classification is EffectClassification.NONREPEATABLE for item in unresolved)


@pytest.mark.parametrize("status", ["cancelled", "dead_lettered"])
def test_terminal_child_cannot_be_launched_again_after_restart(tmp_path, status):
    from types import SimpleNamespace

    from openprogram.runtime.execution.workflows import WorkflowCancelled

    executions, _, eid, aid = _setup(tmp_path)
    launches = []

    async def child(name, *, input_data, child_execution_id, parent_execution_id, **kwargs):
        launches.append(child_execution_id)
        return SimpleNamespace(
            execution_id=child_execution_id, parent_execution_id=parent_execution_id,
            workflow_name=name, input_data=input_data, status=status, outputs={},
        )

    for _ in range(2):
        runtime = DurableWorkflowRuntime(EffectStore(executions), execution_id=eid, attempt_id=aid, child_runner=child)
        with pytest.raises(WorkflowCancelled if status == "cancelled" else RuntimeError):
            asyncio.run(runtime.run_child_workflow("delivery", {}))
    assert len(launches) == 1


@pytest.mark.parametrize("sibling_first", [False, True])
def test_dag_resume_keeps_inputs_independent_of_sibling_completion(tmp_path, sibling_first):
    store, _, eid, aid = _setup(tmp_path)
    sent, conditions = [], []

    async def run(value, *, add_dependency=False):
        runtime = DurableWorkflowRuntime(EffectStore(store), execution_id=eid, attempt_id=aid)
        ready = asyncio.Event()

        async def seed(_):
            if sibling_first:
                await ready.wait()
            return "seed"

        async def a(_):
            return "A"

        async def b(_):
            if sibling_first:
                ready.set()
            else:
                await ready.wait()
            return "B"

        async def when(outputs):
            conditions.append(dict(outputs))
            return True

        async def c(context):
            sent.append(context)
            ready.set()
            return "C"

        async def wait(_):
            return await runtime.wait_for_signal("ok")

        steps = [
            # The root inputs are explicit so changing initial_input touches only C.
            (StepDefinition("seed", seed), None),
            (StepDefinition("a", a, depends_on=("seed",)), None),
            (StepDefinition("b", b), None),
            StepDefinition("c", c, depends_on=("a", "b") if add_dependency else ("a",), when=when,
                           classification=EffectClassification.NONREPEATABLE),
            StepDefinition("wait", wait, depends_on=("b", "c")),
        ]
        result = await runtime.run_dag(steps, initial_input=value)
        if result.status == "suspended":
            runtime.deliver_signal("ok", True)
        return result

    assert asyncio.run(run(1)).status == "suspended"
    resumed = asyncio.run(run(1))
    assert resumed.status == "completed", resumed.error
    assert resumed.outputs["wait"] is True
    assert conditions == [{"seed": "seed", "a": "A"}]
    assert sent == [{"input": 1, "deps": {"a": "A"}, "outputs": {"seed": "seed", "a": "A"}}]
    for changed in (asyncio.run(run(2)), asyncio.run(run(1, add_dependency=True))):
        assert changed.status == "failed" and "EffectConflict" in changed.error
    assert len(sent) == 1
