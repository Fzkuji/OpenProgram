"""Turns the event layer and the usage ledger into spans and metrics.

Nothing in the agent loop calls OpenTelemetry. The recorder subscribes to
the events the runtime already emits and to the usage hook every model call
already fires, and builds one trace per turn from them:

    invoke_agent openprogram          turn.start … turn.end | turn.failed
    ├── chat <model>                  model.response_started … completed,
    │                                 tokens and cost from the usage hook
    └── execute_tool <tool>           tool.before … tool.after, or the time a
                                      read ran that started before its turn

Span and attribute names follow the OpenTelemetry GenAI semantic
conventions (``gen_ai.*``); what they have no name for is ``openprogram.*``.
A model call outside any turn (a title, a compaction, a memory write) is a
span of its own, under the session's open turn when there is one.

Content stays out: a prompt is its length and a tool call its name, outcome,
duration and result length, unless ``log_user_prompts`` or
``log_tool_details`` is on. Content that goes out first loses every secret
shape ``state.secret_removal`` knows and is cut at 64 KiB.

Every handler is fail-open: an exception is logged at debug level and the
turn goes on. Open spans are bounded; the oldest is ended as ``abandoned``
when a turn never reports its end.
"""
from __future__ import annotations

import json
import logging
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable

from openprogram.operations.telemetry.metrics_export import ran_between
from openprogram.state.secrets.removal import remove_secret_values, remove_secrets
from openprogram.state.trace_context import current_trace_context

_log = logging.getLogger(__name__)

#: The longest content attribute; Codex caps exported response text the same way.
CONTENT_LIMIT = 64 * 1024
#: Open turns, model calls or tool calls kept at once before the oldest is ended.
MAX_OPEN = 512

EVENT_TYPES = frozenset({
    "session.start",
    "chat.before_send",
    "user.prompt_submitted",
    "turn.start",
    "turn.end",
    "turn.failed",
    "model.response_started",
    "model.response_completed",
    "tool.before",
    "tool.after",
})

#: Call kinds the agent loop's own model requests carry; any other call (a
#: title, a compaction, a model asked from inside a tool) is a span of its own.
_LOOP_CALL_KINDS = frozenset({"chat", "exec", "subagent", "direct"})

_TOKEN_TYPES = (
    ("input", "input_tokens"),
    ("output", "output_tokens"),
    ("cache_read", "cache_read_tokens"),
    ("cache_write", "cache_write_tokens"),
)


def content(value: Any) -> str:
    """``value`` as text that may leave the computer: secrets removed, capped."""
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(remove_secret_values(value), ensure_ascii=False, default=str)
    text = remove_secrets(remove_secret_values(text))
    if len(text) > CONTENT_LIMIT:
        text = text[:CONTENT_LIMIT] + "…[truncated]"
    return text


def _ns(ts: float) -> int:
    return int(ts * 1_000_000_000)


@dataclass
class _Totals:
    tokens: dict[str, int] = field(default_factory=lambda: {name: 0 for name, _ in _TOKEN_TYPES})
    cost: float = 0.0
    calls: int = 0

    def add(self, usage) -> None:
        for name, attr in _TOKEN_TYPES:
            self.tokens[name] += int(getattr(usage, attr, 0) or 0)
        self.cost += float(getattr(usage, "cost_total", 0.0) or 0.0)
        self.calls += 1

    def attributes(self) -> dict:
        return {
            "gen_ai.usage.input_tokens": self.tokens["input"],
            "gen_ai.usage.output_tokens": self.tokens["output"],
            "gen_ai.usage.cache_read.input_tokens": self.tokens["cache_read"],
            "gen_ai.usage.cache_creation.input_tokens": self.tokens["cache_write"],
            "openprogram.cost.usd": round(self.cost, 8),
        }


@dataclass
class _Turn:
    span: Any
    session: str | None
    ts: float
    usage: _Totals = field(default_factory=_Totals)
    tool_calls: int = 0


@dataclass
class _Open:
    span: Any
    turn: str | None
    session: str | None
    ts: float
    name: str = ""
    usage: _Totals = field(default_factory=_Totals)
    #: Makes the span from its start time, for a span whose start is known only at its end.
    begin: Callable[[float], Any] | None = None


