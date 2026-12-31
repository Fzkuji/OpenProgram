"""Numeric observations of owned Agent attempts for the Worker's local performance log.

The driver's context follows asyncio tasks and to_thread. The sender has a
different lifetime, so it keeps only a copy of a matching frame's identifiers.
No lookup by active session, fallback to the most recent request or I/O here.

An attempt ends with one ``turn_attempt`` line however many steps it had. It
adds up what the lines of its parts would have to be put together for: how
long the acknowledgement took, from there to the first request, from the first
content to the first frame, the time tools and compaction ran, the processor
time, and what the computer was doing meanwhile.
"""
from __future__ import annotations

import contextvars
import functools
import hashlib
import os
import threading
import time
from collections import Counter, OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterator, TypeVar

from openprogram.runtime import interface_link
from openprogram.state.trace_context import current_trace_context

_MAX_OPEN_TOOLS = 256
_MAX_ACKNOWLEDGED = 256
_R = TypeVar("_R")
RETRY_REASONS = frozenset({
    "rate_limit", "network_wait", "credential", "credential_wait", "transport",
    "overloaded", "timeout", "server_error", "structured_output", "other",
})
_current: contextvars.ContextVar[AttemptTiming | None] = contextvars.ContextVar("turn_timing", default=None)
_request: contextvars.ContextVar[ModelTiming | None] = contextvars.ContextVar("response_timing", default=None)


def digest(*parts: str) -> str:
    """Length-prefixed components distinguish the same message id across sessions."""
    value = hashlib.blake2s(digest_size=10)
    for part in parts:
        if not isinstance(part, str) or not part or len(part) > 4096:
            return ""
        data = part.encode("utf-8", "replace")
        value.update(len(data).to_bytes(4, "big"))
        value.update(data)
    return value.hexdigest()


def _elapsed(started: float) -> float:
    return _between(started, time.monotonic())


def _between(started: float, ended: float) -> float:
    return round(max(0.0, ended - started) * 1000, 3)


