"""What a command of an :class:`~openprogram.interfaces.app.App` takes, how its
arguments are checked, and how it runs.

The command line, :meth:`App.call`, :meth:`App.acall` and the MCP server all
go through :meth:`CommandEntry.validate` and :meth:`CommandEntry.invoke` /
:meth:`CommandEntry.ainvoke`, so a command accepts the same arguments and
behaves the same whichever way it is called.
"""
from __future__ import annotations

import asyncio
import contextvars
from dataclasses import dataclass, field
import enum
import inspect
import re
import threading
from types import MappingProxyType
from typing import Any, Callable, Mapping

from openprogram.host.cancellation import _current_cancel
from openprogram.host.errors import OpenProgramError
from openprogram.runtime.agent.tool_schema import (
    _CALLABLE_EXCLUDED_PARAMS,
    _TOOL_NAME_RE,
    _is_data_type,
    _python_type_to_json_schema,
    _resolved_annotations,
    _strip_optional,
    callable_to_tool_spec,
    cancel_parameter,
)

_RESERVED_SUBCOMMANDS = frozenset({"schema", "serve-mcp"})
#: Flags each command's own parser defines (``--json``, ``-h``/``--help``):
#: a parameter of the same name could not be given on the command line.
_RESERVED_PARAMETERS = frozenset({"json", "help"})
_SENTENCE_END_RE = re.compile(r"[.!?。！？](?=\s|$)")


def _first_sentence(text: str) -> str:
    cleaned = " ".join((text or "").split()).strip()
    if not cleaned:
        return ""
    match = _SENTENCE_END_RE.search(cleaned)
    return cleaned[: match.end()].strip() if match else cleaned


class CommandArgumentError(OpenProgramError, TypeError):
    """Arguments a command cannot take: an unknown or missing one, or a value
    its parameter's type does not allow.

    :meth:`App.call` and :meth:`App.acall` raise it, the command line prints
    it and exits with status 2, and the MCP server returns it as an error
    result. ``message`` is the reason without the command's name.
    """

    def __init__(self, command: str, message: str) -> None:
        self.command = command
        self.message = message
        super().__init__(f"{command}: {message}")


