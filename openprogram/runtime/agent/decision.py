"""decision — let the model pick the next step from a declared set of options.

The model picks one option, and the framework resolves the pick into the
step's result: a picked function runs (with the arguments the model filled
and the runtime injects) and its return value comes back; a picked value
comes back as it is. The calling code writes no ``if`` on the pick.

    from openprogram.runtime.agent import decision

    reply = decision.make("Pick how to handle this message.", {
        "analyze":  analyze_sentiment,        # a function
        "fallback": fallback_reply,           # a function
        "done":     "CONVERSATION_OVER",      # a plain value
    })

The same options, resolved the same way, have three entry points:

  - ``decision.make(prompt, options)``: the model picks straight away.
    Inside an Agent method it uses that method's runtime; elsewhere it opens
    one for the call, as ``agent()`` does.
  - ``agent(prompt, choices=options)``: the model works first (reasons,
    calls tools) and its closing reply is the pick.
  - ``Agent.choose(prompt, {id: meaning})`` and ``Agent.achoose``: options
    are IDs with what each means, and the pick is the ID.

Option containers
-----------------
``dict`` — ``{name: handler}``. ``handler`` is a callable (function
option) or any non-callable (value option). Attach a description to a
value option with ``{name: (value, "description")}``.

``list`` — items are callables, ``(callable, "description")``, or the
string-option forms (``"name"``, ``("name", "description")``,
``("name", "description", schema)``). A bare string option resolves to
its own name.
"""

from __future__ import annotations

import inspect
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator

from openprogram.host.errors import OpenProgramError

# Set while a model request's reply must pick an option from a menu.
_picking: ContextVar[bool] = ContextVar("decision_picking", default=False)


@contextmanager
def picking() -> Iterator[None]:
    """Mark the model requests made inside as ones whose reply picks an option.

    ``make`` and its re-picks, and ``Runtime.exec(choices=...)``, run inside it.
    """
    token = _picking.set(True)
    try:
        yield
    finally:
        _picking.reset(token)


def is_picking() -> bool:
    """Whether the model request being made now must pick an option."""
    return _picking.get()

# ---------------------------------------------------------------------------
# Parameters the runtime auto-injects — never surfaced to the LLM as a
# choosable argument, and filled from the runtime on dispatch.
# ---------------------------------------------------------------------------
_AUTO_PARAMS = {"runtime", "exec_runtime", "review_runtime"}
_CALL_KEY_ALIASES = ("call", "action", "function", "tool")
_VALIDATABLE_TYPES = {str, int, float, bool, list, dict}
_TYPE_PLACEHOLDERS = {
    "str": '"<str>"', "int": "0", "float": "0.0",
    "bool": "false", "list": "[]", "dict": "{}",
}


# ===========================================================================
# Option list → registry
# ===========================================================================


def _functions_to_registry(options) -> dict:
    """Build a registry dict from a heterogeneous options list."""
    registry: dict = {}
    for item in options:
        name, entry = _normalize_option(item)
        if name in registry:
            raise ValueError(f"Duplicate option name {name!r} in options list")
        registry[name] = entry
    return registry


def _normalize_option(item) -> tuple[str, dict]:
    # Callable: bare function.
    if callable(item) and not isinstance(item, (tuple, str)):
        return _callable_entry(item, override_desc=None)

    # Text option: bare string name.
    if isinstance(item, str):
        return item, {
            "function": None, "description": "", "input": {}, "_is_text": True,
        }

    # Tuple: dispatch by first element.
    if isinstance(item, tuple):
        if len(item) == 0:
            raise TypeError("Empty tuple in options list")
        first = item[0]
        if callable(first) and not isinstance(first, str):
            override = item[1] if len(item) >= 2 else None
            return _callable_entry(first, override_desc=override)
        if isinstance(first, str):
            name = first
            desc = item[1] if len(item) >= 2 else ""
            schema = item[2] if len(item) >= 3 else {}
            return name, {
                "function": None, "description": desc,
                "input": _normalize_text_schema(schema), "_is_text": True,
            }
        raise TypeError(
            f"First element of option tuple must be callable or str, "
            f"got {type(first).__name__}"
        )

    raise TypeError(
        f"Option must be callable, str, or tuple; got {type(item).__name__}"
    )


