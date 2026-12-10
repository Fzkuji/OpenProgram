"""Data models for OpenProgram's built-in trajectory & counterfactual eval harness."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal


EvalAssertionKind = Literal[
    "exact_match",
    "contains",
    "json_schema",
    "no_tool_errors",
    "cost_under_usd",
    "latency_under_ms",
    "tool_used",
]


@dataclass(frozen=True)
class EvalAssertion:
    kind: str
    value: Any = None
    weight: float = 1.0


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    execution_id: str
    assertions: tuple[EvalAssertion, ...] = ()
    counterfactual: dict[str, Any] | None = None
    description: str = ""


@dataclass(frozen=True)
class EvalSuite:
    suite_id: str
    name: str
    cases: tuple[EvalCase, ...] = ()
    description: str = ""
    created_at: float = 0.0
    version: int = 1
    parent_version: int | None = None
    workspace_id: str = "default"


@dataclass(frozen=True)
class EvalAssertionResult:
    kind: str
    passed: bool
    score: float
    detail: str = ""


@dataclass(frozen=True)
class EvalCaseResult:
    case_id: str
    execution_id: str
    passed: bool
    score: float
    assertions: tuple[EvalAssertionResult, ...] = ()
    counterfactual_diff: dict[str, Any] | None = None


@dataclass(frozen=True)
class EvalRunReport:
    run_id: str
    suite_id: str
    total_cases: int
    passed_cases: int
    pass_rate: float
    mean_score: float
    cases: tuple[EvalCaseResult, ...] = ()
    created_at: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)
