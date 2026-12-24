"""Data structures, failure taxonomy, and source-leak detection for the SDK Authoring Benchmark."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path, PurePosixPath
import re
import tempfile
from typing import Any, Iterable, Mapping, Sequence

FAILURE_CATEGORIES: tuple[str, ...] = (
    "passed",
    "import_error",
    "api_misuse",
    "schema_error",
    "runtime_error",
    "timeout",
    "source_leak",
    "grader_failed",
)

ALLOWED_DOC_PATTERNS: tuple[str, ...] = (
    "README.md",
    "docs/capabilities/agentic-programming/*.html",
    "docs/reference/api/agent.html",
    "docs/reference/api/runtime.html",
    "docs/interfaces/sdk.html",
)

_FILE_TOOLS = frozenset({
    "read",
    "read_file",
    "view",
    "view_file",
    "open",
    "grep",
    "grep_search",
    "rg",
    "glob",
    "find",
    "find_files",
    "find_by_name",
    "list_dir",
    "ls",
    "cat",
    "head",
    "tail",
})

_SHELL_TOOLS = frozenset({
    "bash",
    "shell",
    "exec",
    "run_command",
    "terminal",
    "python",
})

_PATH_ARG_KEYS = (
    "file_path",
    "path",
    "paths",
    "target",
    "directory",
    "dir",
    "root",
    "SearchPath",
    "DirectoryPath",
    "AbsolutePath",
    "pattern",
)

_SHELL_ARG_KEYS = ("command", "cmd", "script", "code", "CommandLine")

# Matches path segments targeting the openprogram package source tree (e.g.
# "openprogram/...", "/repo/openprogram", "site-packages/openprogram/...") while
# NOT matching Python import statements like "from openprogram import Agent" or
# documentation paths like "docs/reference/api/agent.html".
_OPENPROGRAM_PATH_RE = re.compile(
    r"(?:^|[/\\])openprogram(?:[/\\]|$)",
    re.IGNORECASE,
)
_SHELL_OPENPROGRAM_PATH_RE = re.compile(
    r"""(?:^|[\s"'`=:(])(?:\.{0,2}[/\\]|[^\s"'`]*[/\\])openprogram(?:[/\\][^\s"'`]*|(?=\s|$|["'`]))|(?:^|[\s"'`=:(])openprogram[/\\][^\s"'`]*""",
    re.IGNORECASE,
)
_SHELL_BARE_OPENPROGRAM_CMD_RE = re.compile(
    r"""(?:^|[;&|\n][ \t]*)(?:cat|head|tail|ls|find|grep|rg|ag|fd|sed|awk|less|more)\b[^\n;|&]*[ \t]+openprogram(?=[ \t]|$|[;&|\n])""",
    re.IGNORECASE,
)
_INSPECT_OPENPROGRAM_RE = re.compile(
    r"inspect\.(?:getsource|getsourcefile|getfile|getsourcelines)\s*\(\s*openprogram\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TaskSpec:
    """Metadata describing one benchmark task."""

    task_id: str
    title: str
    optional: bool = False
    task_dir: Path | None = None
    target_file: str = ""


@dataclass(frozen=True)
class SourceLeak:
    """One detected read/search of forbidden ``openprogram/`` source files."""

    tool: str
    target: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {"tool": self.tool, "target": self.target, "reason": self.reason}


@dataclass
class GradeResult:
    """Result returned by a task's ``check.py`` grader."""

    passed: bool
    category: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.category not in FAILURE_CATEGORIES:
            raise ValueError(
                f"Invalid failure category {self.category!r}; expected one of {FAILURE_CATEGORIES}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "category": self.category,
            "message": self.message,
            "details": dict(self.details),
        }


@dataclass
class TaskResult:
    """Full recorded outcome for one task in a benchmark run."""

    task_id: str
    title: str
    optional: bool
    passed: bool
    category: str
    message: str
    attempts: int = 1
    duration_s: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None
    source_leaks: list[SourceLeak] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "optional": self.optional,
            "passed": self.passed,
            "category": self.category,
            "message": self.message,
            "attempts": self.attempts,
            "duration_s": round(self.duration_s, 3),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd": self.cost_usd,
            "source_leaks": [leak.to_dict() for leak in self.source_leaks],
            "details": dict(self.details),
        }


@dataclass
class BenchmarkReport:
    """Top-level report written as JSON and Markdown."""

    run_id: str
    mode: str
    evaluation_scope: str
    created_at: str
    total_tasks: int
    required_tasks: int
    required_passed: int
    passed_tasks: int
    results: list[TaskResult]
    model: str | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "mode": self.mode,
            "evaluation_scope": self.evaluation_scope,
            "created_at": self.created_at,
            "model": self.model,
            "total_tasks": self.total_tasks,
            "required_tasks": self.required_tasks,
            "required_passed": self.required_passed,
            "passed_tasks": self.passed_tasks,
            "notes": self.notes,
            "results": [asdict_item for asdict_item in (r.to_dict() for r in self.results)],
        }


