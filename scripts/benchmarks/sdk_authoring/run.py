"""Runner for the OpenProgram SDK Authoring Benchmark."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Sequence

from scripts.benchmarks.sdk_authoring.models import (
    ALLOWED_DOC_PATTERNS,
    BenchmarkReport,
    GradeResult,
    SourceLeak,
    TaskResult,
    TaskSpec,
    classify_failure,
    detect_source_leaks,
    parse_tool_log_events,
)
from scripts.benchmarks.sdk_authoring.tasks import TASK_SPECS

REPO_ROOT = Path(__file__).resolve().parents[3]
BENCHMARK_ROOT = Path(__file__).resolve().parent
DEFAULT_OUTPUT_DIR = BENCHMARK_ROOT / "results"


def select_tasks(
    filters: Sequence[str] | None = None,
    specs: Sequence[TaskSpec] = TASK_SPECS,
) -> list[TaskSpec]:
    """Select tasks matching comma-separated or repeated id/prefix filters."""
    if not filters:
        return list(specs)
    tokens: list[str] = []
    for raw in filters:
        for part in str(raw).split(","):
            cleaned = part.strip()
            if cleaned:
                tokens.append(cleaned)
    if not tokens:
        return list(specs)

    selected: list[TaskSpec] = []
    seen: set[str] = set()
    for token in tokens:
        matched = [
            spec
            for spec in specs
            if spec.task_id == token or spec.task_id.startswith(token)
        ]
        if not matched:
            available = ", ".join(s.task_id for s in specs)
            raise ValueError(f"Unknown task filter {token!r}; available tasks: {available}")
        for spec in matched:
            if spec.task_id not in seen:
                seen.add(spec.task_id)
                selected.append(spec)
    return selected


def build_live_prompt(
    spec: TaskSpec,
    workspace_dir: Path,
    *,
    repo_root: Path = REPO_ROOT,
) -> str:
    """Build the doc-only authoring prompt for ``--mode live``."""
    assert spec.task_dir is not None
    task_md = (spec.task_dir / "task.md").read_text(encoding="utf-8").strip()
    allowed_docs = "\n".join(f"- {repo_root / pattern}" for pattern in ALLOWED_DOC_PATTERNS)
    return (
        f"You are completing an SDK authoring benchmark task in `{workspace_dir}`.\n\n"
        "## Strict Isolation Rules (Audited)\n"
        f"- Write all solution files inside the current workspace directory: `{workspace_dir}`.\n"
        "- Read ONLY the allowed SDK documentation files below (plus files you create in the workspace):\n"
        f"{allowed_docs}\n"
        f"- Do NOT read, search, grep, glob, list, or inspect `{repo_root / 'openprogram'}/`, "
        f"`{repo_root / 'tests'}/`, `{repo_root / 'examples'}/`, `{repo_root / 'scripts'}/`, "
        "or installed `site-packages/openprogram` source files. Any access to `openprogram/` "
        "will be flagged as `source_leak` and fail the benchmark.\n"
        "- Do NOT use `inspect.getsource`, `inspect.getfile`, or shell commands (`cat`, `rg`, `grep`, "
        "`find`, `ls`) against `openprogram/`.\n"
        "- You may run your own workspace scripts with Python/pytest to verify your solution.\n\n"
        "## Task Specification\n"
        f"{task_md}\n"
    )


def _load_grader(spec: TaskSpec) -> Callable[..., GradeResult]:
    assert spec.task_dir is not None
    check_path = spec.task_dir / "check.py"
    mod_name = f"_sdk_bench_check_{spec.task_id}"
    sys.modules.pop(mod_name, None)
    loader_spec = importlib.util.spec_from_file_location(mod_name, str(check_path))
    if loader_spec is None or loader_spec.loader is None:
        raise ImportError(f"Could not load grader at {check_path}")
    module = importlib.util.module_from_spec(loader_spec)
    loader_spec.loader.exec_module(module)
    grade_fn = getattr(module, "grade", None)
    if not callable(grade_fn):
        raise AttributeError(f"{check_path} does not define grade(workspace, *, live=False)")
    return grade_fn


def grade_task_workspace(
    spec: TaskSpec,
    workspace_dir: Path,
    *,
    live_grade: bool = False,
) -> GradeResult:
    """Invoke a task's ``check.py`` grader and catch unexpected grader crashes."""
    try:
        grade_fn = _load_grader(spec)
        return grade_fn(workspace_dir, live=live_grade)
    except Exception as exc:  # noqa: BLE001 - isolated grader crash becomes grader_failed
        return GradeResult(
            passed=False,
            category="grader_failed",
            message=f"Grader crashed ({type(exc).__name__}): {exc}",
        )


