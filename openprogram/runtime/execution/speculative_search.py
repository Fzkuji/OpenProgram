"""Speculative Best-of-N, early-prune race & beam tree-search execution orchestrator."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import contextlib
from dataclasses import asdict, dataclass, field
import inspect
import logging
import math
import threading
import time
from typing import Any, Awaitable, Callable, Literal, Mapping, Sequence

from openprogram.runtime.execution.branch_selector import (
    BranchCandidate,
    BranchSelectionReport,
    select_winning_branch,
)
from openprogram.state.speculative_runs import SpeculativeRunStore, get_speculative_run_store

_log = logging.getLogger(__name__)
_VALID_STRATEGIES = frozenset({"best_of_n", "early_prune_race", "beam_tree_search"})
_VALID_EXECUTION_MODES = frozenset({"auto", "live", "dry_run"})

_ORCH_LOCK = threading.Lock()
_DEFAULT_ORCH: SpeculativeSearchOrchestrator | None = None
_SPECULATIVE_DISTILLER_FN: Callable[[str, str, str | None, Any], Any] | None = None


def register_speculative_distiller(fn: Callable[[str, str, str | None, Any], Any] | None) -> None:
    """Register runtime distiller callback without importing ``runtime.evals`` inside ``runtime.execution``."""
    global _SPECULATIVE_DISTILLER_FN
    _SPECULATIVE_DISTILLER_FN = fn


def _finite_float(val: Any, name: str, *, minimum: float = 0.0) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be numeric")
    num = float(val)
    if not math.isfinite(num) or num < minimum:
        raise ValueError(f"{name} must be finite and >= {minimum}")
    return num


def _int_bound(val: Any, name: str, *, minimum: int, maximum: int) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be an integer")
    if val < minimum or val > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return int(val)


@dataclass(frozen=True)
class SpeculativeSearchConfig:
    """Validated configuration for a speculative Best-of-N / beam tree-search rollout."""

    prompt: str
    strategy: Literal["best_of_n", "early_prune_race", "beam_tree_search"] = "best_of_n"
    n_branches: int = 3
    beam_width: int = 2
    max_depth: int = 2
    max_concurrency: int = 4
    candidate_models: tuple[str, ...] = ()
    temperatures: tuple[float, ...] = (0.2, 0.7, 1.0)
    max_budget_usd: float | None = None
    per_branch_budget_usd: float | None = None
    first_verified_wins: bool = False
    auto_apply_winner: bool = False
    base_sandbox_id: str | None = None
    placement: dict[str, Any] | None = None
    reference: str = ""
    execution_mode: Literal["auto", "live", "dry_run"] = "auto"
    test_command: str | None = None
    verify_paths: tuple[str, ...] = ()
    system_prompt: str = ""
    distill_playbook: bool = False

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | SpeculativeSearchConfig) -> SpeculativeSearchConfig:
        if isinstance(data, SpeculativeSearchConfig):
            return data
        if not isinstance(data, Mapping):
            raise ValueError("speculative search config must be an object")
        prompt = str(data.get("prompt") or "").strip()
        if not prompt:
            raise ValueError("prompt is required")
        strat = str(data.get("strategy") or "best_of_n").strip().lower()
        if strat not in _VALID_STRATEGIES:
            raise ValueError(f"unsupported strategy: {strat!r}")

        n_branches = _int_bound(data.get("n_branches", 3), "n_branches", minimum=1, maximum=16)
        beam_width = _int_bound(data.get("beam_width", 2), "beam_width", minimum=1, maximum=8)
        max_depth = _int_bound(data.get("max_depth", 2), "max_depth", minimum=1, maximum=4)
        max_conc = _int_bound(data.get("max_concurrency", min(4, n_branches)), "max_concurrency", minimum=1, maximum=16)

        raw_models = data.get("candidate_models") or ()
        if not isinstance(raw_models, (list, tuple)):
            raise ValueError("candidate_models must be a list of strings")
        models = tuple(str(m).strip()[:128] for m in raw_models if str(m).strip())

        raw_temps = data.get("temperatures")
        if raw_temps is None:
            temps: tuple[float, ...] = (0.2, 0.7, 1.0)
        elif isinstance(raw_temps, (list, tuple)) and len(raw_temps) > 0:
            temps = tuple(_finite_float(t, "temperatures", minimum=0.0) for t in raw_temps[:16])
        else:
            raise ValueError("temperatures must be a non-empty list of numbers")

        max_budget = (
            _finite_float(data["max_budget_usd"], "max_budget_usd", minimum=0.0)
            if data.get("max_budget_usd") is not None
            else None
        )
        per_budget = (
            _finite_float(data["per_branch_budget_usd"], "per_branch_budget_usd", minimum=0.0)
            if data.get("per_branch_budget_usd") is not None
            else None
        )
        raw_place = data.get("placement")
        if raw_place is not None and not isinstance(raw_place, dict):
            raise ValueError("placement must be an object")
        exec_mode = str(data.get("execution_mode") or "auto").strip().lower()
        if exec_mode not in _VALID_EXECUTION_MODES:
            raise ValueError(f"unsupported execution_mode: {exec_mode!r}")
        raw_verify = data.get("verify_paths") or ()
        if not isinstance(raw_verify, (list, tuple)):
            raise ValueError("verify_paths must be a list of strings")
        verify_paths = tuple(str(p).strip()[:512] for p in raw_verify if str(p).strip())[:32]
        test_cmd = str(data["test_command"]).strip()[:2048] if data.get("test_command") else None

        return cls(
            prompt=prompt,
            strategy=strat,  # type: ignore[arg-type]
            n_branches=n_branches,
            beam_width=beam_width,
            max_depth=max_depth,
            max_concurrency=max_conc,
            candidate_models=models,
            temperatures=temps,
            max_budget_usd=max_budget,
            per_branch_budget_usd=per_budget,
            first_verified_wins=bool(data.get("first_verified_wins", False)),
            auto_apply_winner=bool(data.get("auto_apply_winner", False)),
            base_sandbox_id=str(data["base_sandbox_id"]).strip() if data.get("base_sandbox_id") else None,
            placement=dict(raw_place) if raw_place is not None else None,
            reference=str(data.get("reference") or "")[:32768],
            execution_mode=exec_mode,  # type: ignore[arg-type]
            test_command=test_cmd,
            verify_paths=verify_paths,
            system_prompt=str(data.get("system_prompt") or "")[:16384],
            distill_playbook=bool(data.get("distill_playbook", False)),
        )


@dataclass(frozen=True)
class BranchExecutionResult:
    """Result returned by a single speculative branch executor."""

    output_text: str
    verifier_passed: bool = False
    verifier_score: float = 0.0
    taint_violations: int = 0
    test_results: dict[str, bool] = field(default_factory=dict)
    diff_lines_changed: int = 0
    impact_files_count: int = 0
    cost_usd: float = 0.0
    irrecoverable_error: str | None = None
    checkpoint_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


BranchExecutor = Callable[
    [dict[str, Any]],
    Awaitable[BranchExecutionResult] | BranchExecutionResult,
]


def _default_branch_executor(ctx: dict[str, Any]) -> BranchExecutionResult:
    """Deterministic lightweight fallback branch rollout when no custom executor is supplied."""
    prompt = str(ctx.get("prompt") or "")
    model_id = str(ctx.get("model_id") or "default")
    temp = float(ctx.get("temperature") or 0.7)
    depth = int(ctx.get("depth") or 0)
    parent_out = str(ctx.get("parent_output") or "")
    prefix = f"{parent_out}\n" if parent_out else ""
    out = f"{prefix}[{model_id}@T={temp:.2f}:d={depth}] {prompt}"
    return BranchExecutionResult(
        output_text=out,
        verifier_passed=True,
        verifier_score=round(max(0.5, min(0.95, 0.85 - abs(temp - 0.5) * 0.2)), 4),
        taint_violations=0,
        diff_lines_changed=max(1, len(out) // 32),
        impact_files_count=1,
        cost_usd=0.01,
    )


class SpeculativeSearchOrchestrator:
    """Orchestrates parallel Best-of-N, early-prune races & CoW beam tree search."""

    def __init__(
        self,
        store: SpeculativeRunStore | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._clock = clock
        self._lock = threading.Lock()
        self._events: dict[str, list[dict[str, Any]]] = {}
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any] | None]]]] = {}
        self._active_tasks: dict[str, tuple[asyncio.AbstractEventLoop, set[asyncio.Task[Any]]]] = {}
        self._cancelled_searches: set[str] = set()

    def store(self) -> SpeculativeRunStore:
        return self._store if self._store is not None else get_speculative_run_store()

    def _emit_event(self, search_id: str, event_type: str, payload: dict[str, Any], *, terminal: bool = False) -> None:
        ev = {"type": event_type, "search_id": search_id, "ts": self._clock(), **payload}
        with self._lock:
            if search_id not in self._events and len(self._events) >= 256:
                oldest = next(iter(self._events))
                if oldest != search_id:
                    self._events.pop(oldest, None)
            buf = self._events.setdefault(search_id, [])
            buf.append(ev)
            if len(buf) > 400:
                del buf[: len(buf) - 400]
            subs = list(self._subscribers.get(search_id, ()))
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, ev)
                if terminal:
                    loop.call_soon_threadsafe(q.put_nowait, None)
            except Exception:
                _log.debug("speculative SSE push failed", exc_info=True)

    async def stream_events(self, search_id: str) -> AsyncIterator[dict[str, Any]]:
        """Yield historical and live branch-race SSE events for *search_id*."""
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=512)
        with self._lock:
            backlog = list(self._events.get(search_id, ()))
            done = any(e.get("type") in {"search.completed", "search.cancelled", "search.failed"} for e in backlog)
            if not done:
                self._subscribers.setdefault(search_id, []).append((loop, q))
        for item in backlog:
            yield item
        if done:
            return
        try:
            while True:
                item = await q.get()
                if item is None:
                    return
                yield item
                if item.get("type") in {"search.completed", "search.cancelled", "search.failed"}:
                    return
        finally:
            with self._lock:
                subs = self._subscribers.get(search_id, [])
                self._subscribers[search_id] = [(lp, qq) for lp, qq in subs if qq is not q]

    async def run_search(
        self,
        config: SpeculativeSearchConfig | Mapping[str, Any],
        *,
        workspace_id: str = "default",
        org_id: str | None = None,
        session_id: str | None = None,
        parent_execution_id: str | None = None,
        executor: BranchExecutor | None = None,
        sandbox_forker: Callable[[dict[str, Any]], Any] | None = None,
        sandbox_deleter: Callable[[str, str], Any] | None = None,
        placement_resolver: Callable[[dict[str, Any]], Any] | None = None,
        placement_releaser: Callable[[str], Any] | None = None,
        pairwise_judge_fn: Callable[[str, str, str, str], Mapping[str, Any]] | None = None,
        winner_promoter: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
        quarantine_store: Any = None,
        distiller_fn: Callable[[str, str, str | None, Any], Any] | None = None,
    ) -> dict[str, Any]:
        """Run a speculative Best-of-N, early-prune race, or beam tree-search rollout."""
        cfg = SpeculativeSearchConfig.from_dict(config)
        st = self.store()
        eff_exec = executor or _default_branch_executor

        run = await asyncio.to_thread(
            st.create_run,
            workspace_id=workspace_id,
            org_id=org_id,
            session_id=session_id,
            parent_execution_id=parent_execution_id,
            prompt=cfg.prompt,
            strategy=cfg.strategy,
            n_branches=cfg.n_branches,
            total_budget_usd=cfg.max_budget_usd,
            config=asdict(cfg),
            now=self._clock(),
        )
        sid = str(run["search_id"])
        self._emit_event(sid, "search.started", {"strategy": cfg.strategy, "n_branches": cfg.n_branches})

        loop = asyncio.get_running_loop()
        task_set: set[asyncio.Task[Any]] = set()
        with self._lock:
            self._active_tasks[sid] = (loop, task_set)

        models = cfg.candidate_models or ("default",)
        sem = asyncio.Semaphore(cfg.max_concurrency)
        budget_state = {"tripped": False, "spent": 0.0}
        budget_lock = asyncio.Lock()
        winner_found_ev = asyncio.Event()
        all_candidates: list[BranchCandidate] = []
        created_sandboxes: dict[str, tuple[str, str]] = {}
        promoted_branch_id: str | None = None

        async def _run_one_branch(
            *,
            idx: int,
            depth: int,
            parent_branch: dict[str, Any] | None = None,
        ) -> tuple[dict[str, Any], BranchCandidate]:
            model_id = models[idx % len(models)]
            temp = cfg.temperatures[idx % len(cfg.temperatures)]
            branch = await asyncio.to_thread(
                st.create_branch,
                search_id=sid,
                parent_branch_id=str(parent_branch["branch_id"]) if parent_branch else None,
                depth=depth,
                model_id=model_id,
                temperature=temp,
                now=self._clock(),
            )
            bid = str(branch["branch_id"])
            lease_id: str | None = None
            mesh_node_id: str | None = None
            sandbox_id: str | None = None
            checkpoint_id: str | None = None

            try:
                async with sem:
                    if sid in self._cancelled_searches:
                        raise asyncio.CancelledError("search cancelled")
                    async with budget_lock:
                        if cfg.max_budget_usd is not None and budget_state["spent"] >= cfg.max_budget_usd:
                            budget_state["tripped"] = True
                            raise asyncio.CancelledError("budget_exceeded")

                    if cfg.placement is not None and placement_resolver is not None:
                        p_res = placement_resolver({"search_id": sid, "branch_id": bid, "placement": cfg.placement, "workspace_id": workspace_id})
                        if inspect.isawaitable(p_res):
                            p_res = await p_res
                        if isinstance(p_res, dict):
                            mesh_node_id = str(p_res.get("node_id") or "") or None
                            lease_doc = p_res.get("lease")
                            if isinstance(lease_doc, dict):
                                lease_id = str(lease_doc.get("lease_id") or "") or None

                    base_sbx = (
                        str(parent_branch.get("sandbox_id") or "")
                        if parent_branch and parent_branch.get("sandbox_id")
                        else (cfg.base_sandbox_id or "")
                    )
                    if base_sbx and sandbox_forker is not None:
                        f_res = sandbox_forker({
                            "search_id": sid,
                            "branch_id": bid,
                            "sandbox_id": base_sbx,
                            "checkpoint_id": parent_branch.get("checkpoint_id") if parent_branch else None,
                            "workspace_id": workspace_id,
                        })
                        if inspect.isawaitable(f_res):
                            f_res = await f_res
                        if isinstance(f_res, dict):
                            sbx_doc = f_res.get("sandbox") if isinstance(f_res.get("sandbox"), dict) else f_res
                            sandbox_id = str(sbx_doc.get("sandbox_id") or "") or None
                            if sandbox_id:
                                created_sandboxes[bid] = (
                                    sandbox_id,
                                    str(sbx_doc.get("workspace_id") or workspace_id),
                                )
                            cp_doc = f_res.get("checkpoint")
                            if isinstance(cp_doc, dict):
                                checkpoint_id = str(cp_doc.get("checkpoint_id") or "") or None

                    await asyncio.to_thread(
                        st.update_branch,
                        bid,
                        sandbox_id=sandbox_id,
                        checkpoint_id=checkpoint_id,
                        mesh_node_id=mesh_node_id,
                    )
                    self._emit_event(
                        sid,
                        "branch.started",
                        {"branch_id": bid, "depth": depth, "model_id": model_id, "sandbox_id": sandbox_id, "mesh_node_id": mesh_node_id},
                    )

                    ctx = {
                        "search_id": sid,
                        "branch_id": bid,
                        "branch_index": idx,
                        "depth": depth,
                        "prompt": cfg.prompt,
                        "model_id": model_id,
                        "temperature": temp,
                        "workspace_id": workspace_id,
                        "sandbox_id": sandbox_id,
                        "checkpoint_id": checkpoint_id,
                        "mesh_node_id": mesh_node_id,
                        "parent_branch_id": str(parent_branch["branch_id"]) if parent_branch else None,
                        "parent_checkpoint_id": parent_branch.get("checkpoint_id") if parent_branch else None,
                        "parent_output": parent_branch.get("output_text") if parent_branch else None,
                    }
                    raw_out = eff_exec(ctx)
                    res = await raw_out if inspect.isawaitable(raw_out) else raw_out
                    if not isinstance(res, BranchExecutionResult):
                        raise TypeError("branch executor must return BranchExecutionResult")

                    delta_cost = max(0.0, float(res.cost_usd))
                    await asyncio.to_thread(st.add_spent_usd, sid, delta_cost)
                    tripped_now = False
                    async with budget_lock:
                        budget_state["spent"] += delta_cost
                        if cfg.max_budget_usd is not None and budget_state["spent"] > cfg.max_budget_usd + 1e-9:
                            if not budget_state["tripped"]:
                                tripped_now = True
                            budget_state["tripped"] = True
                    if tripped_now:
                        cur_task = asyncio.current_task()
                        for other_t in list(task_set):
                            if other_t is not cur_task and not other_t.done():
                                other_t.cancel()

                    b_status = "completed"
                    prune_reason: str | None = None
                    if cfg.per_branch_budget_usd is not None and delta_cost > cfg.per_branch_budget_usd + 1e-9:
                        b_status = "pruned"
                        prune_reason = "per_branch_budget_exceeded"
                    elif cfg.strategy == "early_prune_race" and res.irrecoverable_error:
                        b_status = "pruned"
                        prune_reason = str(res.irrecoverable_error)
                    elif cfg.strategy == "early_prune_race" and res.taint_violations > 0:
                        b_status = "pruned"
                        prune_reason = "taint_violation"
                    elif res.verifier_passed and res.taint_violations == 0:
                        b_status = "verified"

                    final_cp = res.checkpoint_id or checkpoint_id
                    updated_branch = await asyncio.to_thread(
                        st.update_branch,
                        bid,
                        status=b_status,
                        verifier_score=float(res.verifier_score),
                        taint_violations=int(res.taint_violations),
                        cost_usd=delta_cost,
                        output_text=res.output_text,
                        checkpoint_id=final_cp,
                        prune_reason=prune_reason,
                        diff_stat={
                            "lines_changed": res.diff_lines_changed,
                            "impact_files": res.impact_files_count,
                        },
                        verifier_report={
                            "passed": res.verifier_passed,
                            "score": res.verifier_score,
                            "test_results": res.test_results,
                            "metadata": res.metadata,
                        },
                        finished_at=self._clock(),
                    )
                    assert updated_branch is not None
                    self._emit_event(
                        sid,
                        "branch.pruned" if b_status == "pruned" else "branch.completed",
                        {
                            "branch_id": bid,
                            "status": b_status,
                            "verifier_score": res.verifier_score,
                            "taint_violations": res.taint_violations,
                            "prune_reason": prune_reason,
                        },
                    )
                    if cfg.first_verified_wins and b_status == "verified" and cfg.strategy == "early_prune_race":
                        winner_found_ev.set()
                        for other_t in list(task_set):
                            if other_t is not asyncio.current_task() and not other_t.done():
                                other_t.cancel()

                    cand = BranchCandidate(
                        branch_id=bid,
                        model_id=model_id,
                        output_text=res.output_text,
                        status=b_status,
                        taint_violations=int(res.taint_violations),
                        verifier_passed=bool(res.verifier_passed),
                        verifier_score=float(res.verifier_score),
                        test_results=dict(res.test_results),
                        diff_lines_changed=int(res.diff_lines_changed),
                        impact_files_count=int(res.impact_files_count),
                        cost_usd=delta_cost,
                        metadata=dict(res.metadata),
                    )
                    return updated_branch, cand
            except asyncio.CancelledError:
                p_reason = (
                    "first_verified_winner"
                    if winner_found_ev.is_set()
                    else ("budget_exceeded" if budget_state["tripped"] else "cancelled")
                )
                b_stat = "cancelled" if sid in self._cancelled_searches else "pruned"
                upd = await asyncio.to_thread(
                    st.update_branch,
                    bid,
                    status=b_stat,
                    prune_reason=p_reason,
                    finished_at=self._clock(),
                )
                assert upd is not None
                self._emit_event(sid, "branch.pruned", {"branch_id": bid, "status": b_stat, "prune_reason": p_reason})
                return upd, BranchCandidate(branch_id=bid, model_id=model_id, output_text="", status=b_stat)
            except Exception as exc:
                upd = await asyncio.to_thread(
                    st.update_branch,
                    bid,
                    status="failed",
                    prune_reason=f"{type(exc).__name__}: {exc}",
                    finished_at=self._clock(),
                )
                assert upd is not None
                self._emit_event(sid, "branch.failed", {"branch_id": bid, "error": f"{type(exc).__name__}: {exc}"})
                return upd, BranchCandidate(branch_id=bid, model_id=model_id, output_text="", status="failed")
            finally:
                if lease_id and placement_releaser is not None:
                    try:
                        rel_res = placement_releaser(lease_id)
                        if inspect.isawaitable(rel_res):
                            await rel_res
                    except Exception:
                        _log.debug("speculative branch lease release failed (%s)", lease_id, exc_info=True)

        async def _run_batch(items: Sequence[tuple[int, int, dict[str, Any] | None]]) -> list[tuple[dict[str, Any], BranchCandidate]]:
            batch_tasks: list[asyncio.Task[tuple[dict[str, Any], BranchCandidate]]] = []
            for idx_i, d_i, p_branch in items:
                t = asyncio.create_task(_run_one_branch(idx=idx_i, depth=d_i, parent_branch=p_branch))
                task_set.add(t)
                batch_tasks.append(t)
            try:
                return list(await asyncio.gather(*batch_tasks))
            finally:
                for t in batch_tasks:
                    task_set.discard(t)

        try:
            if cfg.strategy == "beam_tree_search":
                frontier: list[dict[str, Any] | None] = [None]
                seq_idx = 0
                for depth in range(cfg.max_depth):
                    db_run = await asyncio.to_thread(st.get_run, sid)
                    if sid in self._cancelled_searches or budget_state["tripped"] or (db_run and db_run.get("status") == "cancelled"):
                        if db_run and db_run.get("status") == "cancelled":
                            self._cancelled_searches.add(sid)
                        break
                    batch_specs: list[tuple[int, int, dict[str, Any] | None]] = []
                    per_parent = cfg.n_branches if depth == 0 else max(1, cfg.n_branches // max(1, len(frontier)))
                    for parent_b in frontier:
                        for _ in range(per_parent):
                            batch_specs.append((seq_idx, depth, parent_b))
                            seq_idx += 1
                    outcomes = await _run_batch(batch_specs)
                    depth_branches = [b for b, _ in outcomes]
                    depth_cands = [c for _, c in outcomes]
                    all_candidates.extend(depth_cands)

                    # Rank depth survivors and keep top beam_width checkpoints for expansion
                    depth_sel = await asyncio.to_thread(
                        select_winning_branch,
                        cfg.prompt,
                        depth_cands,
                        workspace_id=workspace_id,
                        reference=cfg.reference,
                        pairwise_judge_fn=pairwise_judge_fn,
                        quarantine_store=quarantine_store,
                    )
                    branch_by_id = {str(b["branch_id"]): b for b in depth_branches}
                    next_frontier: list[dict[str, Any]] = []
                    for r_row in depth_sel.rankings:
                        if r_row.get("disqualified_taint"):
                            continue
                        b_doc = branch_by_id.get(str(r_row["branch_id"]))
                        if b_doc is not None and b_doc.get("status") in {"completed", "verified"}:
                            next_frontier.append(b_doc)
                        if len(next_frontier) >= cfg.beam_width:
                            break
                    if not next_frontier:
                        break
                    frontier = next_frontier
            else:
                batch_specs = [(i, 0, None) for i in range(cfg.n_branches)]
                outcomes = await _run_batch(batch_specs)
                all_candidates.extend(c for _, c in outcomes)

            selection: BranchSelectionReport = await asyncio.to_thread(
                select_winning_branch,
                cfg.prompt,
                all_candidates,
                workspace_id=workspace_id,
                reference=cfg.reference,
                pairwise_judge_fn=pairwise_judge_fn,
                quarantine_store=quarantine_store,
            )

            # Persist Arena Elo ratings back onto branch rows
            for r_row in selection.rankings:
                await asyncio.to_thread(
                    st.update_branch,
                    str(r_row["branch_id"]),
                    arena_elo=float(r_row["arena_elo"]),
                )

            db_run_final = await asyncio.to_thread(st.get_run, sid)
            db_cancelled = bool(db_run_final and db_run_final.get("status") == "cancelled")
            if db_cancelled:
                self._cancelled_searches.add(sid)
            final_status = "cancelled" if sid in self._cancelled_searches else (
                "budget_exceeded" if budget_state["tripped"] else "completed"
            )
            win_id = None if final_status == "cancelled" else selection.winning_branch_id
            if cfg.auto_apply_winner and win_id and final_status != "cancelled":
                win_branch = await asyncio.to_thread(st.get_branch, win_id)
                if win_branch is not None and int(win_branch.get("taint_violations") or 0) == 0:
                    if winner_promoter is not None:
                        p_res = winner_promoter(run, win_branch)
                        if inspect.isawaitable(p_res):
                            await p_res
                    await asyncio.to_thread(st.update_branch, win_id, status="promoted")
                    promoted_branch_id = win_id

            final_run = await asyncio.to_thread(
                st.update_run,
                sid,
                status=final_status,
                winning_branch_id=win_id,
                selection_report=selection.to_dict(),
                completed_at=self._clock(),
            )
            branches = await asyncio.to_thread(st.list_branches, sid)
            distilled_playbook: dict[str, Any] | None = None
            eff_distiller = distiller_fn or _SPECULATIVE_DISTILLER_FN
            if cfg.distill_playbook and win_id and final_status == "completed" and eff_distiller is not None:
                try:
                    if inspect.iscoroutinefunction(eff_distiller):
                        distilled_playbook = await eff_distiller(sid, workspace_id, org_id, st)
                    else:
                        d_res = await asyncio.to_thread(eff_distiller, sid, workspace_id, org_id, st)
                        distilled_playbook = await d_res if inspect.isawaitable(d_res) else d_res
                except Exception:
                    _log.debug("playbook distillation skipped for %s", sid, exc_info=True)
            self._emit_event(
                sid,
                "search.cancelled" if final_status == "cancelled" else "search.completed",
                {"status": final_status, "winning_branch_id": win_id, "reason": selection.reason},
                terminal=True,
            )
            payload_out: dict[str, Any] = {
                "run": final_run,
                "branches": branches,
                "selection_report": selection.to_dict(),
            }
            if distilled_playbook is not None:
                payload_out["distilled_playbook"] = distilled_playbook
            return payload_out
        except Exception as exc:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    st.update_run,
                    sid,
                    status="failed",
                    selection_report={"error": f"{type(exc).__name__}: {exc}"},
                    completed_at=self._clock(),
                )
            self._emit_event(
                sid,
                "search.failed",
                {"status": "failed", "error": f"{type(exc).__name__}: {exc}"},
                terminal=True,
            )
            raise
        finally:
            if sandbox_deleter is not None and created_sandboxes:
                for bid_k, (sbx_id, sbx_ws) in list(created_sandboxes.items()):
                    if bid_k == promoted_branch_id:
                        continue
                    with contextlib.suppress(Exception):
                        d_res = sandbox_deleter(sbx_id, sbx_ws)
                        if inspect.isawaitable(d_res):
                            await d_res
            with self._lock:
                self._active_tasks.pop(sid, None)
                self._cancelled_searches.discard(sid)

    def promote_branch(
        self,
        search_id: str,
        branch_id: str,
        *,
        workspace_id: str | None = None,
        promoter: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
    ) -> dict[str, Any]:
        """Manually promote an untainted surviving branch from *search_id*."""
        st = self.store()
        run = st.get_run(search_id, workspace_id=workspace_id)
        if run is None:
            raise FileNotFoundError(f"speculative search {search_id!r} not found")
        branch = st.get_branch(branch_id)
        if branch is None or branch.get("search_id") != search_id:
            raise FileNotFoundError(f"branch {branch_id!r} not found in search {search_id!r}")
        if int(branch.get("taint_violations") or 0) > 0:
            raise ValueError(f"cannot promote tainted branch {branch_id!r}")
        if branch.get("status") not in {"completed", "verified", "promoted"}:
            raise ValueError(f"branch {branch_id!r} status {branch.get('status')!r} is not promotable")
        if promoter is not None:
            promoter(run, branch)
        updated_branch = st.update_branch(branch_id, status="promoted")
        updated_run = st.update_run(search_id, winning_branch_id=branch_id)
        return {"run": updated_run, "branch": updated_branch}

    def cancel_search(self, search_id: str, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Cancel an active speculative search and its in-flight branch tasks."""
        st = self.store()
        run = st.get_run(search_id, workspace_id=workspace_id)
        if run is None:
            raise FileNotFoundError(f"speculative search {search_id!r} not found")
        with self._lock:
            self._cancelled_searches.add(search_id)
            active = self._active_tasks.get(search_id)
        if active is not None:
            loop, tasks = active
            for t in list(tasks):
                try:
                    loop.call_soon_threadsafe(t.cancel)
                except Exception:
                    _log.debug("task cancel dispatch failed", exc_info=True)
        updated = st.update_run(search_id, status="cancelled", completed_at=self._clock())
        self._emit_event(search_id, "search.cancelled", {"status": "cancelled"}, terminal=True)
        return {"run": updated}


def get_speculative_search_orchestrator(store: SpeculativeRunStore | None = None) -> SpeculativeSearchOrchestrator:
    global _DEFAULT_ORCH
    if store is not None:
        return SpeculativeSearchOrchestrator(store=store)
    with _ORCH_LOCK:
        if _DEFAULT_ORCH is None:
            _DEFAULT_ORCH = SpeculativeSearchOrchestrator()
        return _DEFAULT_ORCH


def reset_speculative_search_orchestrator() -> None:
    global _DEFAULT_ORCH
    with _ORCH_LOCK:
        _DEFAULT_ORCH = None


__all__ = [
    "BranchExecutionResult",
    "SpeculativeSearchConfig",
    "SpeculativeSearchOrchestrator",
    "get_speculative_search_orchestrator",
    "register_speculative_distiller",
    "reset_speculative_search_orchestrator",
]