def _callable_entry(fn, override_desc) -> tuple[str, dict]:
    import types
    import typing

    raw = getattr(fn, "_fn", fn)
    input_meta = getattr(fn, "input_meta", {}) or {}
    doc = (raw.__doc__ or "").strip()
    desc = (
        override_desc if override_desc
        else (doc.split("\n\n", 1)[0].strip() if doc else "")
    )

    sig = inspect.signature(raw)
    try:
        hints = typing.get_type_hints(raw)
    except Exception:
        hints = {}
    input_spec: dict = {}
    for pname, param in sig.parameters.items():
        meta = input_meta.get(pname, {}) or {}
        is_auto = pname in _AUTO_PARAMS
        is_hidden = bool(meta.get("hidden", False))
        source = "context" if (is_auto or is_hidden) else "llm"
        ann = hints.get(pname, param.annotation)
        origin = typing.get_origin(ann)
        if origin is typing.Union or origin is getattr(types, "UnionType", None):
            non_none = [a for a in typing.get_args(ann) if a is not type(None)]
            if len(non_none) == 1:
                ann = non_none[0]
                origin = typing.get_origin(ann)
        if origin in (list, dict):
            ann = origin
        entry: dict = {
            "source": source,
            "type": (
                ann
                if ann is not inspect.Parameter.empty
                else str
            ),
        }
        if "description" in meta:
            entry["description"] = meta["description"]
        if "options" in meta:
            entry["options"] = meta["options"]
        input_spec[pname] = entry

    return raw.__name__, {
        "function": fn, "description": desc,
        "input": input_spec, "_is_text": False,
    }


# Keys a *meta-spec* dict may use. A schema dict whose keys all fall in
# this set is read as a meta-spec ({type, description, ...}); any other
# dict is read as a nested object schema (its keys are field names).
_META_KEYS = {"type", "description", "options", "fields", "items"}


def _normalize_field(value) -> dict:
    """Normalize one schema field value into a field-spec dict.

    A field value can be, recursively:
      - a Python type (``str`` / ``int`` / ...) — a scalar of that type
      - a ``str`` — a description; the field is a ``str`` scalar
      - ``[item]`` — a list; every element matches ``item``
      - a meta-spec dict ``{type, description, options, fields, items}``
      - any other dict — a nested object; its keys are field names
    """
    if isinstance(value, str):
        return {"type": str, "description": value}
    if isinstance(value, type):
        return {"type": value}
    if isinstance(value, list):
        if len(value) != 1:
            raise TypeError(
                "A list schema needs exactly one item template, "
                "e.g. [str] or [{...}]"
            )
        return {"type": list, "items": _normalize_field(value[0])}
    if isinstance(value, dict):
        if value and not set(value).issubset(_META_KEYS):
            # Nested object — keys are field names.
            return {
                "type": dict,
                "fields": {k: _normalize_field(v) for k, v in value.items()},
            }
        entry: dict = {"type": value.get("type", str)}
        if "description" in value:
            entry["description"] = value["description"]
        if "options" in value:
            entry["options"] = value["options"]
        if "fields" in value:
            entry["type"] = dict
            entry["fields"] = {
                k: _normalize_field(v) for k, v in value["fields"].items()
            }
        if "items" in value:
            entry["type"] = list
            entry["items"] = _normalize_field(value["items"])
        return entry
    raise TypeError(
        f"Schema value must be a type, str, list, or dict; "
        f"got {type(value).__name__}"
    )


def _normalize_text_schema(schema) -> dict:
    """Turn a text option's user-supplied schema into registry input_spec form."""
    if not isinstance(schema, dict):
        raise TypeError(
            f"Text option schema must be a dict, got {type(schema).__name__}"
        )
    out: dict = {}
    for arg_name, value in schema.items():
        field = _normalize_field(value)
        field["source"] = "llm"
        out[arg_name] = field
    return out


# ===========================================================================
# Menu rendering
# ===========================================================================


def _field_placeholder(meta: dict) -> str:
    """JSON-snippet placeholder for one field, recursing into nested shapes."""
    t = meta.get("type", str)
    if t is dict and "fields" in meta:
        inner = ", ".join(
            f'"{k}": {_field_placeholder(v)}' for k, v in meta["fields"].items()
        )
        return "{" + inner + "}"
    if t is list and "items" in meta:
        return "[" + _field_placeholder(meta["items"]) + "]"
    tname = getattr(t, "__name__", None) or str(t)
    return _TYPE_PLACEHOLDERS.get(tname, "null")


