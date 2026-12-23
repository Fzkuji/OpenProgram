"""Measurements on recorded executions, independent of the number of assertions."""
from __future__ import annotations

import math
from statistics import median
from typing import Any

from openprogram.runtime.evals.models import EvalCaseResult
from openprogram.runtime.execution.model import ExecutionStatus, TERMINAL_EXECUTION_STATUSES
from openprogram.runtime.execution.trajectory import TrajectoryBundle, measurement


def duration_ms(bundle: TrajectoryBundle) -> float | None:
    return measurement(bundle.metadata.get("duration_ms"))


def recorded_cost(bundle: TrajectoryBundle) -> float | None:
    value = measurement(bundle.total_cost_usd)
    # TrajectoryBundle defaults to zero even if nobody reported a price.
    if bundle.metadata.get("cost_observed", value != 0) is not True:
        return None
    return value


def execution_metrics(
    bundles: dict[str, TrajectoryBundle], results: list[EvalCaseResult],
) -> dict[str, Any]:
    """Count a shared execution once, including the cost of unsuccessful work."""
    failed = {case.execution_id for case in results if not case.passed}
    successes = sum(
        b.status == ExecutionStatus.COMPLETED and key not in failed
        for key, b in bundles.items()
    )
    durations = sorted(ms for b in bundles.values() if (ms := duration_ms(b)) is not None)
    costs = [cost for b in bundles.values() if (cost := recorded_cost(b)) is not None]
    return {
        "executions": len(bundles),
        "unfinished": sum(b.status not in TERMINAL_EXECUTION_STATUSES for b in bundles.values()),
        "successes": successes,
        "success_rate": successes / len(bundles),
        "duration_samples": len(durations),
        "p50_ms": median(durations) if durations else None,
        "p95_ms": durations[math.ceil(len(durations) * .95) - 1] if durations else None,
        "cost_samples": len(costs),
        "recorded_cost_per_success_usd": (
            round(math.fsum(costs) / successes, 8)
            if successes and len(costs) == len(bundles) else None
        ),
    }
