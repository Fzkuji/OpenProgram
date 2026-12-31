"""Arguments a tool refuses, and the hint after an edit that matched nothing."""
from __future__ import annotations

import pytest

from openprogram.models.providers.schema.validation import validate_tool_arguments
from openprogram.models.providers.types import Tool, ToolCall
from openprogram.programs.tools.files._edit_match import format_not_found_diagnostic


def test_wave26f_p0_3_validation_blocks_non_finite_json_smuggling_and_deep_nesting():
    tool = Tool(
        name="num_tool",
        description="Number tool",
        parameters={
            "type": "object",
            "properties": {
                "config": {
                    "type": "object",
                    "properties": {"threshold": {"type": "number"}},
                },
                "matrix": {"type": "array"},
            },
        },
    )

    # Double-encoded JSON with non-RFC NaN / Infinity must be rejected.
    with pytest.raises(ValueError):
        validate_tool_arguments(
            tool,
            ToolCall(id="nan1", name="num_tool", arguments={"config": '{"threshold": NaN}'}),
        )
    with pytest.raises(ValueError):
        validate_tool_arguments(
            tool,
            ToolCall(id="inf1", name="num_tool", arguments={"matrix": "[Infinity]"}),
        )

    # Direct Python float("nan") must also be rejected cleanly.
    with pytest.raises(ValueError, match="non-finite"):
        validate_tool_arguments(
            tool,
            ToolCall(id="nan2", name="num_tool", arguments={"config": {"threshold": float("nan")}}),
        )

    # Deeply nested structures & nested JSON strings must fail cleanly with ValueError, never RecursionError.
    deep_obj: dict = {}
    cursor = deep_obj
    for _ in range(500):
        nxt: dict = {}
        cursor["k"] = nxt
        cursor = nxt
    cursor["leaf"] = "1"
    deep_tool = Tool(
        name="deep",
        description="Deep",
        parameters={"type": "object", "properties": {"payload": {"type": "object"}}},
    )
    with pytest.raises(ValueError, match="nesting depth"):
        validate_tool_arguments(
            deep_tool,
            ToolCall(id="d1", name="deep", arguments={"payload": deep_obj}),
        )
    deep_res = validate_tool_arguments(
        tool,
        ToolCall(id="d2", name="num_tool", arguments={"matrix": ("[" * 2000) + ("]" * 2000)}),
    )
    assert isinstance(deep_res["matrix"], list)


def test_the_edit_hint_names_tabs_and_no_missing_line():
    text = "class Foo:\n\tdef bar(self):\n\t\treturn 1\n"
    diag = format_not_found_diagnostic(text, "def bar(self):\n    return 1", max_preview_lines=0)
    assert "indentation differs: file uses tabs)" in diag
    assert "at line)" not in diag