class _Busy:
    """How long at least one of several overlapping things ran."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._open = 0
        self._since = 0.0
        self._done = 0.0

    def start(self) -> None:
        with self._lock:
            if not self._open:
                self._since = time.monotonic()
            self._open += 1

    def end(self) -> None:
        with self._lock:
            self._open -= 1
            if not self._open:
                self._done += time.monotonic() - self._since

    def ms(self) -> float:
        """The time so far, what still runs included."""
        with self._lock:
            return round((self._done + (time.monotonic() - self._since if self._open else 0.0)) * 1000, 3)


# When the chat command of a turn arrived and when its acknowledgement was
# sent, kept from there to the start of the attempt's own thread.
_acknowledged: OrderedDict[str, tuple[float, float]] = OrderedDict()
_acknowledged_lock = threading.Lock()


def acknowledged(session_id: str, message_id: str, received: float) -> None:
    """The ``chat_ack`` of a command that arrived at ``received`` (``time.monotonic``) is sent."""
    turn = digest(session_id, message_id)
    if not turn:
        return
    with _acknowledged_lock:
        _acknowledged[turn] = received, time.monotonic()
        while len(_acknowledged) > _MAX_ACKNOWLEDGED:
            _acknowledged.popitem(last=False)


#: What happens between the acknowledgement of a message and its first request, in this order: the
#: attempt starts, the message is stored and its history read, the turn's context is bound, its profile,
#: tools, model and prompt are resolved, the history is assembled, and the request leaves.
#: Each part begins where the one before it ended.
_PREPARATION = ("start_ms", "message_ms", "bind_ms", "resolve_ms", "context_ms", "send_ms")


@dataclass
class AttemptTiming:
    ids: dict[str, str]
    sink: Callable[..., Any]
    started: float = field(default_factory=time.monotonic)
    status: str = "unknown"
    reason: str | None = None
    preparing: float | None = None
    finishing: float | None = None
    model: str = ""
    closed: bool = False
    #: The Worker's own loop runs the turn, so it sees every step and tool.
    native: bool = False
    steps: int = 0
    tools: int = 0
    acknowledged: float | None = None
    requested: float | None = None
    first_content: float | None = None
    first_frame: float | None = None
    reused: bool | None = None
    #: Processor seconds of the thread the reply loop runs in.
    turn_cpu: float = 0.0
    tool_time: _Busy = field(default_factory=_Busy)
    compaction_time: _Busy = field(default_factory=_Busy)
    preparation: dict[str, float] = field(default_factory=dict)
    prepared_at: float | None = None
    parts_over: int = 0

    def prepared(self, part: str, ended: float | None = None) -> None:
        """A part of the preparation is over. Told again, by a turn that a stop hook asked for, it does not count."""
        place = _PREPARATION.index(part)
        if place < self.parts_over:
            return
        ended = time.monotonic() if ended is None else ended
        self.preparation[part] = _between(self.started if self.prepared_at is None else self.prepared_at, ended)
        self.prepared_at, self.parts_over = ended, place + 1

    def network(self, net) -> None:
        """Where a request's time went (``safe_http.NetTiming``), told when its reply's headers are there."""
        request = _request.get()
        if request is None or self.reused is not None:
            return  # A tool's or a compaction's own request, or a later step's.
        self.reused = bool(net.reused)
        self.requested = max(request.started, time.monotonic() - (net.wait or 0.0) / 1000)
        self.prepared("send_ms", self.requested)

    def summary(self) -> dict[str, Any]:
        """What the parts of the attempt add up to; a part nothing told of is absent."""
        fields: dict[str, Any] = {"compaction_ms": self.compaction_time.ms(), **self.preparation}
        if self.native:
            fields.update(steps=self.steps, tools=self.tools, tool_ms=self.tool_time.ms())
        if self.reused is not None:
            fields["reused"] = self.reused
        if self.acknowledged is not None and self.requested is not None:
            fields["request_ms"] = _between(self.acknowledged, self.requested)
        if self.first_content is not None and self.first_frame is not None:
            fields["frame_ms"] = _between(self.first_content, self.first_frame)
        try:
            fields["load"] = round(os.getloadavg()[0], 2)
        except (AttributeError, OSError):
            pass  # Windows has none.
        return fields

    def record(self, kind: str, **fields: Any) -> None:
        if self.closed:
            return
        try:
            self.sink(kind, **self.ids, **fields)
        except Exception:
            return  # Neither a missing Worker nor a broken diagnostic may affect a turn.


@contextmanager
def observe_attempt(execution, attempt, user_message_id: str | None) -> Iterator[AttemptTiming | None]:
    """Use the driver's existing immutable owner snapshot, including its task run."""
    sink = getattr(interface_link.current(), "record_turn_performance", None)
    if sink is None:
        yield None
        return
    timing = AttemptTiming({
        "task": digest(execution.run_id),
        "turn": digest(execution.session_id, user_message_id or execution.execution_id),
        "execution": digest(execution.execution_id),
        "attempt": digest(attempt.attempt_id),
    }, sink)
    from openprogram.host.security.safe_http import observing_network

    with _acknowledged_lock:
        ack = _acknowledged.pop(timing.ids["turn"], None)
    fields: dict[str, Any] = {}
    if ack is not None:
        fields["ack_ms"] = _between(*ack)
        timing.acknowledged = timing.prepared_at = ack[1]
        timing.prepared("start_ms", timing.started)
    token = _current.set(timing)
    own, process = time.thread_time(), time.process_time()
    try:
        with observing_network(timing.network):
            yield timing
    finally:
        _current.reset(token)
        fields["cpu_ms"] = round((timing.turn_cpu + time.thread_time() - own) * 1000, 3)
        fields["process_cpu_ms"] = round((time.process_time() - process) * 1000, 3)
        fields.update(timing.summary())
        if attempt.generation == 1 and attempt.activated_at is not None:
            fields["queue_ms"] = round((attempt.activated_at - execution.created_at) * 1000, 3)
        if timing.finishing is not None:
            fields["finish_ms"] = _elapsed(timing.finishing)
        timing.record("turn_attempt", ms=_elapsed(timing.started), status=timing.status,
                      reason=timing.reason, **fields)
        timing.closed = True


def in_turn_thread(run: Callable[..., _R], *args: Any) -> _R:
    """Run the reply loop here, in its own thread, and count its processor time as the turn's."""
    timing = _current.get()
    began = time.thread_time()
    try:
        return run(*args)
    finally:
        if timing is not None:
            timing.turn_cpu += time.thread_time() - began


def settled(execution) -> None:
    timing = _current.get()
    if timing is not None and timing.ids["execution"] == digest(execution.execution_id):
        timing.status = execution.status.value
        timing.reason = execution.reason_code


def prepared(part: str) -> None:
    """This part of what comes before the first request (``_PREPARATION``) is over."""
    timing = _current.get()
    if timing is not None:
        timing.prepared(part)


def preparing_context() -> None:
    timing = _current.get()
    if timing is not None:
        timing.prepared("bind_ms")
        timing.native = True
        timing.preparing = time.monotonic()


def context_ready(model) -> None:
    timing = _current.get()
    if timing is not None and timing.preparing is not None:
        timing.prepared("context_ms")
        timing.model = digest(getattr(model, "id", ""))
        timing.record("turn_context", ms=_elapsed(timing.preparing), status="completed", model=timing.model)
        timing.preparing = None


def finishing(cancel_event) -> None:
    timing = _current.get()
    if timing is not None:
        timing.finishing = time.monotonic()
        if timing.preparing is not None:
            # A failing context builder never reaches the provider boundary.
            status = "cancelled" if cancel_event is not None and cancel_event.is_set() else "failed"
            timing.record("turn_context", ms=_elapsed(timing.preparing), status=status)
            timing.preparing = None


def frame_handed_over(frame) -> None:
    """A frame of the turn went to the clients' queues."""
    timing = _current.get()
    if timing is None or timing.first_frame is not None:
        return
    kind = frame.get("type")
    if kind == "chat_ack" and timing.acknowledged is None:
        timing.acknowledged = time.monotonic()  # A channel's or a Job's turn acknowledges inside its attempt.
    elif kind == "chat_response" and timing.first_content is not None:
        data = frame.get("data")
        if isinstance(data, dict) and data.get("type") == "stream_event":
            timing.first_frame = time.monotonic()


