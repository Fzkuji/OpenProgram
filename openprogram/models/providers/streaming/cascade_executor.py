"""Speculative draft-and-verify cascade execution engine with automatic escalation."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
import time
from typing import Any, Awaitable, Callable, Mapping, Sequence

from openprogram.models.providers.streaming.bandit_router import (
    BanditModelRouter,
    BanditRouteDecision,
    get_bandit_model_router,
)
from openprogram.models.providers.streaming.complexity_classifier import ComplexityFeatures
from openprogram.state.bandit_routing import CascadeTierArm

_HEDGING_RE = re.compile(
    r"(?:\b(?:i cannot|i can't|i'm unable to|i am unable to|i don't know|"
    r"i do not know|as an ai|as a language model)\b)",
    re.IGNORECASE,
)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


def _extract_json_candidate(text: str) -> Any:
    stripped = text.strip()
    try:
        return json.loads(stripped)
    except ValueError:
        pass
    m = _FENCED_JSON_RE.search(text)
    if m:
        return json.loads(m.group(1).strip())
    raise ValueError("no valid JSON found")


@dataclass(frozen=True)
class CascadeVerification:
    """Fast deterministic quality & structural check result on a draft response."""

    passed: bool
    confidence: float
    reason: str
    checks: dict[str, Any] = field(default_factory=dict)


def verify_draft_response(
    draft_text: str,
    *,
    complexity: ComplexityFeatures,
    ok: bool = True,
    expect_json: bool = False,
    required_json_keys: Sequence[str] = (),
    threshold: float = 0.65,
    verifier_fn: Callable[[str, dict[str, Any]], float | tuple[float, str]] | None = None,
) -> CascadeVerification:
    """Evaluate draft output quality using zero-cost deterministic structural & confidence checks."""
    text = str(draft_text or "").strip()
    checks: dict[str, Any] = {"ok": bool(ok), "char_len": len(text)}
    if not ok or not text:
        return CascadeVerification(
            passed=False,
            confidence=0.0,
            reason="empty_or_error",
            checks=checks,
        )

    confidence = 0.90
    reasons: list[str] = []

    if expect_json:
        try:
            parsed = _extract_json_candidate(text)
            if required_json_keys:
                if not isinstance(parsed, Mapping):
                    raise ValueError("expected JSON object for required keys")
                missing = [k for k in required_json_keys if k not in parsed]
                if missing:
                    checks["missing_json_keys"] = missing
                    raise ValueError(f"missing JSON keys: {missing}")
            checks["json_valid"] = True
        except Exception as exc:
            checks["json_valid"] = False
            checks["json_error"] = str(exc)
            return CascadeVerification(
                passed=False,
                confidence=0.05,
                reason="invalid_structured_json",
                checks=checks,
            )

    if _HEDGING_RE.search(text[:2000]):
        confidence = min(confidence, 0.35)
        reasons.append("low_confidence_hedging")
        checks["hedging_detected"] = True

    if complexity.signals.get("code_density", 0.0) >= 0.35:
        fence_count = text.count("```")
        if fence_count % 2 != 0:
            confidence = min(confidence, 0.25)
            reasons.append("incomplete_code_output")
            checks["unbalanced_code_fences"] = True

    if complexity.score >= 0.60 and len(text) < 80:
        confidence = min(confidence, 0.40)
        reasons.append("under_elaborated_complex_prompt")
        checks["short_complex_answer"] = True

    if verifier_fn is not None:
        v_res = verifier_fn(text, {"complexity": complexity, "checks": checks})
        if isinstance(v_res, tuple):
            v_conf, v_reason = float(v_res[0]), str(v_res[1] or "custom_verifier")
        else:
            v_conf, v_reason = float(v_res), "custom_verifier"
        confidence = max(0.0, min(1.0, v_conf))
        if v_reason and confidence < threshold:
            reasons.append(v_reason)

    passed = confidence >= float(threshold)
    reason = reasons[0] if reasons else "accepted"
    return CascadeVerification(
        passed=passed,
        confidence=round(confidence, 4),
        reason=reason,
        checks=checks,
    )


@dataclass(frozen=True)
class CascadeAttempt:
    """Single attempt outcome during speculative draft-and-verify cascade execution."""

    arm: CascadeTierArm
    output: Any
    text: str
    ok: bool
    cost_usd: float
    latency_ms: float
    verification: CascadeVerification | None = None


@dataclass(frozen=True)
class CascadeExecutionResult:
    """Final cascade response with full escalation trace & cost-savings ledger."""

    decision: BanditRouteDecision
    final_attempt: CascadeAttempt
    attempts: tuple[CascadeAttempt, ...]
    escalated: bool
    escalation_reason: str
    total_cost_usd: float
    baseline_cost_usd: float
    cost_saved_usd: float
    total_latency_ms: float

    def routing_headers(self) -> dict[str, str]:
        return self.decision.routing_headers(
            final_model=self.final_attempt.arm.model,
            escalated=self.escalated,
            cost_saved_usd=self.cost_saved_usd,
        )


RunnerFn = Callable[
    [CascadeTierArm, int],
    Awaitable[tuple[bool, str, float, Any]],
]


class CascadeExecutor:
    """Executes draft arm, verifies output deterministically, and escalates when needed."""

    def __init__(self, router: BanditModelRouter | None = None) -> None:
        self._router = router

    def router(self) -> BanditModelRouter:
        return self._router if self._router is not None else get_bandit_model_router()

    async def execute(
        self,
        decision: BanditRouteDecision,
        runner_fn: RunnerFn,
        *,
        expect_json: bool = False,
        required_json_keys: Sequence[str] = (),
        verifier_fn: Callable[[str, dict[str, Any]], float | tuple[float, str]] | None = None,
    ) -> CascadeExecutionResult:
        """Run selected draft arm, verify quality, and escalate across stronger arms if needed."""
        attempts: list[CascadeAttempt] = []
        arms_to_try: list[CascadeTierArm] = [
            decision.selected_arm,
            *decision.escalation_chain[: max(0, decision.max_cascades - 1)],
        ]

        escalated = False
        esc_reason = ""
        draft_conf: float | None = None
        total_cost = 0.0
        total_lat = 0.0

        for idx, arm in enumerate(arms_to_try):
            t0 = time.monotonic()
            ok, text, cost_usd, payload = await runner_fn(arm, idx)
            lat_ms = max(0.0, (time.monotonic() - t0) * 1000.0)
            eff_cost = max(0.0, float(cost_usd or 0.0))
            if eff_cost == 0.0 and arm.unit_cost_per_1k > 0.0:
                eff_cost = (max(1, decision.est_tokens) / 1000.0) * arm.unit_cost_per_1k
            total_cost += eff_cost
            total_lat += lat_ms

            is_last = idx == (len(arms_to_try) - 1)
            ver = verify_draft_response(
                text,
                complexity=decision.complexity,
                ok=ok,
                expect_json=expect_json,
                required_json_keys=required_json_keys,
                threshold=decision.confidence_threshold,
                verifier_fn=verifier_fn,
            )
            if idx == 0:
                draft_conf = ver.confidence
            attempts.append(
                CascadeAttempt(
                    arm=arm,
                    output=payload,
                    text=text,
                    ok=ok,
                    cost_usd=eff_cost,
                    latency_ms=lat_ms,
                    verification=ver,
                )
            )
            if ver.passed or is_last:
                break
            escalated = True
            esc_reason = ver.reason

        final_attempt = attempts[-1]
        baseline_cost = max(
            0.0,
            (max(1, decision.est_tokens) / 1000.0) * decision.frontier_baseline_cost_per_1k,
        )
        cost_saved = max(0.0, baseline_cost - total_cost)
        final_q = (
            final_attempt.verification.confidence
            if final_attempt.verification is not None and final_attempt.ok
            else (1.0 if final_attempt.ok else 0.0)
        )

        self.router().record_outcome(
            decision,
            final_arm=final_attempt.arm,
            escalated=escalated,
            escalation_reason=esc_reason,
            draft_confidence=draft_conf,
            actual_cost_usd=total_cost,
            latency_ms=total_lat,
            quality_score=final_q,
        )

        return CascadeExecutionResult(
            decision=decision,
            final_attempt=final_attempt,
            attempts=tuple(attempts),
            escalated=escalated,
            escalation_reason=esc_reason,
            total_cost_usd=round(total_cost, 6),
            baseline_cost_usd=round(baseline_cost, 6),
            cost_saved_usd=round(cost_saved, 6),
            total_latency_ms=round(total_lat, 2),
        )


__all__ = [
    "CascadeAttempt",
    "CascadeExecutionResult",
    "CascadeExecutor",
    "CascadeVerification",
    "verify_draft_response",
]
