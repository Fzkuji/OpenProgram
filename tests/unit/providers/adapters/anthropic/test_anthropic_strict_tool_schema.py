"""Strict tool schema regression tests for the Anthropic Messages adapter."""

from __future__ import annotations

import copy

from jsonschema import Draft7Validator

from openprogram.models.providers.adapters.anthropic.anthropic import (
    _anthropic_strict_on,
    _build_tools,
)
from openprogram.models.providers.types import Context, Model
from openprogram.programs import agent_tools


def _sonnet_model() -> Model:
    return Model(
        id="claude-sonnet-5-5",
        name="Claude Sonnet 5.5",
        api="anthropic-messages",
        provider="anthropic",
        base_url="https://api.anthropic.com",
    )


def _walk_nodes(node, path: str = ""):
    if isinstance(node, dict):
        yield path or "$", node
        for key, value in node.items():
            if key not in ("enum", "examples"):
                yield from _walk_nodes(value, f"{path}.{key}")
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            yield from _walk_nodes(item, f"{path}[{idx}]")


def test_all_builtin_tools_have_no_list_typed_or_untyped_enums_on_anthropic() -> None:
    model = _sonnet_model()
    tools = agent_tools(toolset="full")
    strict = _anthropic_strict_on(model, is_oauth=False)
    assert strict is True

    built = _build_tools(Context(tools=tools), is_oauth=False, model=model, strict=strict)
    assert built is not None and len(built) == len(tools)

    violations = []
    for entry in built:
        for path, node in _walk_nodes(entry["input_schema"]):
            if "enum" in node and isinstance(node.get("type"), list):
                violations.append((entry["name"], path, "list-type+enum", node))
            if "enum" in node and "type" not in node:
                violations.append((entry["name"], path, "untyped-enum", node))

    assert violations == []

    by_name = {entry["name"]: entry for entry in built}
    for name, prop in (
        ("memory_get", "space"),
        ("memory_search", "space"),
        ("memory_update", "space"),
        ("memory_update", "layer"),
        ("cron", "type"),
        ("scheduler", "type"),
        ("web_fetch", "format"),
        ("web_search", "provider"),
        ("web_search", "combine"),
        ("lsp_call_hierarchy", "direction"),
    ):
        entry = by_name[name]
        # The event of a scheduled task has open fields, which strict would narrow.
        assert entry.get("strict") is (None if name in ("cron", "scheduler") else True)
        prop_schema = entry["input_schema"]["properties"][prop]
        assert "anyOf" in prop_schema
        assert {"type": "null"} in prop_schema["anyOf"]
        string_branches = [b for b in prop_schema["anyOf"] if b.get("type") == "string"]
        assert len(string_branches) == 1
        assert None not in string_branches[0]["enum"]

    mg_schema = by_name["memory_get"]["input_schema"]
    validator = Draft7Validator(mg_schema)
    assert validator.is_valid({"path": "MEMORY.md", "heading": None, "block_id": None, "space": None})
    assert validator.is_valid({"path": "MEMORY.md", "heading": None, "block_id": None, "space": "self"})
    assert not validator.is_valid({"path": "MEMORY.md", "heading": None, "block_id": None, "space": "bad"})


def test_mcp_legacy_nullable_enum_is_normalized_and_non_strict_stays_passthrough() -> None:
    model = _sonnet_model()
    raw_params = {
        "type": "object",
        "properties": {
            "space": {"type": ["string", "null"], "enum": ["self", "global"]},
            "opt": {"type": "string"},
        },
        "required": ["space"],
    }
    tool = copy.deepcopy(raw_params)
    from openprogram.models.providers.types import Tool

    custom = Tool(name="custom_mcp", description="Custom", parameters=tool)

    strict_built = _build_tools(Context(tools=[custom]), is_oauth=False, model=model, strict=True)
    assert strict_built is not None
    assert strict_built[0].get("strict") is True
    assert strict_built[0]["input_schema"]["properties"]["space"] == {
        "anyOf": [
            {"type": "string", "enum": ["self", "global"]},
            {"type": "null"},
        ],
    }

    loose_built = _build_tools(Context(tools=[custom]), is_oauth=True, model=model, strict=False)
    assert loose_built is not None
    assert "strict" not in loose_built[0]
    assert loose_built[0]["input_schema"] == raw_params
    assert loose_built[0]["input_schema"] is not tool
