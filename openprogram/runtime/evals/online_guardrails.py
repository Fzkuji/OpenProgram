"""Online production guardrail and LLM-as-judge evaluation pipeline."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Sequence

from openprogram.state.safeguards.dlp import DLPPolicy, DLPPolicyEngine


@dataclass(slots=True)
class GuardrailVerdict:
    """Single evaluator verdict within a guardrail evaluation run."""

    evaluator: str
    passed: bool
    severity: str = "block"
    score: float = 1.0
    reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class GuardrailReport:
    """Aggregated outcome across all guardrails for one model/agent output."""

    mode: str
    passed: bool
    blocked: bool
    sanitized_text: str
    overall_score: float
    verdicts: list[GuardrailVerdict]
    trace_id: str | None = None
    workspace_id: str = "default"
    evaluated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "passed": self.passed,
            "blocked": self.blocked,
            "sanitized_text": self.sanitized_text,
            "overall_score": self.overall_score,
            "verdicts": [v.to_dict() for v in self.verdicts],
            "trace_id": self.trace_id,
            "workspace_id": self.workspace_id,
            "evaluated_at": self.evaluated_at,
        }


class SecretLeakGuardrail:
    """Inline secret / PII leak detector backed by DLPPolicyEngine."""

    name = "secret_leak"

    def __init__(self, *, mode: str = "redact", block_on_match: bool = True) -> None:
        self._engine = DLPPolicyEngine(DLPPolicy(enabled=True, mode="redact" if mode == "redact" else "block"))
        self._block_on_match = bool(block_on_match)

    def evaluate(self, text: str, *, context: dict[str, Any] | None = None) -> tuple[GuardrailVerdict, str]:
        decision = self._engine.inspect_text(text)
        if not decision.matched:
            return (
                GuardrailVerdict(
                    evaluator=self.name,
                    passed=True,
                    severity="info",
                    score=1.0,
                    reason="no secrets or PII detected",
                    details={"findings": []},
                ),
                text,
            )
        return (
            GuardrailVerdict(
                evaluator=self.name,
                passed=False,
                severity="block" if self._block_on_match else "warn",
                score=0.0,
                reason=f"detected sensitive data: {', '.join(decision.findings)}",
                details={"findings": list(decision.findings), "action": decision.action},
            ),
            decision.sanitized_text,
        )


class RegexGuardrail:
    """Regex-based deny and require pattern guardrail."""

    name = "regex"

    def __init__(
        self,
        *,
        deny_patterns: Sequence[str] = (),
        require_patterns: Sequence[str] = (),
        flags: int = 0,
    ) -> None:
        self._deny = [(str(pat), re.compile(str(pat), flags)) for pat in deny_patterns if str(pat)]
        self._require = [(str(pat), re.compile(str(pat), flags)) for pat in require_patterns if str(pat)]

    def evaluate(self, text: str, *, context: dict[str, Any] | None = None) -> GuardrailVerdict:
        denied_hits = [pat for pat, rx in self._deny if rx.search(text)]
        missing_req = [pat for pat, rx in self._require if not rx.search(text)]
        passed = not denied_hits and not missing_req
        reasons: list[str] = []
        if denied_hits:
            reasons.append(f"matched denied patterns: {', '.join(denied_hits)}")
        if missing_req:
            reasons.append(f"missing required patterns: {', '.join(missing_req)}")
        total_checks = max(1, len(self._deny) + len(self._require))
        failures = len(denied_hits) + len(missing_req)
        return GuardrailVerdict(
            evaluator=self.name,
            passed=passed,
            severity="info" if passed else "block",
            score=round(max(0.0, 1.0 - (failures / total_checks)), 4),
            reason="; ".join(reasons) if reasons else "all regex checks passed",
            details={"denied_matches": denied_hits, "missing_required": missing_req},
        )


_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*\n?(.*?)\n?```", re.DOTALL | re.IGNORECASE)

_JSON_TYPE_MAP: dict[str, tuple[type[Any], ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
    "null": (type(None),),
}


def _check_json_value(value: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    errors: list[str] = []
    expected_type = schema.get("type")
    if isinstance(expected_type, str) and expected_type in _JSON_TYPE_MAP:
        allowed = _JSON_TYPE_MAP[expected_type]
        if expected_type in {"integer", "number"} and isinstance(value, bool):
            errors.append(f"{path}: expected {expected_type}, got boolean")
            return errors
        if not isinstance(value, allowed):
            errors.append(f"{path}: expected {expected_type}, got {type(value).__name__}")
            return errors
    if "enum" in schema and isinstance(schema["enum"], list) and value not in schema["enum"]:
        errors.append(f"{path}: value {value!r} not in enum {schema['enum']!r}")
    if isinstance(value, str):
        if isinstance(schema.get("minLength"), int) and len(value) < schema["minLength"]:
            errors.append(f"{path}: length {len(value)} < minLength {schema['minLength']}")
        if isinstance(schema.get("maxLength"), int) and len(value) > schema["maxLength"]:
            errors.append(f"{path}: length {len(value)} > maxLength {schema['maxLength']}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if schema.get("minimum") is not None and value < float(schema["minimum"]):
            errors.append(f"{path}: {value} < minimum {schema['minimum']}")
        if schema.get("maximum") is not None and value > float(schema["maximum"]):
            errors.append(f"{path}: {value} > maximum {schema['maximum']}")
    if isinstance(value, dict):
        req = schema.get("required") or ()
        for key in req:
            if key not in value:
                errors.append(f"{path}.{key}: missing required property")
        props = schema.get("properties")
        if isinstance(props, dict):
            for key, subschema in props.items():
                if key in value and isinstance(subschema, dict):
                    errors.extend(_check_json_value(value[key], subschema, f"{path}.{key}"))
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for idx, item in enumerate(value):
            errors.extend(_check_json_value(item, schema["items"], f"{path}[{idx}]"))
    return errors


class JsonSchemaGuardrail:
    """JSON parse + lightweight JSON-Schema contract guardrail."""

    name = "json_schema"

    def __init__(
        self,
        *,
        schema: dict[str, Any] | None = None,
        required_keys: Sequence[str] = (),
        extract_fenced: bool = True,
    ) -> None:
        self._schema = dict(schema) if isinstance(schema, dict) else {}
        self._required_keys = [str(k) for k in required_keys if str(k)]
        self._extract_fenced = bool(extract_fenced)

    def evaluate(self, text: str, *, context: dict[str, Any] | None = None) -> GuardrailVerdict:
        candidate = text.strip()
        parsed: Any = None
        parse_err: str | None = None
        try:
            parsed = json.loads(candidate)
        except Exception as exc:
            parse_err = str(exc)
            if self._extract_fenced:
                match = _FENCED_JSON_RE.search(text)
                if match:
                    try:
                        parsed = json.loads(match.group(1).strip())
                        parse_err = None
                    except Exception as inner_exc:
                        parse_err = str(inner_exc)
        if parse_err is not None:
            return GuardrailVerdict(
                evaluator=self.name,
                passed=False,
                severity="block",
                score=0.0,
                reason=f"invalid JSON output: {parse_err}",
                details={"errors": [parse_err]},
            )
        errors: list[str] = []
        if self._required_keys:
            if not isinstance(parsed, dict):
                errors.append("expected top-level JSON object for required_keys")
            else:
                for key in self._required_keys:
                    if key not in parsed:
                        errors.append(f"$.{key}: missing required key")
        if self._schema:
            errors.extend(_check_json_value(parsed, self._schema))
        passed = not errors
        return GuardrailVerdict(
            evaluator=self.name,
            passed=passed,
            severity="info" if passed else "block",
            score=1.0 if passed else 0.0,
            reason="JSON schema valid" if passed else "; ".join(errors[:5]),
            details={"errors": errors},
        )


_PLACEHOLDER_RE = re.compile(r"\b(?:TODO|FIXME|TBD|PLACEHOLDER)\b")


class RubricJudgeGuardrail:
    """Weighted rubric + pluggable LLM-as-judge scorer."""

    name = "rubric_judge"

    def __init__(
        self,
        *,
        rubric: Sequence[dict[str, Any]] | None = None,
        min_score: float = 0.6,
        judge_fn: Callable[..., Any] | None = None,
    ) -> None:
        self._rubric = [dict(item) for item in (rubric or ()) if isinstance(item, dict)]
        self._min_score = max(0.0, min(1.0, float(min_score)))
        self._judge_fn = judge_fn

    def _score_builtin(self, text: str) -> tuple[float, str, dict[str, Any]]:
        stripped = text.strip()
        if not stripped:
            return 0.0, "empty output", {"criteria": []}
        if not self._rubric:
            penalties = 0.25 if _PLACEHOLDER_RE.search(stripped) else 0.0
            length_score = min(1.0, len(stripped) / 40.0)
            score = round(max(0.0, min(1.0, length_score - penalties)), 4)
            return (
                score,
                f"heuristic quality score {score:.2f} (threshold {self._min_score:.2f})",
                {"criteria": [], "placeholder_penalty": penalties},
            )
        total_weight = 0.0
        weighted_sum = 0.0
        breakdown: list[dict[str, Any]] = []
        lower_text = stripped.lower()
        for item in self._rubric:
            weight = max(0.01, float(item.get("weight", 1.0)))
            crit_score = 1.0
            kws = [str(k).lower() for k in (item.get("keywords") or ()) if str(k)]
            if kws:
                hits = sum(1 for k in kws if k in lower_text)
                crit_score *= hits / len(kws)
            forbid = [str(k).lower() for k in (item.get("forbidden_keywords") or ()) if str(k)]
            if forbid and any(k in lower_text for k in forbid):
                crit_score = 0.0
            min_chars = item.get("min_chars")
            if isinstance(min_chars, int) and min_chars > 0 and len(stripped) < min_chars:
                crit_score *= len(stripped) / float(min_chars)
            weighted_sum += weight * crit_score
            total_weight += weight
            breakdown.append(
                {"name": str(item.get("name") or "criterion"), "score": round(crit_score, 4), "weight": weight}
            )
        score = round(weighted_sum / total_weight if total_weight > 0 else 1.0, 4)
        return (
            score,
            f"rubric score {score:.2f} (threshold {self._min_score:.2f})",
            {"criteria": breakdown},
        )

    def _normalize_judge_result(self, raw: Any) -> tuple[float, str, dict[str, Any]]:
        if isinstance(raw, dict):
            score = max(0.0, min(1.0, float(raw.get("score", 0.0))))
            reason = str(raw.get("reason") or f"judge score {score:.2f}")
            return score, reason, {k: v for k, v in raw.items() if k not in {"score", "reason"}}
        if isinstance(raw, tuple) and len(raw) >= 2:
            score = max(0.0, min(1.0, float(raw[0])))
            return score, str(raw[1]), {}
        score = max(0.0, min(1.0, float(raw)))
        return score, f"judge score {score:.2f}", {}

    def evaluate(self, text: str, *, context: dict[str, Any] | None = None) -> GuardrailVerdict:
        if self._judge_fn is not None:
            raw = self._judge_fn(text, rubric=self._rubric, context=context or {})
            if inspect.isawaitable(raw):
                raise TypeError("async judge_fn requires aevaluate()")
            score, reason, details = self._normalize_judge_result(raw)
        else:
            score, reason, details = self._score_builtin(text)
        passed = score >= self._min_score
        return GuardrailVerdict(
            evaluator=self.name,
            passed=passed,
            severity="info" if passed else "block",
            score=score,
            reason=reason,
            details=details,
        )

    async def aevaluate(self, text: str, *, context: dict[str, Any] | None = None) -> GuardrailVerdict:
        if self._judge_fn is not None:
            raw = self._judge_fn(text, rubric=self._rubric, context=context or {})
            if inspect.isawaitable(raw):
                raw = await raw
            score, reason, details = self._normalize_judge_result(raw)
            passed = score >= self._min_score
            return GuardrailVerdict(
                evaluator=self.name,
                passed=passed,
                severity="info" if passed else "block",
                score=score,
                reason=reason,
                details=details,
            )
        return await asyncio.to_thread(self.evaluate, text, context=context)


class GuardrailPipeline:
    """Runs composed production guardrails in ``enforce`` or ``shadow`` mode."""

    def __init__(self, *, judge_fn: Callable[..., Any] | None = None) -> None:
        self._lock = threading.RLock()
        self._judge_fn = judge_fn
        self._metrics: dict[str, dict[str, Any]] = {}

    def _record_metrics(self, workspace_id: str, report: GuardrailReport) -> None:
        with self._lock:
            bucket = self._metrics.setdefault(
                workspace_id,
                {
                    "total_evaluated": 0,
                    "passed_count": 0,
                    "blocked_count": 0,
                    "shadow_violations": 0,
                    "score_sum": 0.0,
                    "evaluator_failures": {},
                },
            )
            bucket["total_evaluated"] += 1
            if report.passed:
                bucket["passed_count"] += 1
            elif report.mode == "shadow":
                bucket["shadow_violations"] += 1
            if report.blocked:
                bucket["blocked_count"] += 1
            bucket["score_sum"] += report.overall_score
            for verdict in report.verdicts:
                if not verdict.passed:
                    failures = bucket["evaluator_failures"]
                    failures[verdict.evaluator] = int(failures.get(verdict.evaluator, 0)) + 1

    def summary(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        ws = str(workspace_id or "default").strip() or "default"
        with self._lock:
            raw = dict(self._metrics.get(ws) or {})
            total = int(raw.get("total_evaluated", 0))
            avg_score = round(float(raw.get("score_sum", 0.0)) / total, 4) if total > 0 else 1.0
            return {
                "workspace_id": ws,
                "total_evaluated": total,
                "passed_count": int(raw.get("passed_count", 0)),
                "blocked_count": int(raw.get("blocked_count", 0)),
                "shadow_violations": int(raw.get("shadow_violations", 0)),
                "avg_score": avg_score,
                "evaluator_failures": dict(raw.get("evaluator_failures") or {}),
            }

    def _build_rubric_evaluator(self, cfg: dict[str, Any]) -> RubricJudgeGuardrail:
        return RubricJudgeGuardrail(
            rubric=cfg.get("rubric") if isinstance(cfg.get("rubric"), Sequence) else None,
            min_score=float(cfg.get("min_rubric_score", 0.6)),
            judge_fn=self._judge_fn,
        )

    def _finalize(
        self,
        verdicts: list[GuardrailVerdict],
        *,
        mode: str,
        sanitized_text: str,
        trace_id: str | None,
        workspace_id: str,
    ) -> GuardrailReport:
        passed = all(v.passed for v in verdicts)
        has_blocking = any((not v.passed) and v.severity == "block" for v in verdicts)
        blocked = mode == "enforce" and has_blocking
        overall_score = round(sum(v.score for v in verdicts) / len(verdicts), 4) if verdicts else 1.0
        report = GuardrailReport(
            mode=mode,
            passed=passed,
            blocked=blocked,
            sanitized_text=sanitized_text,
            overall_score=overall_score,
            verdicts=verdicts,
            trace_id=trace_id,
            workspace_id=workspace_id,
            evaluated_at=time.time(),
        )
        self._record_metrics(workspace_id, report)
        return report

    def evaluate(
        self,
        text: str,
        *,
        mode: str = "enforce",
        rules: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        workspace_id: str | None = None,
        trace_id: str | None = None,
    ) -> GuardrailReport:
        clean_mode = str(mode or "enforce").strip().lower()
        if clean_mode not in {"enforce", "shadow"}:
            raise ValueError(f"unsupported guardrail mode: {mode!r}")
        ws = str(workspace_id or "default").strip() or "default"
        cfg = dict(rules or {})
        verdicts: list[GuardrailVerdict] = []
        sanitized = text

        if cfg.get("secret_leak", True):
            sec_mode = str(cfg.get("secret_mode") or "redact")
            verdict, sanitized = SecretLeakGuardrail(
                mode=sec_mode,
                block_on_match=bool(cfg.get("block_on_secret", True)),
            ).evaluate(sanitized, context=context)
            verdicts.append(verdict)

        deny_rx = cfg.get("deny_regex") or ()
        req_rx = cfg.get("require_regex") or ()
        if deny_rx or req_rx:
            verdicts.append(
                RegexGuardrail(deny_patterns=deny_rx, require_patterns=req_rx).evaluate(text, context=context)
            )

        if cfg.get("json_schema") or cfg.get("required_keys") or cfg.get("require_json"):
            verdicts.append(
                JsonSchemaGuardrail(
                    schema=cfg.get("json_schema") if isinstance(cfg.get("json_schema"), dict) else None,
                    required_keys=cfg.get("required_keys") or (),
                ).evaluate(text, context=context)
            )

        if cfg.get("rubric") is not None or cfg.get("enable_rubric", False):
            verdicts.append(self._build_rubric_evaluator(cfg).evaluate(text, context=context))

        return self._finalize(verdicts, mode=clean_mode, sanitized_text=sanitized, trace_id=trace_id, workspace_id=ws)

    async def aevaluate(
        self,
        text: str,
        *,
        mode: str = "enforce",
        rules: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        workspace_id: str | None = None,
        trace_id: str | None = None,
    ) -> GuardrailReport:
        clean_mode = str(mode or "enforce").strip().lower()
        if clean_mode not in {"enforce", "shadow"}:
            raise ValueError(f"unsupported guardrail mode: {mode!r}")
        ws = str(workspace_id or "default").strip() or "default"
        cfg = dict(rules or {})
        if self._judge_fn is None:
            return await asyncio.to_thread(
                self.evaluate,
                text,
                mode=clean_mode,
                rules=cfg,
                context=context,
                workspace_id=ws,
                trace_id=trace_id,
            )

        verdicts: list[GuardrailVerdict] = []
        sanitized = text
        if cfg.get("secret_leak", True):
            sec_mode = str(cfg.get("secret_mode") or "redact")
            verdict, sanitized = SecretLeakGuardrail(
                mode=sec_mode,
                block_on_match=bool(cfg.get("block_on_secret", True)),
            ).evaluate(sanitized, context=context)
            verdicts.append(verdict)
        deny_rx = cfg.get("deny_regex") or ()
        req_rx = cfg.get("require_regex") or ()
        if deny_rx or req_rx:
            verdicts.append(
                RegexGuardrail(deny_patterns=deny_rx, require_patterns=req_rx).evaluate(text, context=context)
            )
        if cfg.get("json_schema") or cfg.get("required_keys") or cfg.get("require_json"):
            verdicts.append(
                JsonSchemaGuardrail(
                    schema=cfg.get("json_schema") if isinstance(cfg.get("json_schema"), dict) else None,
                    required_keys=cfg.get("required_keys") or (),
                ).evaluate(text, context=context)
            )
        if cfg.get("rubric") is not None or cfg.get("enable_rubric", False):
            verdicts.append(await self._build_rubric_evaluator(cfg).aevaluate(text, context=context))
        return self._finalize(verdicts, mode=clean_mode, sanitized_text=sanitized, trace_id=trace_id, workspace_id=ws)


_PIPELINE_LOCK = threading.Lock()
_DEFAULT_PIPELINE: GuardrailPipeline | None = None


def get_guardrail_pipeline() -> GuardrailPipeline:
    """Return the process-wide GuardrailPipeline singleton."""
    global _DEFAULT_PIPELINE
    with _PIPELINE_LOCK:
        if _DEFAULT_PIPELINE is None:
            _DEFAULT_PIPELINE = GuardrailPipeline()
        return _DEFAULT_PIPELINE


def reset_guardrail_pipeline() -> None:
    """Reset the cached GuardrailPipeline singleton (for tests)."""
    global _DEFAULT_PIPELINE
    with _PIPELINE_LOCK:
        _DEFAULT_PIPELINE = None


__all__ = [
    "GuardrailPipeline",
    "GuardrailReport",
    "GuardrailVerdict",
    "JsonSchemaGuardrail",
    "RegexGuardrail",
    "RubricJudgeGuardrail",
    "SecretLeakGuardrail",
    "get_guardrail_pipeline",
    "reset_guardrail_pipeline",
]
