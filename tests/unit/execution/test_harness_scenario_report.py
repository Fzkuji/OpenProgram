"""Task rates use all scheduled samples, with separate timing and billing coverage."""
import pytest

from scripts.testing.harness_scenarios.report import compare, summarize


def test_unsuccessful_work_stays_in_duration_and_spend():
    result = summarize([
        {"passed": True, "duration_ms": 40, "cost_usd": 0.1},
        {"passed": False, "failures": ["cancelled"], "duration_ms": 700, "cost_usd": 0.2},
    ])
    assert result["success_rate"] == .5
    assert result["failure_reasons"] == {"cancelled": 1}
    assert result["p50_ms"] == 370
    assert result["p95_ms"] == 700
    assert result["timing_status"] == "insufficient_samples"
    assert result["recorded_cost_per_success_usd"] == pytest.approx(.3)


def test_absent_output_and_explicit_timeout_count_even_without_measurements():
    result = summarize([
        {"passed": True, "duration_ms": 1, "cost_usd": 0.0},
        {},
        {"passed": False, "failures": ["timeout"]},
    ])
    assert result["success_rate"] == pytest.approx(1 / 3)
    assert result["failure_reasons"] == {"abandoned": 1, "timeout": 1}
    assert result["cost_status"] == "unknown"
    assert result["timing_status"] == "incomplete"
    assert result["duration_samples"] == result["cost_samples"] == 1
    assert result["recorded_cost_per_success_usd"] is None


@pytest.mark.parametrize("unknown", [None, -1, float("nan"), float("inf"), False, "0"])
def test_bad_measurement_does_not_count_as_observed(unknown):
    row = summarize([{"passed": True, "duration_ms": unknown, "cost_usd": unknown}])
    assert row["duration_samples"] == row["cost_samples"] == 0
    assert row["recorded_cost_per_success_usd"] is row["p95_ms"] is row["p50_ms"] is None


def test_cost_per_success_needs_a_success():
    row = summarize([{"passed": False, "failures": ["failed"], "cost_usd": .5}])
    assert row["cost_status"] == "no_success"
    assert row["recorded_cost_per_success_usd"] is None


def test_comparison_requires_observed_complete_tasks_and_no_early_abandonment():
    def run(time, n=20, passed=True):
        return summarize([{"passed": passed, "duration_ms": time}] * n)

    assert compare(run(100), run(111), None)["latency"] == "review"
    assert compare(run(100), run(110), None)["latency"] == "within_threshold"
    for before, after, switch in [
        (run(100, 19), run(90, 19), None), (run(100), run(90), "retrieval"),
        (run(100), run(1, passed=False), None), (run(100), run(90, 21), None),
    ]:
        difference = compare(before, after, switch)
        assert difference["latency"] == "unknown"
        assert difference["p95_change_fraction"] is None
