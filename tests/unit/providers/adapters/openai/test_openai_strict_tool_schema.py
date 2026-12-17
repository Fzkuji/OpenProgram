from __future__ import annotations

import copy

import pytest

from openprogram.models.providers.shared.openai_responses import convert_responses_tools
from openprogram.models.providers.types import Tool


def test_codex_tool_schema_drops_unsupported_all_of_without_mutating_tool() -> None:
    parameters = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["observe", "verify"]},
            "value": {"type": "string"},
        },
        "required": ["action"],
        "allOf": [{
            "if": {
                "properties": {"action": {"const": "verify"}},
                "required": ["action"],
            },
            "then": {"required": ["value"]},
        }],
        "additionalProperties": False,
    }
    original = copy.deepcopy(parameters)

    converted = convert_responses_tools(
        [Tool(name="page_tool", description="Browser action", parameters=parameters)],
        "openai-codex",
        "gpt-5.6-luna",
    )

    assert converted[0]["strict"] is True
    assert "allOf" not in converted[0]["parameters"]
    assert converted[0]["parameters"]["required"] == ["action", "value"]
    assert converted[0]["parameters"]["properties"]["value"]["type"] == [
        "string",
        "null",
    ]
    assert parameters == original


def test_strict_optional_enum_accepts_null() -> None:
    """Nullable enums must widen via anyOf with typed branches rather than
    combining ``type: [T, "null"]`` with ``enum``, which Anthropic's strict
    tool-use validator rejects with 400 Invalid schema.
    """
    from jsonschema import Draft7Validator

    from openprogram.models.providers.schema.strict import fixup_for_strict

    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "space": {"type": "string", "enum": ["self", "global"], "description": "mem space"},
            "mode": {"enum": ["a", "b"]},
            "kind": {"type": "string", "enum": ["x", "y"]},
            "pre_nullable": {"type": ["string", "null"], "enum": ["p", "q"]},
        },
        "required": ["query", "kind", "pre_nullable"],
    }
    original = copy.deepcopy(parameters)

    converted = convert_responses_tools(
        [Tool(name="memory_search", description="Search", parameters=parameters)],
        "openai-codex",
        "gpt-5.6-luna",
    )[0]["parameters"]
    props = converted["properties"]

    assert props["space"] == {
        "anyOf": [
            {"type": "string", "enum": ["self", "global"]},
            {"type": "null"},
        ],
        "description": "mem space",
    }
    assert props["mode"] == {
        "anyOf": [
            {"type": "string", "enum": ["a", "b"]},
            {"type": "null"},
        ],
    }
    assert props["pre_nullable"] == {
        "anyOf": [
            {"type": "string", "enum": ["p", "q"]},
            {"type": "null"},
        ],
    }
    # A required scalar enum stays exact.
    assert props["kind"] == {"type": "string", "enum": ["x", "y"]}
    assert parameters == original
    assert fixup_for_strict(converted) == converted

    validator = Draft7Validator(converted)
    assert validator.is_valid({"query": "hi", "kind": "x", "space": None, "mode": None, "pre_nullable": None})
    assert validator.is_valid({"query": "hi", "kind": "x", "space": "self", "mode": "a", "pre_nullable": "p"})
    assert not validator.is_valid({"query": "hi", "kind": "x", "space": "invalid", "mode": "a", "pre_nullable": "p"})


def test_claude_code_workflow_reaches_codex_with_arbitrary_json_args(monkeypatch) -> None:
    from openprogram.models.gateway.messages import parse_request
    from openprogram.models.providers.adapters.openai_codex.openai_codex import _build_request_body
    from openprogram.models.providers.types import Model

    monkeypatch.setenv("OPENPROGRAM_STRICT_TOOLS", "1")
    model = Model(id="gpt-6.2-astra", name="Astra", api="openai-codex",
                  provider="openai-codex", base_url="https://example.invalid")
    # Claude Code's Workflow accepts args verbatim, including scalars, arrays and null.
    workflow = {
        "type": "object",
        "properties": {
            "script": {"type": "string"},
            "args": {"description": "Optional input value exposed to the script verbatim."},
        },
        "additionalProperties": False,
    }
    body = {"messages": [{"role": "user", "content": "Hello"}], "tools": [
        {"name": "Workflow", "input_schema": copy.deepcopy(workflow)},
        {"name": "Read", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}},
    ]}
    _, context, _, _ = parse_request(body, model=model)
    tools = _build_request_body(model, context, {}, [])["tools"]
    assert tools[0]["strict"] is False
    assert tools[0]["parameters"] == workflow
    assert body["tools"][0]["input_schema"] == workflow
    assert tools[1]["strict"] is True


@pytest.mark.parametrize("array_schema", [
    {"type": "array"},
    {"type": ["array", "null"]},
    {"type": "array", "items": {}},
])
def test_arrays_of_arbitrary_json_keep_their_schema(array_schema) -> None:
    parameters = {"type": "object", "properties": {"values": array_schema}}
    tool = Tool(name="collect", description="Collect values", parameters=parameters)
    wire = convert_responses_tools([tool], "openai-codex")[0]
    assert wire["strict"] is False
    assert wire["parameters"] == parameters
