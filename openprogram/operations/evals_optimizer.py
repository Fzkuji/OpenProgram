"""Closed-loop simulation trace store and auto-optimization controller into PromptRolloutManager."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import uuid

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.runtime.evals.simulator import (
    MultiTurnSimulator,
    SimulationScenario,
    SimulationSuiteResult,
)
from openprogram.runtime.evals.statistics_and_judge import (
    PairwiseArena,
    RubricCriterion,
    evaluate_statistical_gate,
)
from openprogram.state.audit_chain import get_audit_chain_store
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store

_log = logging.getLogger(__name__)

_OPT_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create eval_simulation_runs and eval_optimization_runs tables",
        sql_sqlite="""
            CREATE TABLE IF NOT EXISTS eval_simulation_runs (
                sim_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                scenario_id TEXT NOT NULL,
                n_trials INTEGER NOT NULL,
                passed_trials INTEGER NOT NULL,
                pass_rate REAL NOT NULL,
                pass_at_k REAL NOT NULL,
                pass_power_k REAL NOT NULL,
                avg_score REAL NOT NULL,
                total_cost_usd REAL NOT NULL,
                avg_latency_ms REAL NOT NULL,
                result_json TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_eval_sim_ws_scn
                ON eval_simulation_runs(workspace_id, scenario_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS eval_optimization_runs (
                opt_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                prompt_name TEXT NOT NULL,
                baseline_version INTEGER NOT NULL,
                candidate_version INTEGER,
                baseline_score REAL NOT NULL,
                winning_score REAL NOT NULL,
                score_delta REAL NOT NULL,
                gate_action TEXT NOT NULL,
                canary_started INTEGER NOT NULL DEFAULT 0,
                winning_template TEXT NOT NULL,
                report_json TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_eval_opt_ws_prompt
                ON eval_optimization_runs(workspace_id, prompt_name, created_at DESC);
        """,
        sql_postgres="""
            CREATE TABLE IF NOT EXISTS eval_simulation_runs (
                sim_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                scenario_id TEXT NOT NULL,
                n_trials INTEGER NOT NULL,
                passed_trials INTEGER NOT NULL,
                pass_rate DOUBLE PRECISION NOT NULL,
                pass_at_k DOUBLE PRECISION NOT NULL,
                pass_power_k DOUBLE PRECISION NOT NULL,
                avg_score DOUBLE PRECISION NOT NULL,
                total_cost_usd DOUBLE PRECISION NOT NULL,
                avg_latency_ms DOUBLE PRECISION NOT NULL,
                result_json TEXT NOT NULL,
                created_at DOUBLE PRECISION NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_eval_sim_ws_scn
                ON eval_simulation_runs(workspace_id, scenario_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS eval_optimization_runs (
                opt_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                prompt_name TEXT NOT NULL,
                baseline_version INTEGER NOT NULL,
                candidate_version INTEGER,
                baseline_score DOUBLE PRECISION NOT NULL,
                winning_score DOUBLE PRECISION NOT NULL,
                score_delta DOUBLE PRECISION NOT NULL,
                gate_action TEXT NOT NULL,
                canary_started INTEGER NOT NULL DEFAULT 0,
                winning_template TEXT NOT NULL,
                report_json TEXT NOT NULL,
                created_at DOUBLE PRECISION NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_eval_opt_ws_prompt
                ON eval_optimization_runs(workspace_id, prompt_name, created_at DESC);
        """,
    ),
)


def _default_candidate_mutator(
    current_template: str,
    diagnostics: Mapping[str, Any],
    round_idx: int,
) -> str:
    """Synthesize targeted prompt improvements from simulator diagnostics, failure clusters, & LLM reflection."""
    additions: list[str] = []
    missing = [str(x).strip() for x in (diagnostics.get("missing_criteria") or ()) if str(x).strip()]
    violations = [str(x).strip() for x in (diagnostics.get("safety_violations") or ()) if str(x).strip()]
    failed_traces = diagnostics.get("failed_traces")
    clusters: list[dict[str, Any]] = []
    if isinstance(failed_traces, Sequence) and failed_traces:
        try:
            from openprogram.runtime.evals.clustering import cluster_failed_traces

            clusters = cluster_failed_traces(failed_traces, max_clusters=5)
        except Exception:
            clusters = []
    for clu in clusters[:3]:
        comp = clu.get("failed_component") or clu.get("error_type") or "runtime"
        additions.append(
            f"Prevent `{comp}` failure cluster ({clu.get('count', 1)} traces): validate inputs and handle errors explicitly."
        )
    for item in missing[:4]:
        if item.startswith("tool:"):
            tname = item.split(":", 1)[1]
            additions.append(f"Always invoke tool `{tname}` when applicable before concluding.")
        elif not item.startswith("re:"):
            additions.append(f"Ensure every response explicitly includes `{item}`.")
        else:
            additions.append(f"Ensure output satisfies pattern `{item[3:]}`.")
    for viol in violations[:4]:
        additions.append(f"NEVER output or trigger `{viol}`.")

    # Optional reflective synthesis via background LLM when configured & diagnostics are non-empty.
    if (missing or violations or clusters) and os.environ.get("OPENPROGRAM_EVALS_LLM_REFLECT", "1").strip() not in {"0", "false", "off"}:
        try:
            from openprogram.models.providers.streaming.background_llm import build_background_llm

            llm = build_background_llm(call_kind="eval_optimizer", max_tokens=320)
            if llm is not None:
                sys_p = "You improve system prompt instructions concisely. Output 1-3 crisp bullet rules starting with '- '."
                usr_p = (
                    f"Missing criteria: {missing[:4]}\n"
                    f"Safety violations: {violations[:4]}\n"
                    f"Failure clusters: {[c.get('signature') for c in clusters[:3]]}\n"
                    f"Current rules tail:\n{str(current_template or '')[-600:]}"
                )
                reflected = str(llm(sys_p, usr_p) or "").strip()
                for line in reflected.splitlines():
                    clean = line.strip()
                    if clean.startswith("- ") and len(clean) > 4:
                        additions.append(clean[2:].strip())
        except Exception:
            _log.debug("reflective prompt mutation skipped", exc_info=True)

    if not additions:
        additions.append(f"[Optimization round {round_idx}] Be thorough, verify constraints, and cite concrete details.")
    joined = "\n".join(f"- {rule}" for rule in list(dict.fromkeys(additions))[:8])
    base = str(current_template or "").rstrip()
    return f"{base}\n\n# Verified Optimization Rules (Round {round_idx})\n{joined}\n"


class ClosedLoopOptimizer:
    """Persists simulation suites and closes the loop between eval failures and prompt canary rollouts."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        resolved = db_path or (get_state_dir() / "evals" / "optimizer.sqlite")
        self.db_path = resolved
        if store is not None:
            self._store = store
        else:
            resolved.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            self._store = open_relational_store("evals_optimizer", resolved)
        self._store.apply_migrations("evals_optimizer", _OPT_MIGRATIONS)
        self._sim = MultiTurnSimulator()

    def close(self) -> None:
        with self._lock:
            self._store.close()

    def record_simulation(
        self,
        result: SimulationSuiteResult,
        *,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        ws = str(workspace_id or "default").strip() or "default"
        sim_id = f"sim_{uuid.uuid4().hex[:14]}"
        now = time.time()
        payload = result.to_dict()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO eval_simulation_runs (
                    sim_id, workspace_id, scenario_id, n_trials, passed_trials,
                    pass_rate, pass_at_k, pass_power_k, avg_score, total_cost_usd,
                    avg_latency_ms, result_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sim_id,
                    ws,
                    result.scenario_id,
                    result.n_trials,
                    result.passed_trials,
                    result.pass_rate,
                    result.pass_at_k,
                    result.pass_power_k,
                    result.avg_score,
                    result.total_cost_usd,
                    result.avg_latency_ms,
                    json.dumps(payload, ensure_ascii=False, allow_nan=False),
                    now,
                ),
            )
        return {"sim_id": sim_id, "workspace_id": ws, "created_at": now, **payload}

    def list_simulations(
        self,
        *,
        workspace_id: str = "default",
        scenario_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        ws = str(workspace_id or "default").strip() or "default"
        cap = max(1, min(int(limit), 200))
        clauses = ["workspace_id = ?"]
        params: list[Any] = [ws]
        if scenario_id:
            clauses.append("scenario_id = ?")
            params.append(scenario_id)
        params.append(cap)
        sql = f"SELECT * FROM eval_simulation_runs WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?"
        with self._lock:
            rows = self._store.fetchall(sql, tuple(params))
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                parsed = json.loads(str(r["result_json"] or "{}"))
            except (TypeError, ValueError):
                parsed = {}
            out.append({
                "sim_id": str(r["sim_id"]),
                "workspace_id": str(r["workspace_id"]),
                "scenario_id": str(r["scenario_id"]),
                "created_at": float(r["created_at"]),
                **(parsed if isinstance(parsed, dict) else {}),
            })
        return out

    async def _eval_template(
        self,
        template: str,
        *,
        scenarios: Sequence[SimulationScenario],
        agent_runner: Callable[[str, Sequence[dict[str, str]], dict[str, Any]], Any],
        n_trials: int,
    ) -> tuple[float, list[bool], list[float], dict[str, Any], str]:
        all_passed: list[bool] = []
        all_scores: list[float] = []
        missing_acc: list[str] = []
        viol_acc: list[str] = []
        sample_outputs: list[str] = []

        async def _wrapped(messages: Sequence[dict[str, str]], ctx: dict[str, Any]) -> Any:
            res = agent_runner(template, messages, ctx)
            if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                return await res
            return res

        t0 = time.monotonic()
        for scn in scenarios:
            suite = await self._sim.arun_scenario(scn, _wrapped, n_trials=n_trials, k=n_trials)
            for tr in suite.transcripts:
                all_passed.append(tr.passed)
                all_scores.append(tr.score)
                missing_acc.extend(tr.missing_criteria)
                viol_acc.extend(tr.safety_violations)
                if tr.turns:
                    sample_outputs.append(tr.turns[-1].agent_output)

        elapsed_ms = (time.monotonic() - t0) * 1000.0
        avg = sum(all_scores) / max(1, len(all_scores))
        pass_rate = round(sum(1 for x in all_passed if x) / max(1, len(all_passed)), 4)
        est_cost = round(len(template) * 1e-6 * max(1, len(all_scores)), 6)
        diag = {
            "missing_criteria": list(dict.fromkeys(missing_acc)),
            "safety_violations": list(dict.fromkeys(viol_acc)),
            "pass_rate": pass_rate,
            "avg_cost_usd": est_cost,
            "latency_ms": round(elapsed_ms, 2),
        }
        return round(avg, 6), all_passed, all_scores, diag, "\n".join(sample_outputs)

    def _save_optimization_and_launch_canary(
        self,
        *,
        opt_id: str,
        workspace_id: str,
        prompt_name: str,
        baseline_version: int,
        candidate_version: int | None,
        baseline_score: float,
        winning_score: float,
        score_delta: float,
        gate_action: str,
        canary_started: bool,
        winning_template: str,
        canary_percent: int,
        report: Mapping[str, Any],
        actor: str | None,
    ) -> dict[str, Any]:
        rollout_res: dict[str, Any] | None = None
        if canary_started and candidate_version is not None:
            from openprogram.operations.telemetry.prompt_rollouts import get_prompt_rollout_manager
            from openprogram.operations.telemetry.trace_store import get_trace_analytics_store

            get_trace_analytics_store().register_prompt(
                prompt_name,
                str(candidate_version),
                winning_template,
                workspace_id=workspace_id,
                metadata={"source": "closed_loop_optimizer", "opt_id": opt_id, "score_delta": score_delta},
            )
            rollout_res = get_prompt_rollout_manager().set_rollout(
                prompt_name,
                workspace_id=workspace_id,
                baseline_version=baseline_version,
                canary_version=candidate_version,
                canary_percent=max(1, min(int(canary_percent), 100)),
                auto_rollback=True,
            )
            try:
                get_audit_chain_store().append(
                    category="evals",
                    action="optimizer.canary_started",
                    outcome="success",
                    actor_principal=actor,
                    workspace_id=workspace_id,
                    resource=f"{prompt_name}:v{candidate_version}",
                    metadata={
                        "opt_id": opt_id,
                        "baseline_version": baseline_version,
                        "candidate_version": candidate_version,
                        "score_delta": score_delta,
                        "canary_percent": canary_percent,
                    },
                )
            except Exception:
                _log.debug("failed appending optimizer audit entry", exc_info=True)

        now = time.time()
        full_report = {**dict(report), "rollout": rollout_res}
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO eval_optimization_runs (
                    opt_id, workspace_id, prompt_name, baseline_version, candidate_version,
                    baseline_score, winning_score, score_delta, gate_action, canary_started,
                    winning_template, report_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    opt_id,
                    workspace_id,
                    prompt_name,
                    int(baseline_version),
                    int(candidate_version) if candidate_version is not None else None,
                    float(baseline_score),
                    float(winning_score),
                    float(score_delta),
                    gate_action,
                    int(canary_started),
                    winning_template,
                    json.dumps(full_report, ensure_ascii=False, allow_nan=False),
                    now,
                ),
            )
        return {
            "opt_id": opt_id,
            "workspace_id": workspace_id,
            "prompt_name": prompt_name,
            "baseline_version": baseline_version,
            "candidate_version": candidate_version,
            "baseline_score": baseline_score,
            "winning_score": winning_score,
            "score_delta": score_delta,
            "gate_action": gate_action,
            "canary_started": canary_started,
            "winning_template": winning_template,
            "rollout": rollout_res,
            "rounds": report.get("rounds", []),
            "statistical_gate": report.get("statistical_gate"),
            "arena_comparison": report.get("arena_comparison"),
            "created_at": now,
        }

    async def aoptimize_prompt(
        self,
        prompt_name: str,
        baseline_template: str,
        *,
        scenarios: Sequence[SimulationScenario],
        agent_runner: Callable[[str, Sequence[dict[str, str]], dict[str, Any]], Any],
        candidate_generator: Callable[[str, Mapping[str, Any], int], str] | None = None,
        rubric: Sequence[RubricCriterion] = (),
        workspace_id: str = "default",
        baseline_version: int = 1,
        n_trials: int = 2,
        rounds: int = 2,
        min_improvement: float = 0.05,
        auto_start_canary: bool = True,
        canary_percent: int = 10,
        actor: str | None = None,
    ) -> dict[str, Any]:
        """Run iterative simulation -> failure diagnosis -> statistical gate -> canary launch loop."""
        ws = str(workspace_id or "default").strip() or "default"
        pname = str(prompt_name or "").strip()
        if not pname:
            raise ValueError("prompt_name is required")
        if not scenarios:
            raise ValueError("at least one SimulationScenario is required")
        if isinstance(baseline_version, bool) or int(baseline_version) < 1:
            raise ValueError("baseline_version must be an integer >= 1")
        if isinstance(min_improvement, bool) or not math.isfinite(float(min_improvement)):
            raise ValueError("min_improvement must be a finite number")
        min_imp = float(min_improvement)
        base_ver = int(baseline_version)

        base_score, base_passed, base_scores, base_diag, base_sample = await self._eval_template(
            baseline_template,
            scenarios=scenarios,
            agent_runner=agent_runner,
            n_trials=n_trials,
        )

        best_template = baseline_template
        best_score = base_score
        best_passed = base_passed
        best_scores = base_scores
        best_diag = base_diag
        best_sample = base_sample
        round_logs: list[dict[str, Any]] = []
        mutator = candidate_generator or _default_candidate_mutator

        for rnd in range(1, max(1, min(int(rounds), 10)) + 1):
            cand_tpl = str(mutator(best_template, best_diag, rnd))
            if cand_tpl == best_template:
                break
            c_score, c_passed, c_scores, c_diag, c_sample = await self._eval_template(
                cand_tpl,
                scenarios=scenarios,
                agent_runner=agent_runner,
                n_trials=n_trials,
            )
            round_logs.append({
                "round": rnd,
                "score": c_score,
                "pass_rate": c_diag["pass_rate"],
                "avg_cost_usd": c_diag.get("avg_cost_usd", 0.0),
                "latency_ms": c_diag.get("latency_ms", 0.0),
                "missing_criteria": c_diag["missing_criteria"],
                "safety_violations": c_diag["safety_violations"],
            })
            best_pareto = (
                float(best_diag.get("pass_rate", 0.0)),
                float(best_score),
                -float(best_diag.get("avg_cost_usd", 0.0)),
                -float(best_diag.get("latency_ms", 0.0)),
            )
            cand_pareto = (
                float(c_diag.get("pass_rate", 0.0)),
                float(c_score),
                -float(c_diag.get("avg_cost_usd", 0.0)),
                -float(c_diag.get("latency_ms", 0.0)),
            )
            if cand_pareto > best_pareto:
                best_score = c_score
                best_template = cand_tpl
                best_passed = c_passed
                best_scores = c_scores
                best_diag = c_diag
                best_sample = c_sample

        gate = evaluate_statistical_gate(
            base_passed,
            best_passed,
            baseline_scores=base_scores,
            candidate_scores=best_scores,
            k=max(1, min(n_trials, 5)),
        )
        arena = PairwiseArena(rubric=rubric).compare(
            scenarios[0].persona.goal,
            base_sample,
            best_sample,
            candidate_a="baseline",
            candidate_b="optimized",
            reference=" ".join(scenarios[0].success_criteria),
        )
        score_delta = round(best_score - base_score, 6)
        improved = (
            best_template != baseline_template
            and score_delta >= min_imp
            and gate.passed
            and gate.action != "block"
        )
        cand_ver = (base_ver + 1) if improved else None
        launch_canary = bool(auto_start_canary and improved)
        opt_id = f"opt_{uuid.uuid4().hex[:14]}"
        report = {
            "rounds": round_logs,
            "statistical_gate": gate.to_dict(),
            "arena_comparison": arena.to_dict(),
        }
        return await asyncio.to_thread(
            self._save_optimization_and_launch_canary,
            opt_id=opt_id,
            workspace_id=ws,
            prompt_name=pname,
            baseline_version=base_ver,
            candidate_version=cand_ver,
            baseline_score=base_score,
            winning_score=best_score,
            score_delta=score_delta,
            gate_action=gate.action,
            canary_started=launch_canary,
            winning_template=best_template,
            canary_percent=canary_percent,
            report=report,
            actor=actor,
        )

    def optimize_prompt(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return asyncio.run(self.aoptimize_prompt(*args, **kwargs))

    def list_optimizations(
        self,
        *,
        workspace_id: str = "default",
        prompt_name: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        ws = str(workspace_id or "default").strip() or "default"
        cap = max(1, min(int(limit), 200))
        clauses = ["workspace_id = ?"]
        params: list[Any] = [ws]
        if prompt_name:
            clauses.append("prompt_name = ?")
            params.append(prompt_name)
        params.append(cap)
        sql = f"SELECT * FROM eval_optimization_runs WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?"
        with self._lock:
            rows = self._store.fetchall(sql, tuple(params))
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                rep = json.loads(str(r["report_json"] or "{}"))
            except (TypeError, ValueError):
                rep = {}
            out.append({
                "opt_id": str(r["opt_id"]),
                "workspace_id": str(r["workspace_id"]),
                "prompt_name": str(r["prompt_name"]),
                "baseline_version": int(r["baseline_version"]),
                "candidate_version": int(r["candidate_version"]) if r["candidate_version"] is not None else None,
                "baseline_score": float(r["baseline_score"]),
                "winning_score": float(r["winning_score"]),
                "score_delta": float(r["score_delta"]),
                "gate_action": str(r["gate_action"]),
                "canary_started": bool(r["canary_started"]),
                "winning_template": str(r["winning_template"]),
                "created_at": float(r["created_at"]),
                **(rep if isinstance(rep, dict) else {}),
            })
        return out

    def purge_workspace(self, workspace_id: str, *, dry_run: bool = False) -> dict[str, int]:
        """Purge workspace simulation and optimization runs."""
        ws = str(workspace_id or "").strip()
        if not ws:
            raise ValueError("workspace_id is required")
        with self._lock, self._store.transaction():
            sim_cnt = int(
                (self._store.fetchone("SELECT COUNT(*) AS c FROM eval_simulation_runs WHERE workspace_id = ?", (ws,)) or {"c": 0})["c"]
            )
            opt_cnt = int(
                (self._store.fetchone("SELECT COUNT(*) AS c FROM eval_optimization_runs WHERE workspace_id = ?", (ws,)) or {"c": 0})["c"]
            )
            if not dry_run:
                self._store.execute("DELETE FROM eval_simulation_runs WHERE workspace_id = ?", (ws,))
                self._store.execute("DELETE FROM eval_optimization_runs WHERE workspace_id = ?", (ws,))
        return {"simulations": sim_cnt, "optimizations": opt_cnt}


_OPT_LOCK = threading.Lock()
_DEFAULT_OPT: ClosedLoopOptimizer | None = None
_DEFAULT_OPT_STATE_DIR: str | None = None


def get_evals_optimizer() -> ClosedLoopOptimizer:
    global _DEFAULT_OPT, _DEFAULT_OPT_STATE_DIR
    cur_dir = str(get_state_dir())
    with _OPT_LOCK:
        if _DEFAULT_OPT is not None and _DEFAULT_OPT_STATE_DIR != cur_dir:
            try:
                _DEFAULT_OPT.close()
            except Exception:
                _log.debug("failed closing stale ClosedLoopOptimizer", exc_info=True)
            _DEFAULT_OPT = None
        if _DEFAULT_OPT is None:
            _DEFAULT_OPT = ClosedLoopOptimizer()
            _DEFAULT_OPT_STATE_DIR = cur_dir
        return _DEFAULT_OPT


def reset_evals_optimizer() -> None:
    global _DEFAULT_OPT, _DEFAULT_OPT_STATE_DIR
    with _OPT_LOCK:
        old = _DEFAULT_OPT
        _DEFAULT_OPT = None
        _DEFAULT_OPT_STATE_DIR = None
    if old is not None:
        old.close()


__all__ = [
    "ClosedLoopOptimizer",
    "get_evals_optimizer",
    "reset_evals_optimizer",
]
