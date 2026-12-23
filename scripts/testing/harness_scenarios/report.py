"""Aggregate scheduled trials. Measurements and successful tasks have separate coverage."""
from __future__ import annotations

from collections import Counter
import math
from statistics import median

MIN_TIMINGS = 20


def _measurements(trials, name):
    return [value for row in trials if type(value := row.get(name)) in (float, int)
            and math.isfinite(value) and value >= 0]


def summarize(trials):
    n = len(trials)
    if not n:
        raise ValueError("empty task category")
    failures = [row for row in trials if row.get("passed") is not True or row.get("failures")]
    reasons = Counter(code for row in failures for code in row.get("failures") or ["abandoned"])
    successes = n - len(failures)
    times = sorted(_measurements(trials, "duration_ms"))
    costs = _measurements(trials, "cost_usd")
    observed = [r for r in trials if "model_requests" in r]
    return {
        "scheduled": n,
        "successes": successes,
        "failures": len(failures),
        "success_rate": successes / n,
        "failure_reasons": dict(reasons),
        "duration_samples": len(times),
        "p50_ms": median(times) if times else None,
        "p95_ms": times[math.ceil(len(times) * .95) - 1] if times else None,
        "timing_status": ("incomplete" if len(times) != n else
                          "insufficient_samples" if n < MIN_TIMINGS else "measured"),
        "cost_samples": len(costs),
        "recorded_cost_per_success_usd": (
            round(math.fsum(costs) / successes, 8) if len(costs) == n and successes else None
        ),
        "cost_status": ("unknown" if len(costs) != n else "no_success" if not successes else "measured"),
        "observations": {
            "samples": len(observed),
            **{key: sum(row[key] for row in observed) for key in (
                "model_requests", "tool_calls", "attempts", "approvals", "prefetch_seen", "summary_seen",
            )},
        },
    }


def compare(reference, candidate, disabled):
    """Only compare complete, successful samples where the policy was exercised."""
    policy = {"retrieval": "prefetch_seen", "compaction": "summary_seen"}.get(disabled)
    applicable = not policy or (
        reference["observations"][policy] > 0 and candidate["observations"][policy] == 0
    )
    comparable = (applicable and reference["scheduled"] == candidate["scheduled"] and
                  all(side["timing_status"] == "measured" and side["success_rate"] == 1
                      for side in (reference, candidate)))
    change = None
    latency = "unknown"
    if comparable and reference["p95_ms"] > 0:
        change = candidate["p95_ms"] / reference["p95_ms"] - 1
        latency = ("review" if candidate["p95_ms"] * 10 > reference["p95_ms"] * 11
                   else "within_threshold")
    return {
        "success_rate_delta": candidate["success_rate"] - reference["success_rate"],
        "policy": ("observed" if applicable else "not_observed") if policy else "source_comparison",
        "p95_change_fraction": change,
        "latency": latency,
    }
