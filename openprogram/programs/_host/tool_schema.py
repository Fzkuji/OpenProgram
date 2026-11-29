"""A function's JSON Schema, read from its type hints and docstring."""
from __future__ import annotations

import inspect
import re
from typing import Any, Callable, Optional, Union, get_args, get_origin


# ---------------------------------------------------------------------------
# Schema generation from type hints + docstring
# ---------------------------------------------------------------------------

_DOC_ARG_RE = re.compile(r"^\s*(\w+)\s*:\s*(.+)$")

def _parse_docstring(doc: str) -> tuple[str, dict[str, str]]:
    """Returns (description, {arg_name: arg_doc}).

    Description = first paragraph. Arg docs from a Google-style
    "Args:" section. Other sections (Returns, Raises) ignored.
    """
    if not doc:
        return "", {}
    lines = inspect.cleandoc(doc).split("\n")
    desc_lines: list[str] = []
    args: dict[str, str] = {}
    in_args = False
    desc_done = False  # flips after first blank line — preserves rest
    current_arg: Optional[str] = None
    for line in lines:
        stripped = line.strip()
        if stripped.lower() in ("args:", "arguments:", "parameters:"):
            in_args = True
            current_arg = None
            desc_done = True
            continue
        if in_args and stripped.lower() in ("returns:", "return:", "raises:",
                                              "yields:", "examples:"):
            in_args = False
            current_arg = None
            continue
        if in_args:
            m = _DOC_ARG_RE.match(line)
            if m:
                current_arg = m.group(1)
                args[current_arg] = m.group(2).strip()
            elif current_arg and stripped:
                args[current_arg] += " " + stripped
            continue
        if desc_done:
            continue
        if stripped:
            desc_lines.append(stripped)
        elif desc_lines:
            # First blank line ends the short-description paragraph
            # but we KEEP scanning (Args: may come later).
            desc_done = True
    return " ".join(desc_lines).strip(), args


_PRIMITIVE_TYPES = {
    str: "string", int: "integer", float: "number", bool: "boolean",
}


def _python_type_to_json_schema(tp: Any, *, preserve_null: bool = False) -> dict[str, Any]:
    """Best-effort conversion. Handles primitives, Optional, list[X],
    dict, Literal[...], Union[A, B] (becomes {"oneOf": [...]}).
    Mapping values preserve declared null unions recursively. Ordinary fields
    retain the existing Optional/default conversion. Anything exotic falls
    back to {} (LLM gets a free-form value)."""
    if tp is None or tp is type(None):
        return {"type": "null"}
    if tp in _PRIMITIVE_TYPES:
        return {"type": _PRIMITIVE_TYPES[tp]}

    origin = get_origin(tp)
    args = get_args(tp)

    # Two union spellings reach here and they have DIFFERENT origins:
    #   * ``Optional[X]`` / ``Union[X, None]``  → origin is ``typing.Union``
    #   * ``X | None`` (PEP 604, py3.10+)        → origin is ``types.UnionType``
    # The old code only matched ``typing.Union``, so every parameter
    # written in the modern ``X | None`` style (e.g. ``path: str | None``)
    # fell through to the ``return {}`` at the bottom and produced a
    # schema with NO ``type`` key. OpenAI/codex's Responses API rejects
    # such a tool with HTTP 400 ("parameter '<x>' must have a 'type'
    # key"), which silently broke tool use for every tool using that
    # syntax (bash.timeout, glob.path, …) — including the main chat.
    import types as _types
    _union_origins = (Union, getattr(_types, "UnionType", ()))
    if origin in _union_origins:
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            # Optional[X] → schema of X (caller marks it optional via
            # absence from required list).
            value = _python_type_to_json_schema(non_none[0], preserve_null=preserve_null)
        else:
            value = {"oneOf": [_python_type_to_json_schema(a, preserve_null=preserve_null) for a in non_none]}
        return _allow_null(value) if preserve_null and type(None) in args else value

    if origin in (list, tuple):
        if args:
            return {"type": "array", "items": _python_type_to_json_schema(args[0], preserve_null=preserve_null)}
        return {"type": "array"}

    from collections.abc import Mapping
    if tp in (dict, Mapping) or origin in (dict, Mapping):
        values = _python_type_to_json_schema(args[1], preserve_null=True) if len(args) > 1 else True
        return {"type": "object", "additionalProperties": values}

    # Literal[...]
    if hasattr(tp, "__class__") and tp.__class__.__name__ == "_LiteralGenericAlias":
        return {"enum": list(args)}

    return {}


def _allow_null(schema: dict[str, Any]) -> dict[str, Any]:
    """Widen a JSON schema so it also accepts ``null``. Used for optional
    params (those with a Python default) — the model may pass null to mean
    "unspecified", and the impl already handles None/""; rejecting null at
    the validator would make the whole tool call fail. Idempotent."""
    if not schema:
        # Bare {} already accepts anything (incl. null) — nothing to do.
        return schema
    out = dict(schema)
    t = out.get("type")
    if t is None:
        if "oneOf" in out:
            variants = list(out["oneOf"])
            if not any(v.get("type") == "null" for v in variants):
                variants.append({"type": "null"})
            out["oneOf"] = variants
        elif "enum" in out:
            if None not in out["enum"]:
                out["enum"] = [*out["enum"], None]
        # else: no type/oneOf/enum — treat as free-form, accepts null.
        return out
    if (t == "null" or (isinstance(t, list) and "null" in t)):
        return out
    if _holds_object(out):
        # The Codex backend fails the whole request, with an empty error event,
        # when a type list with "null" describes an object or an array of
        # objects; the same choice spelled as anyOf is accepted.
        description = out.pop("description", None)
        widened: dict[str, Any] = {"anyOf": [out, {"type": "null"}]}
        if description is not None:
            widened["description"] = description
        return widened
    out["type"] = [*t, "null"] if isinstance(t, list) else [t, "null"]
    return out


