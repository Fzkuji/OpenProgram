"""Optional tool params (those with a Python default) must accept ``null`` in
their JSON schema — the model naturally passes null to mean "unspecified",
and the impl already treats None/"" as "use the default". Before this fix a
bare {"type":"string"} rejected null at the validator and the whole tool call
failed (observed: agent's agent_id=None → "None is not of type 'string'").

Applies to EVERY tool, not just agent.
"""
from __future__ import annotations

from typing import Annotated, NotRequired, Required, TypedDict

from openprogram.runtime.agent.tool_schema import (
    _build_parameters_schema,
    _allow_null,
    _widen_optionals_to_null,
    _close_objects,
)

_NotRequiredInt = NotRequired[int]
_AnnotatedStr = Annotated[str, "meta"]


class _TypedEdgeItem(TypedDict):
    id: Required[str]
    count: NotRequired[int]
    tag: Annotated[str, "meta"]


def _type_of(schema_prop):
    return schema_prop.get("type")


def _accepts_null(schema_prop) -> bool:
    t = schema_prop.get("type")
    if t == "null":
        return True
    if isinstance(t, list):
        return "null" in t
    if t is None:
        for union_key in ("oneOf", "anyOf"):
            if union_key in schema_prop:
                return any(v.get("type") == "null" for v in schema_prop[union_key])
        if "enum" in schema_prop:
            return None in schema_prop["enum"]
        return True  # free-form
    return False


# ── generator marks required; the exit-point widens optionals ──
# Architecture (mirrors opencode's provider/transform.ts `schema()`): the
# generator only decides `required`; widening optionals to accept null happens
# once, centrally, at the schema exit point (_widen_optionals_to_null), so it
# covers BOTH generated and hand-written schemas.

def test_generator_marks_only_no_default_as_required():
    def fn(prompt: str, agent_id: str = "", wait: bool = True):
        """
        prompt: p
        agent_id: a
        wait: w
        """
    schema = _build_parameters_schema(fn)
    # required = only the no-default param; generator does NOT add null itself
    assert schema.get("required") == ["prompt"]


def test_exit_point_widens_optionals_not_required():
    # The full pipeline: generate → widen. Optionals accept null, required
    # stays strict. This is exactly what a tool's final .parameters looks like.
    def fn(prompt: str, agent_id: str = "", wait: bool = True):
        """
        prompt: p
        agent_id: a
        wait: w
        """
    schema = _widen_optionals_to_null(_build_parameters_schema(fn))
    props = schema["properties"]
    assert _accepts_null(props["agent_id"]), props["agent_id"]
    assert _accepts_null(props["wait"]), props["wait"]
    assert props["prompt"].get("type") == "string"  # required → not widened


def test_exit_point_widens_handwritten_schema():
    # Hand-written schema (the ~80 params the generator never saw) is covered
    # by the same exit point.
    handwritten = {
        "type": "object",
        "properties": {
            "action": {"type": "string"},
            "command": {"type": "string", "description": "optional"},
        },
        "required": ["action"],
    }
    out = _widen_optionals_to_null(handwritten)
    assert out["properties"]["action"].get("type") == "string"  # required
    assert _accepts_null(out["properties"]["command"])           # optional


# ── _allow_null unit behaviour ──

def test_allow_null_widens_string():
    assert _allow_null({"type": "string"})["type"] == ["string", "null"]


def test_allow_null_idempotent():
    once = _allow_null({"type": "string"})
    twice = _allow_null(once)
    assert once == twice


def test_allow_null_empty_schema_untouched():
    assert _allow_null({}) == {}


def test_allow_null_oneof_adds_null_variant():
    out = _allow_null({"oneOf": [{"type": "string"}, {"type": "integer"}]})
    assert any(v.get("type") == "null" for v in out["oneOf"])


# Declared fields remain closed; anonymous objects retain dynamic keys.

def test_object_type_closed():
    out = _close_objects({"type": "object", "properties": {}})
    assert out["additionalProperties"] is False


def test_anonymous_object_or_null_remains_mapping():
    out = _close_objects({"type": ["object", "null"]})
    assert out["additionalProperties"] is True


def test_nested_object_closed():
    out = _close_objects({
        "type": "object",
        "properties": {"cfg": {"type": "object", "properties": {}}},
    })
    assert out["additionalProperties"] is False
    assert out["properties"]["cfg"]["additionalProperties"] is False


def test_non_object_untouched():
    out = _close_objects({"type": "string"})
    assert "additionalProperties" not in out


def test_close_objects_idempotent():
    once = _close_objects({"type": "object", "properties": {}})
    assert _close_objects(once) == once


def test_get_mcp_prompt_arguments_retain_dynamic_keys():
    from openprogram.programs import agent_tools
    t = next((x for x in agent_tools(toolset="full") if x.name == "get_mcp_prompt"), None)
    assert t is not None
    args = t.parameters["properties"]["arguments"]
    assert args.get("additionalProperties") == {}  # dict[str, Any] values remain free-form.


# ── the actual bug: the agent tool's optional saved-Agent parameter ──
# (named ``agent``; ``agent_id`` is its older name, accepted but not advertised)

