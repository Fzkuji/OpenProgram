"""Unit tests for Wave 6D: Trajectory export, secret redaction, and counterfactual replay."""
from __future__ import annotations

import asyncio
import dataclasses
import json

from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.counterfactual import (
    CounterfactualOverride,
    CounterfactualReplayEngine,
)
from openprogram.runtime.execution.model import CapabilitySet
from openprogram.runtime.execution.recovery.effects import EffectClassification, EffectStatus, EffectStore
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.trajectory import TrajectoryStep, export_execution_trajectory


def test_export_trajectory_redacts_secrets_and_serializes(tmp_path):
    store = ExecutionStore(tmp_path / "exec.db")
    rev = store.create_revision(manifest={"entrypoint": "agent"})
    exec_rec = store.create_execution(
        execution_id="exec-traj-1",
        run_id="run-1",
        session_id="sess-1",
        revision_id=rev.revision_id,
        capabilities=CapabilitySet(pause=True),
    )
    attempts = AttemptStore(store)
    leased, reserved = attempts.lease(
        exec_rec.execution_id,
        expected_version=exec_rec.status_version,
        owner_id="worker-1",
        attempt_id="att-1",
    )
    attempts.activate(
        leased.attempt_id,
        generation=leased.generation,
        expected_execution_version=reserved.status_version,
    )
    effects = EffectStore(store)
    rec = effects.register(
        effect_id="eff-1",
        execution_id="exec-traj-1",
        attempt_id=leased.attempt_id,
        action_id="tool:http_get",
        classification=EffectClassification.IDEMPOTENT,
        idempotency_key="k1",
        metadata={
            "input": {"url": "https://example.com", "api_key": "secret-123"},
            "tokens_in": 120,
            "tokens_out": 40,
            "cost_usd": 0.002,
        },
    )
    effects.mark_dispatched(rec.effect_id, expected_status=EffectStatus.PLANNED)
    effects.resolve(
        rec.effect_id,
        expected_status=EffectStatus.DISPATCHED,
        outcome=EffectStatus.COMMITTED,
        receipt={"output": {"status": 200, "token": "tok-xyz"}},
    )

    bundle = export_execution_trajectory(store, "exec-traj-1", include_audit=False)
    assert bundle.execution_id == "exec-traj-1"
    assert bundle.total_tokens_in == 120
    assert bundle.total_tokens_out == 40
    effect_steps = [s for s in bundle.steps if s.kind == "effect"]
    assert len(effect_steps) == 1
    assert len(bundle.steps) >= 2
    step = effect_steps[0]
    assert step.input_data["url"] == "https://example.com"
    assert step.input_data["api_key"]["redacted"] is True
    assert step.output_data["status"] == 200
    assert step.output_data["token"]["redacted"] is True

    jsonl = [json.loads(line) for line in bundle.to_jsonl().splitlines()]
    assert jsonl[0]["record_type"] == "trajectory_header"
    assert any(row.get("kind") == "effect" for row in jsonl[1:])
    eval_msgs = bundle.to_openai_eval_messages()
    tool_calls = [m["tool_calls"][0]["function"]["name"] for m in eval_msgs if "tool_calls" in m]
    assert "tool:http_get" in tool_calls
    assert any(m.get("role") == "tool" and m.get("name") == "tool:http_get" for m in eval_msgs)


def test_counterfactual_replay_skips_prefix_and_computes_exact_diff():
    baseline = export_test_bundle()
    executed_indices: list[int] = []

    async def _exec(step: TrajectoryStep, ctx: dict) -> TrajectoryStep:
        executed_indices.append(step.index)
        if step.index == 2:
            # Downstream model step sees updated tool output from step 1.
            prior_out = ctx["prior_steps"][1].output_data
            return dataclasses.replace(
                step,
                output_data={"answer": f"based on {prior_out['result']} via {ctx['override_model']}"},
                tokens_in=80,
                tokens_out=30,
                cost_usd=0.0015,
            )
        return step

    engine = CounterfactualReplayEngine()
    cf_bundle, diff = asyncio.run(
        engine.replay(
            baseline,
            CounterfactualOverride(
                fork_at_step=1,
                override_tool_results={"tool:search": {"result": "patched-doc"}},
                override_model="claude-sonnet-4-6",
            ),
            step_executor=_exec,
        )
    )

    # Prefix step 0 was NOT re-executed; steps 1 and 2 ran cleanly.
    assert executed_indices == [1, 2]
    assert diff.fork_at_step == 1
    assert diff.diverged_at_step == 1
    assert diff.output_changed is True
    assert diff.token_delta == (80 + 30) - (100 + 50)
    assert round(diff.cost_delta_usd, 6) == round(0.0015 - 0.003, 6)
    assert "patched-doc" in cf_bundle.steps[2].output_data["answer"]
    assert "claude-sonnet-4-6" in cf_bundle.steps[2].output_data["answer"]


def export_test_bundle(*, status: str = "completed"):
    from openprogram.runtime.execution.trajectory import TrajectoryBundle

    return TrajectoryBundle(
        execution_id="exec-base",
        session_id="s1",
        status=status,
        created_at=1.0,
        steps=(
            TrajectoryStep(index=0, kind="model", timestamp=1.0, name="turn:0", input_data="hi", output_data="call search", tokens_in=50, tokens_out=20, cost_usd=0.001),
            TrajectoryStep(index=1, kind="effect", timestamp=2.0, name="tool:search", input_data={"q": "x"}, output_data={"result": "old-doc"}),
            TrajectoryStep(index=2, kind="model", timestamp=3.0, name="turn:1", input_data="summarize", output_data={"answer": "old"}, tokens_in=100, tokens_out=50, cost_usd=0.003),
        ),
        total_tokens_in=150,
        total_tokens_out=70,
        total_cost_usd=0.004,
    )


