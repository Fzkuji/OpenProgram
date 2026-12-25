"""
Event bus: the framework-wide event layer.

Three APIs live here:

* **Typed events** (``docs/reference/design/proactive/event-layer.html``):
  a frozen :class:`Event` (core trio ``type``/``payload``/``ts`` plus ``id``,
  ``origin`` and an open ``metadata`` pocket), emitted to the process-wide
  singleton from :func:`get_event_bus`. Sources call ``emit(make_event(...))``;
  consumers call ``subscribe(handler, types={...})``. Sources and consumers
  never know each other — only the bus.

* **Gate dispatch** (``emit_gate`` / ``subscribe_gate``): the synchronous
  veto path for the registry's gate-kind types (``registry.EVENTS``). Gate
  subscribers run in the emitter's thread, in registration order; any
  returned reason denies the action. Gates must be fast — no LLM calls, no
  slow IO.

* **Transform dispatch** (``emit_transform`` / ``subscribe_transform``):
  the synchronous rewrite path for transform-kind types. Each subscriber
  receives the event and the current value and returns the value the next
  one sees (``None`` keeps it), in registration order; the emitter uses
  what the last one returned.

The process-wide bus (``get_event_bus``) appends every completed typed
dispatch as one JSON line via ``event_log.log_event`` — per-session
``events.jsonl`` files with 5 MB rotation.  A gate event observed through
``emit`` defers that write until ``emit_gate`` can put its verdict on the
same line as a ``gate`` field.
"""
from __future__ import annotations

import asyncio
import contextvars
import inspect
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from openprogram.state.standalone import is_standalone_run

from openprogram.host._platform.asyncio import run_in_background
from openprogram.runtime.events.event_log import log_event as _log_event
from openprogram.runtime.events.registry import CONTINUES, EVENTS

_log = logging.getLogger(__name__)

# Event

#: ``origin`` values: who caused the event.
ORIGINS = ("user", "agent", "tool", "system", "proactive")


@dataclass(frozen=True)
class Event:
    """One "something just happened" record. Frozen: append-only semantics,
    safe to share across threads."""

    id: str
    ts: float
    type: str            # e.g. "tool.before", "credential.cooldown"
    origin: str          # one of ORIGINS
    payload: dict = field(default_factory=dict)
    metadata: dict = field(default_factory=dict)  # open pocket: session/turn/…


def _context_metadata() -> dict:
    """session/turn from the store ContextVars, when inside an agent turn.

    Mirrors ``checkpoint.helpers.checkpoint_before_edit``: graceful empty
    dict outside a dispatcher-driven turn (unit tests, B-class sources), so
    A-class events get their correlation for free and B-class events simply
    don't carry a turn — exactly the design's metadata-pocket semantics.
    """
    meta: dict = {}
    try:
        from openprogram.state.store import _store, _current_turn_id

        shim = _store.get()
        if shim is not None and getattr(shim, "session_id", None):
            meta["session"] = shim.session_id
        turn_id = _current_turn_id.get()
        if turn_id:
            meta["turn"] = turn_id
    except Exception:
        # Correlation is optional; the event is emitted without it.
        _log.debug("event correlation metadata unavailable", exc_info=True)
    return meta


def make_event(
    type: str,
    origin: str,
    payload: dict | None = None,
    metadata: dict | None = None,
) -> Event:
    """Build an Event, auto-filling id/ts and the ContextVar correlation
    (session/turn). Explicit ``metadata`` keys win over the auto ones."""
    meta = _context_metadata()
    if metadata:
        meta.update(metadata)
    return Event(
        id=uuid.uuid4().hex,
        ts=time.time(),
        type=type,
        origin=origin,
        payload=payload or {},
        metadata=meta,
    )


def emit_safe(
    type: str,
    origin: str,
    payload: dict | None = None,
    metadata: dict | None = None,
) -> None:
    """Tap helper for sources: build + emit on the process bus, swallowing
    every failure — the event layer must never break the emitting code path."""
    try:
        get_event_bus().emit(make_event(type, origin, payload, metadata))
    except Exception:
        # The event layer must never break the emitting code path.
        _log.warning("event %s not emitted", type, exc_info=True)


# 透传信封：外部源（job runner / channels / worktree / functions watcher /
# sub_agent）原本直接 import webui 的 _broadcast 把现成 WS 帧推给前端——这是
# "外部源直连中枢"的耦合。改成 emit 一个 `ws.frame` 事件、payload 里放原始帧；
# webui 订阅它原样广播。前端零改动（收到的帧一字不差），但外部源不再认识 webui。
# 设计：docs/design/proactive/framework-evolution.md 步 4。
WS_FRAME_EVENT = "ws.frame"


