"""Run-to-run evaluation diffing for regression and improvement detection."""
from __future__ import annotations

from dataclasses import dataclass

from openprogram.runtime.evals.models import EvalCaseResult, EvalRunReport


@dataclass(frozen=True)
class EvalCaseDiff:
    """Comparison outcome for a single eval case across two runs."""

    case_id: str
    execution_id: str
    status: str  # regression | improvement | unchanged | added | removed
    baseline_passed: bool | None
    candidate_passed: bool | None
    baseline_score: float | None
    candidate_score: float | None
    score_delta: float


@dataclass(frozen=True)
class EvalRunDiff:
    """Structured comparison between a baseline and a candidate EvalRunReport."""

    baseline_run_id: str
    candidate_run_id: str
    suite_id: str
    pass_rate_delta: float
    mean_score_delta: float
    suite_mismatch: bool = False
    regressions: tuple[EvalCaseDiff, ...] = ()
    improvements: tuple[EvalCaseDiff, ...] = ()
    cases: tuple[EvalCaseDiff, ...] = ()


def diff_eval_runs(baseline: EvalRunReport, candidate: EvalRunReport) -> EvalRunDiff:
    """Compute per-case regressions, improvements, and metric deltas across two runs."""
    base_by_id: dict[str, EvalCaseResult] = {c.case_id: c for c in baseline.cases}
    cand_by_id: dict[str, EvalCaseResult] = {c.case_id: c for c in candidate.cases}

    ordered_ids: list[str] = list(base_by_id.keys())
    for cid in cand_by_id:
        if cid not in base_by_id:
            ordered_ids.append(cid)

    diffs: list[EvalCaseDiff] = []
    regressions: list[EvalCaseDiff] = []
    improvements: list[EvalCaseDiff] = []

    for cid in ordered_ids:
        b = base_by_id.get(cid)
        c = cand_by_id.get(cid)
        if b is not None and c is not None:
            delta = round(c.score - b.score, 4)
            if b.passed and not c.passed:
                status = "regression"
            elif not b.passed and c.passed:
                status = "improvement"
            elif delta < -1e-6:
                status = "regression"
            elif delta > 1e-6:
                status = "improvement"
            else:
                status = "unchanged"
            item = EvalCaseDiff(
                case_id=cid,
                execution_id=c.execution_id,
                status=status,
                baseline_passed=b.passed,
                candidate_passed=c.passed,
                baseline_score=b.score,
                candidate_score=c.score,
                score_delta=delta,
            )
        elif b is None and c is not None:
            item = EvalCaseDiff(
                case_id=cid,
                execution_id=c.execution_id,
                status="added",
                baseline_passed=None,
                candidate_passed=c.passed,
                baseline_score=None,
                candidate_score=c.score,
                score_delta=round(c.score, 4),
            )
        else:
            assert b is not None
            item = EvalCaseDiff(
                case_id=cid,
                execution_id=b.execution_id,
                status="removed",
                baseline_passed=b.passed,
                candidate_passed=None,
                baseline_score=b.score,
                candidate_score=None,
                score_delta=round(-b.score, 4),
            )
        diffs.append(item)
        if item.status == "regression":
            regressions.append(item)
        elif item.status == "improvement":
            improvements.append(item)

    mismatch = bool(baseline.suite_id and candidate.suite_id and baseline.suite_id != candidate.suite_id)
    return EvalRunDiff(
        baseline_run_id=baseline.run_id,
        candidate_run_id=candidate.run_id,
        suite_id=candidate.suite_id or baseline.suite_id,
        pass_rate_delta=round(candidate.pass_rate - baseline.pass_rate, 4),
        mean_score_delta=round(candidate.mean_score - baseline.mean_score, 4),
        suite_mismatch=mismatch,
        regressions=tuple(regressions),
        improvements=tuple(improvements),
        cases=tuple(diffs),
    )


__all__ = ["EvalCaseDiff", "EvalRunDiff", "diff_eval_runs"]