def render_options(available) -> str:
    """Render the LLM-facing options menu from an options list/registry.

    Only ``source="llm"`` parameters are shown — runtime / context params
    stay hidden. Each option gets a ``Call:`` example with JSON-native
    placeholder values; nested object / list schemas render nested.
    """
    if isinstance(available, (list, tuple)):
        available = _functions_to_registry(available)

    lines: list[str] = []
    for name, spec in available.items():
        description = spec.get("description", "")
        input_spec = spec.get("input", {})

        llm_fields = [
            (n, m) for n, m in input_spec.items() if m.get("source") == "llm"
        ]
        sig_parts: list[str] = []
        param_details: list[str] = []
        for param_name, param_info in llm_fields:
            type_obj = param_info.get("type", str)
            type_name = getattr(type_obj, "__name__", None) or str(type_obj)
            sig_parts.append(f"{param_name}: {type_name}")
            detail = f"    {param_name}"
            if "description" in param_info:
                detail += f": {param_info['description']}"
            if "options" in param_info:
                opts = ", ".join(f'"{o}"' for o in param_info["options"])
                detail += f" (options: {opts})"
            param_details.append(detail)

        sig = f"{name}({', '.join(sig_parts)})" if sig_parts else f"{name}()"
        lines.append(sig)
        if description:
            lines.append(f"    {description}")
        lines.extend(param_details)

        if llm_fields:
            example_args = ", ".join(
                f'"{n}": {_field_placeholder(m)}' for n, m in llm_fields
            )
            lines.append(f'    Call: {{"call": "{name}", "args": {{{example_args}}}}}')
        else:
            lines.append(f'    Call: {{"call": "{name}"}}')
        lines.append("")

    return "\n".join(lines)


# ===========================================================================
# Reply parsing
# ===========================================================================


class _ParseError(Exception):
    """Internal — one failed parse/validate attempt inside parse_args."""
    def __init__(self, kind: str, message: str):
        self.kind = kind
        self.message = message
        super().__init__(message)


class DecisionError(OpenProgramError, ValueError):
    """Raised when the LLM's reply cannot be resolved to a valid choice
    after all re-pick attempts are exhausted.

    Subclasses ``ValueError`` so existing ``except ValueError`` keeps
    working; catch ``DecisionError`` specifically to handle "the model
    never picked a valid option" without swallowing unrelated errors —
    e.g. a GUI planner treating it as "end the step".
    """


def _iter_json_objects_with_end(text: str):
    """Yield ``(end_pos, obj)`` for each top-level JSON object in text."""
    start = text.find("{")
    while start != -1:
        depth = 0
        in_string = False
        escape = False
        next_pos = start + 1
        for i in range(start, len(text)):
            c = text[i]
            if escape:
                escape = False
                continue
            if c == "\\":
                escape = True
                continue
            if c == '"' and not escape:
                in_string = not in_string
                continue
            if in_string:
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    try:
                        parsed = json.loads(text[start:i + 1])
                    except json.JSONDecodeError:
                        pass
                    else:
                        next_pos = i + 1
                        yield i + 1, parsed
                    break
        start = text.find("{", next_pos)


def _iter_json_objects(text: str):
    """Yield every top-level dict that parses as JSON in text."""
    for _, parsed in _iter_json_objects_with_end(text):
        yield parsed


def _has_call_key(obj) -> str | None:
    if not isinstance(obj, dict):
        return None
    for k in _CALL_KEY_ALIASES:
        if k in obj:
            return k
    return None


def _normalize_action(obj: dict, matched_key: str) -> dict:
    if matched_key == "call":
        return obj
    out = {"call": obj[matched_key]}
    for k, v in obj.items():
        if k != matched_key:
            out[k] = v
    return out


def extract_action(text: str) -> dict | None:
    """Extract ``{"call": "...", "args": {...}}`` from LLM text, or None.

    When multiple JSON objects appear in the reply (e.g. reasoning or a
    fenced example before the final pick), returns the last valid action
    object by position per ``DECISION_FINISH_INSTRUCTION``.
    """
    if not text:
        return None
    best_end = -1
    best_action: dict | None = None
    for end_pos, obj in _iter_json_objects_with_end(text):
        key = _has_call_key(obj)
        if key and end_pos >= best_end:
            best_end = end_pos
            best_action = _normalize_action(obj, key)
    for m in re.finditer(r"```(?:json)?\s*\n?(.*?)\n?\s*```", text, re.DOTALL):
        fence = m.group(1)
        fence_start = m.start(1)
        try:
            obj = json.loads(fence)
        except json.JSONDecodeError:
            for local_end, obj in _iter_json_objects_with_end(fence):
                key = _has_call_key(obj)
                end_pos = fence_start + local_end
                if key and end_pos >= best_end:
                    best_end = end_pos
                    best_action = _normalize_action(obj, key)
            continue
        key = _has_call_key(obj)
        end_pos = m.end(1)
        if key and end_pos >= best_end:
            best_end = end_pos
            best_action = _normalize_action(obj, key)
    return best_action


