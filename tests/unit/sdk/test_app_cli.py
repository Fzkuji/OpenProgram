"""Unit tests for ``openprogram.interfaces.sdk.App`` CLI parsing, schema consistency, and cancellation."""
from __future__ import annotations

import io
import json
from typing import Any, Literal, Optional, Union

import pytest

from openprogram import App, Cancelled, check_cancelled
from openprogram.host import cancellation
from openprogram.interfaces.sdk import App as LegacyApp
from openprogram.runtime.agent.tool_schema import callable_to_tool_spec


def _build_sample_app() -> App:
    app = App("sample_cli", description="Sample unified CLI and MCP app.")

    @app.command
    def analyze(
        path: str,
        count: int = 3,
        threshold: float = 0.5,
        dry_run: bool = False,
        strict: bool = True,
        tags: list[str] = ["default"],  # noqa: B006
        nums: Optional[list[int]] = None,
        mode: Literal["fast", "accurate"] = "fast",
        level: Literal[1, 2, 3] = 1,
        note: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        target: Union[int, str] = "auto",
    ) -> dict[str, Any]:
        """Analyze an input file.

        Additional explanation should stay out of searchHint.

        Args:
            path: Target file path.
            count: Maximum items.
            threshold: Confidence threshold.
            dry_run: Preview without writing.
            strict: Enforce strict checks.
            tags: Filter tags.
            nums: Optional integer list.
            mode: Execution mode.
            level: Numeric level.
            note: Optional note.
            metadata: Structured JSON metadata.
            target: Numeric ID or string label.
        """
        return {
            "path": path,
            "count": count,
            "threshold": threshold,
            "dry_run": dry_run,
            "strict": strict,
            "tags": tags,
            "nums": nums,
            "mode": mode,
            "level": level,
            "note": note,
            "metadata": metadata,
            "target": target,
        }

    @app.command(name="greet-user", search_hint="Greet someone by name.")
    async def greet(name: str, formal: bool) -> str:
        """Say hello."""
        return f"Dear {name}," if formal else f"Hi {name}!"

    return app


def test_schema_reuses_tool_schema_and_sets_search_hint() -> None:
    app = _build_sample_app()
    doc = app.schema()
    assert doc["name"] == "sample_cli"
    by_name = {c["name"]: c for c in doc["commands"]}
    assert set(by_name) == {"analyze", "greet-user"}

    analyze_fn = app.commands["analyze"].fn
    expected = callable_to_tool_spec(analyze_fn)
    assert by_name["analyze"]["inputSchema"] == expected["parameters"]
    assert by_name["analyze"]["description"] == expected["description"]
    assert by_name["analyze"]["_meta"] == {"anthropic/searchHint": "Analyze an input file."}
    assert by_name["greet-user"]["_meta"] == {"anthropic/searchHint": "Greet someone by name."}


def test_cli_list_and_schema_subcommands() -> None:
    app = _build_sample_app()
    out = io.StringIO()
    err = io.StringIO()

    assert app.main(["--list"], stdout=out, stderr=err) == 0
    lines = out.getvalue().strip().splitlines()
    assert any("analyze" in line and "Analyze an input file." in line for line in lines)
    assert any("greet-user" in line and "Greet someone by name." in line for line in lines)

    json_out = io.StringIO()
    assert app.main(["--list", "--json"], stdout=json_out, stderr=err) == 0
    listed = json.loads(json_out.getvalue())
    assert [item["name"] for item in listed] == ["analyze", "greet-user"]

    schema_out = io.StringIO()
    assert app.main(["schema"], stdout=schema_out, stderr=err) == 0
    schema_payload = json.loads(schema_out.getvalue())
    assert schema_payload == app.schema()

    single_out = io.StringIO()
    assert app.main(["schema", "analyze"], stdout=single_out, stderr=err) == 0
    assert json.loads(single_out.getvalue()) == app.schema("analyze")

    missing_err = io.StringIO()
    assert app.main(["schema", "missing"], stdout=io.StringIO(), stderr=missing_err) == 2
    assert "Unknown command" in missing_err.getvalue()

    trailing_out = io.StringIO()
    assert app.main(["schema", "--json"], stdout=trailing_out, stderr=err) == 0
    assert json.loads(trailing_out.getvalue()) == app.schema()

    trailing_single_out = io.StringIO()
    assert app.main(["schema", "analyze", "--json"], stdout=trailing_single_out, stderr=err) == 0
    assert json.loads(trailing_single_out.getvalue()) == app.schema("analyze")


