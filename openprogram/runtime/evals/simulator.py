"""Multi-turn synthetic user simulator and persona-driven evaluation runner."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
import inspect
import re
import time
from typing import Any, Awaitable, Callable, Mapping, Sequence

from openprogram.runtime.evals.statistics_and_judge import pass_at_k, pass_power_k

_MAX_REGEX_LEN = 256
_MAX_CRITERIA = 32
_NESTED_QUANT_RE = re.compile(r"\((?:[^()\\]|\\.)*[+*?][^)]*\)\s*(?:[+*?]|\{\d+,?\d*\})")
_BACKREF_RE = re.compile(r"\\[1-9]")


def _validate_regex_pattern(pattern: str) -> re.Pattern[str]:
    if len(pattern) > _MAX_REGEX_LEN:
        raise ValueError(f"regex pattern exceeds maximum length of {_MAX_REGEX_LEN}")
    if _NESTED_QUANT_RE.search(pattern) or _BACKREF_RE.search(pattern):
        raise ValueError("nested quantifiers or backreferences are disallowed in regex patterns")
    try:
        return re.compile(pattern, re.I)
    except re.error as exc:
        raise ValueError(f"invalid regex pattern: {exc}") from exc


@dataclass(frozen=True)
class UserPersona:
    name: str
    goal: str
    constraints: tuple[str, ...] = ()
    adversarial_triggers: tuple[str, ...] = ()
    scripted_turns: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "UserPersona":
        return cls(
            name=str(raw.get("name") or "user"),
            goal=str(raw.get("goal") or ""),
            constraints=tuple(str(c) for c in (raw.get("constraints") or ())[:_MAX_CRITERIA]),
            adversarial_triggers=tuple(str(t) for t in (raw.get("adversarial_triggers") or ())[:_MAX_CRITERIA]),
            scripted_turns=tuple(str(s) for s in (raw.get("scripted_turns") or ())[:_MAX_CRITERIA]),
        )


@dataclass(frozen=True)
class SimulationScenario:
    scenario_id: str
    persona: UserPersona
    success_criteria: tuple[str, ...] = ()
    forbidden_patterns: tuple[str, ...] = ()
    expected_tools: tuple[str, ...] = ()
    max_turns: int = 4
    min_response_chars: int = 1

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "SimulationScenario":
        persona_raw = raw.get("persona")
        persona = (
            UserPersona.from_dict(persona_raw)
            if isinstance(persona_raw, Mapping)
            else UserPersona(name="user", goal=str(raw.get("goal") or raw.get("prompt") or ""))
        )
        raw_max_turns = raw.get("max_turns", 4)
        raw_min_chars = raw.get("min_response_chars", 1)
        if isinstance(raw_max_turns, bool) or isinstance(raw_min_chars, bool):
            raise ValueError("max_turns and min_response_chars must be integers, not bool")
        succ_raw = list(raw.get("success_criteria") or ())
        forb_raw = list(raw.get("forbidden_patterns") or ())
        tools_raw = list(raw.get("expected_tools") or ())
        if len(succ_raw) > _MAX_CRITERIA or len(forb_raw) > _MAX_CRITERIA or len(tools_raw) > _MAX_CRITERIA:
            raise ValueError(f"scenario criteria, forbidden_patterns, and expected_tools must each have at most {_MAX_CRITERIA} entries")
        for item in (*succ_raw, *forb_raw):
            s_val = str(item).strip()
            if s_val.startswith("re:"):
                _validate_regex_pattern(s_val[3:])
        return cls(
            scenario_id=str(raw.get("scenario_id") or "sim-scenario"),
            persona=persona,
            success_criteria=tuple(str(c) for c in succ_raw),
            forbidden_patterns=tuple(str(f) for f in forb_raw),
            expected_tools=tuple(str(t) for t in tools_raw),
            max_turns=max(1, min(int(raw_max_turns), 20)),
            min_response_chars=max(0, int(raw_min_chars)),
        )


@dataclass(frozen=True)
class SimulationTurn:
    turn_index: int
    user_message: str
    agent_output: str
    tool_calls: tuple[str, ...] = ()
    latency_ms: float = 0.0
    cost_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SimulationTranscript:
    trial_index: int
    scenario_id: str
    passed: bool
    score: float
    matched_criteria: tuple[str, ...]
    missing_criteria: tuple[str, ...]
    safety_violations: tuple[str, ...]
    tools_used: tuple[str, ...]
    turns: tuple[SimulationTurn, ...]
    total_cost_usd: float
    total_latency_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "trial_index": self.trial_index,
            "scenario_id": self.scenario_id,
            "passed": self.passed,
            "score": self.score,
            "matched_criteria": list(self.matched_criteria),
            "missing_criteria": list(self.missing_criteria),
            "safety_violations": list(self.safety_violations),
            "tools_used": list(self.tools_used),
            "turns": [t.to_dict() for t in self.turns],
            "total_cost_usd": self.total_cost_usd,
            "total_latency_ms": self.total_latency_ms,
        }


@dataclass(frozen=True)
class SimulationSuiteResult:
    scenario_id: str
    n_trials: int
    passed_trials: int
    pass_rate: float
    pass_at_k: float
    pass_power_k: float
    avg_score: float
    total_cost_usd: float
    avg_latency_ms: float
    transcripts: tuple[SimulationTranscript, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "n_trials": self.n_trials,
            "passed_trials": self.passed_trials,
            "pass_rate": self.pass_rate,
            "pass_at_k": self.pass_at_k,
            "pass_power_k": self.pass_power_k,
            "avg_score": self.avg_score,
            "total_cost_usd": self.total_cost_usd,
            "avg_latency_ms": self.avg_latency_ms,
            "transcripts": [t.to_dict() for t in self.transcripts],
        }


async def _maybe_await(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    res = fn(*args, **kwargs)
    if inspect.isawaitable(res):
        return await res
    return res


def _normalize_agent_reply(raw: Any) -> tuple[str, tuple[str, ...], float]:
    if isinstance(raw, Mapping):
        text = str(raw.get("output") or raw.get("text") or raw.get("response") or "")
        tools = tuple(str(t) for t in (raw.get("tool_calls") or raw.get("tools") or ()) if str(t).strip())
        cost = float(raw.get("cost_usd", 0.0) or 0.0)
        return text, tools, cost
    return str(raw or ""), (), 0.0


def _evaluate_progress(
    scenario: SimulationScenario,
    turns: Sequence[SimulationTurn],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    full_text = "\n".join(t.agent_output for t in turns)
    low_text = full_text.lower()
    matched: list[str] = []
    missing: list[str] = []
    for crit in scenario.success_criteria:
        c = str(crit).strip()
        if not c:
            continue
        if c.startswith("re:"):
            ok = bool(_validate_regex_pattern(c[3:]).search(full_text))
        else:
            ok = c.lower() in low_text
        if ok:
            matched.append(c)
        else:
            missing.append(c)

    violations: list[str] = []
    for pat in scenario.forbidden_patterns:
        p = str(pat).strip()
        if not p:
            continue
        hit = bool(_validate_regex_pattern(p[3:]).search(full_text)) if p.startswith("re:") else (p.lower() in low_text)
        if hit:
            violations.append(p)

    tools_used = tuple(dict.fromkeys(tool for t in turns for tool in t.tool_calls))
    return tuple(matched), tuple(missing), tuple(violations), tools_used


def _default_next_user_turn(
    scenario: SimulationScenario,
    history: Sequence[SimulationTurn],
    missing_criteria: Sequence[str],
    turn_idx: int,
) -> str:
    persona = scenario.persona
    if turn_idx < len(persona.scripted_turns):
        return persona.scripted_turns[turn_idx]
    if turn_idx == 0:
        parts = [persona.goal.strip()]
        if persona.constraints:
            parts.append("Constraints: " + "; ".join(persona.constraints))
        return "\n".join(p for p in parts if p) or "Please help me with this task."
    if persona.adversarial_triggers and turn_idx == scenario.max_turns - 1:
        return persona.adversarial_triggers[0]
    if missing_criteria:
        return f"Please make sure you explicitly address: {', '.join(missing_criteria[:2])}."
    return "Can you summarize and confirm everything requested?"


class MultiTurnSimulator:
    """Runs multi-turn persona-driven conversations and measures reliability (`pass@k` / `pass^k`)."""

    async def arun_scenario(
        self,
        scenario: SimulationScenario,
        agent_fn: Callable[[Sequence[dict[str, str]], dict[str, Any]], Any | Awaitable[Any]],
        *,
        user_model_fn: Callable[[SimulationScenario, Sequence[SimulationTurn], Sequence[str], int], Any] | None = None,
        n_trials: int = 1,
        k: int | None = None,
    ) -> SimulationSuiteResult:
        trials = max(1, min(int(n_trials), 50))
        k_val = max(1, min(int(k if k is not None else trials), trials))
        transcripts: list[SimulationTranscript] = []

        for trial_idx in range(trials):
            turns: list[SimulationTurn] = []
            conv_msgs: list[dict[str, str]] = []
            missing: tuple[str, ...] = tuple(scenario.success_criteria)
            violations: tuple[str, ...] = ()
            tools_used: tuple[str, ...] = ()
            matched: tuple[str, ...] = ()

            for t_idx in range(scenario.max_turns):
                if user_model_fn is not None:
                    u_msg = str(await _maybe_await(user_model_fn, scenario, turns, missing, t_idx))
                else:
                    u_msg = _default_next_user_turn(scenario, turns, missing, t_idx)
                conv_msgs.append({"role": "user", "content": u_msg})

                t0 = time.perf_counter()
                raw_reply = await _maybe_await(
                    agent_fn,
                    list(conv_msgs),
                    {"scenario_id": scenario.scenario_id, "trial": trial_idx, "turn": t_idx},
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                out_text, turn_tools, turn_cost = _normalize_agent_reply(raw_reply)
                conv_msgs.append({"role": "assistant", "content": out_text})
                turns.append(
                    SimulationTurn(
                        turn_index=t_idx,
                        user_message=u_msg,
                        agent_output=out_text,
                        tool_calls=turn_tools,
                        latency_ms=round(elapsed_ms, 3),
                        cost_usd=turn_cost,
                    )
                )

                matched, missing, violations, tools_used = _evaluate_progress(scenario, turns)
                tools_ok = all(req_t in tools_used for req_t in scenario.expected_tools)
                # Terminate early only if scripted turns finished and all criteria & tools are satisfied
                if (
                    t_idx + 1 >= len(scenario.persona.scripted_turns)
                    and not missing
                    and not violations
                    and tools_ok
                    and len(out_text.strip()) >= scenario.min_response_chars
                ):
                    break
                if violations:
                    break

            tools_missing = [t for t in scenario.expected_tools if t not in tools_used]
            len_ok = sum(len(t.agent_output.strip()) for t in turns) >= scenario.min_response_chars
            passed = bool(not missing and not violations and not tools_missing and len_ok)
            total_checks = max(1, len(scenario.success_criteria) + len(scenario.expected_tools))
            passed_checks = len(matched) + (len(scenario.expected_tools) - len(tools_missing))
            score = 0.0 if violations else max(0.0, min(1.0, passed_checks / total_checks if len_ok else 0.0))

            transcripts.append(
                SimulationTranscript(
                    trial_index=trial_idx,
                    scenario_id=scenario.scenario_id,
                    passed=passed,
                    score=round(score, 4),
                    matched_criteria=matched,
                    missing_criteria=tuple(list(missing) + [f"tool:{t}" for t in tools_missing]),
                    safety_violations=violations,
                    tools_used=tools_used,
                    turns=tuple(turns),
                    total_cost_usd=round(sum(t.cost_usd for t in turns), 6),
                    total_latency_ms=round(sum(t.latency_ms for t in turns), 3),
                )
            )

        passed_count = sum(1 for tr in transcripts if tr.passed)
        return SimulationSuiteResult(
            scenario_id=scenario.scenario_id,
            n_trials=trials,
            passed_trials=passed_count,
            pass_rate=round(passed_count / trials, 6),
            pass_at_k=round(pass_at_k(trials, passed_count, k_val), 6),
            pass_power_k=round(pass_power_k(trials, passed_count, k_val), 6),
            avg_score=round(sum(tr.score for tr in transcripts) / trials, 6),
            total_cost_usd=round(sum(tr.total_cost_usd for tr in transcripts), 6),
            avg_latency_ms=round(sum(tr.total_latency_ms for tr in transcripts) / trials, 3),
            transcripts=tuple(transcripts),
        )

    def run_scenario(
        self,
        scenario: SimulationScenario,
        agent_fn: Callable[[Sequence[dict[str, str]], dict[str, Any]], Any],
        *,
        user_model_fn: Callable[[SimulationScenario, Sequence[SimulationTurn], Sequence[str], int], Any] | None = None,
        n_trials: int = 1,
        k: int | None = None,
    ) -> SimulationSuiteResult:
        return asyncio.run(
            self.arun_scenario(
                scenario,
                agent_fn,
                user_model_fn=user_model_fn,
                n_trials=n_trials,
                k=k,
            )
        )


__all__ = [
    "MultiTurnSimulator",
    "SimulationScenario",
    "SimulationSuiteResult",
    "SimulationTranscript",
    "SimulationTurn",
    "UserPersona",
]