def _copy_reference_to_workspace(spec: TaskSpec, dest_dir: Path) -> None:
    assert spec.task_dir is not None
    ref_dir = spec.task_dir / "reference"
    if not ref_dir.is_dir():
        raise FileNotFoundError(f"Reference fixture missing for {spec.task_id}: {ref_dir}")
    for src in ref_dir.rglob("*"):
        rel = src.relative_to(ref_dir)
        target = dest_dir / rel
        if src.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)


def _run_live_via_print(
    *,
    prompt: str,
    workspace_dir: Path,
    log_dir: Path,
    timeout_s: int,
    model: str | None,
    profile: str | None,
) -> dict[str, Any]:
    """Run ``openprogram --print`` in ``workspace_dir`` and capture usage + tool logs."""
    usage_file = log_dir / "usage.json"
    transcript_file = log_dir / "transcript.jsonl"
    cmd = [
        sys.executable,
        "-m",
        "openprogram",
        "--print=-",
        "--standalone",
        "--no-project-binding",
        "--no-web",
        "--output-format",
        "stream-json",
        "--permission-mode",
        "bypass",
        "--usage-file",
        str(usage_file),
        "--transcript-file",
        str(transcript_file),
    ]
    if profile:
        cmd.extend(["--profile", profile])
    if model:
        cmd.extend(["--model", model])

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)

    timed_out = False
    stdout_text = ""
    stderr_text = ""
    returncode = 0
    try:
        done = subprocess.run(
            cmd,
            input=prompt,
            cwd=str(workspace_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout_s,
        )
        stdout_text = done.stdout or ""
        stderr_text = done.stderr or ""
        returncode = done.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout_text = (
            exc.stdout.decode("utf-8", errors="replace")
            if isinstance(exc.stdout, (bytes, bytearray))
            else (exc.stdout or "")
        )
        stderr_text = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, (bytes, bytearray))
            else (exc.stderr or "")
        )
        returncode = 124

    events: list[dict[str, Any]] = []
    if transcript_file.is_file():
        events.extend(parse_tool_log_events(transcript_file.read_text(encoding="utf-8")))
    if not events and stdout_text:
        events.extend(parse_tool_log_events(stdout_text))

    usage: dict[str, Any] = {}
    if usage_file.is_file():
        try:
            parsed = json.loads(usage_file.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                usage = parsed
        except json.JSONDecodeError:
            usage = {}

    if stdout_text:
        (log_dir / "stdout.jsonl").write_text(stdout_text, encoding="utf-8")
    if stderr_text:
        (log_dir / "stderr.log").write_text(stderr_text, encoding="utf-8")

    return {
        "timed_out": timed_out,
        "returncode": returncode,
        "stderr": stderr_text,
        "events": events,
        "usage": usage,
    }


def _run_live_via_worker(
    *,
    prompt: str,
    workspace_dir: Path,
    base_url: str,
    timeout_s: int,
    model: str | None,
) -> dict[str, Any]:
    """Run one turn against a running OpenProgram Worker via ``openprogram.interfaces.sdk``."""
    from openprogram.interfaces.sdk import OpenProgram, ToolCall, UsageUpdate

    events: list[Any] = []
    usage: dict[str, Any] = {}
    timed_out = False
    stderr_text = ""
    returncode = 0

    try:
        with OpenProgram(url=base_url) as client:
            session = client.session(project_path=str(workspace_dir))
            turn = session.start(prompt, model=model)
            deadline = time.monotonic() + timeout_s
            for event in turn:
                if time.monotonic() > deadline:
                    timed_out = True
                    turn.cancel()
                    break
                if isinstance(event, ToolCall):
                    events.append(event)
                elif isinstance(event, UsageUpdate):
                    usage = {
                        "input_tokens": event.usage.input_tokens,
                        "output_tokens": event.usage.output_tokens,
                        "cached_input_tokens": event.usage.cache_read_tokens,
                    }
            result = turn.result()
            if result.usage is not None:
                usage = {
                    "input_tokens": result.usage.input_tokens,
                    "output_tokens": result.usage.output_tokens,
                    "cached_input_tokens": result.usage.cache_read_tokens,
                }
            if not events and result.tool_calls:
                events.extend(result.tool_calls)
    except TimeoutError:
        timed_out = True
        returncode = 124
    except Exception as exc:  # noqa: BLE001 - capture live worker error cleanly
        stderr_text = f"{type(exc).__name__}: {exc}"
        returncode = 1

    return {
        "timed_out": timed_out,
        "returncode": returncode,
        "stderr": stderr_text,
        "events": events,
        "usage": usage,
    }


def _resolve_task_workspace(
    spec: TaskSpec,
    *,
    mode: str,
    workspace_dir: Path | None,
    single_task: bool,
    run_workspaces_dir: Path,
) -> Path:
    if workspace_dir is not None:
        candidate = workspace_dir / spec.task_id
        if candidate.is_dir():
            return candidate
        if single_task:
            if mode == "live":
                workspace_dir.mkdir(parents=True, exist_ok=True)
            return workspace_dir
        if mode == "live":
            candidate.mkdir(parents=True, exist_ok=True)
        return candidate

    task_ws = run_workspaces_dir / spec.task_id
    task_ws.mkdir(parents=True, exist_ok=True)
    if mode == "offline":
        _copy_reference_to_workspace(spec, task_ws)
    return task_ws


def run_benchmark(
    *,
    tasks: Sequence[str] | None = None,
    mode: str = "offline",
    workspace_dir: Path | None = None,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    timeout: int | None = None,
    base_url: str | None = None,
    model: str | None = None,
    profile: str | None = None,
    attempts: int = 1,
    write_baseline: bool = False,
    live_driver: Callable[..., dict[str, Any]] | None = None,
    grader_fn: Callable[..., GradeResult] | None = None,
) -> BenchmarkReport:
    """Execute the SDK Authoring Benchmark and write JSON + Markdown reports."""
    if mode not in {"offline", "live"}:
        raise ValueError(f"Unsupported mode {mode!r}; expected 'offline' or 'live'")
    if attempts < 1:
        raise ValueError("attempts must be >= 1")

    selected = select_tasks(tasks)
    timeout_s = timeout if timeout is not None else (300 if mode == "live" else 60)
    now = datetime.now(timezone.utc)
    run_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}_{mode}"
    output_dir.mkdir(parents=True, exist_ok=True)
    grade_impl = grader_fn or grade_task_workspace

    results: list[TaskResult] = []
    resolved_model: str | None = model
    with tempfile.TemporaryDirectory() as tmp_ws_root:
        tmp_root = Path(tmp_ws_root)
        single_task = len(selected) == 1

        for spec in selected:
            task_ws = _resolve_task_workspace(
                spec,
                mode=mode,
                workspace_dir=workspace_dir,
                single_task=single_task,
                run_workspaces_dir=tmp_root / "workspaces",
            )
            start_t = time.monotonic()

            if mode == "offline":
                grade_res = grade_impl(spec, task_ws, live_grade=False)
                duration_s = time.monotonic() - start_t
                category = classify_failure(
                    passed=grade_res.passed,
                    explicit_category=grade_res.category,
                    message=grade_res.message,
                )
                results.append(
                    TaskResult(
                        task_id=spec.task_id,
                        title=spec.title,
                        optional=spec.optional,
                        passed=grade_res.passed and category == "passed",
                        category=category,
                        message=grade_res.message,
                        attempts=1,
                        duration_s=duration_s,
                        details=dict(grade_res.details),
                    )
                )
                continue

            # Live mode: invoke dev Agent up to `attempts` times and audit tool logs.
            total_in = 0
            total_out = 0
            total_cached = 0
            total_cost: float | None = 0.0
            final_grade = GradeResult(
                passed=False,
                category="runtime_error",
                message="Live authoring did not run",
            )
            all_leaks: list[SourceLeak] = []
            timed_out = False
            attempts_used = 0
            last_log_dir: Path | None = None
            prompt = build_live_prompt(spec, task_ws)

            for attempt_idx in range(1, attempts + 1):
                attempts_used = attempt_idx
                log_dir = output_dir / "logs" / run_id / spec.task_id / f"attempt_{attempt_idx}"
                log_dir.mkdir(parents=True, exist_ok=True)
                last_log_dir = log_dir
                if live_driver is not None:
                    driver_out = live_driver(
                        spec=spec,
                        prompt=prompt,
                        workspace_dir=task_ws,
                        log_dir=log_dir,
                        timeout_s=timeout_s,
                        base_url=base_url,
                        model=model,
                        profile=profile,
                    )
                elif base_url:
                    driver_out = _run_live_via_worker(
                        prompt=prompt,
                        workspace_dir=task_ws,
                        base_url=base_url,
                        timeout_s=timeout_s,
                        model=model,
                    )
                else:
                    driver_out = _run_live_via_print(
                        prompt=prompt,
                        workspace_dir=task_ws,
                        log_dir=log_dir,
                        timeout_s=timeout_s,
                        model=model,
                        profile=profile,
                    )

                usage = driver_out.get("usage") or {}
                if resolved_model is None and usage.get("model"):
                    resolved_model = str(usage["model"])
                total_in += int(usage.get("input_tokens") or 0)
                total_out += int(usage.get("output_tokens") or 0)
                total_cached += int(usage.get("cached_input_tokens") or 0)
                if usage.get("cost_usd") is None:
                    total_cost = None if total_in or total_out else total_cost
                elif total_cost is not None:
                    total_cost += float(usage["cost_usd"])

                leaks = detect_source_leaks(
                    driver_out.get("events") or [],
                    workspace_dir=task_ws,
                    repo_root=REPO_ROOT,
                )
                if leaks:
                    all_leaks.extend(leaks)
                    final_grade = GradeResult(
                        passed=False,
                        category="source_leak",
                        message=f"Detected {len(leaks)} forbidden source read(s) under openprogram/",
                    )
                    break

                if driver_out.get("timed_out"):
                    timed_out = True
                    final_grade = GradeResult(
                        passed=False,
                        category="timeout",
                        message=f"Live dev agent timed out after {timeout_s}s",
                    )
                    break

                # Note: grading in live authoring mode still defaults to deterministic
                # offline check.py (fake model) so grading itself stays $0 & reproducible!
                final_grade = grade_impl(spec, task_ws, live_grade=False)
                if final_grade.passed:
                    break
                if driver_out.get("returncode", 0) != 0 and driver_out.get("stderr"):
                    final_grade = GradeResult(
                        passed=final_grade.passed,
                        category=final_grade.category,
                        message=f"{final_grade.message} (agent stderr: {driver_out['stderr'][:200]})",
                        details=final_grade.details,
                    )

            duration_s = time.monotonic() - start_t
            category = classify_failure(
                passed=final_grade.passed,
                explicit_category=final_grade.category,
                message=final_grade.message,
                timed_out=timed_out,
                source_leaks=all_leaks,
            )
            task_details = dict(final_grade.details)
            if last_log_dir is not None:
                task_details["log_dir"] = str(last_log_dir)
            results.append(
                TaskResult(
                    task_id=spec.task_id,
                    title=spec.title,
                    optional=spec.optional,
                    passed=final_grade.passed and category == "passed",
                    category=category,
                    message=final_grade.message,
                    attempts=attempts_used,
                    duration_s=duration_s,
                    input_tokens=total_in,
                    output_tokens=total_out,
                    cached_input_tokens=total_cached,
                    total_tokens=total_in + total_out,
                    cost_usd=round(total_cost, 6) if total_cost is not None else None,
                    source_leaks=all_leaks,
                    details=task_details,
                )
            )

    required_results = [r for r in results if not r.optional]
    eval_scope = (
        "offline_reference_harness_verification"
        if mode == "offline" and workspace_dir is None
        else ("offline_workspace_grading" if mode == "offline" else "live_agent_evaluation")
    )
    notes = (
        "Offline harness verification using deterministic fake-model grading ($0 API cost). "
        "Does not represent live LLM authoring accuracy."
        if mode == "offline"
        else "Live dev-agent evaluation with doc-only prompt enforcement and tool-log source_leak audit."
    )
    report = BenchmarkReport(
        run_id=run_id,
        mode=mode,
        evaluation_scope=eval_scope,
        created_at=now.isoformat(timespec="seconds"),
        model=resolved_model if mode == "live" else "fake-offline",
        total_tasks=len(results),
        required_tasks=len(required_results),
        required_passed=sum(1 for r in required_results if r.passed),
        passed_tasks=sum(1 for r in results if r.passed),
        results=results,
        notes=notes,
    )
    write_report_files(report, output_dir, write_baseline=write_baseline)
    return report