def emit_ws_frame(frame: dict) -> None:
    """外部源用：把一个现成的 WS 帧（{"type":..., "data":...}）经总线送往前端。
    全失败吞掉——事件层绝不影响调用方。"""
    try:
        get_event_bus().emit(make_event(WS_FRAME_EVENT, "system", {"frame": frame}))
    except Exception:
        # The event layer must never break the emitting code path.
        _log.warning("ws frame %s not emitted", frame.get("type") if isinstance(frame, dict) else frame, exc_info=True)


# Registry warning — one per unregistered type; legacy emit sites migrate
# gradually into registry.EVENTS.

_warned_unregistered: set[str] = set()
_warn_lock = threading.Lock()
_ACTIVE_ASYNC_GATE_TYPES: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "openprogram_active_async_gate_types", default=frozenset(),
)


def _warn_unregistered(event_type: str) -> None:
    if event_type in EVENTS:
        return
    with _warn_lock:
        if event_type not in _warned_unregistered:
            _warned_unregistered.add(event_type)
            _log.warning("event type %r is not in the events registry", event_type)


# Gate dispatch result

@dataclass(frozen=True)
class GateOutcome:
    """Merged verdict of one ``emit_gate`` round. ``allowed`` is False as
    soon as any gate returned a reason; ``reasons`` aggregates them in
    subscriber-registration order."""
    allowed: bool
    reasons: list[str]
    sources: tuple[str, ...] = ()


# Bus

