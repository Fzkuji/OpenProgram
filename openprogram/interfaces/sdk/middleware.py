"""Client middleware and structured-output helpers.

Middlewares intercept turn commands, streaming events, tool calls, results,
and errors with either synchronous or ``async`` hooks.
"""
from __future__ import annotations

import asyncio
import copy
import json
import re
from typing import Any, Sequence

from openprogram.interfaces.sdk import events as ev
from openprogram.models.providers.streams.json_parse import parse_partial_json
from openprogram.models.providers.structured_output import repair_json_candidate


async def _maybe_await(value: Any) -> Any:
    if asyncio.iscoroutine(value) or isinstance(value, asyncio.Future):
        return await value
    return value


class _Drop:
    def __repr__(self) -> str:
        return "SDKMiddleware.DROP"


class SDKMiddleware:
    """Base middleware: hooks around a turn's command, events, result and error.

    Subclasses override any subset of hooks; methods may be sync or ``async``.
    A hook that returns nothing changes nothing; ``on_event`` returns
    :attr:`DROP` to keep an event from the caller.
    """

    #: What ``on_event`` returns to drop the event.
    DROP: Any = _Drop()

    def on_turn_start(self, session_id: str, command: dict[str, Any]) -> Any:
        """Called before a ``chat`` command is sent; may return a modified command dict."""
        return command

    def on_event(self, event: ev.Event) -> Any:
        """Called for each event; return a replacement event, :attr:`DROP`, or nothing to keep it."""
        return event

    def on_tool_call(self, call: ev.ToolCall) -> Any:
        """Called when a :class:`ToolCall` event is observed."""
        return None

    def on_tool_result(self, result: ev.ToolResult) -> Any:
        """Called when a :class:`ToolResult` event is observed."""
        return None

    def on_turn_end(self, result: ev.TurnResult) -> Any:
        """Called when a turn succeeds or cancels; may return a modified :class:`TurnResult`."""
        return result

    def on_error(self, error: BaseException) -> Any:
        """Called when a turn terminates with an exception."""
        return None


class MiddlewareChain:
    """Ordered pipeline running multiple :class:`SDKMiddleware` instances."""

    def __init__(self, middlewares: Sequence[SDKMiddleware] = ()) -> None:
        self._middlewares = tuple(middlewares)

    def __bool__(self) -> bool:
        return bool(self._middlewares)

    async def run_turn_start(self, session_id: str, command: dict[str, Any]) -> dict[str, Any]:
        current = dict(command)
        for mw in self._middlewares:
            updated = await _maybe_await(mw.on_turn_start(session_id, current))
            if isinstance(updated, dict):
                current = updated
        return current

    async def run_event(self, event: ev.Event) -> ev.Event | None:
        current: ev.Event | None = event
        for mw in self._middlewares:
            if current is None:
                return None
            if isinstance(current, ev.ToolCall):
                await _maybe_await(mw.on_tool_call(current))
            elif isinstance(current, ev.ToolResult):
                await _maybe_await(mw.on_tool_result(current))
            result = await _maybe_await(mw.on_event(current))
            if result is SDKMiddleware.DROP:
                return None
            if isinstance(result, ev.Event):
                current = result
        return current

    async def run_turn_end(self, result: ev.TurnResult) -> ev.TurnResult:
        current = result
        for mw in self._middlewares:
            updated = await _maybe_await(mw.on_turn_end(current))
            if isinstance(updated, ev.TurnResult):
                current = updated
        return current

    async def run_error(self, error: BaseException) -> None:
        for mw in self._middlewares:
            await _maybe_await(mw.on_error(error))


def response_format_payload(response_format: Any) -> tuple[Any, type | None]:
    """A ``response_format`` as the Worker takes it, and its Pydantic model class if it is one.

    It takes what a local call's ``response_format=`` takes; a model class
    goes as its JSON Schema, and the reply comes back as an instance.
    Returns ``(wire_payload, model_class)``.
    """
    from openprogram.models.providers.structured_output import model_output, output_model

    model = output_model(response_format)
    if model is None:
        return response_format, None
    output = model_output(model)
    return {"type": "json_schema", "name": output.name, "schema": output.schema}, model


def parse_structured_output(model_cls: type | None, structured_output: Any, text: str) -> Any:
    """Validate structured output against a Pydantic model class when provided."""
    if model_cls is None:
        return None
    if structured_output is not None:
        if isinstance(structured_output, model_cls):
            return structured_output
        if hasattr(model_cls, "model_validate"):
            return model_cls.model_validate(structured_output)
        return model_cls(**structured_output) if isinstance(structured_output, dict) else None
    raw = (text or "").strip()
    if not raw:
        return None
    if hasattr(model_cls, "model_validate_json"):
        try:
            return model_cls.model_validate_json(raw)
        except Exception:
            return None
    try:
        loaded = json.loads(raw)
    except ValueError:
        return None
    return model_cls(**loaded) if isinstance(loaded, dict) else None


def _strip_json_fences(raw: str) -> str:
    trimmed = raw.strip()
    if trimmed.startswith(("{", "[")):
        return trimmed
    if "```" in trimmed:
        m_closed = re.search(r"```(?:[A-Za-z0-9_-]*)\s*(.*?)```", trimmed, re.DOTALL)
        if m_closed is not None:
            return m_closed.group(1).strip()
        m_open = re.search(r"```(?:[A-Za-z0-9_-]*)\s*(.*)$", trimmed, re.DOTALL)
        if m_open is not None:
            return m_open.group(1).strip()
    return trimmed


class PartialObjectStreamParser:
    """Progressive partial-JSON parser yielding de-duplicated snapshots across stream deltas."""

    def __init__(self) -> None:
        self._chunks: list[str] = []
        self.last_emitted: dict[str, Any] | None = None

    @property
    def raw_text(self) -> str:
        return "".join(self._chunks)

    def feed(self, delta: str) -> dict[str, Any] | None:
        if not delta:
            return None
        self._chunks.append(delta)
        cleaned = _strip_json_fences(self.raw_text)
        parsed = parse_partial_json(cleaned)
        if isinstance(parsed, dict) and parsed != self.last_emitted:
            self.last_emitted = copy.deepcopy(parsed)
            return copy.deepcopy(parsed)
        return None

    def finalize(self, model_cls: type | None = None, *, structured_output: Any = None) -> Any:
        cleaned = _strip_json_fences(self.raw_text)
        validated = parse_structured_output(model_cls, structured_output, cleaned)
        if validated is not None:
            return validated
        if model_cls is not None and cleaned:
            repaired = repair_json_candidate(cleaned)
            return parse_structured_output(model_cls, None, repaired)
        if structured_output is not None:
            return structured_output
        parsed = parse_partial_json(cleaned)
        if parsed is None and cleaned:
            repaired = repair_json_candidate(cleaned)
            try:
                loaded = json.loads(repaired)
                parsed = loaded if isinstance(loaded, dict) else None
            except ValueError:
                parsed = None
        return parsed


__all__ = [
    "MiddlewareChain",
    "PartialObjectStreamParser",
    "SDKMiddleware",
    "response_format_payload",
    "parse_structured_output",
]
