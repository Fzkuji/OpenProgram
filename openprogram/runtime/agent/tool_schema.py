"""JSON Schema generation from Python function signatures and docstrings."""
from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping
import enum
import inspect
import re
import threading
from types import UnionType
from typing import (
    Any,
    Callable,
    Literal,
    Optional,
    Union,
    get_args,
    get_origin,
    get_type_hints,
    is_typeddict,
)

_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_DOC_ARG_RE = re.compile(r"^\s*(\w+)\s*:\s*(.+)$")
_PRIMITIVE_TYPES = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
}
#: Parameters a Program may name to have the host pass them in (the cancel
#: event, the progress callback, the call's context) rather than the model.
_PROGRAM_EXCLUDED_PARAMS = frozenset({"on_update", "cancel", "signal", "ctx", "context"})
#: The same for a plain function given as a tool or an ``App`` command.
_CALLABLE_EXCLUDED_PARAMS = frozenset({"signal", "cancel"})
#: Names under which older code receives the cancel event without annotating it.
CANCEL_PARAM_NAMES = ("signal", "cancel")
_EVENT_TYPES = (threading.Event, asyncio.Event)
_EVENT_TYPE_NAMES = frozenset({"threading.Event", "asyncio.Event", "Event"})


def _strip_optional(tp: Any) -> Any:
    """``X`` for ``Optional[X]`` / ``X | None``; the annotation itself otherwise."""
    if isinstance(tp, str):
        text = tp.replace(" ", "")
        if text.startswith("Optional[") and text.endswith("]"):
            return text[len("Optional["):-1]
        parts = [p for p in text.split("|") if p != "None"]
        return parts[0] if len(parts) == 1 else text
    if get_origin(tp) in (Union, UnionType):
        non_none = [a for a in get_args(tp) if a is not type(None)]
        if len(non_none) == 1:
            return non_none[0]
    return tp


def _is_event_type(tp: Any) -> bool:
    """Whether an annotation asks for the cancel event (``threading.Event`` or
    ``asyncio.Event``, optional or not; a string annotation that names one)."""
    tp = _strip_optional(tp)
    if isinstance(tp, str):
        return tp in _EVENT_TYPE_NAMES
    return isinstance(tp, type) and issubclass(tp, _EVENT_TYPES)


def _unwrap_type_wrapper(tp: Any) -> Any:
    """Unwrap ``Annotated[T, ...]``, ``Required[T]``, and ``NotRequired[T]``."""
    while True:
        origin = get_origin(tp)
        if getattr(origin, "__name__", "") in {"Annotated", "Required", "NotRequired"}:
            args = get_args(tp)
            if args:
                tp = args[0]
                continue
        return tp


def _is_data_type(tp: Any) -> bool:
    """Whether a JSON value can carry an argument of this annotation: the
    primitives, ``None``, lists, tuples and dicts of them, ``Literal``,
    an ``Enum``, a ``TypedDict``, ``Any`` and unions of those."""
    tp = _unwrap_type_wrapper(tp)
    if tp is Any or tp is object or tp is None or tp is type(None):
        return True
    if isinstance(tp, str):
        # An annotation left as text (``from __future__ import annotations``
        # in a module whose names do not resolve): only the plain builtins.
        return _strip_optional(tp) in {
            "str", "int", "float", "bool", "list", "dict", "tuple", "Any"}
    if tp in _PRIMITIVE_TYPES or tp in (list, dict, tuple, Mapping):
        return True
    if isinstance(tp, type) and (issubclass(tp, enum.Enum) or is_typeddict(tp)):
        return True
    origin = get_origin(tp)
    if origin is Literal:
        return True
    if origin in (Union, UnionType, list, tuple, dict, Mapping):
        return all(_is_data_type(a) for a in get_args(tp) if a is not Ellipsis)
    return False


def is_injected_parameter(name: str, annotation: Any, reserved: frozenset[str]) -> bool:
    """Whether the caller, not the model or the command line, passes this parameter.

    A parameter annotated ``threading.Event`` or ``asyncio.Event`` receives the
    cancel event, whatever its name. A reserved name (``signal``, ``cancel``,
    and for Programs ``on_update``, ``ctx``, ``context``) is passed in when it
    has no annotation or one that is not data; annotated with a data type, as
    in ``signal: str``, it is an argument like any other.
    """
    if annotation is inspect.Parameter.empty or annotation is None:
        return name in reserved
    if _is_event_type(annotation):
        return True
    return name in reserved and not _is_data_type(annotation)


