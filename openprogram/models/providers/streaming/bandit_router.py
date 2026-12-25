"""Contextual LinUCB / Thompson Sampling router across tier pools & mesh GPUs."""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
import math
import random
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import uuid

from openprogram.models.providers.streaming.complexity_classifier import (
    FEATURE_DIM,
    ComplexityFeatures,
    classify_prompt_complexity,
)
from openprogram.models.providers.streaming.routing import get_adaptive_model_router
from openprogram.state.bandit_routing import (
    TIER_RANK,
    VALID_ALGORITHMS,
    BanditArmState,
    BanditRoutingStore,
    CascadeDecisionRecord,
    CascadeRoutingPolicy,
    CascadeTierArm,
    get_bandit_routing_store,
    normalize_features,
    validate_tier_arms,
)

_log = logging.getLogger(__name__)


class DuplicateFeedbackError(ValueError):
    """Raised when feedback is submitted more than once for the same cascade decision."""

_AUTO_MODE_HINTS = {
    "auto": (1.0, 0.0),
    "cascade:auto": (1.0, 0.0),
    "auto:cost": (1.8, -0.05),
    "auto:quality": (0.25, 0.25),
    "auto:fast": (1.2, -0.02),
}


def is_auto_routing_alias(model: Any) -> bool:
    if not isinstance(model, str):
        return False
    return model.strip().lower() in _AUTO_MODE_HINTS