def test_cli_parses_all_supported_types_and_formats_output() -> None:
    app = _build_sample_app()
    out = io.StringIO()
    err = io.StringIO()

    code = app.main(
        [
            "analyze",
            "--path",
            "report.md",
            "--count",
            "7",
            "--threshold",
            "0.75",
            "--dry-run",
            "--no-strict",
            "--tags",
            "alpha",
            "--tags",
            "beta",
            "--nums",
            "10",
            "20",
            "--mode",
            "accurate",
            "--level",
            "3",
            "--note",
            "ok",
            "--metadata",
            '{"env": "prod", "retries": 2}',
            "--target",
            "42",
            "--json",
        ],
        stdout=out,
        stderr=err,
    )
    assert code == 0, err.getvalue()
    assert json.loads(out.getvalue()) == {
        "path": "report.md",
        "count": 7,
        "threshold": 0.75,
        "dry_run": True,
        "strict": False,
        "tags": ["alpha", "beta"],
        "nums": [10, 20],
        "mode": "accurate",
        "level": 3,
        "note": "ok",
        "metadata": {"env": "prod", "retries": 2},
        "target": 42,
    }

    # Global --json before subcommand, JSON array literal for list[int], and nullable 'null'
    out2 = io.StringIO()
    code2 = app.main(
        [
            "--json",
            "analyze",
            "--path",
            "x.txt",
            "--nums",
            "[4, 5]",
            "--metadata",
            "null",
            "--target",
            "custom-label",
        ],
        stdout=out2,
        stderr=err,
    )
    assert code2 == 0, err.getvalue()
    parsed2 = json.loads(out2.getvalue())
    assert parsed2["nums"] == [4, 5]
    assert parsed2["metadata"] is None
    assert parsed2["target"] == "custom-label"
    assert parsed2["tags"] == ["default"]

    # Nullable str | None accepts 'null' -> None while non-nullable str keeps literal 'null'.
    null_str_out = io.StringIO()
    code_null = app.main(
        ["--json", "analyze", "--path", "null", "--note", "null"],
        stdout=null_str_out,
        stderr=err,
    )
    assert code_null == 0, err.getvalue()
    parsed_null = json.loads(null_str_out.getvalue())
    assert parsed_null["path"] == "null"
    assert parsed_null["note"] is None

    # Human-readable default output (no --json) and async command with required bool
    human_out = io.StringIO()
    code3 = app.main(
        ["greet-user", "--name", "Ada", "--no-formal"],
        stdout=human_out,
        stderr=err,
    )
    assert code3 == 0, err.getvalue()
    assert human_out.getvalue().strip() == "Hi Ada!"


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["unknown-cmd"],
        ["analyze"],  # missing required --path
        ["analyze", "--path", "a.txt", "--count", "not-an-int"],
        ["analyze", "--path", "a.txt", "--mode", "invalid"],
        ["analyze", "--path", "a.txt", "--level", "99"],
        ["analyze", "--path", "a.txt", "--metadata", "{not-json"],
        ["analyze", "--path", "a.txt", "--metadata", "[1, 2]"],  # array, not object
        ["analyze", "--path", "a.txt", "--nums", "abc"],
        ["greet-user", "--name", "Ada"],  # missing required --formal / --no-formal
    ],
)
def test_cli_invalid_args_return_nonzero_with_usage(argv: list[str]) -> None:
    app = _build_sample_app()
    out = io.StringIO()
    err = io.StringIO()
    code = app.main(argv, stdout=out, stderr=err)
    assert code != 0
    assert err.getvalue().strip() != ""


def test_cooperative_cancellation_returns_130(monkeypatch: pytest.MonkeyPatch) -> None:
    app = App("cancel_demo")

    @app.command
    def work(steps: int = 3) -> str:
        """Do cancellable work."""
        for _ in range(steps):
            check_cancelled()
        return "done"

    def _cancel_immediately() -> None:
        raise Cancelled("stopped")

    out = io.StringIO()
    err = io.StringIO()
    # Put back afterwards: the one of the runtime is installed once per process.
    monkeypatch.setattr(cancellation, "_cancellation_check", _cancel_immediately)
    code = app.main(["work"], stdout=out, stderr=err)

    assert code == 130
    assert "Cancelled." in err.getvalue()


