"""Unit tests for ``openprogram.interfaces.sdk.App`` CLI parsing, schema consistency, and cancellation."""
from __future__ import annotations

import io
import json
from typing import Any, Literal, Optional, Union

import pytest

from openprogram.host.cancellation import CancelledError, check_cancelled, set_cancellation_check
from openprogram.interfaces.sdk import App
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


def test_cooperative_cancellation_returns_130() -> None:
    app = App("cancel_demo")

    @app.command
    def work(steps: int = 3) -> str:
        """Do cancellable work."""
        for _ in range(steps):
            check_cancelled()
        return "done"

    def _cancel_immediately() -> None:
        raise CancelledError("stopped")

    out = io.StringIO()
    err = io.StringIO()
    set_cancellation_check(_cancel_immediately)
    try:
        code = app.main(["work"], stdout=out, stderr=err)
    finally:
        set_cancellation_check(None)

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
