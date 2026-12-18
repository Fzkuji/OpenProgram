"""Strict JSON Schema output normalization and local validation."""
from __future__ import annotations

import contextlib
import copy
import json
import re
from collections import deque
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import unquote, urldefrag, urljoin


from openprogram.host._platform.lean_imports import on_use
from openprogram.host.errors import OpenProgramError

# jsonschema loads where a schema is checked, not with the provider types
# every Worker imports before it binds (about 35 modules).
validators = on_use("jsonschema.validators")
jsonschema_exceptions = on_use("jsonschema.exceptions")
referencing = on_use("referencing")
referencing_exceptions = on_use("referencing.exceptions")


_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")
HIDDEN_SUBMIT_TOOL_NAME = "__openprogram_submit_json"
_SCHEMA_MAX_BYTES = 1_048_576
_SCHEMA_MAX_NODES = 4_096
_SCHEMA_MAX_EDGES = 8_192
_SCHEMA_MAX_DEPTH = 100
_REFERENCE_KEYS = ("$ref", "$dynamicRef", "$recursiveRef")
_SCHEMA_MAP_KEYWORDS = frozenset({
    "$defs", "definitions", "dependencies", "properties", "patternProperties",
    "dependentSchemas",
})
_SCHEMA_SINGLE_KEYWORDS = frozenset({
    "additionalItems", "additionalProperties", "contains", "contentSchema", "else", "extends",
    "if", "items", "not", "propertyNames", "then", "unevaluatedItems",
    "unevaluatedProperties",
})
_SCHEMA_LIST_KEYWORDS = frozenset({
    "allOf", "anyOf", "extends", "items", "oneOf", "prefixItems",
})
_SAME_INSTANCE_KEYWORDS = frozenset({
    "allOf", "anyOf", "dependentSchemas", "dependencies", "else", "extends",
    "if", "not", "oneOf", "then",
})


@dataclass(frozen=True)
class JsonSchemaOutput:
    """What a structured reply must be: a JSON Schema and how to get it.

    ``response_format=`` takes one of these, a bare JSON Schema (a dict), or
    a Pydantic model class. The reply is parsed and validated against
    ``schema`` and the call returns the value (an instance of the class, for
    a Pydantic model).

    Attributes:
        schema: The JSON Schema the reply must match.
        name: The schema's name for providers that take one (letters,
            digits, ``_`` and ``-``; at most 64).
        description: What the reply is, for providers that take it.
        strict: Ask the provider to enforce the schema itself where it can.
        fallback: What to use when the model has no native structured
            output: ``"auto"``, a hidden submit tool where the provider
            enforces its arguments; ``"prompt"``, instructions in the prompt;
            ``"none"``, nothing. The reply is validated here either way; with
            nothing to use, the call raises ``StructuredOutputUnsupportedError``.
        max_validation_retries: How many times (0 to 2) the model is asked
            again after a reply that does not validate.
    """

    schema: dict[str, Any]
    name: str = "response"
    description: str | None = None
    strict: bool = True
    fallback: Literal["auto", "none", "prompt"] = "auto"
    max_validation_retries: Literal[0, 1, 2] = 2
    type: Literal["json_schema"] = "json_schema"


@dataclass(frozen=True)
class StructuredOutputCapabilities:
    native: Literal["supported", "unsupported", "unknown"] = "unknown"
    dialect: str | None = None
    streaming: bool = True
    with_tools: bool = False
    strict_tool: bool = False
    schema_profile: str = "none"
    native_model_opt_in: bool = False


@dataclass(frozen=True)
class StructuredOutputPlan:
    mode: Literal["native", "tool", "prompt"]
    original_schema: dict[str, Any]
    provider_schema: dict[str, Any]
    submit_tool_name: str | None = None


class StructuredOutputError(OpenProgramError, ValueError):
    """A structured call could not return a value that fits its schema.

    ``code`` says which failure (``"invalid_schema"``, ``"validation_failed"``,
    ...) and ``issues`` lists what was wrong, each a dict with ``code``,
    ``path`` (a JSON Pointer into the reply) and ``message``. The subclasses,
    importable from ``openprogram.errors``, tell the failures apart:

    - ``StructuredOutputSchemaError``: the schema itself is not usable;
    - ``StructuredOutputValidationError``: the reply did not validate, after
      the retries ``max_validation_retries`` allows;
    - ``StructuredOutputGenerationError``: the model stopped before a
      complete value, or declined to give one;
    - ``StructuredOutputUnsupportedError``: nothing produces structured
      output for this model under the chosen ``fallback``.

    It is also a ``ValueError``, for code written before it had a base.
    """

    def __init__(self, message: str, *, code: str, issues: list[dict[str, str]] | None = None):
        super().__init__(message, code=code)
        self.issues = issues or []


class StructuredOutputSchemaError(StructuredOutputError):
    """The schema is not a usable JSON Schema (or not one this provider takes)."""


