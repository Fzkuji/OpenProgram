"""speculative_solve tool — parallel CoW sandbox/model racing with PairwiseArena & playbook distillation."""
from __future__ import annotations

import asyncio
from typing import Any

from openprogram.programs._authoring.helpers import read_string_param
from openprogram.programs._host.runtime import ToolReturn, function

NAME = "speculative_solve"

DESCRIPTION = (
    "Run parallel speculative Best-of-N, early-prune race, or beam tree-search rollouts across "
    "candidate models and/or Copy-on-Write forked sandboxes, execute verification tests & taint checks, "
    "break ties via PairwiseArena Elo, and optionally promote the winning patch or distill a reusable playbook."
)

SPEC: dict[str, Any] = {
    "name": NAME,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "description": "Problem statement or coding task to solve speculatively.",
            },
            "strategy": {
                "type": "string",
                "enum": ["best_of_n", "early_prune_race", "beam_tree_search"],
                "description": "Speculative search strategy.",
            },
            "n_branches": {
                "type": "integer",
                "minimum": 1,
                "maximum": 8,
                "description": "Number of candidate branches per frontier.",
            },
            "beam_width": {
                "type": "integer",
                "minimum": 1,
                "maximum": 4,
                "description": "Top checkpoints kept between beam depths.",
            },
            "max_depth": {
                "type": "integer",
                "minimum": 1,
                "maximum": 3,
                "description": "Maximum tree depth for beam_tree_search.",
            },
            "candidate_models": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Candidate model specs (e.g. `provider:model`).",
            },
            "max_budget_usd": {
                "type": "number",
                "minimum": 0.0,
                "maximum": 10.0,
                "description": "Hard cumulative USD budget cap across all branches.",
            },
            "base_sandbox_id": {
                "type": "string",
                "description": "Optional live sandbox ID to CoW-fork per branch.",
            },
            "test_command": {
                "type": "string",
                "description": "Verification command to run inside each forked branch sandbox.",
            },
            "auto_apply_winner": {
                "type": "boolean",
                "description": "Automatically promote winning untainted diff onto base_sandbox_id.",
            },
            "distill_playbook": {
                "type": "boolean",
                "description": "Distill verified winning branch into a reusable workspace playbook.",
            },
            "execution_mode": {
                "type": "string",
                "enum": ["auto", "live", "dry_run"],
                "description": "Execution mode (`auto`, `live`, or `dry_run`).",
            },
        },
        "required": ["prompt"],
    },
}


def _tool_check_fn() -> bool:
    return True