def render_markdown_report(report: BenchmarkReport) -> str:
    """Render a concise 1-page Markdown summary of ``report``."""
    lines = [
        "# SDK Authoring Benchmark Report",
        "",
        f"- **Run ID**: `{report.run_id}`",
        f"- **Mode**: `{report.mode}` (`{report.evaluation_scope}`)",
        f"- **Model**: `{report.model or 'default'}`",
        f"- **Timestamp (UTC)**: {report.created_at}",
        f"- **Required Tasks Passed**: {report.required_passed}/{report.required_tasks}",
        f"- **All Tasks Passed (incl. optional)**: {report.passed_tasks}/{report.total_tasks}",
        "",
        f"> {report.notes}",
        "",
        "| Task | Optional | Result | Category | Attempts | Duration (s) | Tokens | Notes |",
        "| --- | --- | --- | --- | ---: | ---: | ---: | --- |",
    ]
    for r in report.results:
        status = "PASS" if r.passed else "FAIL"
        opt = "yes" if r.optional else "no"
        msg = r.message.replace("\n", " ").replace("|", "\\|")
        if len(msg) > 85:
            msg = msg[:82] + "..."
        lines.append(
            f"| `{r.task_id}` | {opt} | {status} | `{r.category}` | "
            f"{r.attempts} | {r.duration_s:.2f} | {r.total_tokens} | {msg} |"
        )

    counts = Counter(r.category for r in report.results)
    breakdown = ", ".join(f"`{cat}`: {cnt}" for cat, cnt in sorted(counts.items()))
    lines.extend([
        "",
        f"**Category Breakdown**: {breakdown}",
        "",
    ])
    return "\n".join(lines)