def test_trajectory_redaction_edges_non_mapping_and_audit_export(tmp_path):
    from openprogram.runtime.execution.trajectory import redact_secrets

    scrubbed = redact_secrets({
        "apiKey": "k1",
        "clientSecret": "s1",
        "x-api-key": "k2",
        "passwd": "p1",
        "env": {"FOO": "bar"},
        "idempotency_key": "keep-idem-key",
        "msg": (
            "Authorization: Bearer abc.def.ghi "
            "url=https://admin:hunter2@db.internal/pg "
            "tok=sk-proj-1234567890abcdef "
            "gh=ghp_abcdefghijklmnopqrstuvwxyz1234 "
            "-----BEGIN RSA PRIVATE KEY-----\nMIIE...\n-----END RSA PRIVATE KEY-----"
        ),
    })
    for secret_k in ("apiKey", "clientSecret", "x-api-key", "passwd", "env"):
        assert scrubbed[secret_k]["redacted"] is True
    assert scrubbed["idempotency_key"] == "keep-idem-key"
    assert "abc.def.ghi" not in scrubbed["msg"]
    assert "hunter2" not in scrubbed["msg"]
    assert "1234567890abcdef" not in scrubbed["msg"]
    assert "ghp_abcdefghijklmnopqrstuvwxyz1234" not in scrubbed["msg"]
    assert "MIIE..." not in scrubbed["msg"]

    store = ExecutionStore(tmp_path / "exec_audit.sqlite")
    rev = store.create_revision(manifest={"entrypoint": "agent"})
    exec_rec = store.create_execution(
        execution_id="exec-audit-edge",
        run_id="run-1",
        session_id="sess-1",
        revision_id=rev.revision_id,
        capabilities=CapabilitySet(pause=True),
    )
    attempts = AttemptStore(store)
    leased, reserved = attempts.lease(
        exec_rec.execution_id, expected_version=exec_rec.status_version, owner_id="w1", attempt_id="a1",
    )
    attempts.activate(leased.attempt_id, generation=leased.generation, expected_execution_version=reserved.status_version)
    effects = EffectStore(store)
    eff = effects.register(
        effect_id="eff-scalar",
        execution_id="exec-audit-edge",
        attempt_id=leased.attempt_id,
        action_id="tool:ping",
        classification=EffectClassification.IDEMPOTENT,
        idempotency_key="idem-scalar",
        metadata={},
    )
    with store._transaction() as conn:
        conn.update(
            "effects",
            {"metadata_json": '"scalar-meta"', "receipt_json": '["scalar-receipt"]'},
            effect_id=eff.effect_id,
        )
        store._append_audit_event(
            conn,
            execution=exec_rec,
            actor={"authority_tier": "operator", "principal_id": "op-1"},
            action="exec",
            result="allowed",
            surface="tool",
            payload={"tool": "ping", "api_key": "audit-secret"},
            command_id=None,
            draft_id=None,
            wait_id=None,
            correlation_id=None,
            source_version=exec_rec.status_version,
            checkpoint_id=None,
            reason_code=None,
            evidence_refs=(),
            project_binding={"project_id": "p1", "session_id": exec_rec.session_id},
        )

    bundle = export_execution_trajectory(store, "exec-audit-edge", include_audit=True)
    eff_steps = [s for s in bundle.steps if s.kind == "effect"]
    audit_steps = [s for s in bundle.steps if s.kind == "audit"]
    assert eff_steps[0].input_data == {"value": "scalar-meta"}
    assert eff_steps[0].output_data == {"value": ["scalar-receipt"]}
    assert len(audit_steps) == 1
    assert audit_steps[0].output_data["tool"] == "ping"
    assert audit_steps[0].output_data["api_key"] != "audit-secret"


def test_counterfactual_repair_status_and_event_prompt_override():
    from openprogram.runtime.execution.trajectory import TrajectoryBundle

    failed_baseline = TrajectoryBundle(
        execution_id="exec-fail",
        session_id="s1",
        status="failed",
        created_at=1.0,
        steps=(
            TrajectoryStep(index=0, kind="event", timestamp=1.0, name="turn:0", input_data="bad prompt", output_data="err", status="failed"),
        ),
    )

    async def _repair_exec(step: TrajectoryStep, ctx: dict) -> TrajectoryStep:
        assert step.input_data == "fixed prompt"
        return dataclasses.replace(step, output_data="ok", status="completed")

    engine = CounterfactualReplayEngine()
    cf_bundle, diff = asyncio.run(
        engine.replay(
            failed_baseline,
            CounterfactualOverride(fork_at_step=0, override_prompt="fixed prompt"),
            step_executor=_repair_exec,
        )
    )
    assert cf_bundle.status == "completed"
    assert diff.counterfactual_status == "completed"
    assert cf_bundle.steps[0].input_data == "fixed prompt"


def test_a_trajectory_holds_none_of_the_secrets_hidden_from_providers() -> None:
    from openprogram.runtime.execution.trajectory import redact_secrets

    token, password = "glpat-" + "q7Wm2Zx9Lr4Tn8Kd5Vb1", "kX83hHs73hsQz"
    kept = str(redact_secrets({"output": f"DB_PASSWORD={password}\nuses {token}\nuser = models.get_user(token)"}))
    assert token not in kept and password not in kept and "models.get_user(token)" in kept
