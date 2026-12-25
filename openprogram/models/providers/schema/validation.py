"""
Tool argument validation — mirrors packages/ai/src/utils/validation.ts

Uses jsonschema for full TypeBox/AJV-equivalent validation including:
- Type checking
- Type coercion (via custom validator)
- Required field validation
- Format validation
"""
from __future__ import annotations

import copy
import difflib
import importlib.util
import json
import math
from typing import Any

from openprogram.host._platform.lean_imports import on_use

from ..types import Tool, ToolCall

_MAX_JSON_COERCE_CHARS = 262_144
_MAX_COERCE_DEPTH = 32


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant not allowed: {token!r}")


def _find_non_finite_path(obj: Any, *, prefix: str = "", _depth: int = 0) -> str | None:
    if _depth >= _MAX_COERCE_DEPTH:
        return None
    if isinstance(obj, float) and not math.isfinite(obj):
        return prefix or "root"
    if isinstance(obj, dict):
        for k, v in obj.items():
            sub_path = f"{prefix}.{k}" if prefix else str(k)
            found = _find_non_finite_path(v, prefix=sub_path, _depth=_depth + 1)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            sub_path = f"{prefix}[{idx}]" if prefix else f"[{idx}]"
            found = _find_non_finite_path(item, prefix=sub_path, _depth=_depth + 1)
            if found is not None:
                return found
    return None

# jsonschema is imported where a tool call is validated, not with the
# provider types every Worker loads before it binds its port.
JSONSCHEMA_AVAILABLE = importlib.util.find_spec("jsonschema") is not None
jsonschema = on_use("jsonschema")


def validate_tool_call(tools: list[Tool], tool_call: ToolCall) -> dict[str, Any]:
    """
    Find a tool by name and validate the tool call arguments.
    
    Args:
        tools: Array of tool definitions
        tool_call: The tool call from the LLM
        
    Returns:
        The validated arguments
        
    Raises:
        ValueError: If tool is not found or validation fails
    """
    tool = next((t for t in tools if t.name == tool_call.name), None)
    if not tool:
        matches = difflib.get_close_matches(
            tool_call.name, [t.name for t in tools], n=3, cutoff=0.55,
        )
        suggestion = (
            f". Did you mean {', '.join(repr(m) for m in matches)}?"
            if matches
            else ""
        )
        raise ValueError(f'Tool "{tool_call.name}" not found{suggestion}')
    return validate_tool_arguments(tool, tool_call)


def _matches_schema_type(instance: Any, schema_type: str) -> bool:
    """Return True when ``instance`` already satisfies JSON Schema type ``schema_type``."""
    if schema_type == "null":
        return instance is None
    if schema_type == "boolean":
        return isinstance(instance, bool)
    if schema_type == "integer":
        return isinstance(instance, int) and not isinstance(instance, bool)
    if schema_type == "number":
        return (
            isinstance(instance, (int, float))
            and not isinstance(instance, bool)
            and math.isfinite(instance)
        )
    if schema_type == "string":
        return isinstance(instance, str)
    if schema_type == "array":
        return isinstance(instance, list)
    if schema_type == "object":
        return isinstance(instance, dict)
    return False


def _matches_declared_type(instance: Any, declared: str | list[str]) -> bool:
    if isinstance(declared, str):
        return _matches_schema_type(instance, declared)
    if isinstance(declared, list):
        return any(
            _matches_schema_type(instance, item)
            for item in declared
            if isinstance(item, str)
        )
    return False


