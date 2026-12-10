"""Composite taint/verifier/flaky-quarantine/PairwiseArena/diff-minimality selector for speculative branches."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import logging
import math
from typing import Any, Callable, Mapping, Sequence

_log = logging.getLogger(__name__)

ArenaRunner = Callable[
    [str, list[dict[str, Any]], str, Callable[[str, str, str, str], Mapping[str, Any]] | None],
    tuple[dict[str, float], list[dict[str, Any]]],
]


def _default_position_swapped_arena(
    prompt: str,
    contenders: list[dict[str, Any]],
    reference: str,
    pairwise_judge_fn: Callable[[str, str, str, str], Mapping[str, Any]] | None,
) -> tuple[dict[str, float], list[dict[str, Any]]]:
    """Position-swapped pairwise Elo tie-breaker with zero cross-module cycle."""
    ratings: dict[str, float] = {str(c["branch_id"]): 1500.0 for c in contenders}
    comparisons: list[dict[str, Any]] = []

    def _invert(raw: str) -> str:
        up = str(raw or "tie").strip().upper()
        return "B" if up == "A" else ("A" if up == "B" else "tie")

    for i in range(len(contenders)):
        for j in range(i + 1, len(contenders)):
            ra = contenders[i]
            rb = contenders[j]
            bid_a = str(ra["branch_id"])
            bid_b = str(rb["branch_id"])
            if pairwise_judge_fn is not None:
                fwd = pairwise_judge_fn(prompt, str(ra["_output"]), str(rb["_output"]), reference)
                rev = pairwise_judge_fn(prompt, str(rb["_output"]), str(ra["_output"]), reference)
                fwd_pick = str(fwd.get("winner") or "tie").strip().upper()
                if fwd_pick not in {"A", "B"}:
                    fwd_pick = "tie"
                swapped_pick = _invert(str(rev.get("winner") or "tie"))
                bias = fwd_pick != swapped_pick
                winner = "tie" if (bias or fwd_pick == "tie") else (bid_a if fwd_pick == "A" else bid_b)
                rationale = str(fwd.get("rationale") or "")
            else:
                sa = float(ra["effective_verifier_score"]) * 1000.0 - float(ra["blast_radius"])
                sb = float(rb["effective_verifier_score"]) * 1000.0 - float(rb["blast_radius"])
                bias = False
                if abs(sa - sb) < 1e-6:
                    fwd_pick = swapped_pick = "tie"
                    winner = "tie"
                elif sa > sb:
                    fwd_pick = swapped_pick = "A"
                    winner = bid_a
                else:
                    fwd_pick = swapped_pick = "B"
                    winner = bid_b
                rationale = f"score_diff={sa - sb:.3f}"

            comparisons.append({
                "candidate_a": bid_a,
                "candidate_b": bid_b,
                "winner": winner,
                "forward_pick": fwd_pick,
                "swapped_pick": swapped_pick,
                "position_bias_detected": bias,
                "rationale": rationale,
            })
            exp_a = 1.0 / (1.0 + 10.0 ** ((ratings[bid_b] - ratings[bid_a]) / 400.0))
            s_a = 1.0 if winner == bid_a else (0.0 if winner == bid_b else 0.5)
            ratings[bid_a] = round(ratings[bid_a] + 32.0 * (s_a - exp_a), 2)
            ratings[bid_b] = round(ratings[bid_b] + 32.0 * ((1.0 - s_a) - (1.0 - exp_a)), 2)

    return ratings, comparisons


@dataclass(frozen=True)
class BranchCandidate:
    """Evaluated candidate rollout eligible for composite ranking."""

    branch_id: str
    model_id: str
    output_text: str
    status: str = "completed"
    taint_violations: int = 0
    verifier_passed: bool = False
    verifier_score: float = 0.0
    test_results: dict[str, bool] = field(default_factory=dict)
    diff_lines_changed: int = 0
    impact_files_count: int = 0
    cost_usd: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BranchSelectionReport:
    """Deterministic multi-tier ranking report, Elo ratings & contrastive learning pairs."""

    winning_branch_id: str | None
    rankings: list[dict[str, Any]]
    arena_comparisons: list[dict[str, Any]]
    contrastive_pairs: list[dict[str, Any]]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_non_flaky_pass_rate(
    test_results: Mapping[str, bool],
    *,
    workspace_id: str = "default",
    quarantine_store: Any = None,
) -> tuple[float, list[str]]:
    """Compute test pass rate excluding tests quarantined in ``FlakyTestQuarantineStore``."""
    if not test_results:
        return 1.0, []
    qstore = quarantine_store
    if qstore is None:
        try:
            from openprogram.state import test_quarantine
            from openprogram.state.paths import get_state_dir
            from openprogram.state.relational import configured_relational_dialect

            has_db = (
                test_quarantine._DEFAULT_QUAR_STORE is not None
                or (get_state_dir() / "evals" / "test_quarantine.sqlite").exists()
                or configured_relational_dialect() == "postgres"
            )
            if has_db:
                qstore = test_quarantine.get_flaky_test_quarantine_store()
        except Exception:
            _log.debug("quarantine store lookup skipped", exc_info=True)

    ignored_flaky: list[str] = []
    kept: list[bool] = []
    for test_id, passed in sorted(test_results.items()):
        is_flaky = False
        if qstore is not None:
            try:
                is_flaky = bool(qstore.is_quarantined(str(test_id), workspace_id=workspace_id))
            except Exception:
                is_flaky = False
        if is_flaky:
            ignored_flaky.append(str(test_id))
        else:
            kept.append(bool(passed))

    if not kept:
        return 1.0, ignored_flaky
    return round(sum(1 for ok in kept if ok) / float(len(kept)), 6), ignored_flaky


def select_winning_branch(
    prompt: str,
    candidates: Sequence[BranchCandidate],
    *,
    workspace_id: str = "default",
    reference: str = "",
    pairwise_judge_fn: Callable[[str, str, str, str], Mapping[str, Any]] | None = None,
    arena_runner: ArenaRunner | None = None,
    quarantine_store: Any = None,
) -> BranchSelectionReport:
    """Rank surviving speculative branches lexicographically across taint, verifiers, Arena & diff."""
    if not candidates:
        return BranchSelectionReport(
            winning_branch_id=None,
            rankings=[],
            arena_comparisons=[],
            contrastive_pairs=[],
            reason="no candidate branches",
        )

    surviving = [c for c in candidates if c.status in {"completed", "verified", "promoted"}]
    has_surviving = bool(surviving)
    pool = surviving if has_surviving else list(candidates)

    scored_rows: list[dict[str, Any]] = []
    for cand in pool:
        non_flaky_rate, ignored_flaky = compute_non_flaky_pass_rate(
            cand.test_results,
            workspace_id=workspace_id,
            quarantine_store=quarantine_store,
        )
        base_v = max(0.0, min(1.0, float(cand.verifier_score))) if math.isfinite(float(cand.verifier_score)) else 0.0
        eff_verifier = round(0.6 * base_v + 0.4 * non_flaky_rate, 6) if cand.test_results else round(base_v, 6)
        blast_radius = max(0, int(cand.diff_lines_changed)) + max(0, int(cand.impact_files_count)) * 10
        scored_rows.append({
            "branch_id": cand.branch_id,
            "model_id": cand.model_id,
            "status": cand.status,
            "taint_violations": max(0, int(cand.taint_violations)),
            "disqualified_taint": int(cand.taint_violations) > 0,
            "verifier_passed": bool(cand.verifier_passed),
            "verifier_score": round(base_v, 6),
            "non_flaky_pass_rate": non_flaky_rate,
            "ignored_flaky_tests": ignored_flaky,
            "effective_verifier_score": eff_verifier,
            "arena_elo": 1500.0,
            "blast_radius": blast_radius,
            "diff_lines_changed": max(0, int(cand.diff_lines_changed)),
            "impact_files_count": max(0, int(cand.impact_files_count)),
            "cost_usd": max(0.0, float(cand.cost_usd)),
            "_output": cand.output_text,
        })

    # Pre-sort cleanly to find top verifier tier eligible for PairwiseArena tournament
    clean_rows = [r for r in scored_rows if not r["disqualified_taint"]]
    arena_pool = clean_rows if clean_rows else scored_rows
    top_eff = max(float(r["effective_verifier_score"]) for r in arena_pool)
    contenders = [r for r in arena_pool if (top_eff - float(r["effective_verifier_score"])) <= 0.05][:8]

    comp_dicts: list[dict[str, Any]] = []
    if has_surviving and len(contenders) >= 2:
        runner = arena_runner or _default_position_swapped_arena
        elo_by_id, comp_dicts = runner(prompt, contenders, reference, pairwise_judge_fn)
        for row in scored_rows:
            if row["branch_id"] in elo_by_id:
                row["arena_elo"] = float(elo_by_id[row["branch_id"]])

    # Final strict lexicographic order:
    # 1. Zero taint violations
    # 2. Hard verifier_passed
    # 3. Highest effective_verifier_score
    # 4. Highest PairwiseArena Elo rating
    # 5. Lowest diff minimality + impact blast radius
    # 6. Deterministic branch_id
    scored_rows.sort(
        key=lambda r: (
            r["disqualified_taint"],
            not r["verifier_passed"],
            -float(r["effective_verifier_score"]),
            -float(r["arena_elo"]),
            int(r["blast_radius"]),
            str(r["branch_id"]),
        )
    )

    winner_row = (
        scored_rows[0]
        if (has_surviving and scored_rows and not scored_rows[0]["disqualified_taint"])
        else None
    )
    winner_id = str(winner_row["branch_id"]) if winner_row is not None else None

    contrastive_pairs: list[dict[str, Any]] = []
    if winner_row is not None:
        win_score = float(winner_row["effective_verifier_score"])
        for loser in scored_rows:
            if loser["branch_id"] == winner_id:
                continue
            contrastive_pairs.append({
                "prompt": prompt,
                "chosen_branch_id": winner_id,
                "chosen_output": winner_row["_output"],
                "rejected_branch_id": loser["branch_id"],
                "rejected_output": loser["_output"],
                "score_delta": round(win_score - float(loser["effective_verifier_score"]), 6),
            })

    clean_rankings = [{k: v for k, v in r.items() if k != "_output"} for r in scored_rows]
    reason = (
        f"selected {winner_id} (eff_verifier={winner_row['effective_verifier_score']}, elo={winner_row['arena_elo']})"
        if winner_row is not None
        else ("no_surviving_branches" if not has_surviving else "no clean untainted branch qualified for promotion")
    )
    return BranchSelectionReport(
        winning_branch_id=winner_id,
        rankings=clean_rankings,
        arena_comparisons=comp_dicts,
        contrastive_pairs=contrastive_pairs,
        reason=reason,
    )


__all__ = [
    "ArenaRunner",
    "BranchCandidate",
    "BranchSelectionReport",
    "compute_non_flaky_pass_rate",
    "select_winning_branch",
]