class _Metrics:
    def __init__(self, meter) -> None:
        self.session_count = meter.create_counter(
            "openprogram.session.count", unit="{session}", description="Sessions started")
        self.turn_count = meter.create_counter(
            "openprogram.turn.count", unit="{turn}", description="Turns finished, by outcome")
        self.turn_duration = meter.create_histogram(
            "openprogram.turn.duration", unit="ms", description="Turn duration")
        self.token_usage = meter.create_counter(
            "openprogram.token.usage", unit="{token}",
            description="Tokens used, by type (input, output, cache_read, cache_write)")
        self.cost_usage = meter.create_counter(
            "openprogram.cost.usage", unit="USD", description="Model cost in US dollars")
        self.model_requests = meter.create_counter(
            "openprogram.model.request.count", unit="{request}", description="Model requests recorded")
        self.tool_calls = meter.create_counter(
            "openprogram.tool.call.count", unit="{call}", description="Tool calls, by tool and outcome")
        self.tool_duration = meter.create_histogram(
            "openprogram.tool.call.duration", unit="ms", description="Tool call duration")


def _current_turn_id() -> str | None:
    try:
        from openprogram.state.store import _current_turn_id as turn_var
        return turn_var.get()
    except Exception:
        return None


class TelemetryRecorder:
    """Spans and metrics from events. ``tracer`` or ``meter`` may be None."""

    def __init__(self, tracer, meter, *, log_user_prompts: bool = False,
                 log_tool_details: bool = False) -> None:
        if tracer is not None and not getattr(tracer, "_is_otlp_json", False):
            try:
                from opentelemetry import trace
                from opentelemetry.trace import Status, StatusCode

                self._trace = trace
                self._error = lambda description: Status(StatusCode.ERROR, description)
            except ImportError:
                self._trace = None
                self._error = lambda description: description
        else:
            self._trace = None
            self._error = lambda description: description
        self._tracer = tracer
        self._metrics = _Metrics(meter) if meter is not None else None
        self._log_prompts = log_user_prompts
        self._log_tools = log_tool_details
        self._lock = threading.RLock()
        self._turns: OrderedDict[str, _Turn] = OrderedDict()
        self._requests: OrderedDict[str, _Open] = OrderedDict()
        self._tools: OrderedDict[str, _Open] = OrderedDict()
        self._prompts: OrderedDict[str, dict] = OrderedDict()

    # wiring

    def attach(self, bus) -> Callable[[], None]:
        """Subscribe to ``bus``; returns the unsubscribe. Usage arrives through :meth:`on_usage`."""
        return bus.subscribe(self.on_event, types=set(EVENT_TYPES), passive=True)

    def on_event(self, event) -> None:
        handler = getattr(self, "_on_" + event.type.replace(".", "_"), None)
        if handler is None:
            return
        try:
            with self._lock:
                handler(event)
        except Exception:
            # Telemetry never breaks the code path that emitted the event.
            _log.debug("telemetry for %s skipped", event.type, exc_info=True)

    def on_usage(self, usage) -> None:
        try:
            with self._lock:
                self._record_usage(usage)
        except Exception:
            _log.debug("telemetry for a usage event skipped", exc_info=True)

    def end_all(self, ts: float) -> None:
        """End every open span as ``abandoned`` (the worker is stopping)."""
        with self._lock:
            for table in (self._tools, self._requests):
                while table:
                    _, item = table.popitem(last=False)
                    self._abandon(item, ts)
            while self._turns:
                _, turn = self._turns.popitem(last=False)
                self._abandon(turn, ts)

    # helpers

    def _span(self, name: str, ts: float, attributes: dict, parent=None):
        begin = self._span_from(name, attributes, parent)
        return begin(ts) if begin is not None else None

    def _span_from(self, name: str, attributes: dict, parent=None) -> Callable[[float], Any] | None:
        """What opens this span once its start time is known, under the trace current now."""
        if self._tracer is None:
            return None
        attrs = dict(attributes)
        ctx = current_trace_context()
        if "trace_id" in ctx and "openprogram.trace_id" not in attrs:
            attrs["openprogram.trace_id"] = ctx["trace_id"]
        if "span_id" in ctx and "openprogram.span_id" not in attrs:
            attrs["openprogram.span_id"] = ctx["span_id"]
        if "tenant_id" in ctx and "openprogram.tenant_id" not in attrs:
            attrs["openprogram.tenant_id"] = ctx["tenant_id"]
        if "workspace_id" in ctx and "openprogram.workspace_id" not in attrs:
            attrs["openprogram.workspace_id"] = ctx["workspace_id"]
        context = self._trace.set_span_in_context(parent) if (parent is not None and self._trace is not None) else parent
        return lambda ts: self._tracer.start_span(name, context=context, start_time=_ns(ts), attributes=attrs)

    @staticmethod
    def _abandon(item: _Open | _Turn, ts: float) -> None:
        span = item.span
        if span is None and isinstance(item, _Open) and item.begin is not None:
            span = item.begin(item.ts)
        if span is not None:
            span.set_attribute("openprogram.outcome", "abandoned")
            span.end(end_time=_ns(ts))

    @staticmethod
    def _put(table: OrderedDict, key: str, item, ts: float) -> None:
        table[key] = item
        while len(table) > MAX_OPEN:
            _, oldest = table.popitem(last=False)
            TelemetryRecorder._abandon(oldest, ts)

    def _turn_key(self, turn: str | None, session: str | None) -> str | None:
        if turn and turn in self._turns:
            return turn
        if session:
            for key in reversed(self._turns):
                if self._turns[key].session == session:
                    return key
        return None

    def _parent_turn(self, event) -> str | None:
        meta = event.metadata or {}
        return self._turn_key(meta.get("turn"), meta.get("session") or event.payload.get("session_id"))

    # sessions and prompts

    def _on_session_start(self, event) -> None:
        if self._metrics is not None:
            self._metrics.session_count.add(1)

    def _prompt(self, msg_id) -> dict:
        entry = self._prompts.pop(str(msg_id), None) or {}
        self._prompts[str(msg_id)] = entry
        while len(self._prompts) > MAX_OPEN:
            self._prompts.popitem(last=False)
        return entry

    def _on_user_prompt_submitted(self, event) -> None:
        if event.payload.get("msg_id"):
            self._prompt(event.payload["msg_id"])["length"] = int(event.payload.get("chars") or 0)

    def _on_chat_before_send(self, event) -> None:
        msg_id, text = event.payload.get("msg_id"), event.payload.get("text")
        if not msg_id or not isinstance(text, str):
            return
        entry = self._prompt(msg_id)
        entry.setdefault("length", len(text))
        if self._log_prompts:
            entry["text"] = content(text)

    # turns

    def _on_turn_start(self, event) -> None:
        payload = event.payload
        key = payload.get("assistant_msg_id")
        if not key or key in self._turns:
            return  # a resumed turn keeps the span it started with
        session = payload.get("session_id") or (event.metadata or {}).get("session")
        ctx = current_trace_context()
        trace_id = str(payload.get("trace_id") or ctx.get("trace_id") or key)
        attributes = {
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": "openprogram",
            "gen_ai.conversation.id": session or "",
            "openprogram.session.id": session or "",
            "openprogram.turn.id": key,
            "openprogram.trace_id": trace_id,
        }
        prompt = self._prompts.pop(str(payload.get("user_msg_id")), None) or {}
        if "length" in prompt:
            attributes["openprogram.user_prompt.length"] = prompt["length"]
        if self._log_prompts and "text" in prompt:
            attributes["openprogram.user_prompt"] = prompt["text"]
        span = self._span("invoke_agent openprogram", event.ts, attributes)
        self._put(self._turns, key, _Turn(span=span, session=session, ts=event.ts), event.ts)

    def _finish_turn(self, event, outcome: str, error_type: str | None = None) -> None:
        key = event.payload.get("assistant_msg_id")
        turn = self._turns.pop(key, None) if key else None
        if turn is None:
            return
        for table in (self._tools, self._requests):
            for child_key in [k for k, item in table.items() if item.turn == key]:
                self._abandon(table.pop(child_key), event.ts)
        if turn.span is not None:
            turn.span.set_attributes({
                **turn.usage.attributes(),
                "openprogram.model.calls": turn.usage.calls,
                "openprogram.tool.calls": turn.tool_calls,
                "openprogram.outcome": outcome,
            })
            if error_type:
                turn.span.set_attribute("error.type", error_type)
                turn.span.set_status(self._error(error_type))
            turn.span.end(end_time=_ns(event.ts))
        if self._metrics is not None:
            duration_ms = max(0.0, (event.ts - turn.ts) * 1000)
            self._metrics.turn_count.add(1, {"outcome": outcome})
            self._metrics.turn_duration.record(duration_ms, {"outcome": outcome})

    def _on_turn_end(self, event) -> None:
        self._finish_turn(event, "completed")

    def _on_turn_failed(self, event) -> None:
        self._finish_turn(event, "failed", str(event.payload.get("error_type") or "error"))

    # model calls

    def _on_model_response_started(self, event) -> None:
        request_id = event.payload.get("request_id")
        if not request_id:
            return
        turn_key = self._parent_turn(event)
        parent = self._turns[turn_key].span if turn_key else None
        span = self._span("chat", event.ts, {
            "gen_ai.operation.name": "chat",
            "openprogram.request.id": request_id,
        }, parent)
        self._put(self._requests, request_id, _Open(
            span=span, turn=turn_key, session=(event.metadata or {}).get("session"),
            ts=event.ts), event.ts)

    def _on_model_response_completed(self, event) -> None:
        request_id = str(event.payload.get("request_id") or "")
        request = self._requests.pop(request_id, None)
        if request is None:
            return
        status = str(event.payload.get("status") or "ok")
        is_failed = status == "failed" or (
            event.payload.get("is_error") and status not in ("cancelled", "incomplete")
        )
        if request.span is not None:
            request.span.set_attribute("openprogram.outcome", status)
            if is_failed:
                request.span.set_attribute("error.type", status or "error")
                request.span.set_status(self._error(status or "error"))
            request.span.end(end_time=_ns(event.ts))

    def _usage_attributes(self, usage, totals: _Totals) -> dict:
        attributes = {
            **totals.attributes(),
            "gen_ai.provider.name": usage.provider or "",
            "gen_ai.request.model": usage.model_id or "",
            "openprogram.call_kind": usage.call_kind or "",
            "openprogram.cost.source": usage.cost_source or "",
            "openprogram.tokens_known": bool(usage.tokens_known),
            "openprogram.request.attempts": totals.calls,
        }
        if usage.first_token_ms is not None:
            attributes["openprogram.first_token_ms"] = int(usage.first_token_ms)
        return attributes

    def _record_usage(self, usage) -> None:
        ts = float(usage.ts or 0.0)
        session = usage.session_id
        turn_id = _current_turn_id()
        request = None
        candidates = reversed(self._requests.values()) if usage.call_kind in _LOOP_CALL_KINDS else ()
        for item in candidates:
            if (turn_id and item.turn == turn_id) or (session and item.session == session):
                request = item
                break
        turn_key = request.turn if request is not None else self._turn_key(turn_id, session)
        if turn_key and turn_key in self._turns:
            self._turns[turn_key].usage.add(usage)

        if request is not None:
            request.usage.add(usage)
            if request.span is not None:
                request.span.set_attributes(self._usage_attributes(usage, request.usage))
                if usage.model_id:
                    request.span.update_name(f"chat {usage.model_id}")
        elif request is None:
            # A call outside the agent loop: a span of its own.
            totals = _Totals()
            totals.add(usage)
            parent_turn = self._turns.get(turn_key) if turn_key else None
            parent = parent_turn.span if parent_turn is not None else None
            span_name = f"chat {usage.model_id}" if usage.model_id else "chat"
            span = self._span(span_name, ts, {
                "gen_ai.operation.name": "chat",
                **self._usage_attributes(usage, totals),
            }, parent)
            if span is not None:
                span.end(end_time=_ns(ts))

        if self._metrics is not None:
            labels = {
                "model": usage.model_id or "",
                "provider": usage.provider or "",
                "call_kind": usage.call_kind or "",
            }
            self._metrics.model_requests.add(1, labels)
            for name, attr in _TOKEN_TYPES:
                value = int(getattr(usage, attr, 0) or 0)
                if value:
                    self._metrics.token_usage.add(value, {**labels, "type": name})
            if usage.cost_total:
                self._metrics.cost_usage.add(float(usage.cost_total), labels)

    # tool calls

    def _on_tool_before(self, event) -> None:
        call_id = str(event.payload.get("tool_call_id") or "")
        name = str(event.payload.get("tool") or "")
        if not call_id or call_id in self._tools:
            return
        turn_key = self._parent_turn(event)
        attributes = {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": name,
            "gen_ai.tool.call.id": call_id,
        }
        if self._log_tools and "args" in event.payload:
            attributes["openprogram.tool.arguments"] = content(event.payload.get("args"))
        parent = self._turns[turn_key].span if turn_key else None
        self._put(self._tools, call_id, _Open(
            span=None, begin=self._span_from(f"execute_tool {name}", attributes, parent),
            turn=turn_key, session=(event.metadata or {}).get("session"),
            ts=event.ts, name=name), event.ts)

    def _on_tool_after(self, event) -> None:
        call_id = str(event.payload.get("tool_call_id") or "")
        tool = self._tools.pop(call_id, None)
        name = str(event.payload.get("tool") or (tool.name if tool else ""))
        is_error = bool(event.payload.get("is_error"))
        outcome = "error" if is_error else "ok"
        began, ended = ran_between(event.payload, tool.ts if tool is not None else event.ts, event.ts)
        if tool is not None:
            if tool.turn and tool.turn in self._turns:
                self._turns[tool.turn].tool_calls += 1
            if tool.begin is not None:
                span = tool.begin(began)
                result = event.payload.get("result_text")
                span.set_attributes({
                    "openprogram.outcome": outcome,
                    "openprogram.tool.result.length": len(result) if isinstance(result, str) else 0,
                })
                if self._log_tools and isinstance(result, str):
                    span.set_attribute("openprogram.tool.result", content(result))
                if is_error:
                    span.set_attribute("error.type", "tool_error")
                    span.set_status(self._error("tool_error"))
                span.end(end_time=_ns(ended))
        if self._metrics is not None:
            labels = {"tool": name, "outcome": outcome}
            self._metrics.tool_calls.add(1, labels)
            if tool is not None:
                self._metrics.tool_duration.record(max(0.0, (ended - began) * 1000), labels)
