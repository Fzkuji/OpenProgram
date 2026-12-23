"""Eval runner executing suites over TrajectoryBundle and CounterfactualReplayEngine."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
import math
from pathlib import Path
import time
from typing import Any, Callable, Literal
import uuid

from openprogram.runtime.evals.metrics import execution_metrics
from openprogram.runtime.evals.models import EvalCaseResult, EvalRunReport, EvalSuite
from openprogram.runtime.evals.scorer import score_bundle
from openprogram.runtime.evals.store import EvalStore, get_eval_store
from openprogram.runtime.execution.counterfactual import (
    CounterfactualOverride,
    CounterfactualReplayEngine,
)
from openprogram.runtime.execution.trajectory import (
    TrajectoryBundle,
    export_execution_trajectory,
)


def _merge_counterfactual(
    base_cf: dict[str, Any] | None,
    variant: dict[str, Any] | None,
) -> CounterfactualOverride | None:
    if base_cf is None and variant is None:
        return None
    merged: dict[str, Any] = dict(base_cf or {})
    if variant:
        if "fork_at_step" in variant and variant["fork_at_step"] is not None:
            merged["fork_at_step"] = int(variant["fork_at_step"])
        if variant.get("override_model") is not None:
            merged["override_model"] = variant["override_model"]
        if variant.get("override_prompt") is not None:
            merged["override_prompt"] = variant["override_prompt"]
        if variant.get("override_tool_results"):
            tools = dict(merged.get("override_tool_results") or {})
            tools.update(dict(variant["override_tool_results"]))
            merged["override_tool_results"] = tools
        if variant.get("override_params"):
            params = dict(merged.get("override_params") or {})
            params.update(dict(variant["override_params"]))
            merged["override_params"] = params
    return CounterfactualOverride(
        fork_at_step=int(merged.get("fork_at_step") or 0),
        override_tool_results=dict(merged.get("override_tool_results") or {}),
        override_model=merged.get("override_model"),
        override_prompt=merged.get("override_prompt"),
        override_params=dict(merged.get("override_params") or {}),
    )


class EvalRunner:
    """Execute evaluation suites against historical and counterfactual trajectories."""

    def __init__(self, *, store: EvalStore | None = None) -> None:
        self._store = store

    def _eval_store(self) -> EvalStore:
        return self._store or get_eval_store()

    async def _run_suite_cases(
        self,
        suite: EvalSuite,
        *,
        bundles: dict[str, TrajectoryBundle],
        custom_rubric: Callable[[TrajectoryBundle], tuple[bool, float, str]] | None = None,
        variant: dict[str, Any] | None = None,
    ) -> list[EvalCaseResult]:
        replay_engine = CounterfactualReplayEngine()
        results: list[EvalCaseResult] = []
        for case in suite.cases:
            bundle = bundles[case.execution_id]
            diff_dict: dict[str, Any] | None = None
            target_bundle = bundle
            override = _merge_counterfactual(
                case.counterfactual if isinstance(case.counterfactual, dict) else None,
                variant,
            )
            if override is not None:
                target_bundle, diff = await replay_engine.replay(bundle, override)
                diff_dict = asdict(diff)
            passed, score, assertions = score_bundle(
                target_bundle,
                case.assertions,
                custom_rubric=custom_rubric,
            )
            results.append(EvalCaseResult(
                case_id=case.case_id,
                execution_id=case.execution_id,
                passed=passed,
                score=score,
                assertions=assertions,
                counterfactual_diff=diff_dict,
            ))
        return results

    def _build_report(
        self,
        suite: EvalSuite,
        results: list[EvalCaseResult],
        bundles: dict[str, TrajectoryBundle],
        *,
        metadata: dict[str, Any] | None = None,
    ) -> EvalRunReport:
        total = len(results)
        passed_cnt = sum(1 for r in results if r.passed)
        mean_score = round(sum(r.score for r in results) / total, 4)
        pass_rate = round(passed_cnt / total, 4)
        meta = {
            "suite_name": suite.name,
            "suite_version": suite.version,
            "execution_metrics": execution_metrics(bundles, results),
        }
        if metadata:
            meta.update(metadata)
        return EvalRunReport(
            run_id=f"eval_{uuid.uuid4().hex[:12]}",
            suite_id=suite.suite_id,
            total_cases=total,
            passed_cases=passed_cnt,
            pass_rate=pass_rate,
            mean_score=mean_score,
            cases=tuple(results),
            created_at=time.time(),
            metadata=meta,
        )

    async def _prepare_bundles(
        self,
        suite: EvalSuite,
        *,
        execution_store: Any,
        vcr_mode: Literal["off", "record", "replay"],
        cassette_path: Path | str | None,
        has_rubric: bool,
    ) -> tuple[dict[str, TrajectoryBundle], Any]:
        if not suite.cases:
            raise ValueError("an evaluation suite needs at least one case")
        ids = {c.case_id for c in suite.cases}
        if len(ids) != len(suite.cases) or any(not cid.strip() for cid in ids):
            raise ValueError("case IDs must be nonempty and unique")
        if not has_rubric and any(not c.assertions for c in suite.cases):
            raise ValueError("each case needs assertions or a custom rubric")

        cassette = None
        if vcr_mode != "off":
            from openprogram.runtime.evals.vcr import AgentVCRCassette

            assert cassette_path is not None
            cassette = AgentVCRCassette(cassette_path, mode=vcr_mode)
            if vcr_mode == "replay":
                await asyncio.to_thread(cassette.load)
        if vcr_mode != "replay" and execution_store is None:
            from openprogram.runtime.execution import default_store

            execution_store = default_store()

        bundles = {}
        for execution_id in dict.fromkeys(c.execution_id for c in suite.cases):
            if vcr_mode == "replay":
                bundle = cassette.replay_trajectory(execution_id)
                if bundle.execution_id != execution_id:
                    raise ValueError("cassette execution ID mismatch")
            else:
                bundle = await asyncio.to_thread(
                    export_execution_trajectory, execution_store, execution_id, include_audit=False,
                )
                if cassette is not None:
                    cassette.record_trajectory(execution_id, bundle)
            bundles[execution_id] = bundle
        return bundles, cassette

    async def evaluate_suite(
        self,
        suite_id: str,
        *,
        execution_store=None,
        custom_rubric: Callable[[TrajectoryBundle], tuple[bool, float, str]] | None = None,
        version: int | None = None,
        vcr_mode: Literal["off", "record", "replay"] = "off",
        cassette_path: Path | str | None = None,
    ) -> EvalRunReport:
        if vcr_mode not in {"off", "record", "replay"}:
            raise ValueError(f"invalid vcr_mode: {vcr_mode!r}")
        if vcr_mode != "off" and cassette_path is None:
            raise ValueError("cassette_path is required when vcr_mode != 'off'")
        eval_store = self._eval_store()
        suite = await asyncio.to_thread(
            eval_store.get_suite_version if version is not None else eval_store.get_suite,
            *(
                (suite_id, int(version))
                if version is not None
                else (suite_id,)
            ),
        )
        if suite is None:
            raise KeyError(f"unknown eval suite: {suite_id}")

        bundles, cassette = await self._prepare_bundles(
            suite,
            has_rubric=custom_rubric is not None,
            execution_store=execution_store,
            vcr_mode=vcr_mode,
            cassette_path=cassette_path,
        )

        results = await self._run_suite_cases(
            suite,
            bundles=bundles,
            custom_rubric=custom_rubric,
        )
        if cassette is not None and vcr_mode == "record":
            await asyncio.to_thread(cassette.save)
        extra_meta = (
            {"vcr_mode": vcr_mode, "cassette_path": str(cassette_path)}
            if vcr_mode != "off"
            else None
        )
        report = self._build_report(suite, results, bundles, metadata=extra_meta)
        await asyncio.to_thread(eval_store.save_run, report)
        return report

    async def run_ab_matrix(
        self,
        suite_id: str,
        variants: list[dict[str, Any]],
        *,
        execution_store=None,
        custom_rubric: Callable[[TrajectoryBundle], tuple[bool, float, str]] | None = None,
        version: int | None = None,
        vcr_mode: Literal["off", "record", "replay"] = "off",
        cassette_path: Path | str | None = None,
    ) -> dict[str, Any]:
        """Run one suite across N counterfactual variants and rank them by pass_rate / mean_score."""
        if not variants:
            raise ValueError("variants must be non-empty")
        if vcr_mode not in {"off", "record", "replay"}:
            raise ValueError(f"invalid vcr_mode: {vcr_mode!r}")
        if vcr_mode != "off" and cassette_path is None:
            raise ValueError("cassette_path is required when vcr_mode != 'off'")
        eval_store = self._eval_store()
        suite = await asyncio.to_thread(
            eval_store.get_suite_version if version is not None else eval_store.get_suite,
            *((suite_id, int(version)) if version is not None else (suite_id,)),
        )
        if suite is None:
            raise KeyError(f"unknown eval suite: {suite_id}")

        bundles, cassette = await self._prepare_bundles(
            suite,
            has_rubric=custom_rubric is not None,
            execution_store=execution_store,
            vcr_mode=vcr_mode,
            cassette_path=cassette_path,
        )
        matrix_id = f"matrix_{uuid.uuid4().hex[:12]}"
        pending_reports: list[tuple[str, EvalRunReport]] = []
        for idx, raw_variant in enumerate(variants):
            if not isinstance(raw_variant, dict):
                raise ValueError("each matrix variant must be a JSON object")
            variant_name = str(raw_variant.get("name") or f"variant_{idx + 1}").strip()
            results = await self._run_suite_cases(
                suite,
                bundles=bundles,
                custom_rubric=custom_rubric,
                variant=raw_variant,
            )
            meta: dict[str, Any] = {"matrix_id": matrix_id, "variant": variant_name}
            if vcr_mode != "off":
                meta["vcr_mode"] = vcr_mode
                meta["cassette_path"] = str(cassette_path)
            report = self._build_report(
                suite,
                results,
                bundles,
                metadata=meta,
            )
            pending_reports.append((variant_name, report))

        if cassette is not None and vcr_mode == "record":
            await asyncio.to_thread(cassette.save)

        entries: list[dict[str, Any]] = []
        for variant_name, report in pending_reports:
            await asyncio.to_thread(eval_store.save_run, report)
            entries.append({
                "variant": variant_name,
                "run_id": report.run_id,
                "pass_rate": report.pass_rate,
                "mean_score": report.mean_score,
                "passed_cases": report.passed_cases,
                "total_cases": report.total_cases,
                "report": asdict(report),
            })

        ranking = sorted(
            (
                {
                    "variant": e["variant"],
                    "run_id": e["run_id"],
                    "pass_rate": e["pass_rate"],
                    "mean_score": e["mean_score"],
                    "passed_cases": e["passed_cases"],
                    "total_cases": e["total_cases"],
                }
                for e in entries
            ),
            key=lambda item: (item["pass_rate"], item["mean_score"]),
            reverse=True,
        )
        out: dict[str, Any] = {
            "matrix_id": matrix_id,
            "suite_id": suite.suite_id,
            "suite_version": suite.version,
            "ranking": ranking,
            "runs": entries,
        }
        if vcr_mode != "off":
            out["vcr_mode"] = vcr_mode
            out["cassette_path"] = str(cassette_path)
        return out

    async def evaluate_pr_gate(
        self,
        suite_id: str,
        *,
        baseline_run_id: str | None = None,
        min_pass_rate: float = 0.95,
        max_regression: float = 0.02,
        fail_on_case_regression: bool = True,
        execution_store=None,
        custom_rubric: Callable[[TrajectoryBundle], tuple[bool, float, str]] | None = None,
        version: int | None = None,
        vcr_mode: Literal["off", "record", "replay"] = "off",
        cassette_path: Path | str | None = None,
    ) -> dict[str, Any]:
        """Run an eval suite as a CI/PR gate against threshold and optional baseline run diff."""
        from openprogram.runtime.evals.diff import diff_eval_runs

        if not (math.isfinite(float(min_pass_rate)) and 0.0 <= float(min_pass_rate) <= 1.0):
            raise ValueError("min_pass_rate must be a finite number in [0.0, 1.0]")
        if not (math.isfinite(float(max_regression)) and float(max_regression) >= 0.0):
            raise ValueError("max_regression must be a finite non-negative number")

        eval_store = self._eval_store()
        prior_baseline: EvalRunReport | None = None
        if baseline_run_id is not None:
            prior_baseline = await asyncio.to_thread(eval_store.get_run, str(baseline_run_id))
            if prior_baseline is None:
                raise KeyError(f"unknown baseline run: {baseline_run_id}")
        elif hasattr(eval_store, "list_runs"):
            prior_runs = await asyncio.to_thread(eval_store.list_runs, suite_id, limit=1)
            if prior_runs:
                prior_baseline = prior_runs[0]

        if prior_baseline is not None and prior_baseline.suite_id != suite_id:
            raise ValueError("baseline must belong to the same suite")

        report = await self.evaluate_suite(
            suite_id,
            execution_store=execution_store,
            custom_rubric=custom_rubric,
            version=version,
            vcr_mode=vcr_mode,
            cassette_path=cassette_path,
        )
        diff = diff_eval_runs(prior_baseline, report) if prior_baseline is not None else None
        reasons: list[str] = []
        if report.metadata["execution_metrics"]["unfinished"]:
            reasons.append("incomplete execution snapshots cannot satisfy a regression gate")
        if report.passed_cases / report.total_cases < float(min_pass_rate):
            reasons.append(
                f"pass_rate {report.pass_rate:.4f} below min_pass_rate {float(min_pass_rate):.4f}"
            )
        if diff is not None and prior_baseline is not None:
            if any(case.status == "removed" for case in diff.cases):
                reasons.append("baseline cases were removed")
            if (
                not prior_baseline.total_cases
                or len({case.case_id for case in prior_baseline.cases}) != prior_baseline.total_cases
                or prior_baseline.metadata.get("execution_metrics", {}).get("unfinished")
            ):
                reasons.append("incomplete baseline")
            elif (
                prior_baseline.passed_cases / prior_baseline.total_cases
                - report.passed_cases / report.total_cases > float(max_regression) + 1e-12
            ):
                reasons.append(
                    f"pass_rate_delta {diff.pass_rate_delta:.4f} exceeds max_regression {abs(float(max_regression)):.4f}"
                )
            if fail_on_case_regression and diff.regressions:
                reg_ids = ", ".join(r.case_id for r in diff.regressions[:5])
                reasons.append(f"{len(diff.regressions)} case regression(s): {reg_ids}")
        return {
            "passed_gate": len(reasons) == 0,
            "reasons": reasons,
            "suite_id": report.suite_id,
            "baseline_run_id": prior_baseline.run_id if prior_baseline is not None else None,
            "report": asdict(report),
            "diff": asdict(diff) if diff is not None else None,
        }
