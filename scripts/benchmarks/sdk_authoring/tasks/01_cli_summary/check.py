"""Deterministic grader for Task 01 (01_cli_summary)."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

from openprogram import StructuredOutputError

from scripts.benchmarks.sdk_authoring.fake_model import (
    fake_runtime_context,
    isolated_home,
    load_workspace_module,
    parse_json_output,
)
from scripts.benchmarks.sdk_authoring.models import GradeResult

REQUIRED_KEYS = {
    "title": str,
    "summary": str,
    "key_points": list,
    "word_count": int,
}


def _validate_summary_payload(data: Any) -> str | None:
    if not isinstance(data, dict):
        return f"Expected JSON object, got {type(data).__name__}"
    for key, expected_type in REQUIRED_KEYS.items():
        if key not in data:
            return f"Missing required key {key!r} in output schema"
        val = data[key]
        if expected_type is int and isinstance(val, bool):
            return f"Key {key!r} must be integer, got bool"
        if not isinstance(val, expected_type):
            return f"Key {key!r} must be {expected_type.__name__}, got {type(val).__name__}"
    if not data["title"].strip() or not data["summary"].strip():
        return "Keys 'title' and 'summary' must be non-empty strings"
    if not data["key_points"] or not all(isinstance(item, str) for item in data["key_points"]):
        return "Key 'key_points' must be a non-empty list of strings"
    return None


def grade(workspace: Path, *, live: bool = False) -> GradeResult:
    """Grade ``cli_summary.py`` inside ``workspace``."""
    workspace = workspace.resolve()
    recorded_calls: list[dict[str, Any]] = []

    def _fake_call(content: list[dict[str, Any]], model: str = "default", response_format: dict | None = None) -> str:
        joined = "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
        recorded_calls.append({"text": joined, "response_format": response_format})
        return json.dumps({
            "title": "SDK Authoring Overview",
            "summary": "OpenProgram supports embedded Agents with Context and JsonSchemaOutput.",
            "key_points": ["Uses Agent", "Validates JSON schema"],
            "word_count": 12,
        })

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_root = Path(tmp_dir)
        sample_file = tmp_root / "sample.txt"
        sample_text = "OpenProgram SDK benchmark document. It tests Agent, Context, and JsonSchemaOutput."
        sample_file.write_text(sample_text, encoding="utf-8")
        missing_file = tmp_root / "does_not_exist.txt"

        try:
            ctx_cm = contextlib.nullcontext() if live else fake_runtime_context(call=_fake_call)
            home_cm = contextlib.nullcontext() if live else isolated_home(tmp_root / "home")
            with home_cm, ctx_cm:
                mod = load_workspace_module(workspace, "cli_summary.py", "_bench_cli_summary")
                main_fn = getattr(mod, "main", None)
                if not callable(main_fn):
                    return GradeResult(
                        passed=False,
                        category="api_misuse",
                        message="cli_summary.py must define a callable main(argv=None) -> int",
                    )

                out = io.StringIO()
                err = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    try:
                        code = main_fn(["--file", str(sample_file)])
                    except SystemExit as exc:
                        code = int(exc.code) if isinstance(exc.code, int) else 1

                if code != 0:
                    return GradeResult(
                        passed=False,
                        category="runtime_error",
                        message=f"main(['--file', sample]) exited with {code}: {err.getvalue().strip()}",
                    )

                try:
                    payload = parse_json_output(out.getvalue())
                except json.JSONDecodeError as exc:
                    return GradeResult(
                        passed=False,
                        category="schema_error",
                        message=f"Output is not valid JSON: {exc}",
                    )

                schema_err = _validate_summary_payload(payload)
                if schema_err is not None:
                    return GradeResult(
                        passed=False,
                        category="schema_error",
                        message=schema_err,
                    )

                if not live:
                    if not recorded_calls:
                        return GradeResult(
                            passed=False,
                            category="api_misuse",
                            message="Agent/Runtime model call was not invoked",
                        )
                    call_info = recorded_calls[0]
                    if "OpenProgram SDK benchmark document." not in call_info["text"]:
                        return GradeResult(
                            passed=False,
                            category="api_misuse",
                            message="Document text was not passed to Agent via Context/prompt",
                        )
                    rf = call_info.get("response_format")
                    if not isinstance(rf, dict):
                        return GradeResult(
                            passed=False,
                            category="api_misuse",
                            message="JsonSchemaOutput / response_format was not passed to Agent",
                        )
                    props = rf.get("properties") if isinstance(rf.get("properties"), dict) else {}
                    missing_schema_keys = [k for k in REQUIRED_KEYS if k not in props]
                    if missing_schema_keys:
                        return GradeResult(
                            passed=False,
                            category="schema_error",
                            message=f"response_format schema missing properties: {missing_schema_keys}",
                        )

                # Missing file must fail cleanly with non-zero exit code.
                err_out = io.StringIO()
                err_err = io.StringIO()
                with contextlib.redirect_stdout(err_out), contextlib.redirect_stderr(err_err):
                    try:
                        bad_code = main_fn(["--file", str(missing_file)])
                    except SystemExit as exc:
                        bad_code = int(exc.code) if isinstance(exc.code, int) else 1
                if bad_code == 0:
                    return GradeResult(
                        passed=False,
                        category="runtime_error",
                        message="Missing input file should return non-zero exit code",
                    )

                return GradeResult(
                    passed=True,
                    category="passed",
                    message="CLI structured JSON summary passed all checks",
                    details={"output": payload},
                )
        except FileNotFoundError as exc:
            return GradeResult(passed=False, category="import_error", message=str(exc))
        except (ImportError, ModuleNotFoundError, SyntaxError, IndentationError) as exc:
            return GradeResult(passed=False, category="import_error", message=f"{type(exc).__name__}: {exc}")
        except StructuredOutputError as exc:
            return GradeResult(passed=False, category="schema_error", message=f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001 - benchmark grader classifies all failures
            return GradeResult(passed=False, category="runtime_error", message=f"{type(exc).__name__}: {exc}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grade 01_cli_summary workspace.")
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args(argv)
    result = grade(args.workspace, live=args.live)
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())
