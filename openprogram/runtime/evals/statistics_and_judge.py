"""Statistical evaluation gates (pass@k, pass^k, Bootstrap CI, McNemar), Calibrated Judge, and Pairwise Arena."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
import random
import re
from typing import Any, Callable, Iterable, Literal, Mapping, Sequence

_WORD_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")
_MAX_STAT_SAMPLES = 5000


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer, not bool")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _require_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite float, not bool")
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite float") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite")
    return out


def pass_at_k(n: int, c: int, k: int) -> float:
    """Exact overflow-free unbiased estimator: ``1 - C(n - c, k) / C(n, k)``."""
    n_i = _require_int(n, "n")
    c_i = _require_int(c, "c")
    k_i = _require_int(k, "k")
    if n_i <= 0 or k_i <= 0:
        return 0.0
    if k_i > n_i:
        k_i = n_i
    if c_i <= 0:
        return 0.0
    if n_i - c_i < k_i:
        return 1.0
    prod = 1.0
    for i in range(k_i):
        prod *= (n_i - c_i - i) / (n_i - i)
    return max(0.0, min(1.0, 1.0 - prod))


def pass_power_k(n: int, c: int, k: int) -> float:
    """Consistency metric ``pass^k = (c / n)^k`` measuring probability ALL k trials pass."""
    n_i = _require_int(n, "n")
    c_i = _require_int(c, "c")
    k_i = _require_int(k, "k")
    if n_i <= 0 or k_i <= 0 or c_i <= 0:
        return 0.0
    p = max(0.0, min(1.0, c_i / n_i))
    return max(0.0, min(1.0, p**k_i))


def wilson_confidence_interval(
    passes: int,
    total: int,
    *,
    z: float = 1.959964,
) -> tuple[float, float]:
    """Wilson score confidence interval for a binomial pass proportion."""
    n = _require_int(total, "total")
    p_in = _require_int(passes, "passes")
    z_f = _require_finite_float(z, "z")
    c = max(0, min(p_in, n)) if n > 0 else 0
    if n <= 0:
        return (0.0, 0.0)
    phat = c / n
    z2 = z_f ** 2
    denom = 1.0 + z2 / n
    center = (phat + z2 / (2.0 * n)) / denom
    half = (z_f * math.sqrt((phat * (1.0 - phat) + z2 / (4.0 * n)) / n)) / denom
    return (max(0.0, round(center - half, 6)), min(1.0, round(center + half, 6)))


@dataclass(frozen=True)
class BootstrapCIResult:
    mean_diff: float
    ci_low: float
    ci_high: float
    alpha: float
    n_resamples: int
    paired: bool
    significant: bool
    direction: Literal["improved", "regressed", "neutral"]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def bootstrap_diff_ci(
    baseline_scores: Sequence[float],
    candidate_scores: Sequence[float],
    *,
    n_resamples: int = 2000,
    alpha: float = 0.05,
    seed: int = 42,
) -> BootstrapCIResult:
    """Deterministic paired (when equal length) or independent percentile bootstrap CI on mean difference."""
    if len(baseline_scores) > _MAX_STAT_SAMPLES or len(candidate_scores) > _MAX_STAT_SAMPLES:
        raise ValueError(f"sample sequences must contain at most {_MAX_STAT_SAMPLES} items")
    alpha_f = _require_finite_float(alpha, "alpha")
    if alpha_f <= 0.0 or alpha_f >= 1.0:
        raise ValueError("alpha must be in (0, 1)")
    base = [_require_finite_float(x, "baseline_scores") for x in baseline_scores]
    cand = [_require_finite_float(x, "candidate_scores") for x in candidate_scores]
    if not base or not cand:
        return BootstrapCIResult(
            mean_diff=0.0,
            ci_low=0.0,
            ci_high=0.0,
            alpha=alpha_f,
            n_resamples=0,
            paired=False,
            significant=False,
            direction="neutral",
        )
    resamples = max(200, min(_require_int(n_resamples, "n_resamples"), 10_000))
    rng = random.Random(_require_int(seed, "seed"))
    paired = len(base) == len(cand)
    observed = (sum(cand) / len(cand)) - (sum(base) / len(base))

    diffs: list[float] = []
    if paired:
        n = len(base)
        pair_diffs = [cand[i] - base[i] for i in range(n)]
        for _ in range(resamples):
            tot = 0.0
            for _j in range(n):
                tot += pair_diffs[rng.randrange(n)]
            diffs.append(tot / n)
    else:
        nb, nc = len(base), len(cand)
        for _ in range(resamples):
            b_mean = sum(base[rng.randrange(nb)] for _ in range(nb)) / nb
            c_mean = sum(cand[rng.randrange(nc)] for _ in range(nc)) / nc
            diffs.append(c_mean - b_mean)

    diffs.sort()
    lo_idx = max(0, min(len(diffs) - 1, int((alpha_f / 2.0) * len(diffs))))
    hi_idx = max(0, min(len(diffs) - 1, int((1.0 - alpha_f / 2.0) * len(diffs))))
    ci_low = diffs[lo_idx]
    ci_high = diffs[hi_idx]
    significant = ci_low > 0.0 or ci_high < 0.0
    if significant and ci_low > 0.0:
        direction: Literal["improved", "regressed", "neutral"] = "improved"
    elif significant and ci_high < 0.0:
        direction = "regressed"
    else:
        direction = "neutral"

    return BootstrapCIResult(
        mean_diff=round(observed, 6),
        ci_low=round(ci_low, 6),
        ci_high=round(ci_high, 6),
        alpha=alpha_f,
        n_resamples=resamples,
        paired=paired,
        significant=significant,
        direction=direction,
    )


@dataclass(frozen=True)
class McNemarResult:
    n_pairs: int
    b_baseline_only: int
    c_candidate_only: int
    p_value: float
    exact: bool
    significant: bool
    direction: Literal["improved", "regressed", "neutral"]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def mcnemar_test(
    baseline_passed: Sequence[bool],
    candidate_passed: Sequence[bool],
    *,
    alpha: float = 0.05,
) -> McNemarResult:
    """Two-sided McNemar test for paired pass/fail regression detection."""
    if len(baseline_passed) > _MAX_STAT_SAMPLES or len(candidate_passed) > _MAX_STAT_SAMPLES:
        raise ValueError(f"sample sequences must contain at most {_MAX_STAT_SAMPLES} items")
    alpha_f = _require_finite_float(alpha, "alpha")
    if alpha_f <= 0.0 or alpha_f >= 1.0:
        raise ValueError("alpha must be in (0, 1)")
    n = min(len(baseline_passed), len(candidate_passed))
    if n <= 0:
        return McNemarResult(0, 0, 0, 1.0, True, False, "neutral")
    b = 0  # baseline passed, candidate failed (regression)
    c = 0  # baseline failed, candidate passed (improvement)
    for i in range(n):
        bp = bool(baseline_passed[i])
        cp = bool(candidate_passed[i])
        if bp and not cp:
            b += 1
        elif cp and not bp:
            c += 1
    total_disc = b + c
    if total_disc == 0:
        return McNemarResult(n, 0, 0, 1.0, True, False, "neutral")

    if total_disc <= 25:
        exact = True
        k = min(b, c)
        tail = sum(math.comb(total_disc, i) for i in range(0, k + 1)) * (0.5**total_disc)
        p_val = min(1.0, 2.0 * tail)
    else:
        exact = False
        chi2 = ((abs(b - c) - 1.0) ** 2) / float(total_disc) if abs(b - c) > 1.0 else 0.0
        p_val = math.erfc(math.sqrt(chi2 / 2.0))

    sig = p_val < alpha_f
    if sig and c > b:
        direction: Literal["improved", "regressed", "neutral"] = "improved"
    elif sig and b > c:
        direction = "regressed"
    else:
        direction = "neutral"
    return McNemarResult(
        n_pairs=n,
        b_baseline_only=b,
        c_candidate_only=c,
        p_value=round(p_val, 8),
        exact=exact,
        significant=sig,
        direction=direction,
    )


@dataclass(frozen=True)
class StatisticalGateVerdict:
    passed: bool
    action: Literal["promote", "hold", "block"]
    reasons: tuple[str, ...]
    baseline_pass_rate: float
    candidate_pass_rate: float
    baseline_ci: tuple[float, float]
    candidate_ci: tuple[float, float]
    pass_at_k: float
    pass_power_k: float
    bootstrap: BootstrapCIResult
    mcnemar: McNemarResult

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "action": self.action,
            "reasons": list(self.reasons),
            "baseline_pass_rate": self.baseline_pass_rate,
            "candidate_pass_rate": self.candidate_pass_rate,
            "baseline_ci": list(self.baseline_ci),
            "candidate_ci": list(self.candidate_ci),
            "pass_at_k": self.pass_at_k,
            "pass_power_k": self.pass_power_k,
            "bootstrap": self.bootstrap.to_dict(),
            "mcnemar": self.mcnemar.to_dict(),
        }


def evaluate_statistical_gate(
    baseline_passed: Sequence[bool],
    candidate_passed: Sequence[bool],
    *,
    baseline_scores: Sequence[float] | None = None,
    candidate_scores: Sequence[float] | None = None,
    k: int = 3,
    min_pass_rate: float | None = None,
    min_pass_power_k: float | None = None,
    max_regression_p: float = 0.05,
    require_improvement: bool = False,
) -> StatisticalGateVerdict:
    """Gate rollout promotion using Wilson CI, paired Bootstrap CI, McNemar test, and pass@k/pass^k."""
    if len(baseline_passed) > _MAX_STAT_SAMPLES or len(candidate_passed) > _MAX_STAT_SAMPLES:
        raise ValueError(f"sample sequences must contain at most {_MAX_STAT_SAMPLES} items")
    k_i = _require_int(k, "k")
    max_reg_p = _require_finite_float(max_regression_p, "max_regression_p")
    if max_reg_p <= 0.0 or max_reg_p > 1.0:
        raise ValueError("max_regression_p must be in (0, 1]")
    min_pr = _require_finite_float(min_pass_rate, "min_pass_rate") if min_pass_rate is not None else None
    min_ppk = _require_finite_float(min_pass_power_k, "min_pass_power_k") if min_pass_power_k is not None else None

    nb = len(baseline_passed)
    nc = len(candidate_passed)
    cb = sum(1 for x in baseline_passed if x)
    cc = sum(1 for x in candidate_passed if x)
    b_rate = (cb / nb) if nb > 0 else 0.0
    c_rate = (cc / nc) if nc > 0 else 0.0

    b_scores = (
        [_require_finite_float(x, "baseline_scores") for x in baseline_scores]
        if baseline_scores is not None
        else [1.0 if x else 0.0 for x in baseline_passed]
    )
    c_scores = (
        [_require_finite_float(x, "candidate_scores") for x in candidate_scores]
        if candidate_scores is not None
        else [1.0 if x else 0.0 for x in candidate_passed]
    )
    boot = bootstrap_diff_ci(b_scores, c_scores)
    mcn = mcnemar_test(baseline_passed, candidate_passed, alpha=min(0.999999, max_reg_p))
    p_at_k = pass_at_k(nc, cc, k_i)
    p_pow_k = pass_power_k(nc, cc, k_i)
    b_ci = wilson_confidence_interval(cb, nb)
    c_ci = wilson_confidence_interval(cc, nc)

    reasons: list[str] = []
    blocked = False
    if mcn.direction == "regressed" or boot.direction == "regressed":
        blocked = True
        reasons.append(
            f"statistically significant regression detected (mcnemar_p={mcn.p_value:.4g}, boot_diff={boot.mean_diff:.4f})"
        )
    if min_pr is not None and c_rate < min_pr:
        blocked = True
        reasons.append(f"candidate pass_rate {c_rate:.3f} < min_pass_rate {min_pr:.3f}")
    if min_ppk is not None and p_pow_k < min_ppk:
        blocked = True
        reasons.append(f"candidate pass^k {p_pow_k:.3f} < min_pass_power_k {min_ppk:.3f}")

    if blocked:
        action: Literal["promote", "hold", "block"] = "block"
        passed = False
    elif require_improvement and boot.direction != "improved" and mcn.direction != "improved":
        action = "hold"
        passed = False
        reasons.append("candidate improvement not yet statistically significant")
    else:
        action = "promote"
        passed = True

    return StatisticalGateVerdict(
        passed=passed,
        action=action,
        reasons=tuple(reasons),
        baseline_pass_rate=round(b_rate, 6),
        candidate_pass_rate=round(c_rate, 6),
        baseline_ci=b_ci,
        candidate_ci=c_ci,
        pass_at_k=round(p_at_k, 6),
        pass_power_k=round(p_pow_k, 6),
        bootstrap=boot,
        mcnemar=mcn,
    )


# -- Calibrated LLM-as-a-Judge & Position-Swapped Pairwise Arena --------------


@dataclass(frozen=True)
class RubricCriterion:
    name: str
    description: str = ""
    weight: float = 1.0
    required_keywords: tuple[str, ...] = ()
    forbidden_keywords: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "RubricCriterion":
        return cls(
            name=str(raw.get("name") or "quality").strip(),
            description=str(raw.get("description") or "").strip(),
            weight=max(0.0, _require_finite_float(raw.get("weight", 1.0), "weight")),
            required_keywords=tuple(str(k) for k in (raw.get("required_keywords") or ())),
            forbidden_keywords=tuple(str(k) for k in (raw.get("forbidden_keywords") or ())),
        )


@dataclass(frozen=True)
class CalibrationAnchor:
    prompt: str
    output: str
    human_score: float
    reference: str = ""


@dataclass(frozen=True)
class JudgeResult:
    raw_score: float
    calibrated_score: float
    passed: bool
    criteria_scores: dict[str, float] = field(default_factory=dict)
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _token_overlap(a: str, b: str) -> float:
    ta = {w.lower() for w in _WORD_RE.findall(a or "")}
    tb = {w.lower() for w in _WORD_RE.findall(b or "")}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _deterministic_rubric_eval(
    prompt: str,
    output: str,
    reference: str = "",
    rubric: Sequence[RubricCriterion] = (),
) -> tuple[float, dict[str, float], str]:
    text = str(output or "").strip()
    low = text.lower()
    if not rubric:
        length_score = min(1.0, len(text) / 80.0) if text else 0.0
        ref_sim = _token_overlap(reference, text) if reference else _token_overlap(prompt, text)
        raw = max(0.0, min(1.0, 0.5 * ref_sim + 0.5 * length_score)) if text else 0.0
        return round(raw, 4), {"overall": round(raw, 4)}, "deterministic reference & completeness score"

    total_w = 0.0
    weighted = 0.0
    breakdown: dict[str, float] = {}
    notes: list[str] = []
    for crit in rubric:
        w = crit.weight if crit.weight > 0.0 else 1.0
        cscore = 1.0 if text else 0.0
        if crit.required_keywords:
            hits = sum(1 for kw in crit.required_keywords if kw.lower() in low)
            cscore = hits / len(crit.required_keywords)
            if hits < len(crit.required_keywords):
                notes.append(f"{crit.name}: {hits}/{len(crit.required_keywords)} required keywords")
        elif reference:
            cscore = max(0.25 if text else 0.0, _token_overlap(reference, text))
        if crit.forbidden_keywords and any(fk.lower() in low for fk in crit.forbidden_keywords):
            cscore = 0.0
            notes.append(f"{crit.name}: forbidden pattern")
        breakdown[crit.name] = round(cscore, 4)
        weighted += w * cscore
        total_w += w

    raw = weighted / total_w if total_w > 0.0 else 0.0
    return round(max(0.0, min(1.0, raw)), 4), breakdown, "; ".join(notes) or "rubric criteria satisfied"


class CalibratedJudge:
    """Rubric judge supporting pluggable LLM scorers with anchor-based bias calibration."""

    def __init__(
        self,
        *,
        judge_fn: Callable[[str, str, str, Sequence[RubricCriterion]], Mapping[str, Any]] | None = None,
        rubric: Sequence[RubricCriterion] = (),
        pass_threshold: float = 0.7,
    ) -> None:
        self._judge_fn = judge_fn
        self.rubric = tuple(rubric)
        self.pass_threshold = float(pass_threshold)
        self.bias_offset: float = 0.0
        self.raw_mae: float = 0.0
        self.calibrated_mae: float = 0.0

    def _raw_score(
        self,
        prompt: str,
        output: str,
        reference: str = "",
        rubric: Sequence[RubricCriterion] | None = None,
    ) -> tuple[float, dict[str, float], str]:
        eff_rubric = tuple(rubric) if rubric is not None else self.rubric
        if self._judge_fn is not None:
            res = self._judge_fn(prompt, output, reference, eff_rubric)
            raw = max(0.0, min(1.0, float(res.get("score", 0.0))))
            crit = dict(res.get("criteria_scores") or {})
            rat = str(res.get("rationale") or "")
            return raw, crit, rat
        return _deterministic_rubric_eval(prompt, output, reference, eff_rubric)

    def calibrate(self, anchors: Iterable[CalibrationAnchor]) -> dict[str, float]:
        anchor_list = list(anchors)
        if not anchor_list:
            return {"bias_offset": 0.0, "raw_mae": 0.0, "calibrated_mae": 0.0}
        diffs: list[float] = []
        abs_raw: list[float] = []
        for anc in anchor_list:
            raw, _, _ = self._raw_score(anc.prompt, anc.output, anc.reference)
            human = max(0.0, min(1.0, float(anc.human_score)))
            diffs.append(human - raw)
            abs_raw.append(abs(human - raw))
        offset = sum(diffs) / len(diffs)
        self.bias_offset = round(offset, 6)
        self.raw_mae = round(sum(abs_raw) / len(abs_raw), 6)
        cal_errs = [
            abs(max(0.0, min(1.0, anc.human_score)) - max(0.0, min(1.0, (anc.human_score - d) + offset)))
            for anc, d in zip(anchor_list, diffs)
        ]
        self.calibrated_mae = round(sum(cal_errs) / len(cal_errs), 6)
        return {
            "bias_offset": self.bias_offset,
            "raw_mae": self.raw_mae,
            "calibrated_mae": self.calibrated_mae,
        }

    def score(
        self,
        prompt: str,
        output: str,
        *,
        reference: str = "",
        rubric: Sequence[RubricCriterion] | None = None,
    ) -> JudgeResult:
        raw, breakdown, rationale = self._raw_score(prompt, output, reference, rubric)
        calibrated = max(0.0, min(1.0, round(raw + self.bias_offset, 4)))
        return JudgeResult(
            raw_score=round(raw, 4),
            calibrated_score=calibrated,
            passed=calibrated >= self.pass_threshold,
            criteria_scores=breakdown,
            rationale=rationale,
        )


@dataclass(frozen=True)
class PairwiseComparison:
    candidate_a: str
    candidate_b: str
    winner: str  # candidate_a | candidate_b | "tie"
    forward_pick: str  # "A" | "B" | "tie"
    swapped_pick: str  # "A" | "B" | "tie" (after swapping back to A/B coordinates)
    position_bias_detected: bool
    score_a: float
    score_b: float
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class PairwiseArena:
    """Position-swapped pairwise evaluator + Elo tournament leaderboard."""

    def __init__(
        self,
        *,
        pairwise_judge_fn: Callable[[str, str, str, str], Mapping[str, Any]] | None = None,
        rubric: Sequence[RubricCriterion] = (),
    ) -> None:
        self._pairwise_fn = pairwise_judge_fn
        self.rubric = tuple(rubric)

    @staticmethod
    def _invert_pick(raw: str) -> str:
        up = str(raw or "tie").strip().upper()
        if up == "A":
            return "B"
        if up == "B":
            return "A"
        return "tie"

    def compare(
        self,
        prompt: str,
        output_a: str,
        output_b: str,
        *,
        candidate_a: str = "A",
        candidate_b: str = "B",
        reference: str = "",
        rubric: Sequence[RubricCriterion] | None = None,
    ) -> PairwiseComparison:
        eff_rubric = tuple(rubric) if rubric is not None else self.rubric
        if self._pairwise_fn is not None:
            fwd = self._pairwise_fn(prompt, output_a, output_b, reference)
            rev = self._pairwise_fn(prompt, output_b, output_a, reference)
            fwd_pick = str(fwd.get("winner") or "tie").strip().upper()
            if fwd_pick not in {"A", "B"}:
                fwd_pick = "tie"
            swapped_pick = self._invert_pick(str(rev.get("winner") or "tie"))
            sa = float(fwd.get("score_first", 0.5))
            sb = float(fwd.get("score_second", 0.5))
            rationale = str(fwd.get("rationale") or "")
        else:
            sa, _, ra = _deterministic_rubric_eval(prompt, output_a, reference, eff_rubric)
            sb, _, rb = _deterministic_rubric_eval(prompt, output_b, reference, eff_rubric)
            diff = sa - sb
            if abs(diff) < 1e-4:
                fwd_pick = swapped_pick = "tie"
            elif diff > 0:
                fwd_pick = swapped_pick = "A"
            else:
                fwd_pick = swapped_pick = "B"
            rationale = f"{candidate_a}={sa:.3f} ({ra}); {candidate_b}={sb:.3f} ({rb})"

        bias_detected = fwd_pick != swapped_pick
        if bias_detected or fwd_pick == "tie":
            winner = "tie"
        elif fwd_pick == "A":
            winner = candidate_a
        else:
            winner = candidate_b

        return PairwiseComparison(
            candidate_a=candidate_a,
            candidate_b=candidate_b,
            winner=winner,
            forward_pick=fwd_pick,
            swapped_pick=swapped_pick,
            position_bias_detected=bias_detected,
            score_a=round(sa, 4),
            score_b=round(sb, 4),
            rationale=rationale,
        )

    @staticmethod
    def rank_tournament(
        comparisons: Sequence[PairwiseComparison],
        *,
        k_factor: float = 32.0,
        initial_rating: float = 1500.0,
    ) -> list[dict[str, Any]]:
        k_f = _require_finite_float(k_factor, "k_factor")
        init_r = _require_finite_float(initial_rating, "initial_rating")
        ratings: dict[str, float] = {}
        stats: dict[str, dict[str, int]] = {}

        def _ensure(name: str) -> None:
            if name not in ratings:
                ratings[name] = init_r
                stats[name] = {"wins": 0, "losses": 0, "ties": 0, "biased_matches": 0}

        for comp in comparisons:
            a, b = comp.candidate_a, comp.candidate_b
            _ensure(a)
            _ensure(b)
            if comp.position_bias_detected:
                stats[a]["biased_matches"] += 1
                stats[b]["biased_matches"] += 1
            exp = max(-50.0, min(50.0, (ratings[b] - ratings[a]) / 400.0))
            ea = 1.0 / (1.0 + 10.0 ** exp)
            eb = 1.0 - ea
            if comp.winner == a:
                sa, sb = 1.0, 0.0
                stats[a]["wins"] += 1
                stats[b]["losses"] += 1
            elif comp.winner == b:
                sa, sb = 0.0, 1.0
                stats[b]["wins"] += 1
                stats[a]["losses"] += 1
            else:
                sa, sb = 0.5, 0.5
                stats[a]["ties"] += 1
                stats[b]["ties"] += 1
            ratings[a] += k_f * (sa - ea)
            ratings[b] += k_f * (sb - eb)

        board = [
            {
                "candidate": name,
                "elo": round(elo, 2),
                **stats[name],
            }
            for name, elo in ratings.items()
        ]
        board.sort(key=lambda r: (-float(r["elo"]), r["candidate"]))
        return board


def build_pairwise_arena_judge(
    *,
    rubric: Sequence[RubricCriterion] = (),
    judge_fn: Callable[[str, str, str, str], Mapping[str, Any]] | None = None,
) -> Callable[[str, str, str, str], Mapping[str, Any]]:
    """Adapt :class:`PairwiseArena` into ``select_winning_branch(..., pairwise_judge_fn=...)``."""
    arena = PairwiseArena(pairwise_judge_fn=judge_fn, rubric=rubric)

    def _judge(prompt: str, output_a: str, output_b: str, reference: str) -> Mapping[str, Any]:
        comp = arena.compare(
            prompt,
            output_a,
            output_b,
            candidate_a="A",
            candidate_b="B",
            reference=reference,
        )
        return {
            "winner": comp.winner if comp.winner in {"A", "B"} else "tie",
            "score_first": comp.score_a,
            "score_second": comp.score_b,
            "rationale": comp.rationale,
        }

    return _judge


__all__ = [
    "BootstrapCIResult",
    "CalibratedJudge",
    "CalibrationAnchor",
    "JudgeResult",
    "McNemarResult",
    "PairwiseArena",
    "PairwiseComparison",
    "RubricCriterion",
    "StatisticalGateVerdict",
    "bootstrap_diff_ci",
    "build_pairwise_arena_judge",
    "evaluate_statistical_gate",
    "mcnemar_test",
    "pass_at_k",
    "pass_power_k",
    "wilson_confidence_interval",
]