def _resolved_annotations(fn: Callable[..., Any]) -> dict[str, Any]:
    """Each parameter's annotation, resolved where it was written as text.

    ``get_type_hints`` resolves all or nothing; when one name does not resolve
    (a class local to a function) the others are resolved one by one, and that
    one stays text.
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    try:
        hints = get_type_hints(fn)
    except Exception:
        hints = {}
        namespace = getattr(inspect.unwrap(fn), "__globals__", {})
        for name, param in sig.parameters.items():
            if isinstance(param.annotation, str):
                with contextlib.suppress(Exception):
                    hints[name] = eval(param.annotation, dict(namespace))  # noqa: S307 - the function's own annotation, as get_type_hints evaluates it
    return {
        name: hints.get(name, param.annotation)
        for name, param in sig.parameters.items()
    }


def cancel_parameter(
    fn: Callable[..., Any],
    names: tuple[str, ...] = CANCEL_PARAM_NAMES,
) -> str | None:
    """The parameter of ``fn`` that receives the cancel event, if any.

    The one annotated ``threading.Event`` or ``asyncio.Event``; else, for code
    written before annotations decided it, an unannotated parameter named in
    ``names`` (``signal`` before ``cancel``). Two parameters annotated as an
    event is a mistake the caller cannot resolve, so it raises ``TypeError``.
    """
    annotations = _resolved_annotations(fn)
    typed = [name for name, ann in annotations.items()
             if ann is not inspect.Parameter.empty and _is_event_type(ann)]
    if len(typed) > 1:
        fn_name = getattr(fn, "__name__", repr(fn))
        raise TypeError(
            f"{fn_name} has more than one parameter annotated as the cancel event: "
            f"{', '.join(typed)}"
        )
    if typed:
        return typed[0]
    for name in names:
        if name in annotations and annotations[name] is inspect.Parameter.empty:
            return name
    return None


def _parse_docstring(doc: str) -> tuple[str, dict[str, str]]:
    """Return ``(description, {arg_name: arg_doc})`` from a docstring.

    ``description`` is the first paragraph. Argument docs come from a
    Google-style ``Args:`` / ``Arguments:`` / ``Parameters:`` section.
    Other sections (``Returns:``, ``Raises:``, etc.) are ignored.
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
        if in_args and stripped.lower() in (
            "returns:",
            "return:",
            "raises:",
            "yields:",
            "examples:",
        ):
            in_args = False
            current_arg = None
            continue
        if in_args:
            match = _DOC_ARG_RE.match(line)
            if match:
                current_arg = match.group(1)
                args[current_arg] = match.group(2).strip()
            elif current_arg and stripped:
                args[current_arg] += " " + stripped
            continue
        if desc_done:
            continue
        if stripped:
            desc_lines.append(stripped)
        elif desc_lines:
            # First blank line ends the short-description paragraph
            # while we keep scanning for an Args: section later.
            desc_done = True
    return " ".join(desc_lines).strip(), args


def _has_object_type(schema: dict[str, Any]) -> bool:
    t = schema.get("type")
    return t == "object" or (isinstance(t, list) and "object" in t)


def _holds_object(schema: dict[str, Any]) -> bool:
    """An object with declared fields, or an array of such objects.

    Free-form mappings are accepted as a type list and keep that form.
    """
    def declared(node: dict[str, Any]) -> bool:
        return _has_object_type(node) and (
            "properties" in node or node.get("additionalProperties") is False
        )

    if declared(schema):
        return True
    t = schema.get("type")
    items = schema.get("items")
    if not ((t == "array" or (isinstance(t, list) and "array" in t)) and isinstance(items, dict)):
        return False
    if declared(items):
        return True
    return any(
        isinstance(branch, dict) and _holds_object(branch)
        for key in ("anyOf", "oneOf")
        for branch in (items.get(key) or [])
    )