def _holds_object(schema: dict[str, Any]) -> bool:
    """An object with declared fields, or an array of such objects; free-form
    mappings are accepted as a type list and keep that form."""
    def declared(node: dict[str, Any]) -> bool:
        return _has_object_type(node) and ("properties" in node or node.get("additionalProperties") is False)
    if declared(schema):
        return True
    t = schema.get("type")
    items = schema.get("items")
    return (t == "array" or (isinstance(t, list) and "array" in t)) and isinstance(items, dict) and declared(items)


def _has_object_type(schema: dict[str, Any]) -> bool:
    t = schema.get("type")
    return t == "object" or (isinstance(t, list) and "object" in t)


def _close_objects(schema: Any) -> Any:
    """Close declared object fields while retaining dynamic mapping schemas."""
    if not isinstance(schema, dict):
        return schema
    out = dict(schema)
    if isinstance(out.get("properties"), dict):
        out["properties"] = {k: _close_objects(v) for k, v in out["properties"].items()}
    if isinstance(out.get("items"), dict):
        out["items"] = _close_objects(out["items"])
    if isinstance(out.get("additionalProperties"), dict):
        out["additionalProperties"] = _close_objects(out["additionalProperties"])
    for key in ("oneOf", "anyOf", "allOf"):
        if isinstance(out.get(key), list):
            out[key] = [_close_objects(v) for v in out[key]]
    if _has_object_type(out) and "additionalProperties" not in out:
        out["additionalProperties"] = "properties" not in out
    return out


def _widen_optionals_to_null(params: Any) -> Any:
    """Given a tool's top-level ``parameters`` object schema, widen every
    OPTIONAL property (one not listed in ``required``) so it also accepts
    ``null``. Close nested declared-field objects while preserving anonymous
    and typed mappings, which provider adapters send without strict mode.

    One central place, applied to both generated and hand-written schemas.
    Idempotent; leaves non-object / malformed schemas untouched."""
    if not isinstance(params, dict):
        return params
    props = params.get("properties")
    if not isinstance(props, dict):
        return params
    required = set(params.get("required") or [])
    out = dict(params)
    out["properties"] = {
        name: _close_objects(
            sch if name in required or not isinstance(sch, dict)
            else _allow_null(sch))
        for name, sch in props.items()
    }
    return out


def _null_defaults(fn: Callable, sig: inspect.Signature) -> dict[str, Any]:
    """Optional parameters whose annotation excludes None, with their defaults."""
    import types
    import typing
    try:
        hints = typing.get_type_hints(fn)
    except Exception:
        hints = {}
    out: dict[str, Any] = {}
    for name, param in sig.parameters.items():
        if param.default is inspect.Parameter.empty or param.default is None:
            continue
        hint = hints.get(name, Any)
        if hint is Any or hint is type(None):
            continue
        if get_origin(hint) in (Union, types.UnionType) and type(None) in get_args(hint):
            continue
        out[name] = param.default
    return out


def _build_parameters_schema(fn: Callable) -> dict[str, Any]:
    """Inspect fn's signature + docstring → JSON schema for `parameters`.

    Uses ``typing.get_type_hints`` so string annotations from
    ``from __future__ import annotations`` resolve to real types.
    Falls back gracefully when a hint references something the
    runtime can't resolve (returns {} for that arg's schema).
    """
    import typing
    sig = inspect.signature(fn)
    _, arg_docs = _parse_docstring(fn.__doc__ or "")
    try:
        resolved_hints = typing.get_type_hints(fn)
    except Exception:
        resolved_hints = {}

    properties: dict[str, dict[str, Any]] = {}
    required: list[str] = []

    for name, param in sig.parameters.items():
        # Framework-injected kwargs — never exposed to the LLM
        if name in {"on_update", "cancel", "ctx", "context"}:
            continue
        # *args / **kwargs unsupported
        if param.kind in (inspect.Parameter.VAR_POSITIONAL,
                           inspect.Parameter.VAR_KEYWORD):
            continue

        ann = resolved_hints.get(name)
        if ann is None and param.annotation is not inspect.Parameter.empty:
            ann = param.annotation  # last-resort raw annotation
        schema = _python_type_to_json_schema(ann) if ann is not None else {}
        if name in arg_docs:
            schema["description"] = arg_docs[name]
        properties[name] = schema
        # A param with a Python default is optional → not in ``required``.
        # (Widening optionals to accept null happens once, centrally, at the
        # schema exit point in ``function()`` — see _widen_optionals_to_null.)
        if param.default is inspect.Parameter.empty:
            required.append(name)

    return {
        "type": "object",
        "properties": properties,
        **({"required": required} if required else {}),
    }