@dataclass(frozen=True)
class CommandEntry:
    """Registered command metadata, schema, and callable.

    ``cancel_param`` names the parameter that receives the cancel event (a
    ``threading.Event``), ``None`` when the function takes none.
    ``output_schema`` is the JSON Schema of an object the function's return
    annotation promises (sent to MCP clients as ``outputSchema``).
    ``extra_meta`` is merged into the tool's MCP ``_meta``.
    """

    name: str
    fn: Callable[..., Any]
    description: str
    input_schema: dict[str, Any]
    search_hint: str
    always_load: bool = False
    render: Callable[[Any], str] | None = None
    cancel_param: str | None = None
    output_schema: dict[str, Any] | None = None
    extra_meta: Mapping[str, Any] = field(default_factory=dict)
    enum_params: Mapping[str, type[enum.Enum]] = field(default_factory=dict)

    def meta(self) -> dict[str, Any]:
        """The tool's MCP ``_meta``: ``extra_meta``, then the tool-search hints
        Claude's clients read (``anthropic/searchHint``, ``anthropic/alwaysLoad``)."""
        meta: dict[str, Any] = dict(self.extra_meta)
        if self.search_hint:
            meta["anthropic/searchHint"] = self.search_hint
        if self.always_load:
            meta["anthropic/alwaysLoad"] = True
        return meta

    def schema_dict(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }
        if self.output_schema is not None:
            entry["outputSchema"] = self.output_schema
        meta = self.meta()
        if meta:
            entry["_meta"] = meta
        return entry

    def validate(self, arguments: Mapping[str, Any] | None) -> dict[str, Any]:
        """Check ``arguments`` against the command's input schema and return
        the keyword arguments to call it with (an ``Enum`` parameter receives
        the member its value names). Raises :class:`CommandArgumentError`."""
        import jsonschema

        if arguments is not None and not isinstance(arguments, Mapping):
            raise CommandArgumentError(
                self.name, f"arguments must be a mapping, got {type(arguments).__name__}")
        kwargs = dict(arguments or {})
        if self.cancel_param is not None and self.cancel_param in kwargs:
            raise CommandArgumentError(
                self.name, f"{self.cancel_param!r} is the cancel event, which the App passes in")
        validator_cls = jsonschema.validators.validator_for(self.input_schema)
        errors = list(validator_cls(self.input_schema).iter_errors(kwargs))
        if errors:
            error = jsonschema.exceptions.best_match(errors)
            where = ".".join(str(part) for part in error.absolute_path)
            raise CommandArgumentError(self.name, f"{where}: {error.message}" if where else error.message)
        for param, enum_cls in self.enum_params.items():
            if kwargs.get(param) is not None and not isinstance(kwargs[param], enum_cls):
                kwargs[param] = enum_cls(kwargs[param])
        return kwargs

    def _with_cancel(self, kwargs: Mapping[str, Any], cancel_event: threading.Event) -> dict[str, Any]:
        call_kwargs = dict(kwargs)
        if self.cancel_param is not None:
            call_kwargs[self.cancel_param] = cancel_event
        return call_kwargs

    async def _await(self, call_kwargs: dict[str, Any], cancel_event: threading.Event) -> Any:
        token = _current_cancel.set(cancel_event)
        try:
            return await self.fn(**call_kwargs)
        finally:
            _current_cancel.reset(token)

    def _call_sync(self, call_kwargs: dict[str, Any], cancel_event: threading.Event) -> Any:
        token = _current_cancel.set(cancel_event)
        try:
            return self.fn(**call_kwargs)
        finally:
            _current_cancel.reset(token)

    def invoke(self, kwargs: Mapping[str, Any], cancel_event: threading.Event) -> Any:
        """Run the command and wait for its result, ``check_cancelled()`` bound
        to ``cancel_event``. An ``async`` command runs on its own event loop,
        in a helper thread when this thread already runs one."""
        call_kwargs = self._with_cancel(kwargs, cancel_event)
        if inspect.iscoroutinefunction(self.fn):
            return _run_blocking(lambda: self._await(call_kwargs, cancel_event))
        return self._call_sync(call_kwargs, cancel_event)

    async def ainvoke(self, kwargs: Mapping[str, Any], cancel_event: threading.Event) -> Any:
        """Run the command from async code: an ``async`` command is awaited, a
        plain one runs in a worker thread. Cancelling the caller sets
        ``cancel_event``, so a command that checks it stops."""
        import anyio

        call_kwargs = self._with_cancel(kwargs, cancel_event)
        try:
            if inspect.iscoroutinefunction(self.fn):
                return await self._await(call_kwargs, cancel_event)
            context = contextvars.copy_context()
            return await anyio.to_thread.run_sync(
                lambda: context.run(self._call_sync, call_kwargs, cancel_event),
                abandon_on_cancel=True,
            )
        except BaseException:
            cancel_event.set()
            raise


