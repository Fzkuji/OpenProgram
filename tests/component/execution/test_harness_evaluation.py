"""A replay must not turn partial work or missing measurements into a win."""
from __future__ import annotations

import asyncio
from contextlib import closing

import pytest

from openprogram.runtime.evals import AgentVCRCassette, EvalAssertion, EvalCase, EvalRunner
from openprogram.runtime.evals.store import EvalStore
from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.trajectory import TrajectoryBundle, TrajectoryStep


@pytest.fixture()
def store(tmp_path):
    with closing(EvalStore(tmp_path / "eval.sqlite")) as db:
        yield db


def case(name="a", execution="ex", kind="contains", value="done"):
    return EvalCase(name, execution, (EvalAssertion(kind, value),))


def trajectory(execution="ex", status="completed", cost=0.0, **metadata):
    step = TrajectoryStep(0, "effect", 1.1, "tool:read", output_data="done", cost_usd=cost)
    return TrajectoryBundle(execution, "s", status, 1.0, (step,), total_cost_usd=cost, metadata=metadata)


def replay(tmp_path, *bundles):
    path = tmp_path / "cases.jsonl"
    cassette = AgentVCRCassette(path, mode="record")
    for bundle in bundles:
        cassette.record_trajectory(bundle.execution_id, bundle)
    cassette.save()
    return {"vcr_mode": "replay", "cassette_path": path}


@pytest.mark.parametrize("cases", [[], [case(), case()], [EvalCase("a", "ex")], [case(name=" ")]])
def test_unscorable_suite_is_not_published(store, tmp_path, cases):
    suite = store.create_suite("test", cases)
    runner = EvalRunner(store=store)
    options = replay(tmp_path, trajectory())
    with pytest.raises(ValueError):
        asyncio.run(runner.evaluate_pr_gate(suite.suite_id, **options))
    with pytest.raises(ValueError):
        asyncio.run(runner.run_ab_matrix(suite.suite_id, [{"name": "control"}], **options))
    assert not store.list_runs(suite.suite_id)


@pytest.mark.parametrize("status", ["failed", "cancelled", "interrupted", "timed_out"])
def test_partial_output_does_not_pass(store, tmp_path, status):
    suite = store.create_suite("test", [case()])
    outcome = asyncio.run(EvalRunner(store=store).evaluate_pr_gate(
        suite.suite_id, **replay(tmp_path, trajectory(status=status))))
    assert not outcome["passed_gate"]
    assert outcome["report"]["passed_cases"] == 0
    assert outcome["report"]["mean_score"] == 0


def test_running_snapshot_can_be_inspected_but_not_approved(store, tmp_path):
    suite = store.create_suite("test", [EvalCase("a", "ex")])
    result = asyncio.run(EvalRunner(store=store).evaluate_pr_gate(
        suite.suite_id, custom_rubric=lambda _: (True, 1, "ok"),
        **replay(tmp_path, trajectory(status="running"))))
    assert result["report"]["cases"][0]["assertions"][0]["passed"]
    assert not result["passed_gate"]


def test_report_charges_failed_work_once_and_keeps_timings(store, tmp_path):
    suite = store.create_suite("test", [case("a"), case("b"), case("c", "other")])
    options = replay(tmp_path, trajectory(cost=0.2, duration_ms=100),
                     trajectory("other", "cancelled", cost=0.7, duration_ms=900))
    report = asyncio.run(EvalRunner(store=store).evaluate_suite(suite.suite_id, **options))
    metrics = store.get_run(report.run_id).metadata["execution_metrics"]
    assert metrics["executions"] == 2
    assert metrics["successes"] == 1
    assert metrics["success_rate"] == 0.5
    assert metrics["duration_samples"] == 2
    assert metrics["p50_ms"] == 500
    assert metrics["p95_ms"] == 900
    assert metrics["cost_samples"] == 2
    assert metrics["recorded_cost_per_success_usd"] == pytest.approx(0.9)
    assert "done" not in str(metrics)


def test_absent_values_and_observed_zero_are_different(store, tmp_path):
    suite = store.create_suite("test", [case("a", kind="latency_under_ms", value=1),
                                        case("b", kind="cost_under_usd", value=0)])
    runner = EvalRunner(store=store)
    for bundle, passed in [(trajectory(), 0), (trajectory(cost_observed=True, duration_ms=0), 2)]:
        result = asyncio.run(runner.evaluate_suite(suite.suite_id, **replay(tmp_path, bundle)))
        assert result.passed_cases == passed
        metrics = result.metadata["execution_metrics"]
        assert metrics["recorded_cost_per_success_usd"] == (0 if passed else None)


def test_gate_does_not_compare_another_suite_or_reward_removing_a_case(store, tmp_path):
    options = replay(tmp_path, trajectory())
    suite = store.create_suite("test", [case(), case("b")])
    runner = EvalRunner(store=store)
    base = asyncio.run(runner.evaluate_suite(suite.suite_id, **options))
    other = store.create_suite("unrelated", [case(), case("b")])
    with pytest.raises(ValueError, match="suite"):
        asyncio.run(runner.evaluate_pr_gate(other.suite_id, baseline_run_id=base.run_id, **options))
    store.update_suite(suite.suite_id, [case()])
    outcome = asyncio.run(runner.evaluate_pr_gate(suite.suite_id, baseline_run_id=base.run_id, **options))
    assert not outcome["passed_gate"]
    assert any("removed" in reason for reason in outcome["reasons"])