def classify_failure(
    *,
    passed: bool = False,
    explicit_category: str | None = None,
    exc: BaseException | None = None,
    message: str = "",
    timed_out: bool = False,
    source_leaks: Sequence[SourceLeak] = (),
    grader_error: bool = False,
) -> str:
    """Classify a task outcome into the canonical failure taxonomy."""
    if timed_out:
        return "timeout"
    if source_leaks:
        return "source_leak"
    if grader_error:
        return "grader_failed"
    if passed:
        return "passed"
    if explicit_category in FAILURE_CATEGORIES and explicit_category != "passed":
        return explicit_category

    if exc is not None:
        if isinstance(exc, (ImportError, ModuleNotFoundError, SyntaxError, IndentationError)):
            return "import_error"
        if isinstance(exc, TimeoutError):
            return "timeout"
        if isinstance(exc, json.JSONDecodeError):
            return "schema_error"
        name = type(exc).__name__
        if "StructuredOutput" in name or "ValidationError" in name:
            return "schema_error"
        if isinstance(exc, (TypeError, AttributeError)):
            msg_lower = f"{exc} {message}".lower()
            if any(
                hint in msg_lower
                for hint in (
                    "openprogram",
                    "agent",
                    "context",
                    "jsonschemaoutput",
                    "response_format",
                    "on_stream",
                    "tools",
                    "app",
                    "unexpected keyword argument",
                    "has no attribute",
                )
            ):
                return "api_misuse"
        exc_msg = str(exc)
        if not message:
            message = exc_msg
        else:
            message = f"{message} {exc_msg}"

    lower = message.lower()
    if any(
        token in lower
        for token in (
            "modulenotfounderror",
            "importerror",
            "syntaxerror",
            "cannot import name",
            "missing target file",
            "no module named",
        )
    ):
        return "import_error"
    if any(
        token in lower
        for token in (
            "schema",
            "structuredoutput",
            "invalid json",
            "jsondecodeerror",
            "missing required key",
            "additionalproperties",
        )
    ):
        return "schema_error"
    if any(
        token in lower
        for token in (
            "api misuse",
            "api_misuse",
            "missing agent",
            "tools=",
            "on_stream",
            "response_format",
            "jsonschemaoutput",
            "searchhint",
            "serve-mcp",
            "did not receive",
            "not passed",
        )
    ):
        return "api_misuse"
    return "runtime_error"


def _is_installed_package_path(parts: tuple[str, ...]) -> bool:
    """Return True when ``parts`` points to an installed ``openprogram`` package."""
    return (
        ("site-packages" in parts or "dist-packages" in parts)
        and any("openprogram" in part.lower() for part in parts)
    )