def write_report_files(
    report: BenchmarkReport,
    output_dir: Path,
    *,
    write_baseline: bool = False,
) -> tuple[Path, Path]:
    """Persist timestamped, ``latest``, and optional ``baseline_offline`` report files."""
    output_dir.mkdir(parents=True, exist_ok=True)
    payload_json = json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n"
    payload_md = render_markdown_report(report)

    json_path = output_dir / f"{report.run_id}.json"
    md_path = output_dir / f"{report.run_id}.md"
    json_path.write_text(payload_json, encoding="utf-8")
    md_path.write_text(payload_md, encoding="utf-8")

    (output_dir / "latest.json").write_text(payload_json, encoding="utf-8")
    (output_dir / "latest.md").write_text(payload_md, encoding="utf-8")

    if write_baseline and report.mode == "offline":
        (output_dir / "baseline_offline.json").write_text(payload_json, encoding="utf-8")
        (output_dir / "baseline_offline.md").write_text(payload_md, encoding="utf-8")

    return json_path, md_path


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the OpenProgram SDK Authoring Benchmark."
    )
    parser.add_argument(
        "--tasks",
        action="append",
        default=None,
        help="Task ID or prefix filter (comma-separated or repeatable, e.g. --tasks 01,04).",
    )
    parser.add_argument(
        "--mode",
        choices=("offline", "live"),
        default="offline",
        help="offline ($0 deterministic grader check) or live (real dev Agent run).",
    )
    parser.add_argument(
        "--workspace-dir",
        type=Path,
        default=None,
        help="Directory holding generated task subdirectories (or single task workspace).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Directory to write JSON and Markdown benchmark reports.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=None,
        help="Per-task timeout in seconds (default: 60 offline, 300 live).",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Optional Worker URL for --mode live (uses openprogram.interfaces.sdk.OpenProgram).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional model override for --mode live (e.g. anthropic/claude-sonnet-4-6).",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help="Optional OpenProgram profile name for --mode live (e.g. dev).",
    )
    parser.add_argument(
        "--attempts",
        type=int,
        default=1,
        help="Max authoring attempts per task in --mode live (default: 1).",
    )
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="Also write results/baseline_offline.{json,md} when running in offline mode.",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    report = run_benchmark(
        tasks=args.tasks,
        mode=args.mode,
        workspace_dir=args.workspace_dir,
        output_dir=args.output_dir,
        timeout=args.timeout,
        base_url=args.base_url,
        model=args.model,
        profile=args.profile,
        attempts=args.attempts,
        write_baseline=args.write_baseline,
    )
    print(render_markdown_report(report))
    return 0 if report.required_passed == report.required_tasks else 1


if __name__ == "__main__":
    raise SystemExit(main())