def timed_compaction(compact: Callable[..., Awaitable[_R]]) -> Callable[..., Awaitable[_R]]:
    """Count the time of ``compact`` as compaction of the turn it runs in."""
    @functools.wraps(compact)
    async def timed(*args: Any, **kwargs: Any) -> _R:
        timing = _current.get()
        if timing is None:
            return await compact(*args, **kwargs)
        timing.compaction_time.start()
        try:
            return await compact(*args, **kwargs)
        finally:
            timing.compaction_time.end()
    return timed


def delivery_ids(session_id: str, message_id: str) -> dict[str, str] | None:
    """A parked or remote frame may have no proof of an owning attempt."""
    turn = digest(session_id, message_id)
    if not turn:
        return None
    timing = _current.get()
    if timing is not None and timing.ids["turn"] == turn:
        return dict(timing.ids)
    return {"turn": turn}


class ModelTiming:
    """One logical provider response. Keep no message, delta or retry text."""

    def __init__(self, timing: AttemptTiming, request_id: str) -> None:
        from openprogram.models.providers.streaming.first_token import FirstToken

        self.started = time.monotonic()
        self.timing = timing
        self.first = FirstToken()
        self.fields: dict[str, Any] = {
            "request": digest(request_id),
            "model": timing.model,
            "trace": digest(current_trace_context().get("trace_id", "")),
        }
        self.retries: Counter[str] = Counter()

    def observe(self, event) -> None:
        if event.type == "message_update":
            update = event.assistant_message_event
            if update.type == "retry":
                reason = update.reason
                self.retries[reason if reason in RETRY_REASONS else "other"] += 1
            elif self.first.first_text_ms is None:
                if update.type != "text_delta" or update.delta:
                    self.first.see(update)
                    if self.timing.first_content is None and self.first.first_token_ms is not None:
                        self.timing.first_content = time.monotonic()
        elif event.type == "message_end" and getattr(event.message, "role", None) == "assistant":
            self.terminal(event.message)

    def terminal(self, message) -> None:
        self.fields.update(model=digest(message.model), reason=message.stop_reason)
        usage = message.usage
        if usage.tokens_reported:
            self.fields.update(
                input_tokens=usage.input, output_tokens=usage.output,
                cache_read_tokens=usage.cache_read, cache_write_tokens=usage.cache_write,
            )


def structured_terminal(message) -> None:
    """Structured candidates may never produce a message_end in this request."""
    request = _request.get()
    if request is not None:
        try:
            request.terminal(message)
        except Exception:
            return  # Diagnostics cannot fail a response or its validation.


@contextmanager
def model_request(request_id: str, response) -> Iterator[None]:
    timing = _current.get()
    if timing is None or timing.closed:
        yield
        return
    model = ModelTiming(timing, request_id)
    timing.steps += 1
    if timing.requested is None:
        timing.requested = model.started  # Until the transport tells the moment itself.
    token = _request.set(model)
    try:
        yield
    finally:
        _request.reset(token)
        timing.record(
            "turn_model", ms=_elapsed(model.started), status=response.status, **model.fields,
            first_token_ms=model.first.first_token_ms, first_text_ms=model.first.first_text_ms,
            retries=sum(model.retries.values()), retry_reasons=dict(model.retries),
        )


class AgentStreamTiming:
    """Pair tool occurrences only within the producer stream that issued them."""

    def __init__(self) -> None:
        self.calls: dict[str, tuple[float, str, str]] = {}
        self.request = ""
        self.pending_repair = False

    def observe(self, event) -> None:
        timing = _current.get()
        if timing is None or timing.closed:
            return
        if event.type in {"message_start", "message_update", "message_end"}:
            if event.type == "message_update" and event.assistant_message_event.type == "structured_output_retry":
                # Validation happens between provider scopes on this producer stream.
                self.pending_repair = True
                return
            request = _request.get()
            if request is not None:
                if self.pending_repair:
                    request.retries["structured_output"] += 1
                    self.pending_repair = False
                self.request = request.fields["request"]
                request.observe(event)
        elif event.type == "tool_execution_start":
            if len(self.calls) < _MAX_OPEN_TOOLS:
                key = digest(event.occurrence_id or event.tool_call_id)
                if key and key not in self.calls:
                    self.calls[key] = (time.monotonic(), digest(event.tool_name), self.request)
                    timing.tool_time.start()
        elif event.type == "tool_execution_end":
            key = digest(event.occurrence_id or event.tool_call_id)
            call = self.calls.pop(key, None)
            if call is not None:
                started, tool, request_id = call
                timing.tool_time.end()
                timing.tools += 1
                timing.record(
                    "turn_tool", ms=_elapsed(started), tool=tool, occurrence=key,
                    request=request_id, status=event.outcome or ("failed" if event.is_error else "completed"),
                )