async def _execute_result(
    prompt: str | None = None,
    *,
    strategy: str = "best_of_n",
    n_branches: int = 3,
    beam_width: int = 2,
    max_depth: int = 2,
    candidate_models: list[str] | None = None,
    max_budget_usd: float | None = 0.50,
    base_sandbox_id: str | None = None,
    test_command: str | None = None,
    auto_apply_winner: bool = False,
    distill_playbook: bool = False,
    execution_mode: str = "auto",
    workspace_id: str = "default",
    **kw: Any,
) -> ToolReturn:
    text_prompt = read_string_param({"prompt": prompt}, "prompt", required=False) or ""
    if not text_prompt.strip():
        text_prompt = str(kw.get("task") or "").strip()
    if not text_prompt:
        return ToolReturn(text="Error: `prompt` is required.", is_error=True)

    eff_n = max(1, min(int(n_branches or 3), 8))
    eff_bw = max(1, min(int(beam_width or 2), 4))
    eff_depth = max(1, min(int(max_depth or 2), 3))
    eff_budget = min(10.0, max(0.0, float(max_budget_usd))) if max_budget_usd is not None else 0.50

    from openprogram.runtime.evals.statistics_and_judge import build_pairwise_arena_judge
    from openprogram.runtime.execution.speculative_agent_executor import (
        SpeculativeAgentExecutor,
        build_sandbox_winner_promoter,
    )
    from openprogram.runtime.execution.speculative_search import (
        SpeculativeSearchConfig,
        get_speculative_search_orchestrator,
    )

    forker = None
    deleter = None
    sandbox_exec_fn = None
    sandbox_patch_fn = None
    promoter = None
    if base_sandbox_id:
        from openprogram.operations.sandbox_manager import get_sandbox_manager

        mgr = get_sandbox_manager()

        async def _fork(ctx: dict[str, Any]) -> dict[str, Any]:
            return await asyncio.to_thread(
                mgr.fork_live_sandbox,
                str(ctx["sandbox_id"]),
                checkpoint_id=ctx.get("checkpoint_id"),
                workspace_id=workspace_id,
            )

        async def _delete(sbx_id: str, sbx_ws: str) -> bool:
            return await asyncio.to_thread(mgr.delete_sandbox, sbx_id, workspace_id=sbx_ws)

        async def _exec(sbx_id: str, command: str, sbx_ws: str) -> dict[str, Any]:
            return await asyncio.to_thread(mgr.exec_command, sbx_id, command, workspace_id=sbx_ws)

        async def _patch(sbx_id: str, patch: str, check: bool, sbx_ws: str) -> dict[str, Any] | None:
            return await asyncio.to_thread(mgr.apply_patch, sbx_id, patch, check, sbx_ws)

        forker = _fork
        deleter = _delete
        sandbox_exec_fn = _exec
        sandbox_patch_fn = _patch
        promoter = build_sandbox_winner_promoter(sandbox_exec_fn=_exec, sandbox_patch_fn=_patch)

    cfg = SpeculativeSearchConfig.from_dict({
        "prompt": text_prompt,
        "strategy": strategy,
        "n_branches": eff_n,
        "beam_width": eff_bw,
        "max_depth": eff_depth,
        "candidate_models": list(candidate_models or ()),
        "max_budget_usd": eff_budget,
        "base_sandbox_id": base_sandbox_id,
        "test_command": test_command,
        "auto_apply_winner": bool(auto_apply_winner),
        "distill_playbook": bool(distill_playbook),
        "execution_mode": execution_mode,
    })
    executor = (
        None
        if cfg.execution_mode == "dry_run"
        else SpeculativeAgentExecutor(
            sandbox_exec_fn=sandbox_exec_fn,
            sandbox_patch_fn=sandbox_patch_fn,
            test_command=cfg.test_command,
            execution_mode=cfg.execution_mode,
        )
    )
    orch = get_speculative_search_orchestrator()
    res = await orch.run_search(
        cfg,
        workspace_id=workspace_id,
        executor=executor,
        sandbox_forker=forker,
        sandbox_deleter=deleter,
        pairwise_judge_fn=build_pairwise_arena_judge(),
        winner_promoter=promoter,
    )

    run = res["run"]
    branches = res["branches"]
    report = res["selection_report"]
    win_id = run.get("winning_branch_id")
    win_branch = next((b for b in branches if b.get("branch_id") == win_id), None)

    lines = [
        f"# speculative_solve ({run.get('status')})",
        f"- search_id: `{run.get('search_id')}`",
        f"- strategy: `{cfg.strategy}` | branches: {len(branches)} | spent_usd: ${float(run.get('spent_usd') or 0.0):.4f}",
        f"- winning_branch_id: `{win_id}` | reason: {report.get('reason', '')}",
        f"- contrastive_pairs: {len(report.get('contrastive_pairs') or ())}",
    ]
    if win_branch is not None:
        lines.append(
            f"- winner verifier_score={win_branch.get('verifier_score')} elo={win_branch.get('arena_elo')}"
        )
        lines.append("")
        lines.append(str(win_branch.get("output_text") or "")[:4096])
    pb = res.get("distilled_playbook")
    if isinstance(pb, dict):
        lines.append("")
        lines.append(f"- distilled_playbook: `{pb.get('playbook_id')}` (`playbook/{pb.get('slug')}`)")
    return ToolReturn(text="\n".join(lines), is_error=(run.get("status") == "failed"))


async def execute(prompt: str | None = None, **kw: Any) -> str:
    """Plain-call string contract returning the rendered speculative_solve summary."""
    res = await _execute_result(prompt=prompt, **kw)
    return res.text or ""


function(
    name=NAME,
    description=DESCRIPTION,
    parameters=SPEC["parameters"],
    toolset=["coding"],
    check_fn=_tool_check_fn,
)(_execute_result)

__all__ = ["DESCRIPTION", "NAME", "SPEC", "_tool_check_fn", "execute"]