def _allow_null(schema: dict[str, Any]) -> dict[str, Any]:
    """Widen a JSON schema so it also accepts ``null`` (idempotent)."""
    if not schema:
        return schema
    out = dict(schema)
    if isinstance(out.get("enum"), list):
        from openprogram.models.providers.schema.strict import normalize_enum_node

        normalize_enum_node(out, make_nullable=True)
        return out
    t = out.get("type")
    if t is None:
        if "oneOf" in out:
            variants = list(out["oneOf"])
            if not any(isinstance(v, dict) and v.get("type") == "null" for v in variants):
                variants.append({"type": "null"})
            out["oneOf"] = variants
        elif "anyOf" in out:
            variants = list(out["anyOf"])
            if not any(isinstance(v, dict) and v.get("type") == "null" for v in variants):
                variants.append({"type": "null"})
            out["anyOf"] = variants
        return out
    if _holds_object(out):
        # Codex rejects a type list with "null" on declared objects / arrays of objects;
        # the same choice spelled as anyOf is accepted.
        annotations: dict[str, Any] = {}
        for key in ("description", "title"):
            if key in out:
                annotations[key] = out.pop(key)
        if isinstance(t, list):
            non_null = [item for item in t if isinstance(item, str) and item != "null"]
            out["type"] = non_null[0] if len(non_null) == 1 else (non_null or "null")
        return {"anyOf": [out, {"type": "null"}], **annotations}
    if t == "null" or (isinstance(t, list) and "null" in t):
        return out
    out["type"] = [*t, "null"] if isinstance(t, list) else [t, "null"]
    return out


def _python_type_to_json_schema(tp: Any, *, preserve_null: bool = False) -> dict[str, Any]:
    """Best-effort conversion from a Python type annotation to JSON Schema.

    Handles primitives, ``Optional`` / ``Union`` / ``X | None``, ``list[X]``,
    ``tuple[X, ...]``, ``tuple[X, Y]``, ``dict`` / ``Mapping``, ``TypedDict``,
    ``Enum``, and ``Literal[...]``.
    Mapping values always preserve declared null unions recursively.
    Exotic annotations fall back to ``{}`` (free-form value).
    """
    tp = _unwrap_type_wrapper(tp)
    if tp is None or tp is type(None):
        return {"type": "null"}
    if tp in _PRIMITIVE_TYPES:
        return {"type": _PRIMITIVE_TYPES[tp]}
    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        return {"enum": [member.value for member in tp]}
    if isinstance(tp, type) and is_typeddict(tp):
        try:
            fields = get_type_hints(tp, include_extras=True)
        except Exception:
            fields = dict(getattr(tp, "__annotations__", {}))
        required_keys = set(getattr(tp, "__required_keys__", frozenset(fields)))
        for key, value in fields.items():
            cur = value
            while getattr(get_origin(cur), "__name__", "") == "Annotated":
                cur_args = get_args(cur)
                if not cur_args:
                    break
                cur = cur_args[0]
            origin_name = getattr(get_origin(cur), "__name__", "")
            if origin_name == "NotRequired":
                required_keys.discard(key)
            elif origin_name == "Required":
                required_keys.add(key)
        out: dict[str, Any] = {
            "type": "object",
            "properties": {
                key: _python_type_to_json_schema(value, preserve_null=preserve_null)
                for key, value in fields.items()
            },
            "additionalProperties": False,
        }
        required = [key for key in fields if key in required_keys]
        if required:
            out["required"] = required
        return out

    origin = get_origin(tp)
    args = get_args(tp)

    if origin in (Union, UnionType):
        non_none = [a for a in args if a is not type(None)]
        if not non_none:
            return {"type": "null"}
        if len(non_none) == 1:
            value = _python_type_to_json_schema(non_none[0], preserve_null=preserve_null)
        else:
            value = {
                "oneOf": [
                    _python_type_to_json_schema(a, preserve_null=preserve_null)
                    for a in non_none
                ]
            }
        return _allow_null(value) if preserve_null and type(None) in args else value

    if origin is list:
        if args:
            return {
                "type": "array",
                "items": _python_type_to_json_schema(args[0], preserve_null=preserve_null),
            }
        return {"type": "array"}

    if origin is tuple:
        if not args or args == ((),):
            return {"type": "array"}
        if len(args) == 2 and args[1] is Ellipsis:
            return {
                "type": "array",
                "items": _python_type_to_json_schema(args[0], preserve_null=preserve_null),
            }
        return {
            "type": "array",
            "items": [
                _python_type_to_json_schema(a, preserve_null=preserve_null)
                for a in args
                if a is not Ellipsis
            ],
        }

    if tp in (dict, Mapping) or origin in (dict, Mapping):
        values = _python_type_to_json_schema(args[1], preserve_null=True) if len(args) > 1 else True
        return {"type": "object", "additionalProperties": values}

    if origin is Literal:
        return {"enum": list(args)}

    return {}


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
    """Widen every optional property in an object schema so it accepts ``null``.

    Also closes nested declared-field objects while preserving anonymous and
    typed mappings. Idempotent; leaves non-object / malformed schemas untouched.
    """
    if not isinstance(params, dict):
        return params
    props = params.get("properties")
    if not isinstance(props, dict):
        return params
    required = set(params.get("required") or [])
    out = dict(params)
    out["properties"] = {
        name: _close_objects(
            sch if name in required or not isinstance(sch, dict) else _allow_null(sch)
        )
        for name, sch in props.items()
    }
    return out