def _scalar_equals(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    return type(a) is type(b) and a == b


def _matches_branch_shape(
    instance: Any, branch: dict[str, Any], *, _depth: int = 0,
) -> bool:
    """Lightweight structural check to pick the right ``anyOf``/``oneOf`` branch."""
    if _depth >= _MAX_COERCE_DEPTH or not isinstance(branch, dict):
        return True
    if "const" in branch and not _scalar_equals(instance, branch["const"]):
        return False
    enum_vals = branch.get("enum")
    if isinstance(enum_vals, list) and not any(_scalar_equals(instance, ev) for ev in enum_vals):
        return False
    btype = branch.get("type")
    if btype is not None and not _matches_declared_type(instance, btype):
        return False
    if isinstance(instance, dict):
        req = branch.get("required")
        if isinstance(req, list) and any(r not in instance for r in req):
            return False
        props = branch.get("properties")
        addl = branch.get("additionalProperties")
        if addl is False and isinstance(props, dict) and any(k not in props for k in instance):
            return False
        if isinstance(props, dict):
            for key, sub in props.items():
                if key in instance and isinstance(sub, dict):
                    if not _matches_branch_shape(instance[key], sub, _depth=_depth + 1):
                        return False
        if isinstance(addl, dict):
            for key, val in instance.items():
                if not (isinstance(props, dict) and key in props):
                    if not _matches_branch_shape(val, addl, _depth=_depth + 1):
                        return False
    elif isinstance(instance, list):
        items = branch.get("items")
        if isinstance(items, dict):
            if any(not _matches_branch_shape(el, items, _depth=_depth + 1) for el in instance):
                return False
        elif isinstance(items, list):
            for idx, item_schema in enumerate(items):
                if idx < len(instance) and isinstance(item_schema, dict):
                    if not _matches_branch_shape(instance[idx], item_schema, _depth=_depth + 1):
                        return False
    for kw in ("anyOf", "oneOf"):
        sub_branches = branch.get(kw)
        if isinstance(sub_branches, list):
            hits = sum(
                1 for sub in sub_branches
                if isinstance(sub, dict) and _matches_branch_shape(instance, sub, _depth=_depth + 1)
            )
            if (kw == "anyOf" and hits == 0) or (kw == "oneOf" and hits != 1):
                return False
    all_of = branch.get("allOf")
    if isinstance(all_of, list):
        for sub in all_of:
            if isinstance(sub, dict) and not _matches_branch_shape(instance, sub, _depth=_depth + 1):
                return False
    return True


def _coerce_untyped_enum(instance: Any, enum_vals: list[Any]) -> Any:
    """Coerce a stringified scalar to match an untyped ``enum`` when possible."""
    if not isinstance(instance, str):
        return instance
    if any(_scalar_equals(instance, ev) for ev in enum_vals):
        return instance
    seen_types: list[str] = []
    for ev in enum_vals:
        if isinstance(ev, bool):
            t = "boolean"
        elif isinstance(ev, int):
            t = "integer"
        elif isinstance(ev, float):
            t = "number"
        else:
            continue
        if t not in seen_types:
            seen_types.append(t)
    for t in seen_types:
        candidate = _coerce_types(instance, {"type": t})
        if _matches_schema_type(candidate, t) and any(_scalar_equals(candidate, ev) for ev in enum_vals):
            return candidate
    return instance


def _coerce_union_branches(
    instance: Any, branches: list[Any], *, _depth: int = 0,
) -> tuple[bool, Any]:
    """Handle union ``anyOf``/``oneOf`` branches without breaking valid values."""
    if _depth >= _MAX_COERCE_DEPTH:
        return False, instance
    dict_branches = [b for b in branches if isinstance(b, dict)]
    # Pass 1: exact shape match without altering already-valid values.
    for branch in dict_branches:
        if _matches_branch_shape(instance, branch, _depth=_depth + 1):
            if isinstance(instance, (list, dict)):
                return True, _coerce_types(instance, branch, _depth=_depth + 1)
            return True, instance
    # Pass 2: matching container type whose children coerce into a valid branch shape.
    if isinstance(instance, (list, dict)):
        for branch in dict_branches:
            btype = branch.get("type")
            if btype is not None and _matches_declared_type(instance, btype):
                candidate = _coerce_types(instance, branch, _depth=_depth + 1)
                if _matches_branch_shape(candidate, branch, _depth=_depth + 1):
                    return True, candidate
    # Pass 3: coerce across non-null branches (scalars, double-encoded JSON, untyped enums, nested unions).
    for branch in dict_branches:
        if branch.get("type") == "null":
            continue
        candidate = _coerce_types(instance, branch, _depth=_depth + 1)
        if _matches_branch_shape(candidate, branch, _depth=_depth + 1):
            return True, candidate
    # Pass 4: fallback container coercion (preferring closed-object key matches).
    if isinstance(instance, (list, dict)):
        matching = [
            b for b in dict_branches
            if b.get("type") is not None and _matches_declared_type(instance, b["type"])
        ]
        if isinstance(instance, dict):
            for branch in matching:
                props = branch.get("properties")
                if (branch.get("additionalProperties") is False and isinstance(props, dict)
                        and any(k not in props for k in instance)):
                    continue
                return True, _coerce_types(instance, branch, _depth=_depth + 1)
        if matching:
            return True, _coerce_types(instance, matching[0], _depth=_depth + 1)
    return False, instance


def _coerce_array_items(instance: list[Any], schema: dict[str, Any], *, _depth: int) -> list[Any]:
    items_schema = schema.get("items")
    if isinstance(items_schema, list):
        return [
            _coerce_types(
                item,
                items_schema[idx] if idx < len(items_schema) else {},
                _depth=_depth + 1,
            )
            for idx, item in enumerate(instance)
        ]
    if items_schema:
        return [_coerce_types(item, items_schema, _depth=_depth + 1) for item in instance]
    return instance


def _coerce_object_fields(instance: dict[str, Any], schema: dict[str, Any], *, _depth: int) -> dict[str, Any]:
    properties = schema.get("properties")
    props_dict = properties if isinstance(properties, dict) else {}
    addl = schema.get("additionalProperties")
    result = {}
    for key, value in instance.items():
        if key in props_dict:
            result[key] = _coerce_types(value, props_dict[key], _depth=_depth + 1)
        elif isinstance(addl, dict):
            result[key] = _coerce_types(value, addl, _depth=_depth + 1)
        else:
            result[key] = value
    all_of = schema.get("allOf")
    if isinstance(all_of, list):
        for sub in all_of:
            if isinstance(sub, dict) and (
                "if" not in sub
                or (isinstance(sub["if"], dict) and _matches_branch_shape(result, sub["if"], _depth=_depth + 1))
            ):
                target = sub.get("then") if "if" in sub else sub
                if isinstance(target, dict):
                    result = _coerce_types(result, target, _depth=_depth + 1)
    return result


def _coerce_types(instance: Any, schema: dict[str, Any], *, _depth: int = 0) -> Any:
    """
    Coerce types to match schema, similar to AJV's coerceTypes.
    
    Supports:
    - string -> number (int/float, rejecting NaN/Inf)
    - number/bool -> string
    - string -> boolean ("true"/"false")
    - double-encoded JSON string -> array/object
    - union type lists & anyOf/oneOf nullable wrappers
    - object ``additionalProperties`` value schemas
    """
    if not isinstance(schema, dict) or _depth >= _MAX_COERCE_DEPTH:
        return instance

    schema_type = schema.get("type")

    if isinstance(schema_type, list):
        str_types = [t for t in schema_type if isinstance(t, str)]
        if instance is None and "null" in str_types:
            return None
        for t in str_types:
            if _matches_schema_type(instance, t):
                if t in ("array", "object"):
                    return _coerce_types(instance, {**schema, "type": t}, _depth=_depth + 1)
                return instance
        for t in str_types:
            if t == "null":
                continue
            coerced = _coerce_types(instance, {**schema, "type": t}, _depth=_depth + 1)
            if _matches_schema_type(coerced, t):
                return coerced
        return instance

    if schema_type is None:
        for keyword in ("anyOf", "oneOf"):
            branches = schema.get(keyword)
            if isinstance(branches, list):
                handled, coerced = _coerce_union_branches(instance, branches, _depth=_depth + 1)
                if handled:
                    return coerced
        enum_vals = schema.get("enum")
        if isinstance(enum_vals, list):
            return _coerce_untyped_enum(instance, enum_vals)
        if isinstance(instance, dict) and (
            isinstance(schema.get("properties"), dict)
            or isinstance(schema.get("additionalProperties"), dict)
            or isinstance(schema.get("allOf"), list)
        ):
            return _coerce_object_fields(instance, schema, _depth=_depth)
        if isinstance(instance, list) and "items" in schema:
            return _coerce_array_items(instance, schema, _depth=_depth)
        all_of = schema.get("allOf")
        if isinstance(all_of, list):
            current = instance
            for sub in all_of:
                if isinstance(sub, dict):
                    current = _coerce_types(current, sub, _depth=_depth + 1)
            return current
        return instance

    if schema_type == "integer":
        if isinstance(instance, str):
            candidate = instance.strip()
            try:
                return int(candidate)
            except (ValueError, TypeError):
                pass
    elif schema_type == "number":
        if isinstance(instance, str):
            candidate = instance.strip()
            try:
                val = float(candidate)
                if math.isfinite(val):
                    return val
            except (ValueError, TypeError):
                pass
    elif schema_type == "string":
        if isinstance(instance, float) and not math.isfinite(instance):
            return instance
        if isinstance(instance, (int, float, bool)):
            return str(instance)
    elif schema_type == "boolean":
        if isinstance(instance, str):
            candidate = instance.strip().lower()
            if candidate in ("true", "1", "yes"):
                return True
            elif candidate in ("false", "0", "no"):
                return False
    elif schema_type == "array":
        if isinstance(instance, str):
            stripped = instance.strip()
            if (
                len(stripped) <= _MAX_JSON_COERCE_CHARS
                and stripped.startswith("[")
                and stripped.endswith("]")
            ):
                try:
                    parsed = json.loads(stripped, parse_constant=_reject_json_constant)
                    if isinstance(parsed, list):
                        instance = parsed
                except (ValueError, TypeError, RecursionError):
                    pass
        if isinstance(instance, list):
            return _coerce_array_items(instance, schema, _depth=_depth)
    elif schema_type == "object":
        if isinstance(instance, str):
            stripped = instance.strip()
            if (
                len(stripped) <= _MAX_JSON_COERCE_CHARS
                and stripped.startswith("{")
                and stripped.endswith("}")
            ):
                try:
                    parsed = json.loads(stripped, parse_constant=_reject_json_constant)
                    if isinstance(parsed, dict):
                        instance = parsed
                except (ValueError, TypeError, RecursionError):
                    pass
        if isinstance(instance, dict):
            return _coerce_object_fields(instance, schema, _depth=_depth)

    return instance


def _accepts_null(schema: Any, validator: Any, *, _depth: int = 0) -> bool | None:
    if _depth >= _MAX_COERCE_DEPTH:
        return None
    if validator is not None:
        try:
            return validator.evolve(schema=schema).is_valid(None)
        except Exception:
            # Unresolved references are not permission to discard a value.
            return None
    if isinstance(schema, bool):
        return schema
    if not isinstance(schema, dict) or "$ref" in schema:
        return None
    if "enum" in schema and None not in schema["enum"]:
        return False
    if "const" in schema and schema["const"] is not None:
        return False
    kind = schema.get("type")
    if kind is not None and kind != "null" and not (isinstance(kind, list) and "null" in kind):
        return False
    if any(keyword in schema for keyword in ("not", "if", "then", "else")):
        # The lightweight fallback does not evaluate these constraints.
        # Unknown null acceptance cannot authorize removal of a property.
        return None
    for keyword in ("allOf", "anyOf", "oneOf"):
        if keyword in schema:
            matches = [_accepts_null(branch, None, _depth=_depth + 1) for branch in schema[keyword]]
            if None in matches:
                return None
            if keyword == "allOf" and not all(matches):
                return False
            if keyword == "anyOf" and not any(matches):
                return False
            if keyword == "oneOf" and matches.count(True) != 1:
                return False
    return True


def _unwrap_strict_anyof(value: Any, schema: dict[str, Any], wire: dict[str, Any]) -> dict[str, Any]:
    """Unwrap ``strict.py``'s nullable ``anyOf`` wrapper when ``schema`` is not a union."""
    if "anyOf" in schema or "oneOf" in schema or not isinstance(wire.get("anyOf"), list):
        return wire
    want_type = "object" if isinstance(value, dict) else ("array" if isinstance(value, list) else None)
    if want_type is None:
        return wire
    for branch in wire["anyOf"]:
        if not isinstance(branch, dict):
            continue
        bt = branch.get("type")
        if bt == want_type or (isinstance(bt, list) and want_type in bt):
            return branch
    return wire


def _restore_optional_nulls(
    value: Any, schema: Any, wire: Any, validator: Any, *, _depth: int = 0,
) -> Any:
    """Decode strict-added nulls while leaving canonical validation in charge."""
    if _depth >= _MAX_COERCE_DEPTH or not isinstance(schema, dict) or not isinstance(wire, dict):
        return value
    wire = _unwrap_strict_anyof(value, schema, wire)
    if isinstance(value, list):
        items, wire_items = schema.get("items", {}), wire.get("items", {})
        result = [
            _restore_optional_nulls(
                item,
                items[index] if isinstance(items, list) and index < len(items) else items,
                wire_items[index] if isinstance(wire_items, list) and index < len(wire_items) else wire_items,
                validator,
                _depth=_depth + 1,
            ) for index, item in enumerate(value)
        ]
    elif not isinstance(value, dict):
        return value
    else:
        result = dict(value)
        properties, wire_properties = schema.get("properties", {}), wire.get("properties", {})
        for name, prop in properties.items():
            if name not in result or name not in wire_properties:
                continue
            wire_prop = wire_properties[name]
            if (result[name] is None and name not in schema.get("required", [])
                    and _accepts_null(prop, validator, _depth=_depth + 1) is False
                    and _accepts_null(wire_prop, validator, _depth=_depth + 1) is True):
                result.pop(name)
            else:
                result[name] = _restore_optional_nulls(
                    result[name], prop, wire_prop, validator, _depth=_depth + 1,
                )
    for branch in schema.get("allOf", []):
        # Strict drops allOf; only properties retained in its wire schema can
        # be decoded. The original conditional constraints still validate.
        result = _restore_optional_nulls(result, branch, wire, validator, _depth=_depth + 1)
    for keyword in ("anyOf", "oneOf"):
        branches = schema.get(keyword, [])
        wire_branches = wire.get(keyword, [])
        if not isinstance(branches, list) or not isinstance(wire_branches, list):
            continue
        non_null = [
            idx for idx, b in enumerate(branches)
            if idx < len(wire_branches) and not (isinstance(b, dict) and b.get("type") == "null")
        ]
        if validator is not None:
            for index in non_null:
                candidate = _restore_optional_nulls(
                    result, branches[index], wire_branches[index], validator, _depth=_depth + 1,
                )
                if len(non_null) == 1 or validator.evolve(schema=schema).is_valid(candidate):
                    return candidate
        elif len(non_null) == 1 and isinstance(result, (dict, list)):
            index = non_null[0]
            return _restore_optional_nulls(
                result, branches[index], wire_branches[index], validator, _depth=_depth + 1,
            )
    return result


def _prepare_arguments(args: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    from openprogram.models.providers.schema import SchemaNormalizationError, normalize

    try:
        copied_raw = copy.deepcopy(args)
    except RecursionError as exc:
        raise ValueError("Tool arguments exceed maximum supported nesting depth") from exc
    copied = _coerce_types(copied_raw, schema)
    validator = jsonschema.Draft7Validator(schema) if JSONSCHEMA_AVAILABLE else None
    if validator is not None and validator.is_valid(copied):
        return copied
    try:
        wire = normalize(schema, "openai_strict")
    except SchemaNormalizationError:
        # A passthrough-only schema must retain its canonical validation.
        return copied
    return _restore_optional_nulls(copied, schema, wire, validator)


def _argument_hints(args: dict[str, Any], schema: dict[str, Any]) -> list[str]:
    """Return actionable parameter typo and allowed-key hints for validation errors."""
    if not isinstance(schema, dict):
        return []
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        return []
    prop_names = list(properties.keys())
    unknown_keys = [k for k in args if k not in properties]
    hints: list[str] = []
    for key in unknown_keys[:5]:
        matches = difflib.get_close_matches(str(key), prop_names, n=2, cutoff=0.6)
        if matches:
            suggested = ", ".join(repr(m) for m in matches)
            hints.append(f"Unknown parameter {key!r} — did you mean {suggested}?")
    required = schema.get("required")
    missing_required = (
        isinstance(required, list) and any(req not in args for req in required)
    )
    if missing_required or (unknown_keys and schema.get("additionalProperties") is False):
        hints.append(f"Allowed parameters: {', '.join(prop_names[:20])}")
    return hints


def validate_tool_arguments(tool: Tool, tool_call: ToolCall) -> dict[str, Any]:
    """
    Validate and coerce tool arguments against the tool's parameter schema.
    
    Mirrors TypeScript validateToolArguments() with AJV:
    - Full JSON Schema validation
    - Type coercion (coerceTypes: true)
    - Formatted error messages
    
    Returns the validated (and potentially coerced) arguments dict.
    Raises ValueError if validation fails.
    """
    if tool_call.unreadable is not None:
        raise ValueError(tool_call.unreadable.reading_error)
    args = tool_call.arguments
    schema = tool.parameters

    if not isinstance(args, dict):
        raise ValueError(f"Tool arguments must be an object, got {type(args).__name__}")

    # If jsonschema is not available, fall back to basic validation
    if not JSONSCHEMA_AVAILABLE:
        return _validate_basic(tool, tool_call, args, schema)
    
    # Restore strict optional defaults, then coerce without mutating input.
    coerced_args = _prepare_arguments(args, schema)
    
    # Validate with jsonschema
    try:
        validator = jsonschema.Draft7Validator(schema)
        validator.validate(coerced_args)
    except jsonschema.ValidationError as e:
        # Format error messages similar to AJV
        errors = []
        for error in validator.iter_errors(coerced_args):
            path = ".".join(str(p) for p in error.path) if error.path else "root"
            errors.append(f"  - {path}: {error.message}")
        
        error_text = "\n".join(errors) if errors else f"  - {e.message}"
        hints = _argument_hints(coerced_args, schema)
        hints_block = (
            "\n\nHints:\n" + "\n".join(f"  - {h}" for h in hints)
            if hints
            else ""
        )
        error_message = (
            f'Validation failed for tool "{tool.name}":\n'
            f'{error_text}{hints_block}\n\n'
            f'Received arguments:\n'
            f'{_format_json(tool_call.arguments)}'
        )
        raise ValueError(error_message)
    bad_path = _find_non_finite_path(coerced_args)
    if bad_path is not None:
        raise ValueError(
            f'Validation failed for tool "{tool.name}":\n'
            f'  - {bad_path}: non-finite number is not allowed'
        )
    return coerced_args


def _validate_basic(tool: Tool, tool_call: ToolCall, args: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """
    Basic validation fallback when jsonschema is not available.

    We still apply the same lightweight type coercion as the full jsonschema
    path so callers get consistent behavior across environments.
    """
    coerced_args = _prepare_arguments(args, schema)

    required = schema.get("required", [])
    for field in required:
        if field not in coerced_args:
            hints = _argument_hints(coerced_args, schema)
            hints_block = (
                "\n\nHints:\n" + "\n".join(f"  - {h}" for h in hints)
                if hints
                else ""
            )
            raise ValueError(
                f'Validation failed for tool "{tool.name}":\n'
                f'  - {field}: Missing required parameter{hints_block}\n\n'
                f'Received arguments:\n'
                f'{_format_json(tool_call.arguments)}'
            )
        if (coerced_args[field] is None
                and _accepts_null(schema.get("properties", {}).get(field, {}), None) is False):
            raise ValueError(f'Validation failed for tool "{tool.name}": {field}: null is not allowed')

    bad_path = _find_non_finite_path(coerced_args)
    if bad_path is not None:
        raise ValueError(
            f'Validation failed for tool "{tool.name}":\n'
            f'  - {bad_path}: non-finite number is not allowed'
        )
    return coerced_args


def _format_json(obj: Any) -> str:
    """Format JSON with indentation for error messages."""
    return json.dumps(obj, indent=2, ensure_ascii=False)


def _validate_output_basic(schema: dict[str, Any], value: Any, *, path: str = "root", _depth: int = 0) -> list[str]:
    errors: list[str] = []
    if _depth >= 16 or not isinstance(schema, dict):
        return errors
    declared_type = schema.get("type")
    if isinstance(declared_type, (str, list)):
        if not _matches_declared_type(value, declared_type):
            errors.append(f"{path}: expected type {declared_type!r}, got {type(value).__name__}")
            return errors
    enum_vals = schema.get("enum")
    if isinstance(enum_vals, list) and not any(type(value) is type(ev) and value == ev for ev in enum_vals):
        errors.append(f"{path}: value is not one of allowed enum {enum_vals!r}")
    if isinstance(value, dict):
        req = schema.get("required")
        if isinstance(req, list):
            for field in req:
                if field not in value:
                    errors.append(f"{path}.{field}: missing required property")
        props = schema.get("properties")
        if isinstance(props, dict):
            for k, sub_schema in props.items():
                if k in value and isinstance(sub_schema, dict):
                    errors.extend(_validate_output_basic(sub_schema, value[k], path=f"{path}.{k}", _depth=_depth + 1))
                    if len(errors) >= 10:
                        return errors[:10]
    elif isinstance(value, list):
        items_schema = schema.get("items")
        if isinstance(items_schema, dict):
            for idx, item in enumerate(value[:512]):
                errors.extend(_validate_output_basic(items_schema, item, path=f"{path}[{idx}]", _depth=_depth + 1))
                if len(errors) >= 10:
                    return errors[:10]
    return errors[:10]


def validate_tool_output(schema: dict[str, Any] | None, payload: Any) -> dict[str, Any]:
    """Validate structured tool output against a JSON Schema (Draft7 when available)."""
    if not isinstance(schema, dict) or not schema:
        return {"valid": True, "errors": []}
    bad_path = _find_non_finite_path(payload)
    if bad_path is not None:
        return {"valid": False, "errors": [f"{bad_path}: non-finite number is not allowed"]}
    errors: list[str] = []
    if JSONSCHEMA_AVAILABLE:
        try:
            validator = jsonschema.Draft7Validator(schema)
            for err in validator.iter_errors(payload):
                loc = ".".join(str(p) for p in err.path) if err.path else "root"
                errors.append(f"{loc}: {err.message}")
                if len(errors) >= 10:
                    break
        except Exception as exc:
            return {"valid": False, "errors": [f"invalid output schema: {exc}"]}
    else:
        errors = _validate_output_basic(schema, payload)
    return {"valid": len(errors) == 0, "errors": errors}