def test_command_registration_validation() -> None:
    app = App("dup")

    @app.command
    def ping() -> str:
        return "pong"

    with pytest.raises(ValueError, match="already registered"):
        app.add_command(ping)

    with pytest.raises(ValueError, match="reserved"):
        app.add_command(ping, name="schema")

    with pytest.raises(ValueError, match="reserved"):
        app.add_command(ping, name="serve-mcp")


def test_top_level_app_alias_and_lazy_import() -> None:
    import openprogram

    assert App is LegacyApp
    assert "App" in openprogram.__all__
    assert openprogram._LAZY["App"] == ("openprogram.interfaces.app", "App")


def test_human_render_callback_and_list_of_dicts_table() -> None:
    import asyncio

    import mcp.types as mcp_types

    app = App("render_demo")

    @app.command(render=lambda res: f"Score: {res['score']} ({res['status']})")
    def summary(item: str) -> dict[str, Any]:
        """Return a summary payload."""
        return {"item": item, "score": 98, "status": "ok"}

    def list_items() -> list[dict[str, Any]]:
        """List structured items."""
        return [
            {"name": "alpha", "count": 3},
            {"name": "beta-longer", "count": 12, "note": "extra"},
        ]

    app.add_command(list_items)

    @app.command
    def empty_list() -> list[dict[str, Any]]:
        """Return an empty list."""
        return []

    def custom_add(x: int) -> dict[str, int]:
        """Double a value."""
        return {"value": x * 2}

    app.add_command(custom_add, render=lambda res: f"doubled={res['value']}")

    # Custom render on @app.command
    out = io.StringIO()
    err = io.StringIO()
    assert app.main(["summary", "--item", "a"], stdout=out, stderr=err) == 0, err.getvalue()
    assert out.getvalue() == "Score: 98 (ok)\n"

    # Custom render on app.add_command
    out_add = io.StringIO()
    assert app.main(["custom_add", "--x", "5"], stdout=out_add, stderr=err) == 0, err.getvalue()
    assert out_add.getvalue() == "doubled=10\n"

    # --json bypasses custom render
    json_out = io.StringIO()
    assert app.main(["summary", "--item", "a", "--json"], stdout=json_out, stderr=err) == 0
    assert json.loads(json_out.getvalue()) == {"item": "a", "score": 98, "status": "ok"}

    # Default list-of-dicts table rendering
    table_out = io.StringIO()
    assert app.main(["list_items"], stdout=table_out, stderr=err) == 0, err.getvalue()
    lines = table_out.getvalue().splitlines()
    assert lines[0].startswith("name")
    assert "count" in lines[0] and "note" in lines[0]
    assert set(lines[1].replace(" ", "")) == {"-"}
    assert "alpha" in lines[2] and "3" in lines[2]
    assert "beta-longer" in lines[3] and "extra" in lines[3]

    # --json bypasses default table rendering
    table_json = io.StringIO()
    assert app.main(["list_items", "--json"], stdout=table_json, stderr=err) == 0
    assert json.loads(table_json.getvalue()) == [
        {"name": "alpha", "count": 3},
        {"name": "beta-longer", "count": 12, "note": "extra"},
    ]

    # Empty list stays silent in human mode
    empty_out = io.StringIO()
    assert app.main(["empty_list"], stdout=empty_out, stderr=err) == 0
    assert empty_out.getvalue() == ""

    # MCP call_tool is unaffected by custom render or table formatting
    server = app.build_mcp_server()
    call_handler = server.request_handlers[mcp_types.CallToolRequest]

    async def _invoke(name: str, arguments: dict[str, Any]) -> Any:
        req = mcp_types.CallToolRequest(
            method="tools/call",
            params=mcp_types.CallToolRequestParams(name=name, arguments=arguments),
        )
        return await call_handler(req)

    res_summary = asyncio.run(_invoke("summary", {"item": "a"})).root
    assert res_summary.isError is False
    assert json.loads(res_summary.content[0].text) == {"item": "a", "score": 98, "status": "ok"}

    res_list = asyncio.run(_invoke("list_items", {})).root
    assert res_list.isError is False
    assert json.loads(res_list.content[0].text) == [
        {"name": "alpha", "count": 3},
        {"name": "beta-longer", "count": 12, "note": "extra"},
    ]

    with pytest.raises(TypeError, match="render must be callable"):
        app.add_command(lambda: "x", name="bad_render", render="not-callable")  # type: ignore[arg-type]
