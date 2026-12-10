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