def test_duration_uses_actual_execution_and_one_snapshot_per_run(store, tmp_path, monkeypatch):
    executions = ExecutionStore(tmp_path / "execution.sqlite")
    rev = executions.create_revision(manifest={})
    ex = executions.create_execution(session_id="s", revision_id=rev.revision_id)
    final = executions.transition_execution(ex.execution_id, expected_version=ex.status_version,
                                            target=ExecutionStatus.INTERRUPTED)
    calls = []
    original = executions.read_event_replay

    def read(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(executions, "read_event_replay", read)
    suite = store.create_suite("test", [case("a", ex.execution_id), case("b", ex.execution_id)])
    report = asyncio.run(EvalRunner(store=store).evaluate_suite(suite.suite_id, execution_store=executions))
    assert calls == [ex.execution_id]
    metrics = report.metadata["execution_metrics"]
    assert metrics["p50_ms"] == pytest.approx((final.terminal_at - final.created_at) * 1000)
    assert metrics["cost_samples"] == 0


@pytest.mark.parametrize(("kind", "value"), [("tool_used", "rea"), ("contains", ""), ("contains", 0)])
def test_tool_prefix_or_empty_string_is_not_evidence(store, tmp_path, kind, value):
    suite = store.create_suite("test", [case(kind=kind, value=value)])
    outcome = asyncio.run(EvalRunner(store=store).evaluate_pr_gate(suite.suite_id, **replay(tmp_path, trajectory())))
    assert not outcome["passed_gate"]


def test_simulated_override_cannot_erase_recorded_spending(store, tmp_path):
    from dataclasses import replace

    bundle = replace(trajectory(cost_observed=True), total_cost_usd=0.3)
    simulated = replace(case(kind="cost_under_usd", value=0), counterfactual={"override_model": "other"})
    suite = store.create_suite("test", [simulated])
    result = asyncio.run(EvalRunner(store=store).evaluate_pr_gate(suite.suite_id, **replay(tmp_path, bundle)))
    assert not result["passed_gate"]
    assert result["report"]["cases"][0]["counterfactual_diff"]["cost_delta_usd"] == 0


@pytest.mark.parametrize("amount", [None, False, ""])
def test_invalid_cassette_totals_are_unobserved_even_with_a_marker(store, tmp_path, amount):
    raw = trajectory(cost_observed=True).to_dict()
    if amount is None:
        del raw["total_cost_usd"]
    else:
        raw["total_cost_usd"] = amount
    path = tmp_path / "invalid.jsonl"
    cassette = AgentVCRCassette(path, mode="record")
    cassette.record_interaction("trajectory", {"execution_id": "ex"}, raw)
    cassette.save()
    suite = store.create_suite("test", [case(kind="cost_under_usd", value=0)])
    result = asyncio.run(EvalRunner(store=store).evaluate_pr_gate(
        suite.suite_id, vcr_mode="replay", cassette_path=path))
    assert not result["passed_gate"]
    assert result["report"]["metadata"]["execution_metrics"]["cost_samples"] == 0


def test_missing_schema_is_not_an_object_assertion(store, tmp_path):
    from dataclasses import replace

    bundle = trajectory()
    bundle = replace(bundle, steps=(replace(bundle.steps[0], output_data="{}"),))
    suite = store.create_suite("test", [case(kind="json_schema", value=None)])
    result = asyncio.run(EvalRunner(store=store).evaluate_pr_gate(suite.suite_id, **replay(tmp_path, bundle)))
    assert not result["passed_gate"]


@pytest.mark.parametrize("source", ["event", "effect"])
@pytest.mark.parametrize("amount", [False, "", "0", -1, 0])
def test_prices_on_durable_records_need_a_real_measurement(store, tmp_path, monkeypatch, source, amount):
    from dataclasses import replace

    from openprogram.runtime.execution.attempts import AttemptStore
    from openprogram.runtime.execution.recovery.effects import EffectClassification, EffectStore

    executions = ExecutionStore(tmp_path / "execution.sqlite")
    rev = executions.create_revision(manifest={})
    ex = executions.create_execution(session_id="s", revision_id=rev.revision_id)
    attempts = AttemptStore(executions)
    attempt, ex = attempts.lease(ex.execution_id, expected_version=ex.status_version, owner_id="owner")
    _, ex = attempts.activate(attempt.attempt_id, generation=attempt.generation,
                              expected_execution_version=ex.status_version)
    # A second zero-price record must not hide the invalid price.
    EffectStore(executions).register(
        effect_id="cost", execution_id=ex.execution_id, attempt_id=attempt.attempt_id,
        action_id="tool:read", classification=EffectClassification.IDEMPOTENT, idempotency_key="cost",
        metadata={"tokens_in": 10, "cost_usd": amount if source == "effect" else 0},
    )
    executions.transition_execution(ex.execution_id, expected_version=ex.status_version,
                                    target=ExecutionStatus.COMPLETED)
    original = executions.read_event_replay

    def with_charge(*args, **kwargs):
        snapshot = original(*args, **kwargs)
        event = replace(snapshot.events[0], payload={"tokens_out": 40, "cost_usd": amount if source == "event" else 0})
        return replace(snapshot, events=(event, *snapshot.events[1:]))

    monkeypatch.setattr(executions, "read_event_replay", with_charge)
    suite = store.create_suite("test", [case("a", ex.execution_id, "cost_under_usd", 0)])
    result = asyncio.run(EvalRunner(store=store).evaluate_pr_gate(suite.suite_id, execution_store=executions))
    observed = type(amount) is int and amount == 0
    assert result["passed_gate"] is observed
    assert result["report"]["metadata"]["execution_metrics"]["cost_samples"] == int(observed)