class EventBus:
    """Process-wide fan-out. Typed subscribers get :class:`Event` objects,
    optionally filtered by type; gate subscribers run synchronously via
    ``emit_gate``."""

    def __init__(self) -> None:
        # [(handler, frozenset(types) | None, asyncio.AbstractEventLoop | None, passive)]
        self._subscribers: list[tuple[Callable, frozenset[str] | None, asyncio.AbstractEventLoop | None, bool]] = []
        self._gates: dict[str, list[Callable]] = {}             # type -> gates
        self._gate_names: dict[int, str] = {}                   # id(gate) -> optional name
        self._gate_fail_closed: dict[int, bool] = {}            # id(gate) -> fail-closed lane flag
        self._gate_order: dict[tuple[str, int], tuple[int, int]] = {}       # (type, id(gate)) -> (priority, seq)
        self._transforms: dict[str, list[Callable]] = {}        # type -> rewriters
        self._transform_order: dict[tuple[str, int], tuple[int, int]] = {}  # (type, id(fn)) -> (priority, seq)
        self._reg_seq: int = 0
        self._lock = threading.Lock()
        self._gate_active = threading.local()   # re-entrancy guard
        self._loop: asyncio.AbstractEventLoop | None = None
        # Only the process-wide singleton logs to disk; isolated buses
        # (create_event_bus) stay silent unless a test flips this.
        self.log_events = False

    def bind_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        """Bind a fallback event loop for dispatching async subscribers from worker threads."""
        self._loop = loop

    # typed API（事件层）

    def emit(self, target: Event) -> None:
        """Emit a typed :class:`Event`.

        Fire-and-forget; a raising handler never breaks the emitter — sources
        must not pay for a bad consumer.
        """
        _warn_unregistered(target.type)
        spec = EVENTS.get(target.type)
        # A gate event may pass through typed observers before its
        # synchronous verdict.  Defer its only log row until emit_gate
        # can include that verdict instead of writing the same ID twice.
        if self.log_events and (spec is None or spec.kind != "gate") and not is_standalone_run():
            _log_event(target)
        with self._lock:
            subs = list(self._subscribers)
        for handler, types, sub_loop, _ in subs:
            if types is not None and target.type not in types:
                continue
            self._call(handler, target, label=target.type, sub_loop=sub_loop)

    def subscribe(
        self,
        handler: Callable[[Event], Any],
        *,
        types: set[str] | frozenset[str] | None = None,
        passive: bool = False,
    ) -> Callable[[], None]:
        """Subscribe to typed events. ``types=None`` receives everything;
        otherwise only those event types. Returns an unsubscribe function.

        ``passive`` is the subscriber's word that it only keeps a record:
        what an event announces (``tool.before``) may be under way already
        when the subscriber hears of it. It hears of everything all the same,
        once and in order. Without it the subscriber is told first
        (:meth:`must_tell_first`)."""
        try:
            sub_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            sub_loop = None
        entry = (handler, frozenset(types) if types is not None else None, sub_loop, bool(passive))
        with self._lock:
            self._subscribers.append(entry)
            if sub_loop is not None and self._loop is None:
                self._loop = sub_loop

        def unsubscribe() -> None:
            with self._lock:
                try:
                    self._subscribers.remove(entry)
                except ValueError:
                    pass

        return unsubscribe

    # gate dispatch（同步否决）

    def subscribe_gate(
        self, type: str, fn: Callable[[Event], "str | None"], *, name: str | None = None,
        fail_closed: bool = False, priority: int = 100,
    ) -> Callable[[], None]:
        """Register a gate for one event type. Gates run in priority order
        (lower ``priority`` runs first; equal priority preserves registration
        order) inside ``emit_gate``; return ``None`` to allow, a reason
        string to deny. When ``fail_closed=True``, exceptions, budget
        timeouts, and re-entrant skips deny instead of allowing; it has no
        effect on an event of ``registry.CONTINUES``.
        Returns an unregister function."""
        with self._lock:
            seq = self._reg_seq
            self._reg_seq += 1
            self._gate_order[(type, id(fn))] = (int(priority), seq)
            gates = self._gates.setdefault(type, [])
            gates.append(fn)
            gates.sort(key=lambda g: self._gate_order.get((type, id(g)), (100, 0)))
            if isinstance(name, str) and name.strip():
                self._gate_names[id(fn)] = name.strip()
            if fail_closed:
                self._gate_fail_closed[id(fn)] = True

        def unregister() -> None:
            with self._lock:
                try:
                    self._gates.get(type, []).remove(fn)
                except ValueError:
                    pass
                self._gate_names.pop(id(fn), None)
                self._gate_fail_closed.pop(id(fn), None)
                self._gate_order.pop((type, id(fn)), None)

        return unregister

    def has_gates(self, type: str) -> bool:
        with self._lock:
            return bool(self._gates.get(type))

    def must_tell_first(self, type: str) -> bool:
        """Whether what an event of this type announces has to wait for the event:
        a gate may refuse it, or a subscriber that is not ``passive`` acts on it."""
        with self._lock:
            return bool(self._gates.get(type)) or any(
                not passive and (types is None or type in types)
                for _, types, _, passive in self._subscribers
            )

    def _finalize_gate_outcome(
        self, event: Event, *, reasons: list[str], sources: list[str],
        gate_count: int, started: float,
    ) -> GateOutcome:
        outcome = GateOutcome(allowed=not reasons, reasons=reasons, sources=tuple(sources))
        if self.log_events and not is_standalone_run():
            gate_info: dict[str, Any] = {
                "allowed": outcome.allowed,
                "reasons": outcome.reasons,
                "duration_ms": int((time.monotonic() - started) * 1000),
                "subscribers": gate_count,
            }
            if outcome.sources:
                gate_info["sources"] = list(outcome.sources)
            _log_event(event, gate=gate_info)
        return outcome

    def emit_gate(
        self, event: Event, timeout_s: float | None = None,
    ) -> GateOutcome:
        """Ask every gate for this event's type, synchronously, in the
        caller's thread. Any deny makes ``allowed`` False; reasons
        aggregate. Gates registered with ``fail_closed=True`` deny on
        exception, budget exhaustion, or re-entrant short-circuit;
        default gates remain fail-open."""
        _warn_unregistered(event.type)
        with self._lock:
            gates = list(self._gates.get(event.type, []))
            gate_names = dict(self._gate_names)
            gate_fail_closed = {} if event.type in CONTINUES else dict(self._gate_fail_closed)
        active: set[str] = getattr(self._gate_active, "types", None) or set()
        self._gate_active.types = active
        if event.type in active:
            fail_closed_sources = [
                gate_names[id(g)]
                for g in gates
                if gate_fail_closed.get(id(g), False) and id(g) in gate_names
            ]
            if any(gate_fail_closed.get(id(g), False) for g in gates):
                _log.warning("re-entrant emit_gate(%s) denied (fail-closed gate registered)", event.type)
                return GateOutcome(
                    allowed=False,
                    reasons=[f"re-entrant gate denied ({event.type})"],
                    sources=tuple(dict.fromkeys(fail_closed_sources)),
                )
            _log.warning("re-entrant emit_gate(%s) allowed without asking gates", event.type)
            return GateOutcome(allowed=True, reasons=[])
        active.add(event.type)
        started = time.monotonic()
        try:
            reasons: list[str] = []
            sources: list[str] = []
            for idx, gate in enumerate(gates):
                is_closed = gate_fail_closed.get(id(gate), False)
                src = gate_names.get(id(gate))
                if timeout_s is not None and time.monotonic() - started > timeout_s:
                    remaining = gates[idx:]
                    if any(gate_fail_closed.get(id(g), False) for g in remaining):
                        reasons.append("fail-closed gate budget exhausted")
                        for g in remaining:
                            if gate_fail_closed.get(id(g), False):
                                gsrc = gate_names.get(id(g))
                                if gsrc and gsrc not in sources:
                                    sources.append(gsrc)
                        _log.warning(
                            "emit_gate(%s) budget %ss exhausted; fail-closed lane denied",
                            event.type, timeout_s,
                        )
                    else:
                        _log.warning(
                            "emit_gate(%s) budget %ss exhausted; remaining gates skipped (fail-open)",
                            event.type, timeout_s,
                        )
                    break
                try:
                    verdict = gate(event)
                except Exception as exc:
                    if is_closed:
                        reasons.append(f"fail-closed gate error: {exc}")
                        if src and src not in sources:
                            sources.append(src)
                        _log.warning("Gate error (%s, fail-closed): %s", event.type, exc, exc_info=True)
                    else:
                        _log.warning("Gate error (%s, fail-open): %s", event.type, exc, exc_info=True)
                    continue
                if verdict:
                    reasons.append(str(verdict))
                    if src and src not in sources:
                        sources.append(src)
            return self._finalize_gate_outcome(
                event, reasons=reasons, sources=sources, gate_count=len(gates), started=started,
            )
        finally:
            active.discard(event.type)

    async def emit_gate_async(
        self, event: Event, timeout_s: float | None = None,
    ) -> GateOutcome:
        """Asynchronous gate dispatch that runs sync gates off the event loop
        and enforces per-call timeouts without stalling concurrent tasks."""
        _warn_unregistered(event.type)
        with self._lock:
            gates = list(self._gates.get(event.type, []))
            gate_names = dict(self._gate_names)
            gate_fail_closed = {} if event.type in CONTINUES else dict(self._gate_fail_closed)
        if not gates:
            return self._finalize_gate_outcome(
                event, reasons=[], sources=[], gate_count=0, started=time.monotonic(),
            )
        active = _ACTIVE_ASYNC_GATE_TYPES.get()
        if event.type in active:
            fail_closed_sources = [
                gate_names[id(g)]
                for g in gates
                if gate_fail_closed.get(id(g), False) and id(g) in gate_names
            ]
            if any(gate_fail_closed.get(id(g), False) for g in gates):
                _log.warning("re-entrant emit_gate_async(%s) denied (fail-closed)", event.type)
                return GateOutcome(
                    allowed=False,
                    reasons=[f"re-entrant gate denied ({event.type})"],
                    sources=tuple(dict.fromkeys(fail_closed_sources)),
                )
            _log.warning("re-entrant emit_gate_async(%s) allowed without asking gates", event.type)
            return GateOutcome(allowed=True, reasons=[])

        tok = _ACTIVE_ASYNC_GATE_TYPES.set(active | {event.type})
        started = time.monotonic()
        loop = asyncio.get_running_loop()
        try:
            reasons: list[str] = []
            sources: list[str] = []
            for idx, gate in enumerate(gates):
                is_closed = gate_fail_closed.get(id(gate), False)
                src = gate_names.get(id(gate))
                remaining_budget: float | None = None
                if timeout_s is not None:
                    remaining_budget = timeout_s - (time.monotonic() - started)
                    if remaining_budget <= 0:
                        rest = gates[idx:]
                        if any(gate_fail_closed.get(id(g), False) for g in rest):
                            reasons.append("fail-closed gate budget exhausted")
                            for g in rest:
                                if gate_fail_closed.get(id(g), False):
                                    gsrc = gate_names.get(id(g))
                                    if gsrc and gsrc not in sources:
                                        sources.append(gsrc)
                        break
                try:
                    if inspect.iscoroutinefunction(gate):
                        coro = gate(event)
                        verdict = (
                            await asyncio.wait_for(coro, timeout=remaining_budget)
                            if remaining_budget is not None else await coro
                        )
                    else:
                        ctx = contextvars.copy_context()
                        fut = loop.run_in_executor(None, ctx.run, gate, event)
                        verdict = (
                            await asyncio.wait_for(fut, timeout=remaining_budget)
                            if remaining_budget is not None else await fut
                        )
                        if inspect.isawaitable(verdict):
                            verdict = (
                                await asyncio.wait_for(verdict, timeout=remaining_budget)
                                if remaining_budget is not None else await verdict
                            )
                except asyncio.TimeoutError:
                    if is_closed:
                        reasons.append("fail-closed gate timed out")
                        if src and src not in sources:
                            sources.append(src)
                        _log.warning("Async gate timed out (%s, fail-closed)", event.type)
                    else:
                        _log.warning("Async gate timed out (%s, fail-open)", event.type)
                    continue
                except Exception as exc:
                    if is_closed:
                        reasons.append(f"fail-closed gate error: {exc}")
                        if src and src not in sources:
                            sources.append(src)
                        _log.warning("Async gate error (%s, fail-closed): %s", event.type, exc, exc_info=True)
                    else:
                        _log.warning("Async gate error (%s, fail-open): %s", event.type, exc, exc_info=True)
                    continue
                if verdict:
                    reasons.append(str(verdict))
                    if src and src not in sources:
                        sources.append(src)
            return self._finalize_gate_outcome(
                event, reasons=reasons, sources=sources, gate_count=len(gates), started=started,
            )
        finally:
            _ACTIVE_ASYNC_GATE_TYPES.reset(tok)

    # transform dispatch（同步改写）

    def subscribe_transform(
        self, type: str, fn: Callable[[Event, Any], Any], *, priority: int = 100,
    ) -> Callable[[], None]:
        """Register a rewriter for one event type. ``fn(event, value)``
        runs in priority order and returns the value the next rewriter sees;
        ``None`` keeps it. Returns an unregister function."""
        with self._lock:
            seq = self._reg_seq
            self._reg_seq += 1
            self._transform_order[(type, id(fn))] = (int(priority), seq)
            rewriters = self._transforms.setdefault(type, [])
            rewriters.append(fn)
            rewriters.sort(key=lambda r: self._transform_order.get((type, id(r)), (100, 0)))

        def unregister() -> None:
            with self._lock:
                try:
                    self._transforms.get(type, []).remove(fn)
                except ValueError:
                    pass
                self._transform_order.pop((type, id(fn)), None)

        return unregister

    def emit_transform(self, event: Event, value: Any) -> Any:
        """Pass ``value`` through every rewriter of this event's type, in
        the caller's thread, and return the result. A raising rewriter is
        skipped (its input carries on), like a fail-open gate."""
        _warn_unregistered(event.type)
        with self._lock:
            rewriters = list(self._transforms.get(event.type, []))
        for fn in rewriters:
            try:
                result = fn(event, value)
            except Exception as exc:
                _log.warning("Transform error (%s, skipped): %s", event.type, exc, exc_info=True)
                continue
            if result is not None:
                value = result
        return value

    def has_transforms(self, type: str) -> bool:
        with self._lock:
            return bool(self._transforms.get(type))

    # shared dispatch

    def _call(
        self,
        handler: Callable,
        arg: Any,
        label: str,
        *,
        sub_loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        if asyncio.iscoroutinefunction(handler):
            try:
                run_in_background(self._safe_call(label, handler, arg), what=f"event handler {label}")
            except RuntimeError:
                target_loop = sub_loop if (sub_loop is not None and sub_loop.is_running()) else self._loop
                if target_loop is not None and target_loop.is_running():
                    asyncio.run_coroutine_threadsafe(self._safe_call(label, handler, arg), target_loop)
                    return
                _log.warning("Event handler skipped (no event loop) (%s)", label)
        else:
            try:
                handler(arg)
            except Exception as exc:
                _log.warning("Event handler error (%s): %s", label, exc, exc_info=True)

    async def _safe_call(self, label: str, handler: Callable, arg: Any) -> None:
        try:
            await handler(arg)
        except Exception as exc:
            _log.warning("Event handler error (%s): %s", label, exc, exc_info=True)

    def clear(self) -> None:
        """Remove all handlers (typed subscribers, gates, transforms)."""
        with self._lock:
            self._subscribers.clear()
            self._gates.clear()
            self._gate_names.clear()
            self._gate_fail_closed.clear()
            self._gate_order.clear()
            self._transforms.clear()
            self._transform_order.clear()


def create_event_bus() -> EventBus:
    """Create a new EventBus instance (isolated; tests, embedded use)."""
    return EventBus()


# process-wide singleton（照 AuthStore / JobRunner 的双检锁先例）

_event_bus: EventBus | None = None
_event_bus_lock = threading.Lock()


def get_event_bus() -> EventBus:
    """The process-wide bus. All sources emit here; all consumers subscribe
    here. Same instance from every thread in the worker process."""
    global _event_bus
    if _event_bus is None:
        with _event_bus_lock:
            if _event_bus is None:
                bus = EventBus()
                bus.log_events = True   # 事件日志常开（仅进程单例落盘）
                _event_bus = bus
    return _event_bus