def _validate_field(name: str, value, meta: dict) -> None:
    """Type / enum / structure check for a field. Recurses into nested
    object (``fields``) and list (``items``) schemas. Raises _ParseError."""
    expected = meta.get("type")

    # Nested object.
    if expected is dict and "fields" in meta:
        if not isinstance(value, dict):
            raise _ParseError(
                "type_mismatch",
                f"Field {name!r} must be an object, got {type(value).__name__}",
            )
        for fname, fmeta in meta["fields"].items():
            if fname not in value:
                raise _ParseError(
                    "missing_required",
                    f"Field {name!r} is missing nested field {fname!r}",
                )
            _validate_field(f"{name}.{fname}", value[fname], fmeta)
        return

    # List.
    if expected is list and "items" in meta:
        if not isinstance(value, list):
            raise _ParseError(
                "type_mismatch",
                f"Field {name!r} must be a list, got {type(value).__name__}",
            )
        for i, item in enumerate(value):
            _validate_field(f"{name}[{i}]", item, meta["items"])
        return

    # Scalar.
    if expected in _VALIDATABLE_TYPES:
        if expected in (int, float) and isinstance(value, bool):
            raise _ParseError(
                "type_mismatch",
                f"Field {name!r} must be {expected.__name__}, got bool",
            )
        if expected is float and isinstance(value, int):
            pass
        elif not isinstance(value, expected):
            raise _ParseError(
                "type_mismatch",
                f"Field {name!r} must be {expected.__name__}, "
                f"got {type(value).__name__} ({value!r})",
            )
    enum = meta.get("options")
    if enum and value not in enum:
        raise _ParseError(
            "enum_violation",
            f"Field {name!r} must be one of {list(enum)}, got {value!r}",
        )


def _try_parse(reply: str, registry: dict, runtime, context: dict | None):
    action = extract_action(reply)
    if action is None:
        raise _ParseError(
            "no_action", "Reply contained no parseable JSON with a 'call' field.",
        )

    call = action.get("call")
    if call not in registry:
        raise _ParseError(
            "unknown_call",
            f"Picked {call!r}, which is not an available option. "
            f"Valid options: {list(registry)}",
        )

    spec = registry[call]
    is_text = spec.get("_is_text", False)
    input_spec = spec.get("input", {})
    raw_args = action.get("args") or {}
    if not isinstance(raw_args, dict):
        raise _ParseError(
            "bad_args",
            f"args must be an object, got {type(raw_args).__name__}",
        )
    args = dict(raw_args)

    if is_text:
        missing = [n for n in input_spec if n not in args]
        if missing:
            raise _ParseError(
                "missing_required",
                f"Option {call!r} is missing required fields: {missing}",
            )
        for fname, meta in input_spec.items():
            _validate_field(fname, args[fname], meta)
        args = {k: v for k, v in args.items() if k in input_spec}
        return call, args

    target = spec["function"]
    raw = getattr(target, "_fn", target)
    sig = inspect.signature(raw)

    if context:
        for pname, pmeta in input_spec.items():
            if pmeta.get("source") == "context" and pname not in args:
                if pname in context:
                    args[pname] = context[pname]

    for p in _AUTO_PARAMS:
        if p in sig.parameters:
            args[p] = runtime

    valid = set(sig.parameters.keys())
    args = {k: v for k, v in args.items() if k in valid}

    missing = [
        n for n, p in sig.parameters.items()
        if p.default is inspect.Parameter.empty and n not in args
    ]
    if missing:
        raise _ParseError(
            "missing_required",
            f"Call {call!r} is missing required arguments: {missing}",
        )

    for fname, meta in input_spec.items():
        if meta.get("source") != "llm" or fname not in args:
            continue
        _validate_field(fname, args[fname], meta)

    return target, args


