"""Commercial Python SDK v2 middleware & structured-output helpers.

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


class SDKMiddleware:
    """Base middleware for SDK v2 turn lifecycle instrumentation and shaping.

    Subclasses override any subset of hooks; methods may be sync or ``async``.
    """

    def on_turn_start(self, session_id: str, command: dict[str, Any]) -> Any:
        """Called before a ``chat`` command is sent; may return a modified command dict."""
        return command

    def on_event(self, event: ev.Event) -> Any:
        """Called for each emitted SDK event; return the event or ``None`` to filter it."""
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
            if result is None:
                # None explicitly suppresses the event only if the hook returned None
                # while overriding on_event; default returns current.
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


def normalize_response_format(response_format: Any) -> tuple[Any, type | None]:
    """Normalize a ``response_format`` dict or Pydantic ``BaseModel`` subclass.

    Returns ``(wire_payload, model_class)``.
    """
    if response_format is None:
        return None, None
    if isinstance(response_format, type) and hasattr(response_format, "model_json_schema"):
        schema = response_format.model_json_schema()
        payload = {
            "type": "json_schema",
            "name": response_format.__name__,
            "schema": schema,
        }
        return payload, response_format
    return response_format, None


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
    "normalize_response_format",
    "parse_structured_output",
]
