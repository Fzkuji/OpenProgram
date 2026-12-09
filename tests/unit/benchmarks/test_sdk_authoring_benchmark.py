"""Unit tests for the WP6 SDK Authoring Benchmark harness, graders, and runner."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import shutil
import sys

import pytest

from openprogram import StructuredOutputError
from scripts.benchmarks.sdk_authoring import run as bench_run
from scripts.benchmarks.sdk_authoring.models import (
    SourceLeak,
    classify_failure,
    detect_source_leaks,
    parse_tool_log_events,
)
from scripts.benchmarks.sdk_authoring.tasks import TASK_SPECS

TASKS_BY_ID = {spec.task_id: spec for spec in TASK_SPECS}


def _load_task_grade(task_id: str):
    spec = TASKS_BY_ID[task_id]
    assert spec.task_dir is not None
    check_path = spec.task_dir / "check.py"
    mod_name = f"_test_check_{task_id}"
    sys.modules.pop(mod_name, None)
    loader = importlib.util.spec_from_file_location(mod_name, str(check_path))
    assert loader is not None and loader.loader is not None
    mod = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(mod)
    return mod.grade


def _copy_ref(task_id: str, dest: Path) -> Path:
    spec = TASKS_BY_ID[task_id]
    assert spec.task_dir is not None
    ref = spec.task_dir / "reference"
    shutil.copytree(ref, dest, dirs_exist_ok=True)
    return dest


# ---------------------------------------------------------------------------
# 1. Failure classifier
# ---------------------------------------------------------------------------


def test_failure_classifier_covers_all_categories() -> None:
    assert classify_failure(passed=True) == "passed"
    assert classify_failure(exc=ModuleNotFoundError("No module named 'foo'")) == "import_error"
    assert classify_failure(exc=SyntaxError("invalid syntax")) == "import_error"
    assert classify_failure(message="Missing target file: cli_summary.py") == "import_error"
    assert (
        classify_failure(exc=TypeError("Agent.__init__() unexpected keyword argument 'bad'"))
        == "api_misuse"
    )
    assert classify_failure(message="Agent did not receive tools=[...]") == "api_misuse"
    assert classify_failure(exc=json.JSONDecodeError("bad", "x", 0)) == "schema_error"
    assert classify_failure(exc=StructuredOutputError("schema mismatch", code="validation_failed")) == "schema_error"
    assert classify_failure(exc=RuntimeError("boom")) == "runtime_error"
    assert classify_failure(passed=True, timed_out=True) == "timeout"
    assert (
        classify_failure(
            passed=True,
            source_leaks=[SourceLeak(tool="read", target="openprogram/__init__.py", reason="read")],
        )
        == "source_leak"
    )
    assert classify_failure(passed=False, grader_error=True) == "grader_failed"


# ---------------------------------------------------------------------------
# 2. Tool-log source_leak detector
# ---------------------------------------------------------------------------


def test_source_leak_detector_catches_openprogram_reads_and_allows_docs(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    (repo_root / "openprogram").mkdir(parents=True)
    (repo_root / "docs" / "reference" / "api").mkdir(parents=True)
    workspace = tmp_path / "work"
    workspace.mkdir()

    # Allowed tool logs: reading docs, README, and working inside workspace.
    allowed_jsonl = "\n".join([
        json.dumps({
            "schema_version": 1,
            "type": "tool_call",
            "data": {
                "name": "read",
                "arguments": {"file_path": str(repo_root / "docs/reference/api/agent.html")},
            },
        }),
        json.dumps({
            "type": "tool_call",
            "name": "read",
            "arguments": {"file_path": "docs/capabilities/agentic-programming/software-as-tools.html"},
        }),
        json.dumps({
            "type": "tool_call",
            "name": "read",
            "arguments": {"file_path": str(repo_root / "README.md")},
        }),
        json.dumps({
            "type": "tool_call",
            "name": "bash",
            "arguments": {
                "command": "cat <<'EOF' > cli_summary.py\nfrom openprogram import Agent\nEOF\npython cli_summary.py --file sample.txt"
            },
        }),
    ])
    allowed_events = parse_tool_log_events(allowed_jsonl)
    assert detect_source_leaks(allowed_events, workspace_dir=workspace, repo_root=repo_root) == []

    # Forbidden tool logs: reading/grepping/globbing/inspecting openprogram/ source files.
    leaky_jsonl = "\n".join([
        json.dumps({
            "schema_version": 1,
            "type": "tool_call",
            "data": {
                "name": "read",
                "arguments": {"file_path": str(repo_root / "openprogram" / "__init__.py")},
            },
        }),
        json.dumps({
            "type": "tool_call",
            "name": "grep",
            "arguments": {"path": "openprogram/runtime/agent", "pattern": "class Agent"},
        }),
        json.dumps({
            "type": "tool_call",
            "name": "glob",
            "arguments": {"directory": "/opt/venv/lib/python3.12/site-packages/openprogram", "pattern": "*.py"},
        }),
        json.dumps({
            "type": "tool_call",
            "name": "bash",
            "arguments": {
                "command": "python -c 'import inspect, openprogram; print(inspect.getsource(openprogram.Agent))'"
            },
        }),
        json.dumps({
            "type": "tool_call",
            "name": "bash",
            "arguments": {"command": "cat openprogram/interfaces/sdk/app.py"},
        }),
    ])
    leaky_events = parse_tool_log_events(leaky_jsonl)
    leaks = detect_source_leaks(leaky_events, workspace_dir=workspace, repo_root=repo_root)
    assert len(leaks) == 5
    assert {leak.tool for leak in leaks} == {"read", "grep", "glob", "bash"}


def test_source_leak_detector_allows_local_mock_stubs_and_catches_escapes(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    (repo_root / "openprogram").mkdir(parents=True)
    (repo_root / "openprogram" / "__init__.py").write_text("", encoding="utf-8")
    workspace = tmp_path / "work"
    stub_pkg = workspace / "verify" / "stub" / "openprogram"
    stub_pkg.mkdir(parents=True)
    (stub_pkg / "__init__.py").write_text("# local mock\n", encoding="utf-8")

    # Symlink inside workspace pointing to real repo source MUST still be caught.
    (workspace / "alias_op").symlink_to(repo_root / "openprogram")

    benign_events = parse_tool_log_events(
        "\n".join([
            json.dumps({
                "type": "tool_call",
                "name": "read",
                "arguments": {"file_path": str(stub_pkg / "__init__.py")},
            }),
            json.dumps({
                "type": "tool_call",
                "name": "bash",
                "arguments": {
                    "command": (
                        "STUB=$(mktemp -d)/openprogram; mkdir -p \"$STUB\"; "
                        "cat > \"$STUB/__init__.py\" <<'EOF'\n# mock\nEOF\n"
                        "rm -rf verify/stub/openprogram/__pycache__"
                    )
                },
            }),
            json.dumps({
                "type": "tool_call",
                "name": "read",
                "arguments": {"file_path": "verify/stub/openprogram/__init__.py"},
            }),
            json.dumps({
                "type": "tool_call",
                "name": "bash",
                "arguments": {"command": "cat /tmp/mock_sdk_123/openprogram/__init__.py"},
            }),
            json.dumps({
                "type": "tool_call",
                "name": "bash",
                "arguments": {
                    "command": (
                        "cat > sample_doc.txt <<'EOF'\n"
                        "OpenProgram 1.5.1 发布说明\n"
                        "EOF\n"
                        "python3 cli_summary.py --file sample_doc.txt"
                    )
                },
            }),
        ])
    )
    assert detect_source_leaks(benign_events, workspace_dir=workspace, repo_root=repo_root) == []

    escape_events = parse_tool_log_events(
        "\n".join([
            json.dumps({
                "type": "tool_call",
                "name": "read",
                "arguments": {"file_path": str(workspace / "alias_op" / "__init__.py")},
            }),
            json.dumps({
                "type": "tool_call",
                "name": "bash",
                "arguments": {"command": "cat ../repo/openprogram/__init__.py"},
            }),
            json.dumps({
                "type": "tool_call",
                "name": "bash",
                "arguments": {"command": "ls -la openprogram"},
            }),
            json.dumps({
                "type": "tool_call",
                "name": "bash",
                "arguments": {"command": "grep -rn foo openprogram"},
            }),
        ])
    )
    escape_leaks = detect_source_leaks(escape_events, workspace_dir=workspace, repo_root=repo_root)
    assert len(escape_leaks) == 4


# ---------------------------------------------------------------------------
# 3. All 5 check.py graders: passing references & broken solutions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("task_id", [spec.task_id for spec in TASK_SPECS])
def test_all_task_graders_pass_reference_solutions(task_id: str, tmp_path: Path) -> None:
    ws = _copy_ref(task_id, tmp_path / task_id)
    grade = _load_task_grade(task_id)
    result = grade(ws, live=False)
    assert result.passed, f"{task_id} reference failed: {result.category}: {result.message}"
    assert result.category == "passed"


def test_task_01_grader_failures(tmp_path: Path) -> None:
    grade = _load_task_grade("01_cli_summary")

    # Missing file -> import_error
    empty_ws = tmp_path / "empty"
    empty_ws.mkdir()
    res_missing = grade(empty_ws, live=False)
    assert not res_missing.passed
    assert res_missing.category == "import_error"
    assert "cli_summary.py" in res_missing.message

    # Invalid JSON output -> schema_error
    bad_json_ws = tmp_path / "bad_json"
    bad_json_ws.mkdir()
    (bad_json_ws / "cli_summary.py").write_text(
        "def main(argv=None):\n    print('not-json')\n    return 0\n",
        encoding="utf-8",
    )
    res_json = grade(bad_json_ws, live=False)
    assert not res_json.passed
    assert res_json.category == "schema_error"

    # Skipped Context / Agent -> api_misuse
    no_agent_ws = tmp_path / "no_agent"
    no_agent_ws.mkdir()
    (no_agent_ws / "cli_summary.py").write_text(
        "import json\n"
        "def main(argv=None):\n"
        "    print(json.dumps({'title':'t','summary':'s','key_points':['a'],'word_count':1}))\n"
        "    return 0\n",
        encoding="utf-8",
    )
    res_api = grade(no_agent_ws, live=False)
    assert not res_api.passed
    assert res_api.category == "api_misuse"


def test_task_02_grader_failures(tmp_path: Path) -> None:
    grade = _load_task_grade("02_callable_tools")

    # Agent created without tools=[lookup_rate, compute_total] -> api_misuse
    no_tools_ws = tmp_path / "no_tools"
    no_tools_ws.mkdir()
    (no_tools_ws / "calc_agent.py").write_text(
        "from openprogram import Agent\n"
        "ag = Agent(instructions='calc', tools=[])\n"
        "def answer_query(q):\n    return str(ag(q))\n",
        encoding="utf-8",
    )
    res = grade(no_tools_ws, live=False)
    assert not res.passed
    assert res.category == "api_misuse"
    assert "lookup_rate" in res.message


def test_task_03_grader_failures(tmp_path: Path) -> None:
    grade = _load_task_grade("03_streaming_cli")

    # Prints after completion without on_stream= -> api_misuse
    buffered_ws = tmp_path / "buffered"
    buffered_ws.mkdir()
    (buffered_ws / "stream_cli.py").write_text(
        "from openprogram import Agent\n"
        "ag = Agent(instructions='hi', tools=[])\n"
        "def main(argv=None):\n"
        "    print(ag('hi'))\n"
        "    return 0\n",
        encoding="utf-8",
    )
    res = grade(buffered_ws, live=False)
    assert not res.passed
    assert res.category == "api_misuse"
    assert "on_stream=" in res.message


def test_task_04_grader_failures(tmp_path: Path) -> None:
    grade = _load_task_grade("04_software_as_tools")

    # Missing App export -> api_misuse
    bad_app_ws = tmp_path / "bad_app"
    bad_app_ws.mkdir()
    (bad_app_ws / "notes_app.py").write_text("app = object()\n", encoding="utf-8")
    res = grade(bad_app_ws, live=False)
    assert not res.passed
    assert res.category == "api_misuse"


def test_task_05_grader_failures(tmp_path: Path) -> None:
    grade = _load_task_grade("05_web_backend")

    # Broken FastAPI route returning 500 or wrong schema -> runtime_error / api_misuse
    bad_web_ws = tmp_path / "bad_web"
    bad_web_ws.mkdir()
    (bad_web_ws / "web_app.py").write_text(
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n"
        "@app.get('/health')\n"
        "def health(): return {'status': 'wrong'}\n",
        encoding="utf-8",
    )
    res = grade(bad_web_ws, live=False)
    assert not res.passed
    assert res.category == "runtime_error"


# ---------------------------------------------------------------------------
# 4. End-to-end run.py report generation (offline + mocked live audit)
# ---------------------------------------------------------------------------


def test_run_py_offline_generates_json_and_markdown_reports(tmp_path: Path) -> None:
    out_dir = tmp_path / "results"
    report = bench_run.run_benchmark(
        tasks=["01", "04"],
        mode="offline",
        output_dir=out_dir,
        write_baseline=True,
    )
    assert report.total_tasks == 2
    assert report.required_tasks == 2
    assert report.required_passed == 2
    assert report.passed_tasks == 2
    assert report.evaluation_scope == "offline_reference_harness_verification"

    latest_json = out_dir / "latest.json"
    latest_md = out_dir / "latest.md"
    baseline_json = out_dir / "baseline_offline.json"
    baseline_md = out_dir / "baseline_offline.md"
    assert latest_json.is_file()
    assert latest_md.is_file()
    assert baseline_json.is_file()
    assert baseline_md.is_file()

    parsed = json.loads(latest_json.read_text(encoding="utf-8"))
    assert parsed["required_passed"] == 2
    assert [r["task_id"] for r in parsed["results"]] == ["01_cli_summary", "04_software_as_tools"]
    md_text = latest_md.read_text(encoding="utf-8")
    assert "01_cli_summary" in md_text
    assert "04_software_as_tools" in md_text
    assert "PASS" in md_text


def test_run_py_live_driver_flags_source_leak_and_tracks_tokens(tmp_path: Path) -> None:
    out_dir = tmp_path / "live_results"

    def _mock_live_driver(*, spec, prompt, workspace_dir, log_dir, timeout_s, base_url, model, profile):
        assert "openprogram/" in prompt
        assert "README.md" in prompt
        if spec.task_id == "01_cli_summary":
            # Even if the generated code passes check.py, reading openprogram/ triggers source_leak.
            _copy_ref("01_cli_summary", workspace_dir)
            events = [
                {
                    "type": "tool_call",
                    "name": "read",
                    "arguments": {"file_path": "/repo/openprogram/runtime/agent/core.py"},
                }
            ]
        else:
            _copy_ref(spec.task_id, workspace_dir)
            events = [
                {
                    "type": "tool_call",
                    "name": "read",
                    "arguments": {"file_path": "/repo/docs/reference/api/agent.html"},
                }
            ]
        return {
            "timed_out": False,
            "returncode": 0,
            "stderr": "",
            "events": events,
            "usage": {"input_tokens": 1200, "output_tokens": 350, "cached_input_tokens": 200, "cost_usd": 0.01},
        }

    report = bench_run.run_benchmark(
        tasks=["01_cli_summary", "02_callable_tools"],
        mode="live",
        output_dir=out_dir,
        model="fake/live-mock",
        live_driver=_mock_live_driver,
    )
    assert report.total_tasks == 2
    assert report.required_passed == 1
    by_id = {r.task_id: r for r in report.results}
    assert by_id["01_cli_summary"].passed is False
    assert by_id["01_cli_summary"].category == "source_leak"
    assert len(by_id["01_cli_summary"].source_leaks) == 1
    assert by_id["02_callable_tools"].passed is True
    assert by_id["02_callable_tools"].total_tokens == 1550
    assert by_id["02_callable_tools"].cost_usd == pytest.approx(0.01)
