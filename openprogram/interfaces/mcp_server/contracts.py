"""Public v1 MCP wrapper-tool contracts and local argument validation."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

import mcp.types as mcp_types
from jsonschema import Draft202012Validator
from mcp.shared.exceptions import McpError



_NON_BLANK_STRING = {"type": "string", "minLength": 1, "pattern": r"\S"}


def _object(
    properties: dict[str, Any], required: list[str] | None = None
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


_RAW_TOOL_DEFINITIONS: tuple[tuple[str, str, dict[str, Any], dict[str, Any], dict[str, bool]], ...] = (
    (
        "sessions_list",
        "List recent OpenProgram sessions.",
        _object({}),
        {
            "type": "object",
            "properties": {"sessions": {"type": "array"}},
            "required": ["sessions"],
        },
        {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False},
    ),
    (
        "session_get",
        "Read the active branch of one OpenProgram session.",
        _object({"session_id": _NON_BLANK_STRING}, ["session_id"]),
        {"type": "object"},
        {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False},
    ),
    (
        "prompt_send",
        "Send a prompt to an existing or new OpenProgram session.",
        _object(
            {"prompt": _NON_BLANK_STRING, "session_id": _NON_BLANK_STRING},
            ["prompt"],
        ),
        {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "text": {"type": "string"},
                "assistant_msg_id": {"type": "string"},
                "failed": {"type": "boolean"},
            },
            "required": ["session_id", "text", "assistant_msg_id", "failed"],
        },
        {"readOnlyHint": False, "idempotentHint": False, "openWorldHint": True},
    ),
    (
        "prompt_cancel",
        "Cancel an active MCP-owned prompt.",
        _object({"session_id": _NON_BLANK_STRING}, ["session_id"]),
        {"type": "object"},
        {"readOnlyHint": False, "idempotentHint": True, "openWorldHint": False},
    ),
    (
        "tools_list",
        "List Runtime tools exposed to this MCP client.",
        _object({}),
        {
            "type": "object",
            "properties": {"tools": {"type": "array"}},
            "required": ["tools"],
        },
        {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False},
    ),
    (
        "tool_call",
        "Call one Runtime tool exposed to this MCP client.",
        _object(
            {
                "name": _NON_BLANK_STRING,
                "arguments": {"type": "object", "default": {}},
            },
            ["name"],
        ),
        # No output schema: a Runtime tool answers in its own text, which is often not JSON,
        # and a declared schema obliges every result to carry structured content.
        None,
        {"readOnlyHint": False, "idempotentHint": False, "openWorldHint": True},
    ),
)

_RAW_LIVE_CONTROL_TOOL_DEFINITIONS: tuple[
    tuple[str, str, dict[str, Any], dict[str, Any], dict[str, bool]], ...
] = (
    (
        "live_status",
        "Check whether Live Control is running and which mode is active.",
        _object({}),
        {
            "type": "object",
            "properties": {
                "running": {"type": "boolean"},
                "mode": {"type": ["string", "null"]},
            },
            "required": ["running", "mode"],
            "additionalProperties": False,
        },
        {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False},
    ),
    (
        "live_annotate",
        "Draw a temporary annotation on the user's screen labeled with the authenticated client id; disappears after 5 seconds (max 20 per minute).",
        _object(
            {
                "x": {"type": "number"},
                "y": {"type": "number"},
                "width": {"type": "number", "minimum": 0},
                "height": {"type": "number", "minimum": 0},
                "label": {"type": "string", "maxLength": 120},
                "kind": {"type": "string", "enum": ["pin", "box"]},
            },
            ["x", "y"],
        ),
        {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["annotated", "not_running", "rate_limited"]},
                "message": {"type": "string"},
            },
            "required": ["status", "message"],
            "additionalProperties": False,
        },
        {"readOnlyHint": False, "idempotentHint": False, "openWorldHint": False},
    ),
    (
        "live_request",
        "Give the running Live Control a plain-text task (max 500 chars). It starts at once, or answers busy while another task runs. Cannot choose mode or inspect screenshots, controls, or steps.",
        _object(
            {
                "task": {"type": "string", "minLength": 1, "maxLength": 500, "pattern": r"\S"},
            },
            ["task"],
        ),
        {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["accepted", "denied", "done", "failed", "busy", "not_running"],
                },
                "message": {"type": "string"},
            },
            "required": ["status", "message"],
            "additionalProperties": False,
        },
        {"readOnlyHint": False, "idempotentHint": False, "openWorldHint": True},
    ),
)

_TOOL_DEFINITIONS = tuple(
    (
        name,
        description,
        json.dumps(schema, separators=(",", ":")),
        json.dumps(output_schema, separators=(",", ":")) if output_schema is not None else None,
        annotations,
    )
    for name, description, schema, output_schema, annotations in _RAW_TOOL_DEFINITIONS
)
_LIVE_CONTROL_TOOL_DEFINITIONS = tuple(
    (
        name,
        description,
        json.dumps(schema, separators=(",", ":")),
        json.dumps(output_schema, separators=(",", ":")) if output_schema is not None else None,
        annotations,
    )
    for name, description, schema, output_schema, annotations in _RAW_LIVE_CONTROL_TOOL_DEFINITIONS
)
LIVE_CONTROL_TOOL_NAMES = frozenset(name for name, *_ in _LIVE_CONTROL_TOOL_DEFINITIONS)
del _RAW_TOOL_DEFINITIONS, _RAW_LIVE_CONTROL_TOOL_DEFINITIONS

_VALIDATORS = MappingProxyType(
    {
        name: Draft202012Validator(json.loads(schema_json))
        for name, _, schema_json, _, _ in _TOOL_DEFINITIONS
    }
)
_LIVE_CONTROL_VALIDATORS = MappingProxyType(
    {
        name: Draft202012Validator(json.loads(schema_json))
        for name, _, schema_json, _, _ in _LIVE_CONTROL_TOOL_DEFINITIONS
    }
)

for _, _, _schema_json, _out_schema_json, _ in (*_TOOL_DEFINITIONS, *_LIVE_CONTROL_TOOL_DEFINITIONS):
    Draft202012Validator.check_schema(json.loads(_schema_json))
    if _out_schema_json is not None:
        Draft202012Validator.check_schema(json.loads(_out_schema_json))


def _materialize_tools(
    definitions: tuple[tuple[str, str, str, str | None, dict[str, bool]], ...],
) -> tuple[mcp_types.Tool, ...]:
    return tuple(
        mcp_types.Tool(
            name=name,
            description=description,
            inputSchema=json.loads(schema_json),
            outputSchema=json.loads(out_schema_json) if out_schema_json is not None else None,
            annotations=mcp_types.ToolAnnotations(**annotations),
        )
        for name, description, schema_json, out_schema_json, annotations in definitions
    )


def get_mcp_tools(*, include_live_control: bool = False) -> tuple[mcp_types.Tool, ...]:
    defs = (
        (*_TOOL_DEFINITIONS, *_LIVE_CONTROL_TOOL_DEFINITIONS)
        if include_live_control
        else _TOOL_DEFINITIONS
    )
    return _materialize_tools(defs)


def get_live_control_mcp_tools() -> tuple[mcp_types.Tool, ...]:
    return _materialize_tools(_LIVE_CONTROL_TOOL_DEFINITIONS)


def build_structured_content(tool_name: str, result: Any) -> dict[str, Any] | None:
    """Project valid JSON tool output into an MCP 2025-11-25 ``structuredContent`` object."""
    if getattr(result, "is_error", False):
        return None
    content = getattr(result, "content", None) or ()
    if not content:
        return None
    raw_text = getattr(content[0], "text", None)
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None
    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return None
    if tool_name == "sessions_list" and isinstance(parsed, list):
        return {"sessions": parsed}
    if tool_name == "tools_list" and isinstance(parsed, list):
        return {"tools": parsed}
    if isinstance(parsed, dict):
        return parsed
    return {"value": parsed}


def _error(code: int, message: str) -> McpError:
    return McpError(mcp_types.ErrorData(code=code, message=message))


def _error_path(error) -> str:
    parts = [str(part) for part in error.absolute_path]
    path = "$" + "".join(
        f"[{part}]" if part.isdigit() else f".{part}" for part in parts
    )
    return path[:160]


def _copy_json(value):
    if isinstance(value, Mapping):
        copied = {}
        for key, item in value.items():
            if type(key) is not str:
                raise TypeError("object keys must be strings")
            copied[key] = _copy_json(item)
        return copied
    if isinstance(value, list):
        return [_copy_json(item) for item in value]
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise TypeError("value is not JSON-compatible")


def validate_tool_call(
    name: str,
    arguments: Mapping[str, Any] | None,
    *,
    include_live_control: bool = False,
) -> dict[str, Any]:
    """Validate one fixed wrapper call and return a detached normalized dict."""
    validator = _VALIDATORS.get(name)
    if validator is None and include_live_control:
        validator = _LIVE_CONTROL_VALIDATORS.get(name)
    if validator is None:
        raise _error(mcp_types.METHOD_NOT_FOUND, "unknown MCP wrapper tool")
    if arguments is None:
        normalized: dict[str, Any] = {}
    elif isinstance(arguments, Mapping):
        copy_failed = False
        try:
            normalized = _copy_json(arguments)
        except Exception:
            copy_failed = True
        if copy_failed:
            raise _error(mcp_types.INVALID_PARAMS, "invalid arguments at $: value")
    else:
        raise _error(mcp_types.INVALID_PARAMS, "invalid arguments at $: type")

    if name == "tool_call" and normalized.get("arguments") is None:
        normalized["arguments"] = {}

    errors = sorted(
        validator.iter_errors(normalized),
        key=lambda error: (_error_path(error), str(error.validator)),
    )
    if errors:
        first = errors[0]
        raise _error(
            mcp_types.INVALID_PARAMS,
            f"invalid arguments at {_error_path(first)}: {first.validator}",
        )
    return normalized


__all__ = [
    "LIVE_CONTROL_TOOL_NAMES",
    "build_structured_content",
    "get_live_control_mcp_tools",
    "get_mcp_tools",
    "validate_tool_call",
]