def parse_args(
    reply: str,
    options,
    runtime=None,
    *,
    context: dict | None = None,
    max_retries: int = 1,
    timeout_s: float | None = None,
    on_retry=None,
) -> tuple[Callable | str, dict]:
    """Parse an LLM reply, locate the chosen option, bind its args.

    On a parse/validate failure the LLM is asked to re-pick (up to
    ``max_retries`` times) via a plain ``runtime.exec`` call — the retry
    is itself a model call and lands in the DAG.

    ``timeout_s`` and ``on_retry`` are forwarded to every inner
    ``runtime.exec()`` re-pick call so a top-level ``exec(timeout_s=N,
    on_retry=fn)`` budget covers the choice-resolution phase too —
    otherwise a stubborn LLM that keeps mis-picking would silently
    consume wall-clock past the caller's deadline. ``timeout_s`` is
    the **remaining** budget the caller has already debited for the
    initial choice-bearing exec, not a fresh wall-clock window.

    ``runtime`` defaults to the Runtime of the enclosing Agent call.

    Returns ``(chosen, kwargs)``: ``chosen`` is the function for a
    callable option, or the name string for a text option.
    """
    runtime = _resolve_runtime(runtime)

    if isinstance(options, (list, tuple)):
        registry = _functions_to_registry(options)
    else:
        registry = options
    if not registry:
        raise ValueError("options list is empty")

    import time
    deadline = (time.monotonic() + timeout_s) if (timeout_s is not None and timeout_s > 0) else None
    last_reply = reply
    last_error: _ParseError | None = None

    for attempt in range(max_retries + 1):
        try:
            return _try_parse(last_reply, registry, runtime, context)
        except _ParseError as e:
            last_error = e
            if attempt >= max_retries:
                break
            remaining = None if deadline is None else max(1e-9, deadline - time.monotonic())
            menu = render_options(registry)
            with picking():
                last_reply = str(runtime.exec(
                    content=[{"type": "text", "text": (
                        f"Previous reply:\n{last_reply[:500]}\n\n"
                        f"Problem: {e.message}\n\n"
                        f"Options:\n{menu}\n\n"
                        "Your previous reply failed to parse or validate. Re-pick an "
                        "option from the list above, fixing the problem described. "
                        "Reply with valid JSON in the format shown in that option's "
                        "Call: example line — JSON only, no prose."
                    )}],
                    tools=[],
                    timeout_s=remaining,
                    on_retry=on_retry,
                ))

    raise DecisionError(
        f"decision failed after {max_retries + 1} attempt(s). "
        f"Last error ({last_error.kind}): {last_error.message}. "
        f"Last reply head: {last_reply[:200]!r}"
    )


# ===========================================================================
# Decision preparation / resolution — shared by ``decision.make`` and
# ``Runtime.exec(choices=...)``.
# ===========================================================================


# Appended to an ``exec(choices=...)`` prompt: the model does its work
# first, then must finish with a single JSON pick from the menu.
DECISION_FINISH_INSTRUCTION = (
    "\n\nDo whatever work you need to first. When you are finished, the "
    "LAST thing in your reply must be a single JSON object picking exactly "
    "one option from the menu below — in the format shown on that option's "
    "``Call:`` line. Options:\n\n"
)


def _resolve_runtime(runtime):
    """Return ``runtime`` or the ambient one of the enclosing function."""
    if runtime is None:
        from openprogram.runtime.agent.scopes.state import _current_runtime
        runtime = _current_runtime.get(None)
    if runtime is None:
        raise RuntimeError(
            "no runtime available — call this inside an Agent method, "
            "or pass runtime= explicitly."
        )
    return runtime


def _normalize_options(options):
    """Split a dict/list of options into (menu, value_table).

    ``menu`` is what ``render_options`` / ``parse_args`` consume — a
    registry dict for dict input, a list for list input. ``value_table``
    maps a value-option name to the value it resolves to.
    """
    values: dict[str, Any] = {}

    if isinstance(options, dict):
        # Dict input: the key is the authoritative option name. A handler
        # can be:
        #   callable                     → function option
        #   (callable, "desc")           → function option + description
        #   ("desc", schema_dict)        → schema option: the model fills
        #                                  the schema, the filled struct
        #                                  is returned
        #   (value, "desc")              → value option + description
        #   any other non-callable       → value option (the value itself)
        registry: dict = {}
        for name, handler in options.items():
            if name in registry:
                raise ValueError(f"Duplicate option name {name!r}")

            if isinstance(handler, tuple) and len(handler) == 2:
                first, second = handler
                if isinstance(second, dict) and not callable(first):
                    # ("description", schema) — a schema option.
                    _, entry = _normalize_option((name, first, second))
                    registry[name] = entry
                    continue
                handler, desc = first, second
            else:
                desc = ""

            if callable(handler):
                _, entry = _callable_entry(handler, override_desc=desc or None)
            else:
                _, entry = _normalize_option((name, desc) if desc else name)
                values[name] = handler
            registry[name] = entry
        return registry, values

    if not isinstance(options, (list, tuple)):
        raise TypeError(
            f"options must be a dict or list, got {type(options).__name__}"
        )

    menu: list = []
    for item in options:
        menu.append(item)
        if isinstance(item, str):
            values[item] = item
        elif isinstance(item, tuple) and item and isinstance(item[0], str):
            values[item[0]] = item[0]
    return menu, values


