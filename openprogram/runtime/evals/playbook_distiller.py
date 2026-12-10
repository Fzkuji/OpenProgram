"""Distill verified execution trajectories & speculative rollouts into statistical-gated playbooks."""
from __future__ import annotations

import logging
import re
from typing import Any, Mapping, Sequence

from openprogram.runtime.evals.statistics_and_judge import evaluate_statistical_gate
from openprogram.runtime.execution.trajectory import TrajectoryBundle, redact_secrets
from openprogram.state.playbook_store import (
    PlaybookStore,
    get_playbook_store,
    normalize_slug,
)
from openprogram.state.speculative_runs import get_speculative_run_store

_log = logging.getLogger(__name__)
_STOPWORDS = frozenset({"the", "and", "for", "with", "that", "this", "from", "into", "when", "using"})
_WORD_RE = re.compile(r"[A-Za-z0-9_]{3,}|[\u4e00-\u9fff]{2,}")


def _keywords_from_text(*texts: str) -> list[str]:
    counts: dict[str, int] = {}
    for text in texts:
        for tok in _WORD_RE.findall(str(text or "").lower()):
            if tok in _STOPWORDS:
                continue
            counts[tok] = counts.get(tok, 0) + 1
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [k for k, _ in ordered[:16]]


def _derive_title(prompt: str, fallback: str = "Distilled Engineering Playbook") -> str:
    clean = " ".join(str(prompt or "").strip().split())
    if not clean:
        return fallback
    return clean[:96]


