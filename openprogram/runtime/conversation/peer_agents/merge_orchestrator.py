"""Peer-agent multi-worktree MergeTrain orchestrator with verification gates & WorkBoard conflict tasks."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Sequence

from openprogram.runtime.verification.gates import _run_builtin_syntax
from openprogram.state.store.project.work_board import ProjectWorkBoard
from openprogram.state.worktree.merge_train import MergeTrain
from openprogram.state.worktree.store import load_worktree


class WorktreeMergeOrchestrator:
    """Coordinates ``MergeTrain``, verification gates, and WorkBoard conflict resolution items."""

    @staticmethod
    def _resolve_branches(targets: Sequence[str]) -> list[str]:
        branches: list[str] = []
        for item in targets:
            raw = str(item or "").strip()
            if not raw:
                continue
            wt = None
            try:
                wt = load_worktree(raw)
            except Exception:
                wt = None
            branches.append(wt.branch_name if wt is not None and wt.branch_name else raw)
        return branches

    @staticmethod
    def _default_gate_check(wt_dir: Path, branch: str, touched_files: tuple[str, ...]) -> tuple[bool, str]:
        del branch
        for rel in touched_files:
            p = (wt_dir / rel).resolve()
            if not p.is_file() or p.suffix not in {".py", ".json", ".toml"}:
                continue
            rep = _run_builtin_syntax([str(p)])
            if not rep.passed:
                return False, "; ".join(str(x) for x in rep.issues) or f"syntax check failed on {rel}"
        return True, "ok"

    def run_merge_train(
        self,
        source_repo: Path | str,
        worktree_or_branch_ids: Sequence[str],
        *,
        base_ref: str = "HEAD",
        integration_branch: str = "merge-train/integration",
        board: ProjectWorkBoard | None = None,
        run_gates: bool = True,
        gate_runner: Callable[[Path, str, tuple[str, ...]], tuple[bool, str]] | None = None,
    ) -> dict[str, Any]:
        branches = self._resolve_branches(worktree_or_branch_ids)
        check_fn = gate_runner if gate_runner is not None else (self._default_gate_check if run_gates else None)
        res = MergeTrain(source_repo).run(
            branches,
            base_ref=base_ref,
            integration_branch=integration_branch,
            post_merge_check=check_fn,
        )

        merged_branches: list[str] = []
        failed_branches: list[str] = []
        created_work_items: list[str] = []

        for step in res.steps:
            if step.status == "merged":
                merged_branches.append(step.branch)
                continue
            failed_branches.append(step.branch)
            if board is not None:
                if step.status == "conflict" and step.conflict is not None:
                    cfiles = ", ".join(step.conflict.conflicted_files)
                    title = f"Resolve merge conflict for {step.branch}"
                    desc = (
                        f"3-way merge conflict on branch {step.branch} into {res.integration_branch}. "
                        f"Conflicted files: {cfiles}"
                    )
                    meta = {
                        "kind": "merge_conflict",
                        "integration_branch": res.integration_branch,
                        "conflict": step.conflict.to_dict(),
                    }
                else:
                    title = f"Fix merge gate failure for {step.branch}"
                    desc = step.gate_error or f"Merge step {step.branch} failed ({step.status})"
                    meta = {
                        "kind": "merge_gate_failure",
                        "integration_branch": res.integration_branch,
                        "status": step.status,
                        "error": step.gate_error,
                    }
                wi = board.create_item(
                    title,
                    description=desc,
                    priority=10,
                    required_skills=("git", "merge_resolution"),
                    metadata=meta,
                )
                created_work_items.append(wi.item_id)

        payload = res.to_dict()
        payload.update({
            "merged_branches": merged_branches,
            "failed_branches": failed_branches,
            "created_work_items": created_work_items,
        })
        return payload


__all__ = ["WorktreeMergeOrchestrator"]