def resolve_decision(
    reply: str,
    menu,
    value_table: dict,
    runtime,
    *,
    context: dict | None = None,
    max_retries: int = 1,
    timeout_s: float | None = None,
    on_retry=None,
) -> Any:
    """Parse an LLM ``reply`` against a prepared menu and resolve the pick.

    ``menu`` / ``value_table`` come from ``_normalize_options``.
    A function option is run and its return value handed back; a value
    option's value is returned as-is. A value option that declared a
    schema returns ``{"decision": name, **llm_supplied_fields}``.

    ``timeout_s`` / ``on_retry`` forward to inner re-pick ``exec()``
    calls inside :func:`parse_args` so the caller's wall-clock budget
    and retry-observability hook cover the resolution phase too.
    """
    chosen, args = parse_args(
        reply, menu, runtime, context=context, max_retries=max_retries,
        timeout_s=timeout_s, on_retry=on_retry,
    )
    if isinstance(chosen, str):
        if args:
            return {"decision": chosen, **args}
        return value_table.get(chosen, chosen)
    return chosen(**args)


# ===========================================================================
# Public entry: make
# ===========================================================================


def make(
    prompt: str,
    options,
    *,
    runtime=None,
    context: dict | None = None,
    max_retries: int = 1,
) -> Any:
    """Let the LLM pick the next step from a set of options — no work first.

    The next-step decision primitive of the Agent method API:
    it hands the model a set of options and resolves the pick into the
    next step's result — a picked function is run and its return value
    handed back, a picked value is returned as-is. The calling
    ``Agent method`` writes no ``if``; the decision itself is the
    branch.

        class Router(Agent):
            def route_message(self, msg: str) -> str:
                return decision.make("Pick how to handle this message.", {
                    "analyze": analyze_sentiment,
                    "done": "CONVERSATION_OVER",
                })

    ``decision.make`` is the *pure-decision* shorthand: the model picks straight
    away. When the model should **do work first** (call tools, reason)
    and only *finish* with a pick, use ``agent(prompt, choices=...)``
    instead — same options, same resolution, but a full turn before the
    decision.

    Args:
        prompt:   Instruction text; the rendered menu is appended.
        options:  A dict ``{name: handler}`` (handler is a callable or
                  any value; ``{name: (value, "desc")}`` to add a
                  description) or a list of callables / option tuples.
        runtime:  Runtime for the model call. Defaults to the ambient
                  runtime of the enclosing ``Agent method``; with none,
                  ``make`` opens one for the call.
        context:  Optional dict for filling ``source="context"`` params
                  of function options.
        max_retries: LLM re-pick attempts on a parse/validate failure.

    Returns:
        The resolved next step — a function option's return value, or a
        value option's value.
    """
    if runtime is None:
        from openprogram.runtime.agent.scopes.state import _current_runtime
        if _current_runtime.get(None) is None:
            from openprogram.runtime.agent.scopes.runtime import runtime_scope
            with runtime_scope() as owned:
                return make(prompt, options, runtime=owned, context=context,
                            max_retries=max_retries)
    runtime = _resolve_runtime(runtime)
    menu, value_table = _normalize_options(options)
    from openprogram.models.providers.http_transport import deadline as _dl
    remain = _dl.remaining()
    timeout_s = None if remain is None else (remain if remain > 0 else 1e-9)
    import time
    started = time.monotonic()
    with picking():
        reply = runtime.exec(content=[
            {"type": "text", "text": f"{prompt}\n\n{render_options(menu)}"},
        ], tools=[], timeout_s=timeout_s)
    next_timeout = (
        None if timeout_s is None
        else max(1e-9, timeout_s - (time.monotonic() - started))
    )
    return resolve_decision(
        reply, menu, value_table, runtime,
        context=context, max_retries=max_retries,
        timeout_s=next_timeout,
    )