def _is_under_docs_or_workspace(
    raw_target: str,
    *,
    workspace_dir: Path | None,
    repo_root: Path | None,
) -> bool:
    """Return True when ``raw_target`` resolves strictly to docs/ or a workspace file."""
    normalized = raw_target.replace("\\", "/").strip()
    if not normalized:
        return True

    parts = PurePosixPath(normalized).parts
    if _is_installed_package_path(parts):
        return False

    op_root = (repo_root / "openprogram").resolve() if repo_root is not None else None
    if workspace_dir is not None:
        ws_resolved = workspace_dir.resolve()
        candidate = Path(raw_target)
        try:
            resolved = (candidate if candidate.is_absolute() else (ws_resolved / candidate)).resolve()
            if op_root is not None and resolved.is_relative_to(op_root):
                return False
            if resolved.is_relative_to(ws_resolved):
                # Relative paths starting with "openprogram/..." only stay allowed
                # when that directory actually exists inside the workspace;
                # otherwise "cat openprogram/..." is assumed to target repo source.
                rel_parts = tuple(p for p in parts if p not in ("", "."))
                if (
                    not candidate.is_absolute()
                    and rel_parts
                    and rel_parts[0] == "openprogram"
                    and not (ws_resolved / candidate).exists()
                ):
                    return False
                return True
        except OSError:
            pass

    # Explicit docs/ paths without openprogram/ segments are allowed.
    if "openprogram" not in parts and (
        normalized.startswith("docs/")
        or "/docs/" in normalized
        or normalized == "README.md"
        or normalized.endswith("/README.md")
    ):
        return True

    return False


def _target_hits_openprogram(
    raw_target: str,
    *,
    workspace_dir: Path | None,
    repo_root: Path | None,
) -> bool:
    if not raw_target or not isinstance(raw_target, str):
        return False
    cleaned = raw_target.strip().strip("\"'")
    if not cleaned:
        return False
    if _is_under_docs_or_workspace(cleaned, workspace_dir=workspace_dir, repo_root=repo_root):
        return False

    posix = cleaned.replace("\\", "/")
    parts = PurePosixPath(posix).parts
    if _is_installed_package_path(parts):
        return True

    op_root = (repo_root / "openprogram").resolve() if repo_root is not None else None
    candidate = Path(cleaned)
    # A path without a drive is absolute too: Git Bash writes those on Windows.
    if candidate.is_absolute() or posix.startswith("/"):
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if op_root is not None and resolved.is_relative_to(op_root):
            return True
        if _is_installed_package_path(parts):
            return True
        # Author-created mock stubs under OS temp directories are allowed unless
        # they actually point inside ``repo_root / "openprogram"``. Other external
        # absolute ``openprogram/...`` paths (worktrees, alt copies, synthetic
        # ``/repo/openprogram/...`` in tests) remain flagged.
        temp_prefixes = ("/tmp", "/private/tmp", "/var/folders", Path(tempfile.gettempdir()).as_posix())
        resolved_temp_prefixes = tuple(Path(pref).resolve().as_posix() for pref in temp_prefixes)
        posix_resolved = resolved.as_posix()
        if any(
            posix == pref or posix.startswith(pref + "/")
            for pref in temp_prefixes
        ) or any(
            posix_resolved == pref or posix_resolved.startswith(pref + "/")
            for pref in resolved_temp_prefixes
        ):
            return False
        return bool(_OPENPROGRAM_PATH_RE.search(posix) and "openprogram" in parts)

    if workspace_dir is not None and op_root is not None:
        try:
            if (workspace_dir.resolve() / candidate).resolve().is_relative_to(op_root):
                return True
        except OSError:
            pass

    # Ignore shell variable/subshell fragments like "$(mktemp -d)/openprogram".
    if "$" in cleaned or ")" in parts[0:1]:
        return False

    rel_parts = tuple(p for p in parts if p not in ("", "."))
    if not rel_parts:
        return False
    if rel_parts[0] == "openprogram":
        return True
    if "openprogram" in rel_parts and repo_root is not None:
        try:
            if (repo_root.resolve() / candidate).resolve().is_relative_to(op_root):
                return True
        except OSError:
            pass
    return False


