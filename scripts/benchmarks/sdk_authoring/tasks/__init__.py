"""Benchmark task definitions and graders."""
from __future__ import annotations

from pathlib import Path

from scripts.benchmarks.sdk_authoring.models import TaskSpec

TASKS_DIR = Path(__file__).resolve().parent

TASK_SPECS: tuple[TaskSpec, ...] = (
    TaskSpec(
        task_id="01_cli_summary",
        title="CLI Structured JSON Summary",
        optional=False,
        task_dir=TASKS_DIR / "01_cli_summary",
        target_file="cli_summary.py",
    ),
    TaskSpec(
        task_id="02_callable_tools",
        title="Plain Callable Tools Agent",
        optional=False,
        task_dir=TASKS_DIR / "02_callable_tools",
        target_file="calc_agent.py",
    ),
    TaskSpec(
        task_id="03_streaming_cli",
        title="Streaming CLI with on_stream",
        optional=False,
        task_dir=TASKS_DIR / "03_streaming_cli",
        target_file="stream_cli.py",
    ),
    TaskSpec(
        task_id="04_software_as_tools",
        title="Software as Tools (App CLI + MCP)",
        optional=False,
        task_dir=TASKS_DIR / "04_software_as_tools",
        target_file="notes_app.py",
    ),
    TaskSpec(
        task_id="05_web_backend",
        title="Minimal Web Backend + HTML UI",
        optional=True,
        task_dir=TASKS_DIR / "05_web_backend",
        target_file="web_app.py",
    ),
)

__all__ = ["TASKS_DIR", "TASK_SPECS"]