def _run_blocking(factory: Callable[[], Any]) -> Any:
    """Run the coroutine ``factory()`` returns to completion and return its result.

    ``asyncio.run`` cannot start inside a running event loop (Jupyter, an
    async test, a server), so there the coroutine runs on a new loop in a
    helper thread while this call waits, as any blocking call would.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())
    outcome: dict[str, Any] = {}
    context = contextvars.copy_context()

    def _target() -> None:
        try:
            outcome["value"] = context.run(lambda: asyncio.run(factory()))
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller's thread
            outcome["error"] = exc

    worker = threading.Thread(target=_target, name="openprogram-app-call", daemon=True)
    worker.start()
    worker.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


def _type_name(annotation: Any) -> str:
    if isinstance(annotation, str):
        return annotation
    return getattr(annotation, "__qualname__", None) or repr(annotation)


def build_entry(
    fn: Callable[..., Any],
    *,
    name: str | None = None,
    description: str | None = None,
    search_hint: str | None = None,
    always_load: bool = False,
    render: Callable[[Any], str] | None = None,
    meta: Mapping[str, Any] | None = None,
) -> CommandEntry:
    """Read a function's signature and docstring into a :class:`CommandEntry`.

    Everything that would only fail when the command runs fails here instead:
    a parameter whose type no flag or MCP argument can carry, a parameter the
    command line could not take (``json``, ``help``), two parameters asking
    for the cancel event.
    """
    if render is not None and not callable(render):
        raise TypeError("render must be callable.")
    if meta is not None and not isinstance(meta, Mapping):
        raise TypeError("meta must be a mapping of _meta keys to JSON values.")
    spec = callable_to_tool_spec(fn, excluded_params=_CALLABLE_EXCLUDED_PARAMS)
    cmd_name = spec["name"] if name is None else name
    if not cmd_name or not _TOOL_NAME_RE.fullmatch(cmd_name):
        raise ValueError(
            "Command name must match [A-Za-z0-9_-]{1,64}, "
            f"got {cmd_name!r}"
        )
    if cmd_name in _RESERVED_SUBCOMMANDS:
        raise ValueError(f"Command name {cmd_name!r} is reserved.")
    try:
        cancel_param = cancel_parameter(fn)
    except TypeError as exc:
        raise TypeError(f"Command {cmd_name!r}: {exc}") from None

    annotations = _resolved_annotations(fn)
    properties = spec["parameters"].get("properties") or {}
    enum_params: dict[str, type[enum.Enum]] = {}
    for param in properties:
        if param in _RESERVED_PARAMETERS:
            raise ValueError(
                f"Command {cmd_name!r}: parameter {param!r} collides with the command line's "
                f"--{param} flag; rename it."
            )
        annotation = annotations.get(param, inspect.Parameter.empty)
        if annotation is inspect.Parameter.empty:
            continue
        if isinstance(annotation, str) and not _is_data_type(annotation):
            # Text that names nothing this module can see (a class local to a
            # function): nothing to judge by, so it is a free-form value.
            continue
        if not _is_data_type(annotation):
            raise TypeError(
                f"Command {cmd_name!r}: parameter {param!r} is annotated {_type_name(annotation)}, "
                "which no command-line flag or MCP argument can carry. Use str, int, float, "
                "bool, a list or dict of those, a Literal, an Enum, a TypedDict or Any."
            )
        inner = _strip_optional(annotation)
        if isinstance(inner, type) and issubclass(inner, enum.Enum):
            enum_params[param] = inner

    output_schema = None
    returns = _return_annotation(fn)
    if returns is not inspect.Parameter.empty and _is_data_type(returns):
        candidate = _python_type_to_json_schema(returns, preserve_null=True)
        if candidate.get("type") == "object":
            output_schema = candidate

    cmd_desc = spec["description"] if description is None else description.strip()
    hint = (
        " ".join(search_hint.split()).strip()
        if search_hint is not None
        else _first_sentence(cmd_desc)
    )
    return CommandEntry(
        name=cmd_name,
        fn=fn,
        description=cmd_desc,
        input_schema=spec["parameters"],
        search_hint=hint,
        always_load=bool(always_load),
        render=render,
        cancel_param=cancel_param,
        output_schema=output_schema,
        extra_meta=MappingProxyType(dict(meta or {})),
        enum_params=MappingProxyType(enum_params),
    )


def _return_annotation(fn: Callable[..., Any]) -> Any:
    """The return annotation, resolved when written as text; ``empty`` if none."""
    try:
        returns = inspect.signature(fn).return_annotation
    except (TypeError, ValueError):
        return inspect.Parameter.empty
    if isinstance(returns, str):
        from typing import get_type_hints

        try:
            return get_type_hints(fn).get("return", returns)
        except Exception:
            return returns
    return returns


__all__ = ["CommandArgumentError", "CommandEntry", "build_entry"]
