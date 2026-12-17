"""Rewrite arbitrary JSON Schema for OpenAI strict mode compatibility.

OpenAI's structured-outputs / strict-mode validation is a constrained
subset of JSON Schema:

  * Every ``object`` schema MUST set ``additionalProperties: false``.
  * Every property declared under an object MUST appear in the
    ``required`` list. Optional fields are expressed by making the
    type a union with ``"null"`` instead of omitting from ``required``.
  * A handful of JSON Schema keywords are not supported and silently
    rejected on the server: ``pattern``, ``format``, ``minLength``,
    ``maxLength``, ``minimum``, ``maximum``, ``multipleOf``, ``minItems``,
    ``maxItems``, ``uniqueItems``, ``default``, ``contentEncoding``,
    ``contentMediaType``, ``examples``, ``$ref`` (in the function-tool
    flavour). Leaving them in a tool definition gets the whole
    completion rejected with 400.

  * Optional ``enum`` works fine and is honoured by constrained decoding
    — the LLM literally cannot emit a value outside the enum.

  * Top-level schema MUST be an ``object``.

This module's ``fixup_for_strict()`` takes a copy of any schema and
applies the rewrites in-place on the copy so the original tool
definition (used by other providers + the docs / catalog) is untouched.

References:
  * https://platform.openai.com/docs/guides/structured-outputs
  * https://openai.com/index/introducing-structured-outputs-in-the-api/
"""

from __future__ import annotations

import copy
from typing import Any


# JSON Schema keywords OpenAI's strict mode doesn't accept. Some are
# numeric/string facet validators (pattern, minimum, …); some are
# documentation-only sugar (default, examples) we'd just lose.
# Stripping them is safe because the LLM constrained-decoding contract
# is "match the schema as declared" — anything we'd express via these
# keywords gets enforced via type / enum / properties instead.
_UNSUPPORTED_KEYWORDS: frozenset[str] = frozenset({
    "pattern",
    "format",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minItems",
    "maxItems",
    "uniqueItems",
    "default",
    "examples",
    "contentEncoding",
    "contentMediaType",
    "$ref",
    "$defs",
    "definitions",
    # OpenAI's strict function-tool dialect rejects ``allOf`` outright
    # (including at the root of an otherwise valid object schema).  Our
    # canonical tools use it only for conditional validation such as
    # ``if action == verify, then require ...``; the runtime validates those
    # arguments again, so dropping the unsupported provider-side constraint
    # preserves functionality instead of making every request fail with 400.
    "allOf",
})


# A schema containing only annotations accepts any JSON value. Projecting it
# into strict mode would require inventing a type the tool never specified.
_ANNOTATIONS = frozenset({
    "$schema", "$id", "$comment", "title", "description", "default", "examples",
    "deprecated", "readOnly", "writeOnly",
})


def requires_tool_passthrough(schema: Any) -> bool:
    """Whether strict would narrow arbitrary values or dynamic object keys.

    Only schema-bearing children are inspected; examples and enum values are data.
    A top-level declared object without additionalProperties keeps the existing
    fixed-field strict conversion, while explicit open keys remain mappings.
    """
    if not isinstance(schema, dict):
        return schema is True
    if schema.keys() <= _ANNOTATIONS:
        return True
    types = schema.get("type")
    if not isinstance(types, list):
        types = [types]
    if "array" in types and "items" not in schema:
        return True
    if "object" in types:
        additional = schema.get("additionalProperties")
        if additional is True or isinstance(additional, dict):
            return True
        if "properties" not in schema and "additionalProperties" not in schema:
            return True
        if schema.get("patternProperties"):
            return True
    for key in ("properties", "patternProperties", "$defs", "definitions"):
        values = schema.get(key)
        if isinstance(values, dict) and any(requires_tool_passthrough(v) for v in values.values()):
            return True
    for key in ("items", "additionalProperties", "additionalItems", "not", "if", "then", "else"):
        value = schema.get(key)
        if requires_tool_passthrough(value) or isinstance(value, list) and any(requires_tool_passthrough(v) for v in value):
            return True
    return any(
        any(requires_tool_passthrough(v) for v in schema.get(key, []))
        for key in ("anyOf", "oneOf", "allOf")
        if isinstance(schema.get(key), list)
    )