def _build_parameters_schema(
    fn: Callable[..., Any],
    *,
    excluded_params: frozenset[str] = _PROGRAM_EXCLUDED_PARAMS,
    preserve_null: bool = False,
    widen_none_default: bool = False,
    reject_varargs: bool = False,
    additional_properties: bool | None = None,
) -> dict[str, Any]:
    """Inspect ``fn``'s signature and docstring to build a ``parameters`` schema."""
    fn_name = getattr(fn, "__name__", repr(fn))
    sig = inspect.signature(fn)
    _, arg_docs = _parse_docstring(getattr(fn, "__doc__", None) or "")
    resolved_hints = _resolved_annotations(fn)

    properties: dict[str, dict[str, Any]] = {}
    required: list[str] = []

    for name, param in sig.parameters.items():
        annotation = resolved_hints.get(name, param.annotation)
        if is_injected_parameter(name, annotation, excluded_params):
            continue
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            if reject_varargs:
                raise ValueError(
                    f"Plain callable tool {fn_name!r} uses unsupported *{name} parameter; "
                    "declare explicit parameters"
                )
            continue

        schema = (
            _python_type_to_json_schema(annotation, preserve_null=preserve_null)
            if annotation is not inspect.Parameter.empty and annotation is not None
            else {}
        )
        if widen_none_default and param.default is None and schema:
            schema = _allow_null(schema)
        if name in arg_docs:
            schema["description"] = arg_docs[name]
        properties[name] = schema
        if param.default is inspect.Parameter.empty:
            required.append(name)

    parameters: dict[str, Any] = {
        "type": "object",
        "properties": properties,
    }
    if additional_properties is not None:
        parameters["additionalProperties"] = additional_properties
    if required:
        parameters["required"] = required
    return parameters


def callable_to_tool_spec(
    fn: Callable[..., Any],
    *,
    excluded_params: frozenset[str] = _CALLABLE_EXCLUDED_PARAMS,
) -> dict[str, Any]:
    """Build an OpenProgram tool spec dict from a plain Python callable.

    ``excluded_params`` are the reserved names :func:`is_injected_parameter`
    applies; a parameter annotated as the cancel event is left out whatever
    its name.
    """
    name = getattr(fn, "__name__", "")
    if not name or name == "<lambda>" or not _TOOL_NAME_RE.fullmatch(name):
        raise ValueError(
            "Plain callable tool must have a valid function name matching "
            f"[A-Za-z0-9_-]{{1,64}}, got {name!r}"
        )
    description, _ = _parse_docstring(getattr(fn, "__doc__", None) or "")
    parameters = _build_parameters_schema(
        fn,
        excluded_params=excluded_params,
        preserve_null=True,
        widen_none_default=True,
        reject_varargs=True,
        additional_properties=False,
    )
    return {"name": name, "description": description, "parameters": parameters}


__all__ = [
    "CANCEL_PARAM_NAMES",
    "_CALLABLE_EXCLUDED_PARAMS",
    "_PROGRAM_EXCLUDED_PARAMS",
    "cancel_parameter",
    "is_injected_parameter",
    "_allow_null",
    "_build_parameters_schema",
    "_close_objects",
    "_has_object_type",
    "_holds_object",
    "_parse_docstring",
    "_python_type_to_json_schema",
    "_widen_optionals_to_null",
    "callable_to_tool_spec",
]
