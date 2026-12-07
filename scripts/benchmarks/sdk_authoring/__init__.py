"""SDK Authoring Benchmark — evaluate whether an Agent can author OpenProgram SDK software from docs alone."""
from __future__ import annotations

from scripts.benchmarks.sdk_authoring.models import (
    ALLOWED_DOC_PATTERNS,
    FAILURE_CATEGORIES,
    BenchmarkReport,
    GradeResult,
    SourceLeak,
    TaskResult,
    TaskSpec,
    classify_failure,
    detect_source_leaks,
    parse_tool_log_events,
)

__all__ = [
    "ALLOWED_DOC_PATTERNS",
    "FAILURE_CATEGORIES",
    "BenchmarkReport",
    "GradeResult",
    "SourceLeak",
    "TaskResult",
    "TaskSpec",
    "classify_failure",
    "detect_source_leaks",
    "parse_tool_log_events",
]
