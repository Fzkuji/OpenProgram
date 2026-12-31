"""Unit tests for Wave 6D: Trajectory export and secret redaction."""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import CapabilitySet, ExecutionStatus
from openprogram.runtime.execution.recovery.effects import EffectClassification, EffectStatus, EffectStore
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.trajectory import export_execution_trajectory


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


def test_a_trajectory_holds_none_of_the_secrets_hidden_from_providers() -> None:
    from openprogram.runtime.execution.trajectory import redact_secrets

    token, password = "glpat-" + "q7Wm2Zx9Lr4Tn8Kd5Vb1", "kX83hHs73hsQz"
    kept = str(redact_secrets({"output": f"DB_PASSWORD={password}\nuses {token}\nuser = models.get_user(token)"}))
    assert token not in kept and password not in kept and "models.get_user(token)" in kept


@pytest.mark.parametrize("source", ["event", "effect"])
@pytest.mark.parametrize("amount", [False, "", "0", -1, 0])
def test_prices_on_durable_records_need_a_real_measurement(tmp_path, monkeypatch, source, amount):
    store = ExecutionStore(tmp_path / "exec.sqlite")
    rev = store.create_revision(manifest={})
    ex = store.create_execution(session_id="s", revision_id=rev.revision_id)
    attempts = AttemptStore(store)
    attempt, ex = attempts.lease(ex.execution_id, expected_version=ex.status_version, owner_id="owner")
    attempts.activate(attempt.attempt_id, generation=attempt.generation, expected_execution_version=ex.status_version)
    # A second zero-price record must not hide the invalid price.
    EffectStore(store).register(
        effect_id="cost", execution_id=ex.execution_id, attempt_id=attempt.attempt_id,
        action_id="tool:read", classification=EffectClassification.IDEMPOTENT, idempotency_key="cost",
        metadata={"tokens_in": 10, "cost_usd": amount if source == "effect" else 0},
    )
    original = store.read_event_replay

    def with_charge(*args, **kwargs):
        snapshot = original(*args, **kwargs)
        event = replace(snapshot.events[0], payload={"tokens_out": 40, "cost_usd": amount if source == "event" else 0})
        return replace(snapshot, events=(event, *snapshot.events[1:]))

    monkeypatch.setattr(store, "read_event_replay", with_charge)
    bundle = export_execution_trajectory(store, ex.execution_id, include_audit=False)
    assert (bundle.total_tokens_in, bundle.total_tokens_out) == (10, 40)
    assert bundle.metadata["cost_observed"] is (type(amount) is int and amount == 0)
    assert bundle.total_cost_usd == 0


def test_duration_is_the_time_from_creation_to_the_end_of_the_execution(tmp_path):
    store = ExecutionStore(tmp_path / "exec.sqlite")
    rev = store.create_revision(manifest={})
    ex = store.create_execution(session_id="s", revision_id=rev.revision_id)
    assert "duration_ms" not in export_execution_trajectory(store, ex.execution_id, include_audit=False).metadata
    final = store.transition_execution(ex.execution_id, expected_version=ex.status_version,
                                       target=ExecutionStatus.INTERRUPTED)
    metadata = export_execution_trajectory(store, ex.execution_id, include_audit=False).metadata
    assert metadata["duration_ms"] == pytest.approx((final.terminal_at - final.created_at) * 1000)
    assert metadata["cost_observed"] is False