def _iter_strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for item in value:
            yield from _iter_strings(item)
    elif isinstance(value, Mapping):
        for v in value.values():
            yield from _iter_strings(v)


def _extract_tool_call(entry: Any) -> tuple[str, dict[str, Any]] | None:
    """Normalize a transcript row, stream-json event, or SDK ToolCall into ``(name, args)``."""
    if entry is None:
        return None
    if hasattr(entry, "name") and hasattr(entry, "arguments"):
        name = str(getattr(entry, "name") or "")
        args = getattr(entry, "arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"raw": args}
        return name, dict(args) if isinstance(args, Mapping) else {}

    if not isinstance(entry, Mapping):
        return None

    kind = entry.get("type")
    if kind == "tool_call":
        payload = entry.get("data") if isinstance(entry.get("data"), Mapping) else entry
        name = str(payload.get("name") or payload.get("tool") or "")
        args = payload.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"raw": args}
        return name, dict(args) if isinstance(args, Mapping) else {}

    if "name" in entry and "arguments" in entry and kind is None:
        name = str(entry.get("name") or "")
        args = entry.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"raw": args}
        return name, dict(args) if isinstance(args, Mapping) else {}

    return None


def parse_tool_log_events(text: str) -> list[dict[str, Any]]:
    """Parse JSONL lines from a ``--transcript-file`` or ``--output-format stream-json`` log."""
    events: list[dict[str, Any]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


def detect_source_leaks(
    events: Iterable[Any],
    *,
    workspace_dir: Path | None = None,
    repo_root: Path | None = None,
) -> list[SourceLeak]:
    """Scan tool-call logs for any read/search/inspection under ``openprogram/``."""
    leaks: list[SourceLeak] = []
    for entry in events:
        extracted = _extract_tool_call(entry)
        if extracted is None:
            continue
        tool_name, args = extracted
        tool_lower = tool_name.lower()

        if tool_lower in _FILE_TOOLS or any(k in args for k in _PATH_ARG_KEYS):
            for key in _PATH_ARG_KEYS:
                if key not in args:
                    continue
                for candidate in _iter_strings(args[key]):
                    if _target_hits_openprogram(
                        candidate, workspace_dir=workspace_dir, repo_root=repo_root
                    ):
                        leaks.append(
                            SourceLeak(
                                tool=tool_name,
                                target=candidate,
                                reason=f"{tool_name} accessed forbidden source path via {key}",
                            )
                        )

        if tool_lower in _SHELL_TOOLS or any(k in args for k in _SHELL_ARG_KEYS):
            for key in _SHELL_ARG_KEYS:
                if key not in args:
                    continue
                for cmd in _iter_strings(args[key]):
                    if _INSPECT_OPENPROGRAM_RE.search(cmd):
                        leaks.append(
                            SourceLeak(
                                tool=tool_name,
                                target=cmd[:160],
                                reason="shell command inspected openprogram module source via inspect",
                            )
                        )
                        continue
                    if _SHELL_BARE_OPENPROGRAM_CMD_RE.search(cmd):
                        leaks.append(
                            SourceLeak(
                                tool=tool_name,
                                target="openprogram",
                                reason="shell command targeted openprogram directory",
                            )
                        )
                        continue
                    for match in _SHELL_OPENPROGRAM_PATH_RE.finditer(cmd):
                        token = match.group(0).strip().strip("\"'`=:( ")
                        if _target_hits_openprogram(
                            token, workspace_dir=workspace_dir, repo_root=repo_root
                        ):
                            leaks.append(
                                SourceLeak(
                                    tool=tool_name,
                                    target=token,
                                    reason="shell command referenced openprogram/ source path",
                                )
                            )
                            break

    return leaks