def test_agent_tool_agent_param_accepts_null():
    from openprogram.programs import agent_tools
    tool = next((t for t in agent_tools(toolset="full") if t.name == "agent"), None)
    assert tool is not None, "agent tool must be registered"
    params = tool.parameters
    assert params, "agent tool must expose a parameters schema"
    props = params["properties"]
    assert "agent" in props
    assert _accepts_null(props["agent"]), props["agent"]
    # optional → not in required
    assert "agent" not in params.get("required", [])


# The Codex backend fails a request whose type list with "null" describes an
# object with declared fields or an array of them; such optionals use anyOf.

def test_allow_null_object_with_fields_uses_any_of():
    steps = {"type": "array", "description": "steps",
             "items": {"type": "object", "properties": {"x": {"type": "number"}}}}
    out = _allow_null(steps)
    assert out == {"anyOf": [{"type": "array", "items": steps["items"]}, {"type": "null"}], "description": "steps"}
    assert _allow_null(out) == out
    assert _allow_null({"type": "object", "properties": {}})["anyOf"][1] == {"type": "null"}


def test_allow_null_free_form_object_keeps_type_list():
    assert _allow_null({"type": "object"})["type"] == ["object", "null"]
    assert _allow_null({"type": "array", "items": {"type": "string"}})["type"] == ["array", "null"]


def test_gemini_folds_a_nullable_union_back_into_its_schema():
    from openprogram.models.providers.schema.dialects import gemini_openapi
    out = gemini_openapi(_allow_null({"type": "object", "properties": {"x": {"type": "number"}}}))
    assert out == {"type": "object", "properties": {"x": {"type": "number"}}, "nullable": True}

    enum_out = gemini_openapi(
        _allow_null({"type": "string", "enum": ["self", "global"], "description": "scope"})
    )
    assert enum_out == {
        "type": "string",
        "enum": ["self", "global"],
        "nullable": True,
        "description": "scope",
    }


def test_allow_null_widens_enums_via_typed_any_of():
    from jsonschema import Draft7Validator

    typed = _allow_null({"type": "string", "enum": ["self", "global"], "description": "mem"})
    assert typed == {
        "anyOf": [
            {"type": "string", "enum": ["self", "global"]},
            {"type": "null"},
        ],
        "description": "mem",
    }
    assert _allow_null(typed) == typed

    bare = _allow_null({"enum": ["incoming", "outgoing"]})
    assert bare == {
        "anyOf": [
            {"type": "string", "enum": ["incoming", "outgoing"]},
            {"type": "null"},
        ],
    }

    legacy_list = _allow_null({"type": ["string", "null"], "enum": ["self", "global"]})
    assert legacy_list == {
        "anyOf": [
            {"type": "string", "enum": ["self", "global"]},
            {"type": "null"},
        ],
    }

    validator = Draft7Validator(typed)
    assert validator.is_valid(None)
    assert validator.is_valid("self")
    assert not validator.is_valid("other")


def test_tool_schema_tuples_typeddict_wrappers_and_partial_annotations():
    from openprogram.runtime.agent.tool_schema import (
        _is_data_type,
        _python_type_to_json_schema,
    )

    item_schema = _python_type_to_json_schema(_TypedEdgeItem)
    assert item_schema == {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "count": {"type": "integer"},
            "tag": {"type": "string"},
        },
        "additionalProperties": False,
        "required": ["id", "tag"],
    }
    assert _is_data_type(_NotRequiredInt) is True
    assert _is_data_type(_AnnotatedStr) is True
    assert _is_data_type("None | str") is True
    assert _is_data_type("Optional[int]") is True

    assert _python_type_to_json_schema(tuple[str, int]) == {
        "type": "array",
        "items": [{"type": "string"}, {"type": "integer"}],
    }
    assert _python_type_to_json_schema(tuple[int, ...]) == {
        "type": "array",
        "items": {"type": "integer"},
    }
    assert _python_type_to_json_schema(tuple[()]) == {"type": "array"}

    # _allow_null converts pre-nullable declared objects and arrays of nullable objects to anyOf.
    pre_obj = _allow_null({"type": ["object", "null"], "properties": {"x": {"type": "string"}}, "title": "Opt"})
    assert pre_obj == {
        "anyOf": [{"type": "object", "properties": {"x": {"type": "string"}}}, {"type": "null"}],
        "title": "Opt",
    }
    arr_nullable_obj = _allow_null({
        "type": "array",
        "items": {"anyOf": [{"type": "object", "properties": {"x": {"type": "number"}}}, {"type": "null"}]},
    })
    assert "anyOf" in arr_nullable_obj and {"type": "null"} in arr_nullable_obj["anyOf"]

    # One unresolvable local annotation must not wipe out resolved hints on sibling params.
    class _LocalOnly:
        pass

    def mixed(resolved: int, unresolvable: "_LocalOnly"):  # type: ignore[name-defined]  # noqa: F821
        return resolved, unresolvable

    built = _build_parameters_schema(mixed)
    assert built["properties"]["resolved"] == {"type": "integer"}