def _compile_steps(raw_steps: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    compiled: list[dict[str, Any]] = []
    tools: list[str] = []
    prev_id: str | None = None
    for idx, step in enumerate(raw_steps, start=1):
        clean = redact_secrets(dict(step))
        step_id = str(clean.get("step_id") or f"s{idx}")
        tool = str(clean.get("tool") or clean.get("name") or "").strip()
        action = str(clean.get("action") or clean.get("name") or tool or f"step_{idx}").strip()[:128]
        deps = [str(d) for d in (clean.get("depends_on") or ()) if str(d).strip()]
        if not deps and prev_id is not None:
            deps = [prev_id]
        compiled.append({
            "step_id": step_id,
            "action": action,
            "tool": tool,
            "depends_on": deps,
            "input": clean.get("input") if "input" in clean else clean.get("input_data"),
            "summary": str(clean.get("summary") or clean.get("expected_outcome") or "")[:320],
        })
        if tool:
            tools.append(tool)
        prev_id = step_id
    return compiled, list(dict.fromkeys(tools))[:32]


class PlaybookDistiller:
    """Extracts, deduplicates, secret-scrubs, and statistically gates reusable playbooks."""

    def __init__(self, playbook_store: PlaybookStore | None = None) -> None:
        self._store = playbook_store

    def store(self) -> PlaybookStore:
        return self._store if self._store is not None else get_playbook_store()

    def _upsert_deduped(
        self,
        *,
        workspace_id: str,
        org_id: str | None,
        title: str,
        description: str,
        keywords: Sequence[str],
        steps: Sequence[Mapping[str, Any]],
        preconditions: Sequence[str],
        verification_contract: Mapping[str, Any],
        source_ids: Sequence[str],
        allowed_tools: Sequence[str],
        dedup_threshold: float,
    ) -> dict[str, Any]:
        st = self.store()
        query = f"{title} {description} {' '.join(keywords)}".strip()
        hits = st.search_playbooks(
            query,
            workspace_id=workspace_id,
            status=None,
            limit=3,
            min_score=max(0.5, float(dedup_threshold)),
        )
        if hits:
            best = hits[0]
            merged_sources = list(dict.fromkeys([*best["source_ids"], *source_ids]))[:64]
            merged_tools = list(dict.fromkeys([*best["allowed_tools"], *allowed_tools]))[:64]
            merged_kw = list(dict.fromkeys([*best["trigger_keywords"], *keywords]))[:32]
            merged_contract = dict(best.get("verification_contract") or {})
            for k, v in verification_contract.items():
                if isinstance(v, list) and isinstance(merged_contract.get(k), list):
                    merged_contract[k] = list(dict.fromkeys([*merged_contract[k], *v]))[:24]
                else:
                    merged_contract[k] = v
            updated = st.update_playbook(
                best["playbook_id"],
                workspace_id=workspace_id,
                title=title or best["title"],
                description=description or best["description"],
                trigger_keywords=merged_kw,
                steps=steps or best["steps"],
                preconditions=preconditions or best["preconditions"],
                verification_contract=merged_contract,
                source_ids=merged_sources,
                allowed_tools=merged_tools,
                bump_version=True,
            )
            assert updated is not None
            return updated

        return st.create_playbook(
            workspace_id=workspace_id,
            org_id=org_id,
            slug=normalize_slug(title),
            title=title,
            description=description,
            trigger_keywords=keywords,
            steps=steps,
            preconditions=preconditions,
            verification_contract=verification_contract,
            source_ids=source_ids,
            allowed_tools=allowed_tools,
            status="draft",
        )

    def distill_from_steps(
        self,
        *,
        workspace_id: str = "default",
        org_id: str | None = None,
        title: str,
        prompt: str = "",
        steps: Sequence[Mapping[str, Any]],
        preconditions: Sequence[str] = (),
        verification_contract: Mapping[str, Any] | None = None,
        source_ids: Sequence[str] = (),
        dedup_threshold: float = 0.88,
    ) -> dict[str, Any]:
        """Compile explicit scrubbed execution steps into a draft playbook."""
        compiled, tools = _compile_steps(steps)
        if not compiled:
            raise ValueError("at least one step is required to distill a playbook")
        clean_title = _derive_title(redact_secrets(str(title or prompt)))
        desc = redact_secrets(str(prompt or clean_title))[:1024]
        contract = redact_secrets(dict(verification_contract or {}))
        kw = _keywords_from_text(clean_title, desc, *tools)
        return self._upsert_deduped(
            workspace_id=workspace_id,
            org_id=org_id,
            title=clean_title,
            description=desc,
            keywords=kw,
            steps=compiled,
            preconditions=[redact_secrets(str(p)) for p in preconditions if str(p).strip()],
            verification_contract=contract,
            source_ids=source_ids,
            allowed_tools=tools,
            dedup_threshold=dedup_threshold,
        )

    def distill_from_trajectory(
        self,
        bundle: TrajectoryBundle,
        *,
        workspace_id: str = "default",
        org_id: str | None = None,
        title: str | None = None,
        prompt: str = "",
        dedup_threshold: float = 0.88,
    ) -> dict[str, Any]:
        """Distill verified tool/effect DAG and invariants from a :class:`TrajectoryBundle`."""
        ok_steps: list[dict[str, Any]] = []
        avoid: list[str] = []
        inferred_prompt = prompt
        for step in bundle.steps:
            if not inferred_prompt and step.kind in {"model", "turn", "event"} and step.input_data:
                inferred_prompt = str(step.input_data)
            if step.kind in {"effect", "tool"}:
                if step.status in {"completed", "ok", "verified", "succeeded"}:
                    ok_steps.append({
                        "action": step.name,
                        "tool": step.name,
                        "input": step.input_data,
                        "summary": str(step.output_data or "")[:240],
                    })
                elif step.status in {"failed", "error", "blocked"}:
                    avoid.append(f"Avoid failed step `{step.name}`: {str(step.output_data or '')[:160]}")
        if not ok_steps:
            raise ValueError(f"trajectory {bundle.execution_id!r} contains no completed tool/effect steps")
        eff_title = _derive_title(redact_secrets(str(title or inferred_prompt or f"Trajectory {bundle.execution_id}")))
        contract: dict[str, Any] = {
            "source_execution_id": bundle.execution_id,
            "source_session_id": bundle.session_id,
            "avoid_patterns": avoid[:8],
        }
        return self.distill_from_steps(
            workspace_id=workspace_id,
            org_id=org_id,
            title=eff_title,
            prompt=inferred_prompt or eff_title,
            steps=ok_steps,
            verification_contract=contract,
            source_ids=[bundle.execution_id, bundle.session_id],
            dedup_threshold=dedup_threshold,
        )

    def distill_from_speculative_run(
        self,
        search_id: str,
        *,
        workspace_id: str = "default",
        org_id: str | None = None,
        speculative_store: Any = None,
        dedup_threshold: float = 0.88,
    ) -> dict[str, Any]:
        """Extract winning verified procedure + contrastive pitfalls from a speculative search."""
        sstore = speculative_store or get_speculative_run_store()
        run = sstore.get_run(search_id, workspace_id=workspace_id)
        if run is None:
            raise FileNotFoundError(f"speculative search {search_id!r} not found")
        branches = sstore.list_branches(search_id)
        win_id = run.get("winning_branch_id")
        winner = next((b for b in branches if b.get("branch_id") == win_id), None)
        if winner is None:
            raise ValueError(f"speculative search {search_id!r} has no winning branch")
        if int(winner.get("taint_violations") or 0) > 0:
            raise ValueError(f"winning branch {win_id!r} failed taint checks and cannot be distilled")

        vrep = winner.get("verifier_report") or {}
        meta = vrep.get("metadata") if isinstance(vrep, Mapping) else {}
        raw_steps = list(meta.get("trajectory_steps") or ()) if isinstance(meta, Mapping) else []
        if not raw_steps:
            raw_steps = [
                {
                    "action": "apply_verified_solution",
                    "tool": "apply_patch" if (meta and meta.get("diff_text")) else str(winner.get("model_id") or "agent"),
                    "summary": str(winner.get("output_text") or "")[:320],
                }
            ]
            test_cmd = (run.get("config") or {}).get("test_command")
            if test_cmd:
                raw_steps.append({
                    "action": "run_verification_tests",
                    "tool": "bash",
                    "input": {"command": str(test_cmd)},
                    "summary": "Verify all regression tests pass without taint violations",
                })

        test_results = vrep.get("test_results") if isinstance(vrep, Mapping) else {}
        req_tests = [str(k) for k, ok in (test_results or {}).items() if ok][:16]
        avoid_patterns: list[str] = []
        sel = run.get("selection_report") or {}
        for pair in sel.get("contrastive_pairs") or ():
            if isinstance(pair, Mapping) and pair.get("loser_reason"):
                avoid_patterns.append(str(pair["loser_reason"])[:200])
        for b in branches:
            if b.get("branch_id") != win_id and b.get("prune_reason"):
                avoid_patterns.append(str(b["prune_reason"])[:200])

        preconditions: list[str] = []
        cfg = run.get("config") or {}
        if cfg.get("test_command"):
            preconditions.append(f"Executable test gate available: `{cfg['test_command']}`")
        if meta and meta.get("verify_paths"):
            preconditions.append(f"Target paths verified: {', '.join(str(p) for p in meta['verify_paths'][:6])}")

        prompt = str(run.get("prompt") or "")
        return self.distill_from_steps(
            workspace_id=workspace_id,
            org_id=org_id or run.get("org_id"),
            title=_derive_title(prompt, fallback=f"Speculative Solution {search_id}"),
            prompt=prompt,
            steps=raw_steps,
            preconditions=preconditions,
            verification_contract={
                "source_search_id": search_id,
                "winning_branch_id": win_id,
                "min_verifier_score": round(float(winner.get("verifier_score") or 0.7), 4),
                "required_tests": req_tests,
                "avoid_patterns": list(dict.fromkeys(avoid_patterns))[:8],
            },
            source_ids=[search_id, str(win_id)],
            dedup_threshold=dedup_threshold,
        )

    def promote_playbook(
        self,
        playbook_id: str,
        *,
        workspace_id: str = "default",
        baseline_passed: Sequence[bool] = (),
        candidate_passed: Sequence[bool] = (),
        baseline_scores: Sequence[float] | None = None,
        candidate_scores: Sequence[float] | None = None,
        min_pass_rate: float = 0.7,
        min_pass_power_k: float | None = None,
        require_improvement: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Promote a distilled playbook only if it passes :func:`evaluate_statistical_gate` (or ``force=True``)."""
        st = self.store()
        pb = st.get_playbook(playbook_id, workspace_id=workspace_id)
        if pb is None:
            raise FileNotFoundError(f"playbook {playbook_id!r} not found")

        if baseline_passed and candidate_passed:
            verdict = evaluate_statistical_gate(
                baseline_passed,
                candidate_passed,
                baseline_scores=baseline_scores,
                candidate_scores=candidate_scores,
                min_pass_rate=min_pass_rate,
                min_pass_power_k=min_pass_power_k,
                require_improvement=require_improvement,
            )
            verdict_dict = verdict.to_dict()
            passed_gate = bool(verdict.passed)
        else:
            contract = pb.get("verification_contract") or {}
            has_evidence = bool(
                pb.get("steps")
                and (
                    contract.get("source_search_id")
                    or contract.get("source_execution_id")
                    or int(pb.get("success_count") or 0) > 0
                )
            )
            passed_gate = bool(has_evidence)
            verdict_dict = {
                "passed": passed_gate,
                "action": "promote" if passed_gate else "hold",
                "reasons": [] if passed_gate else ["no verification trial evidence or paired gate provided"],
            }

        if not passed_gate and not force:
            updated = st.update_playbook(playbook_id, workspace_id=workspace_id, gate_verdict=verdict_dict)
            return {"promoted": False, "playbook": updated or pb, "verdict": verdict_dict}

        if not passed_gate and force:
            verdict_dict = {**verdict_dict, "forced": True}
        updated = st.update_playbook(
            playbook_id,
            workspace_id=workspace_id,
            status="promoted",
            gate_verdict=verdict_dict,
        )
        return {"promoted": True, "playbook": updated or pb, "verdict": verdict_dict}


__all__ = ["PlaybookDistiller"]
