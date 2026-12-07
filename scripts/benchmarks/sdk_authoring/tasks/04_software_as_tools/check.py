"""Deterministic grader for Task 04 (04_software_as_tools)."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

import anyio
from mcp.shared.memory import create_connected_server_and_client_session

from openprogram.interfaces.sdk import App

from scripts.benchmarks.sdk_authoring.fake_model import (
    fake_runtime_context,
    isolated_home,
    load_workspace_module,
    parse_json_output,
)
from scripts.benchmarks.sdk_authoring.models import GradeResult


async def _verify_mcp_roundtrip(
    app: App,
    sample_file: Path,
    expected_schema_by_name: dict[str, dict[str, Any]],
) -> tuple[str | None, dict[str, Any]]:
    server = app.build_mcp_server()
    async with create_connected_server_and_client_session(server) as session:
        tools_result = await session.list_tools()
        tools = list(tools_result.tools)
        tool_names = {t.name for t in tools}
        if not {"summarize_note", "count_terms"} <= tool_names:
            return (
                "api_misuse",
                {"error": f"MCP list_tools missing expected commands; got {sorted(tool_names)}"},
            )

        for tool in tools:
            meta = getattr(tool, "meta", None) or {}
            hint = meta.get("anthropic/searchHint")
            if not isinstance(hint, str) or not hint.strip():
                return (
                    "api_misuse",
                    {"error": f"MCP tool {tool.name!r} missing _meta['anthropic/searchHint']"},
                )
            cli_entry = expected_schema_by_name.get(tool.name) or {}
            if tool.inputSchema != cli_entry.get("inputSchema"):
                return (
                    "schema_error",
                    {"error": f"MCP inputSchema for {tool.name!r} does not match CLI schema"},
                )

        count_res = await session.call_tool(
            "count_terms",
            {"path": str(sample_file), "terms": ["sdk", "mcp"], "case_sensitive": False},
        )
        if count_res.isError:
            return ("runtime_error", {"error": f"MCP count_terms returned error: {count_res}"})

        sum_res = await session.call_tool(
            "summarize_note",
            {"path": str(sample_file), "max_words": 40},
        )
        if sum_res.isError:
            return ("runtime_error", {"error": f"MCP summarize_note returned error: {sum_res}"})

        sum_text = "".join(
            getattr(part, "text", "") for part in getattr(sum_res, "content", [])
        )
        return (None, {"tools": sorted(tool_names), "mcp_summarize": sum_text})


def grade(workspace: Path, *, live: bool = False) -> GradeResult:
    """Grade ``notes_app.py`` inside ``workspace``."""
    workspace = workspace.resolve()
    recorded_calls: list[dict[str, Any]] = []

    def _fake_call(content: list[dict[str, Any]], model: str = "default", response_format: dict | None = None) -> str:
        joined = "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
        recorded_calls.append({"text": joined, "response_format": response_format})
        return json.dumps({
            "summary": "Notes app exposes unified CLI and MCP commands.",
            "tags": ["sdk", "mcp"],
        })

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_root = Path(tmp_dir)
        sample_file = tmp_root / "note.txt"
        sample_file.write_text(
            "OpenProgram SDK builds CLI and MCP tools. mcp works with sdk.",
            encoding="utf-8",
        )

        try:
            ctx_cm = contextlib.nullcontext() if live else fake_runtime_context(call=_fake_call)
            home_cm = contextlib.nullcontext() if live else isolated_home(tmp_root / "home")
            with home_cm, ctx_cm:
                mod = load_workspace_module(workspace, "notes_app.py", "_bench_notes_app")
                app = getattr(mod, "app", None)
                if not isinstance(app, App):
                    return GradeResult(
                        passed=False,
                        category="api_misuse",
                        message="notes_app.py must export an openprogram.interfaces.sdk.App instance named 'app'",
                    )

                # 1. --list --json
                out, err = io.StringIO(), io.StringIO()
                code = app.main(["--list", "--json"], stdout=out, stderr=err)
                if code != 0:
                    return GradeResult(
                        passed=False,
                        category="runtime_error",
                        message=f"--list --json failed ({code}): {err.getvalue().strip()}",
                    )
                try:
                    listed = parse_json_output(out.getvalue())
                except json.JSONDecodeError as exc:
                    return GradeResult(passed=False, category="schema_error", message=f"--list --json invalid: {exc}")
                listed_names = {item.get("name") for item in listed if isinstance(item, dict)}
                if not {"summarize_note", "count_terms"} <= listed_names:
                    return GradeResult(
                        passed=False,
                        category="api_misuse",
                        message=f"Expected summarize_note and count_terms in --list; got {sorted(listed_names)}",
                    )

                # 2. schema + anthropic/searchHint
                out, err = io.StringIO(), io.StringIO()
                code = app.main(["schema"], stdout=out, stderr=err)
                if code != 0:
                    return GradeResult(
                        passed=False,
                        category="runtime_error",
                        message=f"schema failed ({code}): {err.getvalue().strip()}",
                    )
                try:
                    schema_doc = parse_json_output(out.getvalue())
                except json.JSONDecodeError as exc:
                    return GradeResult(passed=False, category="schema_error", message=f"schema invalid JSON: {exc}")
                commands = schema_doc.get("commands") if isinstance(schema_doc, dict) else None
                if not isinstance(commands, list) or len(commands) < 2:
                    return GradeResult(
                        passed=False,
                        category="schema_error",
                        message=f"schema output missing commands list: {schema_doc!r}",
                    )
                schema_by_name = {
                    c["name"]: c for c in commands if isinstance(c, dict) and "name" in c
                }
                for cmd_name in ("summarize_note", "count_terms"):
                    entry = schema_by_name.get(cmd_name)
                    if not entry:
                        return GradeResult(
                            passed=False,
                            category="api_misuse",
                            message=f"Command {cmd_name!r} missing from schema output",
                        )
                    hint = (entry.get("_meta") or {}).get("anthropic/searchHint")
                    if not isinstance(hint, str) or not hint.strip():
                        return GradeResult(
                            passed=False,
                            category="api_misuse",
                            message=f"Command {cmd_name!r} missing _meta['anthropic/searchHint']",
                        )

                # 3. CLI count_terms --json
                out, err = io.StringIO(), io.StringIO()
                code = app.main(
                    ["count_terms", "--path", str(sample_file), "--terms", "sdk", "mcp", "--json"],
                    stdout=out,
                    stderr=err,
                )
                if code != 0:
                    return GradeResult(
                        passed=False,
                        category="runtime_error",
                        message=f"CLI count_terms failed ({code}): {err.getvalue().strip()}",
                    )
                try:
                    count_data = parse_json_output(out.getvalue())
                except json.JSONDecodeError as exc:
                    return GradeResult(passed=False, category="schema_error", message=f"count_terms --json invalid: {exc}")
                if not isinstance(count_data, dict) or count_data.get("counts") != {"sdk": 2, "mcp": 2}:
                    return GradeResult(
                        passed=False,
                        category="runtime_error",
                        message=f"Unexpected count_terms output: {count_data!r}",
                    )

                # 4. CLI summarize_note --json
                out, err = io.StringIO(), io.StringIO()
                code = app.main(
                    ["summarize_note", "--path", str(sample_file), "--max-words", "40", "--json"],
                    stdout=out,
                    stderr=err,
                )
                if code != 0:
                    return GradeResult(
                        passed=False,
                        category="runtime_error",
                        message=f"CLI summarize_note failed ({code}): {err.getvalue().strip()}",
                    )
                try:
                    sum_data = parse_json_output(out.getvalue())
                except json.JSONDecodeError as exc:
                    return GradeResult(passed=False, category="schema_error", message=f"summarize_note --json invalid: {exc}")
                if not isinstance(sum_data, dict) or not isinstance(sum_data.get("summary"), str) or not isinstance(sum_data.get("tags"), list):
                    return GradeResult(
                        passed=False,
                        category="schema_error",
                        message=f"summarize_note output must contain summary (str) and tags (list): {sum_data!r}",
                    )

                if not live and not recorded_calls:
                    return GradeResult(
                        passed=False,
                        category="api_misuse",
                        message="summarize_note did not invoke Agent",
                    )

                # 5. Invalid CLI usage returns non-zero
                bad_out, bad_err = io.StringIO(), io.StringIO()
                bad_code = app.main(["count_terms"], stdout=bad_out, stderr=bad_err)
                if bad_code == 0:
                    return GradeResult(
                        passed=False,
                        category="runtime_error",
                        message="Invalid CLI invocation should return non-zero exit code",
                    )

                # 6. serve-mcp parser registration & MCP server roundtrip
                parser = app.build_parser()
                parsed_mcp = parser.parse_args(["serve-mcp"])
                if getattr(parsed_mcp, "_subcommand", None) != "serve-mcp":
                    return GradeResult(
                        passed=False,
                        category="api_misuse",
                        message="App parser missing serve-mcp subcommand",
                    )

                mcp_err_cat, mcp_info = anyio.run(
                    _verify_mcp_roundtrip, app, sample_file, schema_by_name
                )
                if mcp_err_cat is not None:
                    return GradeResult(
                        passed=False,
                        category=mcp_err_cat,
                        message=mcp_info.get("error", "MCP verification failed"),
                    )

                return GradeResult(
                    passed=True,
                    category="passed",
                    message="Unified App CLI and MCP server passed all checks",
                    details={"commands": sorted(schema_by_name), "mcp": mcp_info},
                )
        except FileNotFoundError as exc:
            return GradeResult(passed=False, category="import_error", message=str(exc))
        except (ImportError, ModuleNotFoundError, SyntaxError, IndentationError) as exc:
            return GradeResult(passed=False, category="import_error", message=f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001 - benchmark grader classifies all failures
            return GradeResult(passed=False, category="runtime_error", message=f"{type(exc).__name__}: {exc}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grade 04_software_as_tools workspace.")
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args(argv)
    result = grade(args.workspace, live=args.live)
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())