def _solve_linear(matrix: Sequence[Sequence[float]], rhs: Sequence[float]) -> list[float]:
    """Solve Mx = rhs using ridge-damped Gaussian elimination with partial pivoting."""
    n = len(rhs)
    aug = [[float(matrix[i][j]) + (1e-6 if i == j else 0.0) for j in range(n)] + [float(rhs[i])] for i in range(n)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if piv != col:
            aug[col], aug[piv] = aug[piv], aug[col]
        diag = aug[col][col]
        if abs(diag) < 1e-12:
            aug[col][col] = 1e-12
            diag = 1e-12
        inv_d = 1.0 / diag
        for j in range(col, n + 1):
            aug[col][j] *= inv_d
        for r in range(n):
            if r == col:
                continue
            factor = aug[r][col]
            if factor == 0.0:
                continue
            for j in range(col, n + 1):
                aug[r][j] -= factor * aug[col][j]
    return [aug[i][n] for i in range(n)]


def _quadratic_uncertainty(a_matrix: Sequence[Sequence[float]], x: Sequence[float]) -> float:
    """Compute sqrt(max(0, x^T A^{-1} x)) without numpy."""
    sol = _solve_linear(a_matrix, x)
    val = sum(float(xi) * float(si) for xi, si in zip(x, sol))
    return math.sqrt(max(0.0, val))


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(float(x) * float(y) for x, y in zip(a, b))


def _arm_provider_hint(arm: CascadeTierArm) -> str:
    if arm.provider:
        return arm.provider
    for sep in ("/", ":"):
        if sep in arm.model:
            return arm.model.split(sep, 1)[0].strip()
    return ""


@dataclass(frozen=True)
class BanditRouteDecision:
    """Result of contextual bandit arm selection plus ordered escalation backups."""

    decision_id: str
    workspace_id: str
    endpoint: str
    requested_model: str
    selected_arm: CascadeTierArm
    escalation_chain: tuple[CascadeTierArm, ...]
    complexity: ComplexityFeatures
    algorithm: str
    score: float
    frontier_baseline_model: str
    frontier_baseline_cost_per_1k: float
    confidence_threshold: float
    max_cascades: int
    est_tokens: int
    dry_run: bool = False
    scored_candidates: list[dict[str, Any]] = field(default_factory=list)

    def routing_headers(
        self,
        *,
        final_model: str | None = None,
        escalated: bool = False,
        cost_saved_usd: float | None = None,
    ) -> dict[str, str]:
        fm = final_model or self.selected_arm.model
        headers = {
            "X-OpenProgram-Routing-Decision": self.decision_id,
            "X-OpenProgram-Routing-Model": fm,
            "X-OpenProgram-Routing-Tier": self.selected_arm.tier,
            "X-OpenProgram-Routing-Complexity": f"{self.complexity.bucket}:{self.complexity.score:.3f}",
            "X-OpenProgram-Routing-Escalated": "true" if escalated else "false",
        }
        if cost_saved_usd is not None:
            headers["X-OpenProgram-Routing-Cost-Saved-USD"] = f"{max(0.0, cost_saved_usd):.6f}"
        return headers


class BanditModelRouter:
    """Complexity-aware LinUCB & Thompson Sampling cascade router."""

    def __init__(
        self,
        store: BanditRoutingStore | None = None,
    ) -> None:
        self._store = store

    def store(self) -> BanditRoutingStore:
        return self._store if self._store is not None else get_bandit_routing_store()

    def _discover_mesh_gpu_arms(
        self,
        workspace_id: str,
        *,
        org_id: str | None = None,
    ) -> list[CascadeTierArm]:
        """Discover active Wave 21B zero-cost peer/local GPU inference pools for this tenant."""
        try:
            from openprogram.state.provider_pools import get_tenant_provider_pool_store

            ps = get_tenant_provider_pool_store()
            deployments = list(
                ps.list_deployments(scope_type="workspace", scope_id=workspace_id, enabled_only=True)
            )
            if org_id:
                deployments.extend(
                    ps.list_deployments(scope_type="org", scope_id=org_id, enabled_only=True)
                )
        except Exception:
            _log.debug("mesh GPU discovery skipped", exc_info=True)
            return []

        arms: list[CascadeTierArm] = []
        seen_models: set[str] = set()
        for dep in deployments:
            is_mesh = dep.deployment_id.startswith("mesh_inf_") or (
                str((dep.headers or {}).get("X-OpenProgram-Mesh-Inference") or "") == "1"
            )
            if not is_mesh:
                continue
            model_name = (dep.model_alias or "").strip()
            if not model_name or model_name in seen_models:
                continue
            seen_models.add(model_name)
            arms.append(
                CascadeTierArm(
                    arm_id=dep.deployment_id,
                    model=model_name,
                    tier="free_mesh",
                    unit_cost_per_1k=0.0,
                    quality_prior=0.64,
                    max_complexity=0.52,
                    enabled=True,
                    provider=dep.provider,
                    is_mesh_gpu=True,
                )
            )
        return arms

    @staticmethod
    def _match_available_model(arm: CascadeTierArm, avail_set: set[str] | None) -> CascadeTierArm | None:
        if avail_set is None:
            return arm
        if arm.model in avail_set:
            return arm
        if arm.provider:
            qualified = f"{arm.provider}/{arm.model}"
            if qualified in avail_set:
                return CascadeTierArm(
                    arm_id=arm.arm_id,
                    model=qualified,
                    tier=arm.tier,
                    unit_cost_per_1k=arm.unit_cost_per_1k,
                    quality_prior=arm.quality_prior,
                    max_complexity=arm.max_complexity,
                    enabled=arm.enabled,
                    provider=arm.provider,
                    is_mesh_gpu=arm.is_mesh_gpu,
                )
        return None

    def _collect_candidates(
        self,
        workspace_id: str,
        policy: CascadeRoutingPolicy | None,
        *,
        org_id: str | None = None,
        available_models: Sequence[str] | None = None,
        allow_model_fn: Callable[[str], bool] | None = None,
    ) -> list[CascadeTierArm]:
        avail_set = {str(m).strip() for m in available_models if str(m).strip()} if available_models is not None else None
        raw_arms: list[CascadeTierArm] = []
        if policy is not None and policy.tiers:
            raw_arms.extend(t for t in policy.tiers if t.enabled)
        if policy is None or policy.prefer_mesh_gpu:
            raw_arms.extend(self._discover_mesh_gpu_arms(workspace_id, org_id=org_id))

        if not raw_arms and avail_set:
            # Synthesize default fast/balanced/frontier tiers from sorted available models when unconfigured.
            ordered = sorted(avail_set)
            tier_names = ("fast", "balanced", "frontier")
            for idx, m in enumerate(ordered[:8]):
                tname = tier_names[min(idx, len(tier_names) - 1)]
                raw_arms.append(
                    CascadeTierArm(
                        arm_id=f"{tname}:{m}",
                        model=m,
                        tier=tname,
                        unit_cost_per_1k={
                            "fast": 0.0008,
                            "balanced": 0.004,
                            "frontier": 0.015,
                        }[tname],
                        quality_prior={"fast": 0.68, "balanced": 0.82, "frontier": 0.94}[tname],
                        max_complexity={"fast": 0.55, "balanced": 0.80, "frontier": 1.0}[tname],
                    )
                )

        router = get_adaptive_model_router()
        healthy: list[CascadeTierArm] = []
        cooled_down: list[CascadeTierArm] = []
        seen_ids: set[str] = set()
        for arm in raw_arms:
            matched = self._match_available_model(arm, avail_set)
            if matched is None or matched.arm_id in seen_ids:
                continue
            if allow_model_fn is not None:
                try:
                    if not allow_model_fn(matched.model):
                        continue
                except Exception:
                    continue
            seen_ids.add(matched.arm_id)
            prov = _arm_provider_hint(matched)
            is_cooled = bool(
                prov
                and (
                    # A limit is recorded under the provider's own model id (``failures/failover.py``).
                    router.rate_limit_remaining_s(prov, matched.model.removeprefix(f"{prov}/")) > 0.0
                    or router.rate_limit_remaining_s(prov, "*") > 0.0
                )
            )
            if is_cooled:
                cooled_down.append(matched)
            else:
                healthy.append(matched)

        return healthy if healthy else cooled_down

    def _score_arm(
        self,
        arm: CascadeTierArm,
        arm_state: BanditArmState,
        complexity: ComplexityFeatures,
        *,
        policy: CascadeRoutingPolicy | None,
        cost_scale: float,
        quality_bias: float,
        baseline_cost_per_1k: float,
        rng: random.Random | None,
    ) -> float:
        algo = policy.algorithm if policy is not None else "linucb"
        alpha = policy.alpha if policy is not None else 1.0
        cost_weight = (policy.cost_weight if policy is not None else 0.35) * cost_scale
        latency_weight = policy.latency_weight if policy is not None else 0.15

        x = normalize_features(complexity.vector, FEATURE_DIM)
        denom_cost = max(baseline_cost_per_1k, arm.unit_cost_per_1k, 1e-6)
        rel_cost = max(0.0, min(1.0, arm.unit_cost_per_1k / denom_cost))

        # Penalize selecting a weak arm when prompt complexity exceeds its ceiling.
        overflow = max(0.0, complexity.score - arm.max_complexity)
        complexity_penalty = 1.65 * overflow + (0.25 if overflow > 0.20 else 0.0)
        mesh_bonus = 0.08 if (arm.is_mesh_gpu and (policy is None or policy.prefer_mesh_gpu)) else 0.0
        avg_lat_norm = (
            min(1.0, (arm_state.total_latency_ms / arm_state.pulls) / 10_000.0)
            if arm_state.pulls > 0
            else 0.05
        )
        prior_score = (
            arm.quality_prior
            + quality_bias
            + mesh_bonus
            - cost_weight * rel_cost
            - latency_weight * avg_lat_norm
            - complexity_penalty
        )

        if algo == "thompson":
            sampled_quality = (
                rng.betavariate(max(0.5, arm_state.beta_alpha), max(0.5, arm_state.beta_beta))
                if rng is not None
                else random.betavariate(max(0.5, arm_state.beta_alpha), max(0.5, arm_state.beta_beta))
            )
            learned_weight = min(1.0, arm_state.pulls / 6.0)
            eff_quality = (1.0 - learned_weight) * arm.quality_prior + learned_weight * sampled_quality
            return (
                eff_quality
                + quality_bias
                + mesh_bonus
                - cost_weight * rel_cost
                - latency_weight * avg_lat_norm
                - complexity_penalty
            )

        # Default: LinUCB with smooth cold-start shrinkage toward prior_score
        theta = _solve_linear(arm_state.a_matrix, arm_state.b_vec)
        ucb_exploit = _dot(theta, x)
        ucb_explore = alpha * _quadratic_uncertainty(arm_state.a_matrix, x)
        linucb_val = ucb_exploit + ucb_explore - 0.5 * cost_weight * rel_cost - 0.5 * complexity_penalty
        learned_weight = min(1.0, arm_state.pulls / 5.0)
        return (1.0 - learned_weight) * prior_score + learned_weight * linucb_val

    def select_route(
        self,
        *,
        workspace_id: str,
        prompt_text: str,
        requested_model: str = "auto",
        endpoint: str = "/v1/chat/completions",
        org_id: str | None = None,
        tools_count: int = 0,
        has_structured_output: bool = False,
        attachments_count: int = 0,
        conversation_turns: int = 1,
        available_models: Sequence[str] | None = None,
        allow_model_fn: Callable[[str], bool] | None = None,
        policy_override: CascadeRoutingPolicy | None = None,
        dry_run: bool = False,
        seed: int | None = None,
    ) -> BanditRouteDecision | None:
        st = self.store()
        policy = policy_override or st.get_policy(workspace_id, fallback_global=True)
        if policy is not None and not policy.enabled:
            return None
        complexity = classify_prompt_complexity(
            prompt_text,
            tools_count=tools_count,
            has_structured_output=has_structured_output,
            attachments_count=attachments_count,
            conversation_turns=conversation_turns,
        )
        candidates = self._collect_candidates(
            workspace_id,
            policy,
            org_id=org_id,
            available_models=available_models,
            allow_model_fn=allow_model_fn,
        )
        if not candidates:
            return None

        req_key = str(requested_model or "auto").strip().lower()
        cost_scale, quality_bias = _AUTO_MODE_HINTS.get(req_key, (1.0, 0.0))
        baseline_cost_per_1k = (
            policy.frontier_baseline_cost_per_1k
            if policy is not None and policy.frontier_baseline_cost_per_1k > 0.0
            else max((c.unit_cost_per_1k for c in candidates), default=0.015)
        )
        baseline_model = (
            policy.frontier_baseline_model
            if policy is not None and policy.frontier_baseline_model
            else max(candidates, key=lambda c: (TIER_RANK.get(c.tier, 1), c.unit_cost_per_1k)).model
        )
        rng = random.Random(seed) if seed is not None else None
        existing_arms = {a.arm_id: a for a in st.list_arms(workspace_id)}

        scored: list[tuple[float, CascadeTierArm]] = []
        for arm in candidates:
            state = existing_arms.get(arm.arm_id)
            if state is None:
                if dry_run:
                    from openprogram.state.bandit_routing import _identity_matrix, _zero_vector

                    state = BanditArmState(
                        workspace_id=workspace_id,
                        arm_id=arm.arm_id,
                        model=arm.model,
                        tier=arm.tier,
                        dim=FEATURE_DIM,
                        a_matrix=_identity_matrix(FEATURE_DIM),
                        b_vec=_zero_vector(FEATURE_DIM),
                        beta_alpha=2.0,
                        beta_beta=1.0,
                        pulls=0,
                        successes=0,
                        escalations=0,
                        total_reward=0.0,
                        total_cost_usd=0.0,
                        total_latency_ms=0.0,
                        updated_at=0.0,
                    )
                else:
                    state = st.get_or_init_arm(
                        workspace_id,
                        arm.arm_id,
                        model=arm.model,
                        tier=arm.tier,
                        dim=FEATURE_DIM,
                    )
            val = self._score_arm(
                arm,
                state,
                complexity,
                policy=policy,
                cost_scale=cost_scale,
                quality_bias=quality_bias,
                baseline_cost_per_1k=baseline_cost_per_1k,
                rng=rng,
            )
            scored.append((val, arm))

        scored.sort(
            key=lambda item: (item[0], -item[1].unit_cost_per_1k, -TIER_RANK.get(item[1].tier, 1)),
            reverse=True,
        )
        best_score, selected = scored[0]

        # Build ascending escalation chain of strictly stronger eligible arms.
        max_cascades = policy.max_cascades if policy is not None else 2
        sel_rank = TIER_RANK.get(selected.tier, 1)
        stronger = [
            arm
            for _sc, arm in scored[1:]
            if arm.model != selected.model
            and (
                TIER_RANK.get(arm.tier, 1) > sel_rank
                or (
                    TIER_RANK.get(arm.tier, 1) == sel_rank
                    and (arm.quality_prior > selected.quality_prior or arm.max_complexity > selected.max_complexity)
                )
            )
        ]
        stronger.sort(
            key=lambda a: (TIER_RANK.get(a.tier, 1), a.max_complexity, a.quality_prior, a.unit_cost_per_1k)
        )
        esc_chain = tuple(stronger[: max(0, max_cascades - 1)])

        decision_id = f"crd_{uuid.uuid4().hex[:16]}"
        est_baseline_cost = max(0.0, (complexity.est_tokens / 1000.0) * baseline_cost_per_1k)
        est_selected_cost = max(0.0, (complexity.est_tokens / 1000.0) * selected.unit_cost_per_1k)
        if not dry_run:
            st.record_decision(
                CascadeDecisionRecord(
                    decision_id=decision_id,
                    workspace_id=workspace_id,
                    endpoint=endpoint,
                    requested_model=requested_model,
                    selected_arm_id=selected.arm_id,
                    selected_model=selected.model,
                    final_model=selected.model,
                    escalated=False,
                    escalation_reason="",
                    complexity_score=complexity.score,
                    complexity_bucket=complexity.bucket,
                    features=list(complexity.vector),
                    actual_cost_usd=est_selected_cost,
                    baseline_cost_usd=est_baseline_cost,
                    cost_saved_usd=max(0.0, est_baseline_cost - est_selected_cost),
                    created_at=time.time(),
                )
            )

        return BanditRouteDecision(
            decision_id=decision_id,
            workspace_id=workspace_id,
            endpoint=endpoint,
            requested_model=requested_model,
            selected_arm=selected,
            escalation_chain=esc_chain,
            complexity=complexity,
            algorithm=policy.algorithm if policy is not None else "linucb",
            score=round(best_score, 6),
            frontier_baseline_model=baseline_model,
            frontier_baseline_cost_per_1k=baseline_cost_per_1k,
            confidence_threshold=policy.escalation_confidence_threshold if policy is not None else 0.65,
            max_cascades=max_cascades,
            est_tokens=complexity.est_tokens,
            dry_run=dry_run,
            scored_candidates=[
                {
                    "arm_id": arm.arm_id,
                    "model": arm.model,
                    "tier": arm.tier,
                    "score": round(val, 6),
                    "unit_cost_per_1k": arm.unit_cost_per_1k,
                    "is_mesh_gpu": arm.is_mesh_gpu,
                }
                for val, arm in scored
            ],
        )

    @staticmethod
    def compute_reward(
        *,
        quality_score: float,
        actual_cost_usd: float,
        baseline_cost_usd: float,
        latency_ms: float = 0.0,
        escalated: bool = False,
        cost_weight: float = 0.35,
        latency_weight: float = 0.15,
    ) -> float:
        q = max(0.0, min(1.0, float(quality_score)))
        if baseline_cost_usd > 0.0:
            saved_ratio = max(-1.0, min(1.0, (baseline_cost_usd - actual_cost_usd) / baseline_cost_usd))
        else:
            saved_ratio = 0.0
        lat_pen = min(1.0, max(0.0, float(latency_ms)) / 10_000.0)
        raw = q + 0.25 * cost_weight * max(0.0, saved_ratio) - 0.15 * latency_weight * lat_pen
        if escalated:
            raw -= 0.45
        return round(max(0.0, min(1.0, raw)), 6)

    def record_outcome(
        self,
        decision: BanditRouteDecision,
        *,
        final_arm: CascadeTierArm | None = None,
        escalated: bool = False,
        escalation_reason: str = "",
        draft_confidence: float | None = None,
        actual_cost_usd: float = 0.0,
        latency_ms: float = 0.0,
        quality_score: float = 1.0,
    ) -> CascadeDecisionRecord | None:
        st = self.store()
        policy = st.get_policy(decision.workspace_id, fallback_global=True)
        cw = policy.cost_weight if policy is not None else 0.35
        lw = policy.latency_weight if policy is not None else 0.15

        baseline_cost = max(
            0.0,
            (max(1, decision.est_tokens) / 1000.0) * decision.frontier_baseline_cost_per_1k,
        )
        cost_saved = max(0.0, baseline_cost - max(0.0, actual_cost_usd))
        final = final_arm or decision.selected_arm

        draft_quality = 0.15 if escalated else quality_score
        draft_reward = self.compute_reward(
            quality_score=draft_quality,
            actual_cost_usd=actual_cost_usd if not escalated else baseline_cost,
            baseline_cost_usd=baseline_cost,
            latency_ms=latency_ms,
            escalated=escalated,
            cost_weight=cw,
            latency_weight=lw,
        )
        st.update_arm_posterior(
            decision.workspace_id,
            decision.selected_arm.arm_id,
            model=decision.selected_arm.model,
            tier=decision.selected_arm.tier,
            features=decision.complexity.vector,
            reward=draft_reward,
            success=(not escalated and quality_score >= 0.5),
            escalated=escalated,
            cost_usd=actual_cost_usd if not escalated else 0.0,
            latency_ms=latency_ms,
        )

        final_reward = draft_reward
        if escalated and final.arm_id != decision.selected_arm.arm_id:
            final_reward = self.compute_reward(
                quality_score=quality_score,
                actual_cost_usd=actual_cost_usd,
                baseline_cost_usd=baseline_cost,
                latency_ms=latency_ms,
                escalated=False,
                cost_weight=cw,
                latency_weight=lw,
            )
            st.update_arm_posterior(
                decision.workspace_id,
                final.arm_id,
                model=final.model,
                tier=final.tier,
                features=decision.complexity.vector,
                reward=final_reward,
                success=quality_score >= 0.5,
                escalated=False,
                cost_usd=actual_cost_usd,
                latency_ms=latency_ms,
            )

        return st.update_decision_outcome(
            decision.decision_id,
            workspace_id=decision.workspace_id,
            final_model=final.model,
            escalated=escalated,
            escalation_reason=escalation_reason,
            draft_confidence=draft_confidence,
            actual_cost_usd=actual_cost_usd,
            baseline_cost_usd=baseline_cost,
            cost_saved_usd=cost_saved,
            latency_ms=latency_ms,
            quality_score=quality_score,
            reward=final_reward,
        )

    def submit_feedback(
        self,
        decision_id: str,
        *,
        workspace_id: str,
        quality_score: float,
        accepted: bool | None = None,
        feedback_note: str | None = None,
    ) -> CascadeDecisionRecord | None:
        st = self.store()
        existing = st.get_decision(decision_id, workspace_id=workspace_id)
        if existing is None:
            return None
        if isinstance(quality_score, bool) or not isinstance(quality_score, (int, float)) or not math.isfinite(float(quality_score)):
            raise ValueError("quality_score must be a finite number")
        q = float(quality_score)
        if q < 0.0 or q > 1.0:
            raise ValueError("quality_score must be within [0.0, 1.0]")
        if not st.mark_feedback_submitted(decision_id, workspace_id=workspace_id):
            raise DuplicateFeedbackError(f"feedback already submitted for decision {decision_id!r}")
        if accepted is False:
            q = min(q, 0.2)
        reward = self.compute_reward(
            quality_score=q,
            actual_cost_usd=existing.actual_cost_usd,
            baseline_cost_usd=existing.baseline_cost_usd,
            latency_ms=existing.latency_ms,
            escalated=existing.escalated,
        )
        arms_by_id = {a.arm_id: a for a in st.list_arms(workspace_id)}
        target_arm_id = existing.selected_arm_id
        target_model = existing.selected_model
        if existing.escalated and existing.final_model and existing.final_model != existing.selected_model:
            matched_arm = next((a for a in arms_by_id.values() if a.model == existing.final_model), None)
            if matched_arm is not None:
                target_arm_id = matched_arm.arm_id
                target_model = matched_arm.model
        existing_arm = arms_by_id.get(target_arm_id)
        true_tier = existing_arm.tier if existing_arm is not None else ("balanced" if existing.escalated else "fast")
        st.update_arm_posterior(
            workspace_id,
            target_arm_id,
            model=target_model,
            tier=true_tier,
            features=existing.features,
            reward=reward,
            success=(q >= 0.5 and accepted is not False),
            escalated=existing.escalated,
            cost_usd=0.0,
            latency_ms=0.0,
        )
        return st.update_decision_outcome(
            decision_id,
            workspace_id=workspace_id,
            final_model=existing.final_model,
            escalated=existing.escalated,
            escalation_reason=existing.escalation_reason,
            draft_confidence=existing.draft_confidence,
            actual_cost_usd=existing.actual_cost_usd,
            baseline_cost_usd=existing.baseline_cost_usd,
            cost_saved_usd=existing.cost_saved_usd,
            latency_ms=existing.latency_ms,
            quality_score=q,
            reward=reward,
            feedback_note=feedback_note,
        )

    def simulate(
        self,
        workspace_id: str,
        prompts: Sequence[str | Mapping[str, Any]],
        *,
        policy_override: CascadeRoutingPolicy | None = None,
        available_models: Sequence[str] | None = None,
        allow_model_fn: Callable[[str], bool] | None = None,
        seed: int = 42,
    ) -> dict[str, Any]:
        if len(prompts) > 50:
            raise ValueError("simulation supports at most 50 prompts")
        items = list(prompts)
        tier_counts: dict[str, int] = {}
        selections: list[dict[str, Any]] = []
        total_est_cost = 0.0
        total_baseline = 0.0

        def _nonneg_int(val: Any, name: str, *, default: int = 0, minimum: int = 0, maximum: int = 10_000) -> int:
            if val is None:
                return default
            if isinstance(val, bool) or not isinstance(val, int) or val < minimum or val > maximum:
                raise ValueError(f"{name} must be an integer in [{minimum}, {maximum}]")
            return int(val)

        for idx, item in enumerate(items):
            if isinstance(item, Mapping):
                pt = str(item.get("prompt") or item.get("text") or "")[:32_768]
                tools_c = _nonneg_int(item.get("tools_count"), "tools_count", default=0)
                struct_out = bool(item.get("has_structured_output"))
                atts_c = _nonneg_int(item.get("attachments_count"), "attachments_count", default=0)
                turns = _nonneg_int(item.get("conversation_turns"), "conversation_turns", default=1, minimum=1)
            else:
                pt = str(item or "")[:32_768]
                tools_c, struct_out, atts_c, turns = 0, False, 0, 1

            dec = self.select_route(
                workspace_id=workspace_id,
                prompt_text=pt,
                requested_model="auto",
                tools_count=tools_c,
                has_structured_output=struct_out,
                attachments_count=atts_c,
                conversation_turns=turns,
                available_models=available_models,
                allow_model_fn=allow_model_fn,
                policy_override=policy_override,
                dry_run=True,
                seed=seed + idx,
            )
            if dec is None:
                selections.append({"index": idx, "selected_model": None, "reason": "no_eligible_model"})
                continue
            tier_counts[dec.selected_arm.tier] = tier_counts.get(dec.selected_arm.tier, 0) + 1
            est_cost = (max(1, dec.est_tokens) / 1000.0) * dec.selected_arm.unit_cost_per_1k
            base_cost = (max(1, dec.est_tokens) / 1000.0) * dec.frontier_baseline_cost_per_1k
            total_est_cost += est_cost
            total_baseline += base_cost
            selections.append({
                "index": idx,
                "selected_arm_id": dec.selected_arm.arm_id,
                "selected_model": dec.selected_arm.model,
                "tier": dec.selected_arm.tier,
                "is_mesh_gpu": dec.selected_arm.is_mesh_gpu,
                "complexity_score": dec.complexity.score,
                "complexity_bucket": dec.complexity.bucket,
                "escalation_chain": [a.model for a in dec.escalation_chain],
                "estimated_cost_usd": round(est_cost, 6),
                "baseline_cost_usd": round(base_cost, 6),
                "score": dec.score,
            })

        saved = max(0.0, total_baseline - total_est_cost)
        pct = (saved / total_baseline * 100.0) if total_baseline > 0.0 else 0.0
        return {
            "workspace_id": workspace_id,
            "prompt_count": len(items),
            "tier_histogram": tier_counts,
            "estimated_cost_usd": round(total_est_cost, 6),
            "baseline_cost_usd": round(total_baseline, 6),
            "projected_savings_usd": round(saved, 6),
            "projected_savings_percent": round(pct, 2),
            "selections": selections,
        }


def _checked_float(val: Any, name: str, *, minimum: float, maximum: float) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    num = float(val)
    if not math.isfinite(num) or num < minimum or num > maximum:
        raise ValueError(f"{name} must be within [{minimum}, {maximum}]")
    return num


def _checked_int(val: Any, name: str, *, minimum: int, maximum: int) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be an integer")
    if val < minimum or val > maximum:
        raise ValueError(f"{name} must be within [{minimum}, {maximum}]")
    return int(val)


def make_policy_override(workspace_id: str, cfg: Mapping[str, Any]) -> CascadeRoutingPolicy:
    """Build an in-memory CascadeRoutingPolicy for dry-run simulation without persisting."""
    algo = str(cfg.get("algorithm") or "linucb").strip().lower()
    if algo not in VALID_ALGORITHMS:
        raise ValueError(f"algorithm must be one of {sorted(VALID_ALGORITHMS)}")
    enabled_raw = cfg.get("enabled", True)
    prefer_mesh_raw = cfg.get("prefer_mesh_gpu", True)
    if not isinstance(enabled_raw, bool) or not isinstance(prefer_mesh_raw, bool):
        raise ValueError("enabled and prefer_mesh_gpu must be booleans")
    tiers = validate_tier_arms(cfg.get("tiers"))
    return CascadeRoutingPolicy(
        workspace_id=workspace_id,
        enabled=enabled_raw,
        algorithm=algo,
        alpha=_checked_float(cfg.get("alpha", 1.0), "alpha", minimum=0.0, maximum=10.0),
        cost_weight=_checked_float(cfg.get("cost_weight", 0.35), "cost_weight", minimum=0.0, maximum=10.0),
        latency_weight=_checked_float(cfg.get("latency_weight", 0.15), "latency_weight", minimum=0.0, maximum=10.0),
        escalation_confidence_threshold=_checked_float(
            cfg.get("escalation_confidence_threshold", 0.65),
            "escalation_confidence_threshold",
            minimum=0.0,
            maximum=1.0,
        ),
        max_cascades=_checked_int(cfg.get("max_cascades", 2), "max_cascades", minimum=1, maximum=8),
        prefer_mesh_gpu=prefer_mesh_raw,
        tiers=tiers,
        frontier_baseline_model=str(cfg.get("frontier_baseline_model") or "")[:192],
        frontier_baseline_cost_per_1k=_checked_float(
            cfg.get("frontier_baseline_cost_per_1k", 0.015),
            "frontier_baseline_cost_per_1k",
            minimum=0.0,
            maximum=100.0,
        ),
        version=1,
        updated_at=time.time(),
    )


_ROUTER_LOCK = threading.Lock()
_DEFAULT_BANDIT_ROUTER: BanditModelRouter | None = None


def get_bandit_model_router() -> BanditModelRouter:
    global _DEFAULT_BANDIT_ROUTER
    with _ROUTER_LOCK:
        if _DEFAULT_BANDIT_ROUTER is None:
            _DEFAULT_BANDIT_ROUTER = BanditModelRouter()
        return _DEFAULT_BANDIT_ROUTER


def reset_bandit_model_router() -> None:
    global _DEFAULT_BANDIT_ROUTER
    with _ROUTER_LOCK:
        _DEFAULT_BANDIT_ROUTER = None


__all__ = [
    "BanditModelRouter",
    "BanditRouteDecision",
    "DuplicateFeedbackError",
    "get_bandit_model_router",
    "is_auto_routing_alias",
    "make_policy_override",
    "reset_bandit_model_router",
]
