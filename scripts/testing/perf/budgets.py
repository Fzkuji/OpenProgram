"""Compare scenario results with the budget file.

The budget file (apps/web/tests/perf/perf-budgets.json) holds, per scenario
and scale, the counts measured on the code that set them. A count above its
budget fails; a count listed as flat that is larger at 10N than at N fails,
whatever the budget, because the work then grows with the user's data.
Times are only held against generous absolute limits, and reported.
"""
from __future__ import annotations

import fnmatch
import json
from dataclasses import dataclass, field
from pathlib import Path

BUDGETS = Path(__file__).resolve().parents[3] / "apps/web/tests/perf/perf-budgets.json"
SCALES = ("N", "10N")
# Measured, never budgeted per scenario: they vary with the machine.
TIMED = ("wall_ms", "long_tasks", "heap_mb")


@dataclass
class Report:
    failures: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failures


def load(path: Path = BUDGETS) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def is_flat(budgets: dict, scenario: str, metric: str) -> bool:
    """A count that should not grow with the data, unless ``grows`` names it
    (for this scenario or for every scenario, ``*``) with the reason."""
    grows = budgets.get("grows", {})
    for exceptions in (grows.get(scenario, {}), grows.get("*", {})):
        if any(fnmatch.fnmatchcase(metric, pattern) for pattern in exceptions):
            return False
    return any(fnmatch.fnmatchcase(metric, pattern) for pattern in budgets.get("flat", ()))


def unsteady(budgets: dict, scenario: str, metric: str) -> str | None:
    """The reason a count is reported but not held, if the budget file names one."""
    for pattern, reason in budgets.get("unsteady", {}).get(scenario, {}).items():
        if fnmatch.fnmatchcase(metric, pattern):
            return reason
    return None


def allowance(budgets: dict, metric: str, value: float) -> float:
    """The largest count that still passes for a budget of ``value``.

    Replayed traffic is deterministic, but React batches frames by when they
    arrive, so counts move by a few between runs; the measured spread is
    recorded per metric family in the budget file's ``tolerance``.
    """
    rules = budgets.get("tolerance", {})
    rule = next((rule for pattern, rule in rules.items()
                 if pattern != "default" and fnmatch.fnmatchcase(metric, pattern)), rules.get("default"))
    if not rule:
        return value
    return value + max(rule.get("min", 0), value * rule.get("ratio", 0))


def compare(budgets: dict, results: dict[str, dict[str, dict]]) -> Report:
    """``results`` is {scale: {scenario: {metric: value}}}."""
    report = Report()
    limits = budgets.get("limits", {})
    report.notes += [f"{scenario}: its budget is an estimate ({why})"
                     for scenario, why in sorted(budgets.get("unmeasured", {}).items())]
    for scenario, per_scale in sorted(budgets["scenarios"].items()):
        for scale in SCALES:
            budget = per_scale.get(scale)
            actual = results.get(scale, {}).get(scenario)
            if budget is None:
                continue
            if actual is None:
                report.failures.append(f"{scenario} [{scale}]: no result (the scenario did not run)")
                continue
            for metric in sorted(set(budget) | set(actual)):
                if metric in TIMED:
                    continue
                value = actual.get(metric, 0)
                if unsteady(budgets, scenario, metric):
                    report.notes.append(f"{scenario} [{scale}] {metric} = {value} (not held: unsteady)")
                    continue
                allowed = budget.get(metric)
                if allowed is None:
                    if value:
                        report.failures.append(
                            f"{scenario} [{scale}] {metric} = {value}: no budget for it (a new part or metric)")
                    continue
                if value > allowance(budgets, metric, allowed):
                    report.failures.append(f"{scenario} [{scale}] {metric} = {value}, budget {allowed}")
                elif value < allowed:
                    report.notes.append(f"{scenario} [{scale}] {metric} = {value}, below its budget {allowed}")
        small, large = results.get("N", {}).get(scenario), results.get("10N", {}).get(scenario)
        if small is not None and large is not None:
            # Measured against the larger of this run's N count and its budget,
            # so a run that happens to count low at N does not fail.
            base = per_scale.get("N", {})
            for metric in sorted(set(small) | set(large)):
                if metric in TIMED or not is_flat(budgets, scenario, metric) or unsteady(budgets, scenario, metric):
                    continue
                at_n = max(small.get(metric, 0), base.get(metric, 0))
                if large.get(metric, 0) > allowance(budgets, metric, at_n):
                    report.failures.append(
                        f"{scenario} {metric} grows with the data: {at_n} at N, "
                        f"{large.get(metric, 0)} at 10N")
    for scale in SCALES:
        for scenario, actual in sorted(results.get(scale, {}).items()):
            if scenario not in budgets["scenarios"]:
                report.failures.append(f"{scenario} [{scale}]: no budget for this scenario")
            own = dict(limits, **budgets.get("scenario_limits", {}).get(scenario, {}))
            for metric, limit in own.items():
                value = actual.get(metric)
                if value is not None and value > limit:
                    report.failures.append(f"{scenario} [{scale}] {metric} = {value}, limit {limit}")
    return report


def updated(budgets: dict, results: dict[str, dict[str, dict]]) -> dict:
    """The budget file with today's counts as the budgets (times left out). A scenario
    with a result leaves ``unmeasured``, which names those with an estimate."""
    scenarios: dict[str, dict] = {}
    for scale in SCALES:
        for scenario, actual in results.get(scale, {}).items():
            scenarios.setdefault(scenario, {})[scale] = {
                metric: value for metric, value in sorted(actual.items()) if metric not in TIMED}
    out = dict(budgets, scenarios=dict(sorted(scenarios.items())))
    estimated = {name: why for name, why in budgets.get("unmeasured", {}).items() if name not in scenarios}
    if estimated:
        out["unmeasured"] = estimated
    else:
        out.pop("unmeasured", None)
    return out


def merge_runs(runs: list[dict[str, dict[str, dict]]]) -> dict[str, dict[str, dict]]:
    """The largest value of each count over several runs (for setting budgets)."""
    merged: dict[str, dict[str, dict]] = {}
    for run in runs:
        for scale, scenarios in run.items():
            for scenario, actual in scenarios.items():
                target = merged.setdefault(scale, {}).setdefault(scenario, {})
                for metric, value in actual.items():
                    target[metric] = max(target.get(metric, value), value)
    return merged


def spread(runs: list[dict[str, dict[str, dict]]]) -> list[str]:
    """Counts that differed between runs: '<scenario> [<scale>] <metric>: a..b'."""
    lines = []
    if len(runs) < 2:
        return lines
    for scale, scenarios in runs[0].items():
        for scenario, actual in scenarios.items():
            for metric in actual:
                values = [run.get(scale, {}).get(scenario, {}).get(metric) for run in runs]
                values = [value for value in values if value is not None]
                if metric not in TIMED and values and min(values) != max(values):
                    lines.append(f"{scenario} [{scale}] {metric}: {min(values)}..{max(values)}")
    return sorted(lines)