def fixup_for_strict(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a deep copy of ``schema`` rewritten for OpenAI strict mode.

    Three rewrites applied recursively to every nested ``object``:

      1. Force ``additionalProperties: false``.
      2. Make every property that isn't already required appear as
         "required + nullable" (``type: [<old>, "null"]``). Strict
         doesn't allow partial-required; we preserve "this field is
         optional" semantics by letting the LLM emit null.
      3. Strip unsupported JSON Schema keywords from the property
         descriptors.

    Top-level non-object schemas (e.g. a tool that takes a string
    argument directly — unusual, but seen in some hand-rolled specs)
    are wrapped in a ``{ type: object, properties: {...} }`` envelope
    so OpenAI's "top-level must be object" rule is met. We don't ship
    any tools that need this today, but the wrap keeps us safe.

    Behaviour is idempotent: calling ``fixup_for_strict`` on an
    already-strict schema is a no-op modulo deep-copy cost.
    """
    if not isinstance(schema, dict):
        return schema
    if requires_tool_passthrough(schema):
        raise ValueError("strict tool schema cannot preserve dynamic mapping keys or arbitrary JSON values")
    out = copy.deepcopy(schema)
    _rewrite_in_place(out)
    if out.get("type") != "object":
        # Strict requires a top-level object schema. Wrap whatever we
        # got into a single-property object so the LLM still has a
        # path to express the original payload.
        return {
            "type": "object",
            "properties": {"value": out},
            "required": ["value"],
            "additionalProperties": False,
        }
    return out


def _schema_types(node: dict[str, Any]) -> list[str]:
    """Return declared type names from a scalar or list ``type`` field."""
    t = node.get("type")
    if isinstance(t, str):
        return [t]
    if isinstance(t, list):
        return [item for item in t if isinstance(item, str)]
    return []


def _holds_declared_object(node: dict[str, Any]) -> bool:
    """Whether ``node`` is a declared-fields object or an array holding one."""
    types = _schema_types(node)
    if "object" in types and isinstance(node.get("properties"), dict):
        return True
    items = node.get("items")
    if "array" not in types or not isinstance(items, dict):
        return False
    if _holds_declared_object(items):
        return True
    return any(
        isinstance(branch, dict) and _holds_declared_object(branch)
        for key in ("anyOf", "oneOf")
        for branch in (items.get(key) or [])
    )


def _wrap_in_nullable_any_of(node: dict[str, Any]) -> None:
    """Rewrite a nullable node in place as ``anyOf: [inner, {"type": "null"}]``.

    OpenAI/Codex strict decoding rejects ``type: ["object", "null"]`` with
    declared fields and arrays of them, so these widen via ``anyOf``.
    """
    annotations: dict[str, Any] = {}
    for key in ("description", "title"):
        if key in node:
            annotations[key] = node[key]
    inner = {k: v for k, v in node.items() if k not in ("description", "title")}
    t = inner.get("type")
    if isinstance(t, list):
        non_null = [item for item in t if isinstance(item, str) and item != "null"]
        if len(non_null) == 1:
            inner["type"] = non_null[0]
        elif non_null:
            inner["type"] = non_null
        else:
            inner["type"] = "null"
    node.clear()
    node.update({"anyOf": [inner, {"type": "null"}], **annotations})


def _rewrite_in_place(node: Any) -> None:
    if isinstance(node, dict):
        # Strip unsupported keywords first (so we don't recurse into
        # them needlessly).
        for kw in list(node.keys()):
            if kw in _UNSUPPORTED_KEYWORDS:
                node.pop(kw, None)
        normalize_enum_node(node, make_nullable=False)

        types = _schema_types(node)
        if "object" in types:
            props = node.get("properties")
            if isinstance(props, dict):
                existing_required = set(node.get("required") or [])
                for name, prop in props.items():
                    _rewrite_in_place(prop)
                    if name not in existing_required:
                        _make_nullable(prop)
                        existing_required.add(name)
                node["required"] = sorted(existing_required)
            # additionalProperties: false is non-negotiable for strict.
            node["additionalProperties"] = False

        if "array" in types:
            items = node.get("items")
            if isinstance(items, dict):
                _rewrite_in_place(items)
            elif isinstance(items, list):
                for it in items:
                    _rewrite_in_place(it)

        # Recurse into the combinators that remain valid in strict. ``allOf``
        # was removed above because the function-tool endpoint rejects it.
        for combinator in ("anyOf", "oneOf"):
            if combinator in node and isinstance(node[combinator], list):
                for sub in node[combinator]:
                    _rewrite_in_place(sub)

        if (
            isinstance(node.get("type"), list)
            and "null" in node["type"]
            and _holds_declared_object(node)
        ):
            _wrap_in_nullable_any_of(node)

    elif isinstance(node, list):
        for item in node:
            _rewrite_in_place(item)


def _infer_json_type(value: Any) -> str | None:
    """Map a JSON scalar Python value to its JSON Schema primitive type name."""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    return None


def _group_enum_values(
    values: list[Any], allowed_types: list[str] | None = None
) -> list[dict[str, Any]]:
    """Build typed ``{"type": ..., "enum": ...}`` branches without mutating lists."""
    if not values:
        return []
    if allowed_types is not None:
        buckets: dict[str, list[Any]] = {typ: [] for typ in allowed_types}
        for val in values:
            inferred = _infer_json_type(val)
            if inferred == "integer" and "integer" not in buckets and "number" in buckets:
                inferred = "number"
            if inferred is None or inferred not in buckets:
                return [{"enum": list(values)}]
            buckets[inferred].append(val)
        return [{"type": typ, "enum": vals} for typ, vals in buckets.items() if vals]

    inferred_list = [_infer_json_type(val) for val in values]
    if any(typ is None for typ in inferred_list):
        return [{"enum": list(values)}]
    # Merge integer + number into number when an untyped numeric enum mixes both.
    has_num = "number" in inferred_list
    has_int = "integer" in inferred_list
    buckets = {}
    for val, typ in zip(values, inferred_list):
        assert typ is not None
        effective = "number" if (has_num and has_int and typ == "integer") else typ
        buckets.setdefault(effective, []).append(val)
    return [{"type": typ, "enum": vals} for typ, vals in buckets.items()]


def normalize_enum_node(node: dict[str, Any], *, make_nullable: bool = False) -> bool:
    """Normalize an ``enum`` schema so nullability uses ``anyOf`` with typed branches.

    Strict structured-output validators (Anthropic / OpenAI) reject ``"type": [T, "null"]``
    paired with ``"enum"``, and Anthropic requires ``"type"`` on enum schemas. Rewrites
    ``node`` in place when needed and never mutates pre-existing lists.
    """
    enum = node.get("enum")
    if not isinstance(enum, list):
        return False

    t = node.get("type")
    has_null = (
        make_nullable
        or (None in enum)
        or (t == "null")
        or (isinstance(t, list) and "null" in t)
    )
    non_null_vals = [val for val in enum if val is not None]

    # Exact required scalar enum (e.g. {"type": "string", "enum": ["a", "b"]}).
    if not has_null and isinstance(t, str) and t != "null":
        return True

    preserved = {k: v for k, v in node.items() if k not in ("type", "enum")}

    branches: list[dict[str, Any]] = []
    if non_null_vals:
        if isinstance(t, str):
            if t != "null":
                branches = [{"type": t, "enum": non_null_vals}]
            else:
                branches = _group_enum_values(non_null_vals)
        elif isinstance(t, list):
            non_null_types = [x for x in t if isinstance(x, str) and x != "null"]
            if len(non_null_types) == 1:
                branches = [{"type": non_null_types[0], "enum": non_null_vals}]
            elif len(non_null_types) > 1:
                branches = _group_enum_values(non_null_vals, non_null_types)
            else:
                branches = _group_enum_values(non_null_vals)
        else:
            branches = _group_enum_values(non_null_vals)

    if has_null:
        replacement: dict[str, Any] = (
            {"anyOf": [*branches, {"type": "null"}], **preserved}
            if branches
            else {"type": "null", **preserved}
        )
    elif len(branches) == 1:
        replacement = {**branches[0], **preserved}
    elif len(branches) > 1:
        replacement = {"anyOf": branches, **preserved}
    else:
        replacement = {"enum": non_null_vals, **preserved} if non_null_vals else preserved

    node.clear()
    node.update(replacement)
    return True


def _make_nullable(prop: dict[str, Any]) -> None:
    """Add ``"null"`` to a property's schema so strict mode accepts omitting it.

    Handles four input shapes:
      * ``"enum"`` schemas → normalized to ``{"anyOf": [{"type": ..., "enum": ...}, {"type": "null"}]}``
      * ``{"type": "string"}`` → ``{"type": ["string", "null"]}``
      * ``{"type": ["string", "integer"]}`` → adds ``"null"`` to the list
      * ``{"anyOf": [...]}`` → appends ``{"type": "null"}`` to the union
    """
    # Every widening builds new collections so shared tool-spec lists are never
    # mutated across schemas.
    if normalize_enum_node(prop, make_nullable=True):
        return
    if _holds_declared_object(prop):
        _wrap_in_nullable_any_of(prop)
        return
    t = prop.get("type")
    if isinstance(t, str):
        if t == "null":
            return
        prop["type"] = [t, "null"]
        return
    if isinstance(t, list):
        if "null" not in t:
            prop["type"] = [*t, "null"]
        return
    # Type omitted but anyOf/oneOf-style union present.
    for combinator in ("anyOf", "oneOf"):
        branches = prop.get(combinator)
        if isinstance(branches, list):
            if not any(isinstance(b, dict) and b.get("type") == "null" for b in branches):
                prop[combinator] = [*branches, {"type": "null"}]
            return
    if "const" in prop and prop.get("const") is not None:
        _wrap_in_nullable_any_of(prop)
        return
