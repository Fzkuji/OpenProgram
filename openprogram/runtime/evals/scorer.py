"""Deterministic and rubric scorers over exported TrajectoryBundles."""
from __future__ import annotations

import json
import math
from typing import Any, Callable, Sequence

from openprogram.runtime.evals.metrics import duration_ms, recorded_cost
from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.runtime.evals.models import EvalAssertion, EvalAssertionResult
from openprogram.runtime.execution.trajectory import TrajectoryBundle


def _finite_float(value: Any, *, default: float | None = None) -> float | None:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _extract_final_output(bundle: TrajectoryBundle) -> str:
    for step in reversed(bundle.steps):
        if step.output_data is not None and (
            step.metadata.get("counterfactual_override")
            or step.kind in {"effect", "assistant", "model", "turn"}
        ):
            if isinstance(step.output_data, str):
                return step.output_data
            return json.dumps(step.output_data, ensure_ascii=False, sort_keys=True, default=str)
    for step in reversed(bundle.steps):
        if step.output_data is not None:
            if isinstance(step.output_data, str):
                return step.output_data
            return json.dumps(step.output_data, ensure_ascii=False, sort_keys=True, default=str)
    return str(bundle.metadata.get("final_output") or "")


def _eval_one(bundle: TrajectoryBundle, assertion: EvalAssertion) -> EvalAssertionResult:
    kind = str(assertion.kind or "").strip().lower()
    expected = assertion.value
    final_out = _extract_final_output(bundle) if kind in {"exact_match", "contains", "json_schema"} else ""

    if kind == "exact_match":
        passed = expected is not None and final_out.strip() == str(expected).strip()
        return EvalAssertionResult(kind=kind, passed=passed, score=1.0 if passed else 0.0)

    if kind == "contains":
        needle = str(expected) if expected is not None else ""
        passed = bool(needle.strip()) and needle in final_out
        return EvalAssertionResult(
            kind=kind,
            passed=passed,
            score=1.0 if passed else 0.0,
            detail="" if passed else f"missing substring {needle!r}",
        )

    if kind == "json_schema":
        if not isinstance(expected, (dict, list, tuple)):
            return EvalAssertionResult(kind, False, 0.0, "expected schema or required keys")
        try:
            obj = json.loads(final_out)
        except ValueError as exc:
            return EvalAssertionResult(kind=kind, passed=False, score=0.0, detail=f"invalid JSON: {exc}")
        required = expected.get("required", ()) if isinstance(expected, dict) else expected
        if not isinstance(required, (list, tuple)) or not all(isinstance(key, str) for key in required):
            return EvalAssertionResult(kind, False, 0.0, "invalid required keys")
        missing = [k for k in required if not isinstance(obj, dict) or k not in obj]
        passed = isinstance(obj, dict) and not missing
        return EvalAssertionResult(
            kind=kind,
            passed=passed,
            score=1.0 if passed else 0.0,
            detail="" if passed else f"missing keys: {missing}",
        )

    if kind == "no_tool_errors":
        errored = [
            s.name for s in bundle.steps
            if str(s.status or "").lower() in {"failed", "error", "not_committed"}
            or (isinstance(s.output_data, dict) and bool(s.output_data.get("is_error")))
        ]
        passed = not errored
        return EvalAssertionResult(
            kind=kind,
            passed=passed,
            score=1.0 if passed else 0.0,
            detail="" if passed else f"failed steps: {errored}",
        )

    if kind == "cost_under_usd":
        cap = _finite_float(expected)
        if cap is None or cap < 0.0:
            return EvalAssertionResult(
                kind=kind,
                passed=False,
                score=0.0,
                detail=f"invalid cost threshold: {expected!r}",
            )
        cost = recorded_cost(bundle)
        if cost is None:
            return EvalAssertionResult(kind, False, 0.0, "cost unavailable")
        passed = cost <= cap
        return EvalAssertionResult(
            kind=kind,
            passed=passed,
            score=1.0 if passed else 0.0,
            detail=f"cost={bundle.total_cost_usd:.6f}, cap={cap:.6f}",
        )

    if kind == "latency_under_ms":
        cap_ms = _finite_float(expected)
        if cap_ms is None or cap_ms < 0.0:
            return EvalAssertionResult(
                kind=kind,
                passed=False,
                score=0.0,
                detail=f"invalid latency threshold: {expected!r}",
            )
        elapsed_ms = duration_ms(bundle)
        if elapsed_ms is None:
            return EvalAssertionResult(kind, False, 0.0, "duration unavailable")
        passed = elapsed_ms <= cap_ms
        return EvalAssertionResult(
            kind=kind,
            passed=passed,
            score=1.0 if passed else 0.0,
            detail=f"latency_ms={elapsed_ms:.1f}, cap={cap_ms:.1f}",
        )

    if kind == "tool_used":
        target = str(expected) if expected is not None else ""
        passed = bool(target.strip()) and any(
            s.kind in {"tool", "effect"} and s.name in {target, f"tool:{target}"} for s in bundle.steps
        )
        return EvalAssertionResult(
            kind=kind,
            passed=passed,
            score=1.0 if passed else 0.0,
            detail="" if passed else f"tool {target!r} not observed",
        )

    return EvalAssertionResult(
        kind=kind,
        passed=False,
        score=0.0,
        detail=f"unknown assertion kind: {kind!r}",
    )


def score_bundle(
    bundle: TrajectoryBundle,
    assertions: Sequence[EvalAssertion],
    *,
    custom_rubric: Callable[[TrajectoryBundle], tuple[bool, float, str]] | None = None,
) -> tuple[bool, float, tuple[EvalAssertionResult, ...]]:
    """Score one trajectory against assertions and optional custom rubric."""
    results: list[EvalAssertionResult] = []
    weighted_sum = 0.0
    total_weight = 0.0
    for assertion in assertions:
        raw_w = _finite_float(assertion.weight, default=1.0)
        w = max(0.0, 1.0 if raw_w is None else raw_w)
        res = _eval_one(bundle, assertion)
        results.append(res)
        weighted_sum += res.score * w
        total_weight += w
    if custom_rubric is not None:
        ok, score, detail = custom_rubric(bundle)
        raw_s = _finite_float(score, default=0.0)
        bounded = max(0.0, min(1.0, 0.0 if raw_s is None else raw_s))
        results.append(EvalAssertionResult(kind="rubric", passed=bool(ok), score=bounded, detail=str(detail or "")))
        weighted_sum += bounded
        total_weight += 1.0
    if not results:
        raise ValueError("an evaluation case needs an assertion or a rubric")
    if bundle.status in {
        ExecutionStatus.FAILED, ExecutionStatus.CANCELLED, ExecutionStatus.INTERRUPTED,
        "error", "timed_out", "timeout",
    }:
        results.append(EvalAssertionResult("execution_status", False, 0.0, bundle.status))
        return False, 0.0, tuple(results)
    mean = weighted_sum / total_weight if total_weight > 0.0 else (sum(r.score for r in results) / len(results))
    return all(r.passed for r in results), round(mean, 4), tuple(results)