class StructuredOutputValidationError(StructuredOutputError):
    """The reply did not validate against the schema, after every allowed retry."""


class StructuredOutputGenerationError(StructuredOutputError):
    """The model stopped before a complete value (``"incomplete"``) or declined to give one (``"refusal"``)."""


class StructuredOutputUnsupportedError(StructuredOutputError):
    """No mode produces structured output for this model: it has no native one and
    ``fallback`` allows none that works (``fallback="prompt"`` always does)."""


def output_model(value: Any) -> type | None:
    """The Pydantic model class ``value`` is, or None.

    A model class is known by its methods (``model_json_schema`` and
    ``model_validate``), so this module does not import Pydantic.
    """
    if (isinstance(value, type) and callable(getattr(value, "model_json_schema", None))
            and callable(getattr(value, "model_validate", None))):
        return value
    return None


def model_output(model: type) -> JsonSchemaOutput:
    """A Pydantic model class as a ``JsonSchemaOutput``: its JSON Schema, named after it."""
    name = re.sub(r"[^A-Za-z0-9_-]", "_", model.__name__)[:64]
    return JsonSchemaOutput(schema=model.model_json_schema(),
                            name=name if _NAME_RE.fullmatch(name) else "response")


def output_value(model: type, value: Any) -> Any:
    """``value``, which already fits the model's JSON Schema, as an instance of ``model``.

    A validator of the model's own, which the JSON Schema cannot express, can
    still refuse the value: that raises ``StructuredOutputValidationError``.
    """
    try:
        return model.model_validate(value)
    except Exception as exc:  # pydantic.ValidationError, or a validator's own error
        issues: list[dict[str, str]] = []
        with contextlib.suppress(Exception):
            issues = [
                {"code": "model_validation",
                 "path": _bounded_pointer(_pointer(error.get("loc") or ())),
                 "message": str(error.get("msg", ""))[:500]}
                for error in exc.errors()[:20]
            ]
        raise StructuredOutputValidationError(
            f"Structured output does not fit {model.__name__}: {exc}",
            code="validation_failed", issues=issues,
        ) from exc


def normalize_response_format(value: dict[str, Any] | JsonSchemaOutput | type) -> JsonSchemaOutput:
    """Copy, normalize, and meta-validate a public response-format value.

    ``value`` is a ``JsonSchemaOutput``, a JSON Schema (or a
    ``{"type": "json_schema", "schema": ...}`` envelope), or a Pydantic model
    class, which becomes its JSON Schema.
    """
    model = output_model(value)
    if model is not None:
        value = model_output(model)
    schema_candidate: Any = None
    if isinstance(value, JsonSchemaOutput):
        schema_candidate = value.schema
    elif isinstance(value, dict):
        schema_candidate = value.get("schema") if value.get("type") == "json_schema" else value
    if isinstance(schema_candidate, (dict, list)) and _schema_exceeds_depth_limit(
        schema_candidate,
        min(_SCHEMA_MAX_DEPTH, _GOOGLE_SCHEMA_MAX_DEPTH),
    ):
        raise StructuredOutputSchemaError(
            "JSON Schema exceeds depth limit",
            code="invalid_schema",
        )
    if isinstance(schema_candidate, dict):
        _preflight_schema(schema_candidate)

    if isinstance(value, JsonSchemaOutput):
        output = JsonSchemaOutput(**{**value.__dict__, "schema": copy.deepcopy(value.schema)})
    elif isinstance(value, dict):
        raw = copy.deepcopy(value)
        if raw.get("type") == "json_schema":
            allowed = {
                "type", "schema", "name", "description", "strict", "fallback",
                "max_validation_retries",
            }
            unknown = sorted(set(raw) - allowed)
            if unknown:
                raise StructuredOutputSchemaError(
                    f"Unknown response_format field: {unknown[0]}", code="invalid_schema"
                )
            schema = raw.pop("schema", None)
            raw.pop("type", None)
            if not isinstance(schema, dict):
                raise StructuredOutputSchemaError(
                    "response_format.schema must be an object", code="invalid_schema"
                )
            try:
                output = JsonSchemaOutput(schema=schema, **raw)
            except (TypeError, ValueError) as exc:
                raise StructuredOutputSchemaError(str(exc), code="invalid_schema") from exc
        else:
            output = JsonSchemaOutput(schema=raw)
    else:
        raise StructuredOutputSchemaError(
            "response_format must be a JSON Schema object or JsonSchemaOutput",
            code="invalid_schema",
        )

    if not isinstance(output.schema, dict):
        raise StructuredOutputSchemaError("schema must be an object", code="invalid_schema")
    if not isinstance(output.name, str) or not _NAME_RE.fullmatch(output.name):
        raise StructuredOutputSchemaError("Invalid structured output name", code="invalid_schema")
    if output.description is not None and not isinstance(output.description, str):
        raise StructuredOutputSchemaError("description must be a string", code="invalid_schema")
    if not isinstance(output.strict, bool):
        raise StructuredOutputSchemaError("strict must be a boolean", code="invalid_schema")
    if output.fallback not in ("auto", "none", "prompt"):
        raise StructuredOutputSchemaError("Invalid structured output fallback", code="invalid_schema")
    if type(output.max_validation_retries) is not int or output.max_validation_retries not in (0, 1, 2):
        raise StructuredOutputSchemaError(
            "max_validation_retries must be 0, 1 or 2", code="invalid_schema"
        )
    _check_schema(output.schema)
    return output


