"""The effect store: one record per idempotency key, and compensation."""
from __future__ import annotations

import pytest

from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import CapabilitySet
from openprogram.runtime.execution.recovery.effects import (
    EffectClassification,
    EffectConflict,
    EffectStatus,
    EffectStore,
)
from openprogram.runtime.execution.store import ExecutionStore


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
    assert effects.get("eff_b") is None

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