# Schemas the metaschema has already passed, by their canonical text. One
# schema is normalized again for every request and every stored record that
# carries it (a Worker start checked the verifier's 60 times, 5 ms each);
# the check depends on nothing but the schema, so a pass is kept.
_CHECKED_SCHEMAS: dict[str, None] = {}
_CHECKED_SCHEMAS_KEPT = 256


def _check_schema(schema: dict[str, Any]) -> None:
    try:
        key: str | None = json.dumps(schema, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        key = None  # not plain JSON: checked every time
    if key is not None and key in _CHECKED_SCHEMAS:
        return
    try:
        validator_cls = validators.validator_for(schema)
        validator_cls.check_schema(schema)
    except (jsonschema_exceptions.SchemaError, RecursionError) as exc:
        message = getattr(exc, "message", "recursive metaschema validation failed")
        raise StructuredOutputSchemaError(
            f"Invalid JSON Schema: {message}", code="invalid_schema"
        ) from exc
    if key is not None:
        if len(_CHECKED_SCHEMAS) >= _CHECKED_SCHEMAS_KEPT:
            _CHECKED_SCHEMAS.pop(next(iter(_CHECKED_SCHEMAS)))
        _CHECKED_SCHEMAS[key] = None


def _reject_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON number: {value}")


def _pointer(parts) -> str:
    return "".join(f"/{str(part).replace('~', '~0').replace('/', '~1')}" for part in parts)


def _bounded_pointer(pointer: str, max_length: int = 512) -> str:
    return pointer if len(pointer) <= max_length else ""


def _strip_trailing_commas(raw: str) -> str:
    """Remove trailing commas before `}` or `]` outside JSON string literals."""
    out: list[str] = []
    in_str = False
    escaped = False
    n = len(raw)
    i = 0
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and raw[j] in " \t\r\n":
                j += 1
            if j < n and raw[j] in ("}", "]"):
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def repair_json_candidate(raw_text: str) -> str:
    """Deterministic zero-cost JSON normalization before falling back to LLM repair."""
    text = str(raw_text or "").strip()
    if not text:
        return text
    # 1) Strip fenced markdown blocks like ```json ... ```
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text, flags=re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    # 2) Check fast path before heuristic slicing
    candidate = text
    # 3) If surrounded by prose, extract outermost {...} or [...]
    if not (candidate.startswith("{") and candidate.endswith("}")) and not (
        candidate.startswith("[") and candidate.endswith("]")
    ):
        obj_start, obj_end = candidate.find("{"), candidate.rfind("}")
        arr_start, arr_end = candidate.find("["), candidate.rfind("]")
        if obj_start != -1 and obj_end > obj_start and (arr_start == -1 or obj_start < arr_start):
            candidate = candidate[obj_start : obj_end + 1]
        elif arr_start != -1 and arr_end > arr_start:
            candidate = candidate[arr_start : arr_end + 1]
    # 4) Remove trailing commas before closing '}' or ']' outside string literals
    cleaned = _strip_trailing_commas(candidate)
    try:
        json.loads(cleaned, parse_constant=_reject_constant)
        return cleaned
    except (TypeError, ValueError, json.JSONDecodeError):
        return text


def parse_and_validate_json_with_repair(raw: str, output: JsonSchemaOutput) -> Any:
    """Parse JSON with deterministic zero-cost repair first, then schema validate."""
    try:
        return parse_and_validate_json(raw, output)
    except StructuredOutputValidationError as exc:
        if exc.code != "invalid_json":
            raise
        repaired = repair_json_candidate(raw)
        if repaired == raw:
            raise
        return parse_and_validate_json(repaired, output)


def parse_and_validate_json(raw: str, output: JsonSchemaOutput) -> Any:
    """Parse one complete JSON value and validate it against the original schema."""
    try:
        value = json.loads(raw, parse_constant=_reject_constant)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise StructuredOutputValidationError(
            "Structured output is not valid JSON", code="invalid_json"
        ) from exc

    def reject_external_resource(uri: str):
        raise referencing_exceptions.NoSuchResource(ref=uri)

    validator = validators.validator_for(output.schema)(
        output.schema,
        registry=referencing.Registry(retrieve=reject_external_resource),
    )
    try:
        errors = sorted(
            validator.iter_errors(value),
            key=lambda error: (
                tuple(str(part) for part in error.absolute_path),
                tuple(str(part) for part in error.absolute_schema_path),
                error.message,
            ),
        )
    except (RecursionError, referencing_exceptions.Unresolvable) as exc:
        raise StructuredOutputSchemaError(
            "JSON Schema reference cannot be evaluated safely",
            code="invalid_schema",
        ) from exc
    if errors:
        issues = [
            {
                "code": "schema_violation",
                "path": _bounded_pointer(_pointer(error.absolute_path)),
                "schema_path": _bounded_pointer(_pointer(error.absolute_schema_path)),
                "message": (
                    "Value does not satisfy JSON Schema constraint: "
                    f"{error.validator or 'unknown'}"
                )[:500],
            }
            for error in errors[:20]
        ]
        raise StructuredOutputValidationError(
            "Structured output failed JSON Schema validation",
            code="validation_failed",
            issues=issues,
        )
    return value


def _preflight_schema(schema: dict[str, Any]) -> None:
    try:
        encoded = json.dumps(
            schema,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise StructuredOutputSchemaError(
            "JSON Schema must be JSON-serializable",
            code="invalid_schema",
        ) from exc
    if len(encoded) > _SCHEMA_MAX_BYTES:
        raise StructuredOutputSchemaError(
            "JSON Schema exceeds byte limit",
            code="invalid_schema",
        )

    nodes = 0
    edges = 0
    pending: list[tuple[Any, int]] = [(schema, 0)]
    while pending:
        current, depth = pending.pop()
        if depth > _SCHEMA_MAX_DEPTH:
            raise StructuredOutputSchemaError(
                "JSON Schema exceeds depth limit",
                code="invalid_schema",
            )
        if not isinstance(current, (dict, list)):
            continue
        nodes += 1
        if nodes > _SCHEMA_MAX_NODES:
            raise StructuredOutputSchemaError(
                "JSON Schema exceeds node limit",
                code="invalid_schema",
            )
        children = current.values() if isinstance(current, dict) else current
        for child in children:
            edges += 1
            if edges > _SCHEMA_MAX_EDGES:
                raise StructuredOutputSchemaError(
                    "JSON Schema exceeds edge limit",
                    code="invalid_schema",
                )
            if isinstance(child, (dict, list)):
                pending.append((child, depth + 1))

    _preflight_references(schema)


def _schema_children(node: dict[str, Any], path: tuple[Any, ...]):
    for keyword in _SCHEMA_MAP_KEYWORDS:
        children = node.get(keyword)
        if isinstance(children, dict):
            for name, child in children.items():
                if isinstance(child, dict):
                    yield child, (*path, keyword, name)
    for keyword in _SCHEMA_SINGLE_KEYWORDS:
        child = node.get(keyword)
        if isinstance(child, dict):
            yield child, (*path, keyword)
    for keyword in _SCHEMA_LIST_KEYWORDS:
        children = node.get(keyword)
        if isinstance(children, list):
            for index, child in enumerate(children):
                if isinstance(child, dict):
                    yield child, (*path, keyword, index)


def _preflight_references(schema: dict[str, Any]) -> None:
    all_values: dict[str, Any] = {}
    pending_values: list[tuple[Any, tuple[Any, ...]]] = [(schema, ())]
    while pending_values:
        value, path = pending_values.pop()
        all_values[_pointer(path)] = value
        if isinstance(value, dict):
            pending_values.extend((child, (*path, key)) for key, child in value.items())
        elif isinstance(value, list):
            pending_values.extend((child, (*path, index)) for index, child in enumerate(value))

    schema_nodes: dict[str, dict[str, Any]] = {}
    node_bases: dict[str, str] = {}
    resource_roots: dict[str, str] = {}
    anchors: dict[tuple[str, str], str] = {}
    evaluation_edges: dict[str, list[str]] = {}
    pending_schemas: list[tuple[dict[str, Any], tuple[Any, ...], str, str]] = [
        (schema, (), "", "")
    ]
    while pending_schemas:
        node, path, inherited_base, inherited_resource_root = pending_schemas.pop()
        pointer = _pointer(path)
        if pointer in schema_nodes:
            continue
        base = inherited_base
        resource_root = inherited_resource_root
        identifier = node.get("$id")
        if isinstance(identifier, str):
            base = urljoin(inherited_base, identifier)
            resource_uri, _fragment = urldefrag(base)
            resource_roots.setdefault(resource_uri, pointer)
            resource_root = pointer
        else:
            resource_uri, _fragment = urldefrag(base)
            resource_roots.setdefault(resource_uri, resource_root)
        schema_nodes[pointer] = node
        node_bases[pointer] = base
        for keyword in ("$anchor", "$dynamicAnchor"):
            anchor = node.get(keyword)
            if isinstance(anchor, str):
                anchors.setdefault((resource_uri, anchor), pointer)
        children = list(_schema_children(node, path))
        for child, child_path in children:
            if child_path[len(path)] in _SAME_INSTANCE_KEYWORDS:
                evaluation_edges.setdefault(pointer, []).append(_pointer(child_path))
            pending_schemas.append((child, child_path, base, resource_root))

    pending = list(schema_nodes)
    visited: set[str] = set()
    while pending:
        pointer = pending.pop()
        if pointer in visited:
            continue
        visited.add(pointer)
        node = schema_nodes[pointer]
        for keyword in _REFERENCE_KEYS:
            reference = node.get(keyword)
            if not isinstance(reference, str):
                continue
            resolved = urljoin(node_bases.get(pointer, ""), reference)
            resource_uri, encoded_fragment = urldefrag(resolved)
            resource_root = resource_roots.get(resource_uri)
            if resource_root is None:
                raise StructuredOutputSchemaError(
                    "JSON Schema remote references are not allowed",
                    code="invalid_schema",
                )
            fragment = unquote(encoded_fragment)
            if fragment.startswith("/"):
                target = f"{resource_root}{fragment}"
            elif not fragment:
                target = resource_root
            else:
                target = anchors.get((resource_uri, fragment))
            if target is None:
                continue
            target_value = all_values.get(target)
            if not isinstance(target_value, dict):
                continue
            evaluation_edges.setdefault(pointer, []).append(target)
            if target not in schema_nodes:
                schema_nodes[target] = target_value
                pending.append(target)

    visiting: set[str] = set()
    visited.clear()

    def visit(pointer: str) -> None:
        if pointer in visiting:
            raise StructuredOutputSchemaError(
                "JSON Schema contains a cyclic reference chain",
                code="invalid_schema",
            )
        if pointer in visited:
            return
        visiting.add(pointer)
        for target in evaluation_edges.get(pointer, ()):
            visit(target)
        visiting.remove(pointer)
        visited.add(pointer)

    for pointer in evaluation_edges:
        visit(pointer)


def build_repair_prompt(error: StructuredOutputValidationError) -> str:
    """Return a bounded, deterministic instruction for one semantic retry."""
    issues = json.dumps(error.issues, ensure_ascii=False, separators=(",", ":"))
    return (
        "Your previous response did not satisfy the requested JSON Schema. "
        "Return only one complete JSON value that satisfies the same schema. "
        f"Failure code: {error.code}. Issues: {issues}"
    )[:3999]


def _project_schema(
    schema: dict[str, Any],
    profile: str,
) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
    if profile in {"none", "passthrough"}:
        return copy.deepcopy(schema), None
    if profile == "google_json_schema":
        graph_issue = _google_reference_graph_issue(schema)
        path = graph_issue[0] if graph_issue is not None else None
        message = graph_issue[1] if graph_issue is not None else None
        if path is None:
            path = _first_unsupported_google_schema_path(schema)
        if path is not None:
            path = _bounded_google_pointer(path)
            return None, {
                "code": "unsupported_schema_constraint",
                "path": path,
                "schema_path": path,
                "message": message or (
                    "Google response_json_schema does not support this constraint"
                ),
            }
        return copy.deepcopy(schema), None

    from openprogram.models.providers.schema import normalize

    try:
        projected = normalize(schema, profile)  # type: ignore[arg-type]
    except Exception:
        return None, {
            "code": "unsupported_schema_constraint",
            "path": "",
            "schema_path": "",
            "message": "Provider schema profile rejected this schema",
        }
    # Existing dialect normalizers may strengthen or delete constraints.
    # Response schemas may use them only when the projection is unchanged.
    if projected == schema:
        return projected, None
    path = _first_schema_difference(schema, projected)
    return None, {
        "code": "unsupported_schema_constraint",
        "path": path,
        "schema_path": path,
        "message": "Provider schema profile would change this constraint",
    }


def _first_schema_difference(original: Any, projected: Any, path: tuple[Any, ...] = ()) -> str:
    if isinstance(original, dict) and isinstance(projected, dict):
        for key in sorted(original):
            if key not in projected:
                return _pointer((*path, key))
            child = _first_schema_difference(original[key], projected[key], (*path, key))
            if child:
                return child
        for key in sorted(projected):
            if key not in original:
                return _pointer((*path, key))
        return ""
    if isinstance(original, list) and isinstance(projected, list):
        for index, (left, right) in enumerate(zip(original, projected)):
            child = _first_schema_difference(left, right, (*path, index))
            if child:
                return child
        if len(original) != len(projected):
            return _pointer((*path, min(len(original), len(projected))))
        return ""
    return "" if original == projected else _pointer(path)


_GOOGLE_SCHEMA_KEYWORDS = frozenset({
    "$anchor",
    "$defs",
    "$id",
    "$ref",
    "additionalProperties",
    "anyOf",
    "description",
    "enum",
    "format",
    "items",
    "maxItems",
    "maximum",
    "minItems",
    "minimum",
    "oneOf",
    "prefixItems",
    "properties",
    "propertyOrdering",
    "required",
    "title",
    "type",
})
_GOOGLE_SCHEMA_MAX_DEPTH = 100
_GOOGLE_SCHEMA_MAX_NODES = 4096
_GOOGLE_SCHEMA_MAX_EDGES = 8192
_GOOGLE_SCHEMA_MAX_POINTER_LENGTH = 512


def _schema_exceeds_depth_limit(value: Any, limit: int) -> bool:
    pending = [(value, 0)]
    deepest_seen: dict[int, int] = {}
    while pending:
        current, depth = pending.pop()
        if depth > limit:
            return True
        if not isinstance(current, (dict, list)):
            continue
        identity = id(current)
        if deepest_seen.get(identity, -1) >= depth:
            continue
        deepest_seen[identity] = depth
        children = current.values() if isinstance(current, dict) else current
        pending.extend(
            (child, depth + 1)
            for child in children
            if isinstance(child, (dict, list))
        )
    return False


def _bounded_google_pointer(pointer: str) -> str:
    return _bounded_pointer(pointer, _GOOGLE_SCHEMA_MAX_POINTER_LENGTH)


def _first_unsupported_google_schema_path(
    schema: Any,
    path: tuple[Any, ...] = (),
) -> str | None:
    if not isinstance(schema, dict):
        return _pointer(path)
    for key in sorted(schema):
        if key not in _GOOGLE_SCHEMA_KEYWORDS:
            return _pointer((*path, key))
    if "$ref" in schema:
        unsupported_siblings = sorted(
            key for key in schema if key != "$ref" and not key.startswith("$")
        )
        if unsupported_siblings:
            return _pointer((*path, unsupported_siblings[0]))
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for name in sorted(properties):
            issue = _first_unsupported_google_schema_path(
                properties[name],
                (*path, "properties", name),
            )
            if issue is not None:
                return issue
    definitions = schema.get("$defs")
    if isinstance(definitions, dict):
        for name in sorted(definitions):
            issue = _first_unsupported_google_schema_path(
                definitions[name],
                (*path, "$defs", name),
            )
            if issue is not None:
                return issue
    items = schema.get("items")
    if isinstance(items, dict):
        issue = _first_unsupported_google_schema_path(items, (*path, "items"))
        if issue is not None:
            return issue
    for keyword in ("prefixItems", "anyOf", "oneOf"):
        for index, branch in enumerate(schema.get(keyword) or []):
            issue = _first_unsupported_google_schema_path(
                branch,
                (*path, keyword, index),
            )
            if issue is not None:
                return issue
    additional = schema.get("additionalProperties")
    if isinstance(additional, dict):
        return _first_unsupported_google_schema_path(
            additional,
            (*path, "additionalProperties"),
        )
    return None


def _google_reference_graph_issue(
    schema: dict[str, Any],
) -> tuple[str, str] | None:
    nodes: dict[tuple[Any, ...], dict[str, Any]] = {}
    edges: dict[
        tuple[Any, ...],
        list[tuple[tuple[Any, ...], tuple[Any, ...] | None]],
    ] = {}
    node_bases: dict[tuple[Any, ...], str] = {}
    paths_by_pointer: dict[str, tuple[Any, ...]] = {}
    resource_roots: dict[str, tuple[Any, ...]] = {}
    anchors: dict[tuple[str, str], tuple[Any, ...]] = {}
    edge_count = 0

    def bounded_pointer(path: tuple[Any, ...]) -> str:
        return _bounded_google_pointer(_pointer(path))

    def limit_issue(limit: str, path: tuple[Any, ...]) -> tuple[str, str]:
        return (
            bounded_pointer(path),
            f"Google response_json_schema exceeds {limit} limit",
        )

    class GraphIssue(Exception):
        def __init__(self, issue: tuple[str, str]):
            self.issue = issue

    def add_edge(
        source: tuple[Any, ...],
        target: tuple[Any, ...],
        required_path: tuple[Any, ...] | None,
        issue_path: tuple[Any, ...],
    ) -> None:
        nonlocal edge_count
        edge_count += 1
        if edge_count > _GOOGLE_SCHEMA_MAX_EDGES:
            raise GraphIssue(limit_issue("edges", issue_path))
        edges[source].append((target, required_path))

    def register(
        node: Any,
        path: tuple[Any, ...],
        depth: int,
        inherited_base: str,
        inherited_resource_root: tuple[Any, ...],
    ) -> None:
        if not isinstance(node, dict):
            return
        if depth > _GOOGLE_SCHEMA_MAX_DEPTH:
            raise GraphIssue(limit_issue("depth", path))
        if len(nodes) >= _GOOGLE_SCHEMA_MAX_NODES:
            raise GraphIssue(limit_issue("nodes", path))

        base = inherited_base
        resource_root = inherited_resource_root
        identifier = node.get("$id")
        if isinstance(identifier, str):
            base = urljoin(inherited_base, identifier)
            resource_uri, _fragment = urldefrag(base)
            existing = resource_roots.get(resource_uri)
            if existing is not None and existing != path:
                raise GraphIssue((
                    bounded_pointer((*path, "$id")),
                    "Google response_json_schema has duplicate resource identifier",
                ))
            resource_roots[resource_uri] = path
            resource_root = path
        else:
            resource_uri, _fragment = urldefrag(base)
            resource_roots.setdefault(resource_uri, resource_root)

        nodes[path] = node
        node_bases[path] = base
        paths_by_pointer[_pointer(path)] = path
        edges.setdefault(path, [])
        anchor = node.get("$anchor")
        if isinstance(anchor, str):
            anchor_key = (resource_uri, anchor)
            existing = anchors.get(anchor_key)
            if existing is not None and existing != path:
                raise GraphIssue((
                    bounded_pointer((*path, "$anchor")),
                    "Google response_json_schema has duplicate anchor in resource",
                ))
            anchors[anchor_key] = path

        required = node.get("required")
        properties = node.get("properties")
        if isinstance(properties, dict):
            for name in sorted(properties):
                child = properties[name]
                if not isinstance(child, dict):
                    continue
                child_path = (*path, "properties", name)
                register(child, child_path, depth + 1, base, resource_root)
            if isinstance(required, list):
                for index, name in enumerate(required):
                    child = properties.get(name)
                    if isinstance(child, dict):
                        add_edge(
                            path,
                            (*path, "properties", name),
                            (*path, "required", index),
                            (*path, "required", index),
                        )

        definitions = node.get("$defs")
        if isinstance(definitions, dict):
            for name in sorted(definitions):
                child = definitions[name]
                if isinstance(child, dict):
                    child_path = (*path, "$defs", name)
                    register(child, child_path, depth + 1, base, resource_root)

        items = node.get("items")
        if isinstance(items, dict):
            child_path = (*path, "items")
            add_edge(path, child_path, None, child_path)
            register(items, child_path, depth + 1, base, resource_root)
        for keyword in ("prefixItems", "anyOf", "oneOf"):
            for index, child in enumerate(node.get(keyword) or []):
                if isinstance(child, dict):
                    child_path = (*path, keyword, index)
                    add_edge(path, child_path, None, child_path)
                    register(child, child_path, depth + 1, base, resource_root)
        additional = node.get("additionalProperties")
        if isinstance(additional, dict):
            child_path = (*path, "additionalProperties")
            add_edge(path, child_path, None, child_path)
            register(additional, child_path, depth + 1, base, resource_root)

    def resolve(path: tuple[Any, ...], ref: str) -> tuple[Any, ...] | None:
        resolved = urljoin(node_bases[path], ref)
        resource_uri, encoded_fragment = urldefrag(resolved)
        resource_root = resource_roots.get(resource_uri)
        if resource_root is None:
            return None
        fragment = unquote(encoded_fragment)
        if not fragment:
            return resource_root
        if fragment.startswith("/"):
            return paths_by_pointer.get(f"{_pointer(resource_root)}{fragment}")
        return anchors.get((resource_uri, fragment))

    try:
        register(schema, (), 0, "", ())
        for path, node in nodes.items():
            ref = node.get("$ref")
            if not isinstance(ref, str):
                continue
            target = resolve(path, ref)
            if target is None:
                return (
                    bounded_pointer((*path, "$ref")),
                    "Google response_json_schema cannot resolve local reference",
                )
            add_edge(path, target, None, (*path, "$ref"))
    except GraphIssue as exc:
        return exc.issue

    outdegree = {path: len(outgoing) for path, outgoing in edges.items()}
    predecessors: dict[tuple[Any, ...], list[tuple[Any, ...]]] = {
        path: [] for path in nodes
    }
    for source, outgoing in edges.items():
        for target, _required_path in outgoing:
            predecessors[target].append(source)
    removable = deque(path for path, degree in outdegree.items() if degree == 0)
    removed: set[tuple[Any, ...]] = set()
    while removable:
        current = removable.popleft()
        if current in removed:
            continue
        removed.add(current)
        for predecessor in predecessors[current]:
            outdegree[predecessor] -= 1
            if outdegree[predecessor] == 0:
                removable.append(predecessor)
    reaches_cycle = set(nodes) - removed

    pending = deque([()])
    visited: set[tuple[Any, ...]] = set()
    while pending:
        current = pending.popleft()
        if current in visited:
            continue
        visited.add(current)
        for target, required_path in edges[current]:
            if required_path is not None:
                if target in reaches_cycle:
                    return (
                        bounded_pointer(required_path),
                        "Google response_json_schema required property enters local reference cycle",
                    )
                continue
            pending.append(target)
    return None


def _tool_choice_allows_hidden_submit(tool_choice: Any) -> bool:
    if tool_choice in (None, "auto", "required"):
        return True
    if isinstance(tool_choice, dict):
        name = tool_choice.get("name")
        function = tool_choice.get("function")
        if isinstance(function, dict):
            name = function.get("name", name)
        return name == HIDDEN_SUBMIT_TOOL_NAME
    return False


def _adapter_contract_matches(model: Any, capabilities: StructuredOutputCapabilities) -> bool:
    provider = getattr(model, "provider", "")
    api = getattr(model, "api", "")
    base_url = (getattr(model, "base_url", "") or "").rstrip("/").lower()
    dialect = capabilities.dialect
    if dialect in {"openai_chat", "openai_responses"}:
        return provider == "openai" and base_url == "https://api.openai.com/v1"
    if dialect == "azure_openai_responses":
        return provider == "azure-openai-responses" and api == "azure-openai-responses"
    if dialect == "anthropic":
        return provider == "anthropic" and base_url == "https://api.anthropic.com"
    if dialect == "google":
        return provider in ("google", "google-vertex") and api == "google-generative-ai"
    if dialect == "bedrock":
        return provider == "amazon-bedrock" and api == "bedrock-converse-stream"
    return True


def _strict_tool_contract_active(
    model: Any,
    capabilities: StructuredOutputCapabilities,
) -> bool:
    if not capabilities.strict_tool:
        return False
    if capabilities.schema_profile != "openai_strict":
        return True
    from openprogram.models.providers.schema import wants_strict_flag

    return wants_strict_flag(
        getattr(model, "api", None),
        getattr(model, "id", None),
    )


def _build_plan(
    model: Any,
    capabilities: StructuredOutputCapabilities,
    output: JsonSchemaOutput,
    tools: list[Any],
    *,
    tool_choice: Any = None,
    parallel_tool_calls: bool | None = None,
) -> StructuredOutputPlan:
    original_schema = copy.deepcopy(output.schema)
    native_profile = capabilities.schema_profile
    if (
        not output.strict
        and capabilities.dialect in {"openai_chat", "openai_responses", "azure_openai_responses"}
        and native_profile == "openai_strict"
    ):
        native_profile = "passthrough"
    native_schema, projection_issue = _project_schema(
        output.schema,
        native_profile,
    )
    has_tools = bool(tools)

    native_available = (
        (
            capabilities.native == "supported"
            or (
                capabilities.native_model_opt_in
                and getattr(model, "structured_output", None) is True
            )
        )
        and _adapter_contract_matches(model, capabilities)
        and getattr(model, "structured_output", None) is not False
        and capabilities.streaming
        and (not has_tools or capabilities.with_tools)
        and native_schema is not None
    )
    if native_available:
        return StructuredOutputPlan(
            mode="native",
            original_schema=original_schema,
            provider_schema=native_schema,
        )

    tool_schema = native_schema
    if capabilities.schema_profile != native_profile:
        tool_schema, tool_issue = _project_schema(
            output.schema,
            capabilities.schema_profile,
        )
        if tool_issue is not None:
            projection_issue = tool_issue

    hidden_conflict = (
        parallel_tool_calls is True
        or not _tool_choice_allows_hidden_submit(tool_choice)
        or any(getattr(tool, "name", None) == HIDDEN_SUBMIT_TOOL_NAME for tool in tools)
    )
    if (
        output.fallback == "auto"
        and _strict_tool_contract_active(model, capabilities)
        and _adapter_contract_matches(model, capabilities)
        and capabilities.streaming
        and tool_schema is not None
        and not hidden_conflict
    ):
        return StructuredOutputPlan(
            mode="tool",
            original_schema=original_schema,
            provider_schema=tool_schema,
            submit_tool_name=HIDDEN_SUBMIT_TOOL_NAME,
        )

    if output.fallback == "prompt":
        return StructuredOutputPlan(
            mode="prompt",
            original_schema=original_schema,
            provider_schema=copy.deepcopy(output.schema),
        )

    provider = getattr(model, "provider", "")
    api = getattr(model, "api", "")
    raise StructuredOutputUnsupportedError(
        f"Structured output is not verified for provider={provider!r}, api={api!r}. "
        'Pass JsonSchemaOutput(..., fallback="prompt") to use prompt-enforced JSON instead.',
        code="unsupported",
        issues=[projection_issue] if projection_issue is not None else None,
    )


def negotiate_structured_output(
    model: Any,
    capabilities: StructuredOutputCapabilities,
    output: JsonSchemaOutput,
    tools: list[Any] | None = None,
    *,
    tool_choice: Any = None,
    parallel_tool_calls: bool | None = None,
) -> StructuredOutputPlan:
    """Choose a verified mode without weakening caller controls."""
    return _build_plan(
        model,
        capabilities,
        output,
        tools or [],
        tool_choice=tool_choice,
        parallel_tool_calls=parallel_tool_calls,
    )


def build_prompt_fallback(output: JsonSchemaOutput) -> str:
    schema = json.dumps(output.schema, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return (
        "Return only one complete JSON value matching this JSON Schema. "
        "Do not use Markdown fences or add explanatory text. JSON Schema: " + schema
    )
