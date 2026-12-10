"""Declarative proactive rule engine for the typed EventBus."""
from __future__ import annotations

import fnmatch
import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Literal, Mapping

from openprogram.runtime.events.bus import Event, EventBus, get_event_bus, make_event
from openprogram.runtime.events.registry import EVENTS

_log = logging.getLogger(__name__)
_MISSING = object()
_DEFAULT_MAX_SESSIONS = 512


def _resolve_field(event: Event, key: str) -> Any:
    """Resolve a dotted field path against event attributes or payload."""
    parts = key.split(".")
    if parts[0] in {"payload", "metadata", "origin", "type", "id", "ts"}:
        cur: Any = getattr(event, parts[0], _MISSING)
        parts = parts[1:]
    elif isinstance(event.payload, Mapping) and parts[0] in event.payload:
        cur = event.payload[parts[0]]
        parts = parts[1:]
    else:
        return _MISSING
    for part in parts:
        if isinstance(cur, Mapping) and part in cur:
            cur = cur[part]
        else:
            return _MISSING
    return cur


def _match_operator(actual: Any, spec: Any) -> bool:
    if not isinstance(spec, Mapping):
        return actual is not _MISSING and actual == spec
    for op, expected in spec.items():
        if op == "exists":
            present = actual is not _MISSING
            if bool(expected) != present:
                return False
            continue
        if actual is _MISSING:
            return False
        if op == "eq":
            if actual != expected:
                return False
        elif op == "neq":
            if actual == expected:
                return False
        elif op == "in":
            try:
                if actual not in expected:
                    return False
            except TypeError:
                return False
        elif op == "contains":
            try:
                if expected not in actual:
                    return False
            except TypeError:
                return False
        elif op == "regex":
            try:
                if not isinstance(actual, str) or re.search(str(expected), actual) is None:
                    return False
            except re.error:
                return False
        elif op == "glob":
            if not isinstance(actual, str) or not fnmatch.fnmatchcase(actual, str(expected)):
                return False
        elif op in {"gt", "gte", "lt", "lte"}:
            try:
                if op == "gt" and not (actual > expected):
                    return False
                if op == "gte" and not (actual >= expected):
                    return False
                if op == "lt" and not (actual < expected):
                    return False
                if op == "lte" and not (actual <= expected):
                    return False
            except TypeError:
                return False
        else:
            return False
    return True


def matches_condition(event: Event, match: Mapping[str, Any] | None) -> bool:
    """Evaluate all declarative predicates in *match* against *event*."""
    if not match:
        return True
    for key, spec in match.items():
        if not _match_operator(_resolve_field(event, str(key)), spec):
            return False
    return True


@dataclass(frozen=True)
class EventRule:
    """One declarative reactive/gate/transform rule attached to :class:`EventBus`."""

    name: str
    event_types: frozenset[str]
    kind: Literal["notify", "gate", "transform"] = "notify"
    priority: int = 100
    match: Mapping[str, Any] = field(default_factory=dict)
    cooldown_s: float = 0.0
    max_fires_per_session: int | None = None
    fail_closed: bool = False
    deny_reason: str | None = None
    emit_event: tuple[str, dict[str, Any]] | None = None
    handler: Callable[..., Any] | None = None


@dataclass
class _RuleState:
    last_fired: float | None = None
    fire_count: int = 0


def _event_session_key(event: Event) -> str:
    if isinstance(event.metadata, Mapping) and event.metadata.get("session"):
        return str(event.metadata["session"])
    if isinstance(event.payload, Mapping) and event.payload.get("session_id"):
        return str(event.payload["session_id"])
    return "_global"


class ProactiveRuleEngine:
    """Evaluates declarative rules with cooldowns, per-session budgets, and hot-reload."""

    def __init__(
        self,
        bus: EventBus | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_sessions: int = _DEFAULT_MAX_SESSIONS,
    ) -> None:
        self._bus = bus if bus is not None else get_event_bus()
        self._clock = clock
        self._max_sessions = max(1, int(max_sessions))
        self._lock = threading.Lock()
        self._rules: dict[str, EventRule] = {}
        self._unsubs: dict[str, list[Callable[[], None]]] = {}
        self._state: OrderedDict[tuple[str, str], _RuleState] = OrderedDict()

    def _budget_available(self, rule: EventRule, event: Event) -> bool:
        session = _event_session_key(event)
        key = (rule.name, session)
        now = self._clock()
        with self._lock:
            entry = self._state.get(key)
            if entry is None:
                return (
                    rule.max_fires_per_session is None or rule.max_fires_per_session > 0
                )
            if rule.max_fires_per_session is not None and entry.fire_count >= rule.max_fires_per_session:
                return False
            if rule.cooldown_s > 0.0 and entry.last_fired is not None and (now - entry.last_fired) < rule.cooldown_s:
                return False
            return True

    def _commit_budget(self, rule: EventRule, event: Event) -> None:
        session = _event_session_key(event)
        key = (rule.name, session)
        now = self._clock()
        with self._lock:
            entry = self._state.get(key)
            if entry is None:
                entry = _RuleState()
                self._state[key] = entry
            self._state.move_to_end(key)
            while len(self._state) > self._max_sessions:
                self._state.popitem(last=False)
            entry.fire_count += 1
            entry.last_fired = now

    def _emit_follow_up(self, rule: EventRule, source_event: Event) -> None:
        if rule.emit_event is None:
            return
        ev_type, extra_payload = rule.emit_event
        if ev_type not in EVENTS:
            _log.warning("rule %r skipped unknown follow-up event %r", rule.name, ev_type)
            return
        payload = dict(extra_payload or {})
        payload.setdefault("rule", rule.name)
        payload.setdefault("trigger_event", source_event.type)
        metadata = {"session": _event_session_key(source_event)} if _event_session_key(source_event) != "_global" else {}
        self._bus.emit(make_event(ev_type, "system", payload, metadata=metadata))

    def _register_rule_on_bus(self, rule: EventRule) -> list[Callable[[], None]]:
        unsubs: list[Callable[[], None]] = []
        if rule.kind == "gate":
            def _gate(ev: Event, _r: EventRule = rule) -> str | None:
                if not matches_condition(ev, _r.match):
                    return None
                if not self._budget_available(_r, ev):
                    return None
                verdict = _r.handler(ev) if _r.handler is not None else (_r.deny_reason or f"denied by rule: {_r.name}")
                if verdict is not None:
                    self._commit_budget(_r, ev)
                    self._emit_follow_up(_r, ev)
                return verdict

            for ev_type in sorted(rule.event_types):
                unsubs.append(
                    self._bus.subscribe_gate(
                        ev_type, _gate, name=rule.name,
                        fail_closed=rule.fail_closed, priority=rule.priority,
                    )
                )
        elif rule.kind == "transform":
            def _transform(ev: Event, value: Any, _r: EventRule = rule) -> Any:
                if _r.handler is None or not matches_condition(ev, _r.match):
                    return None
                if not self._budget_available(_r, ev):
                    return None
                out = _r.handler(ev, value)
                if out is not None:
                    self._commit_budget(_r, ev)
                    self._emit_follow_up(_r, ev)
                return out

            for ev_type in sorted(rule.event_types):
                unsubs.append(
                    self._bus.subscribe_transform(ev_type, _transform, priority=rule.priority)
                )
        else:
            def _notify(ev: Event, _r: EventRule = rule) -> None:
                if not matches_condition(ev, _r.match):
                    return
                if not self._budget_available(_r, ev):
                    return
                self._commit_budget(_r, ev)
                if _r.handler is not None:
                    _r.handler(ev)
                self._emit_follow_up(_r, ev)

            unsubs.append(self._bus.subscribe(_notify, types=rule.event_types))
        return unsubs

    def add_rule(self, rule: EventRule) -> str:
        """Install or replace *rule* atomically on the EventBus."""
        self.remove_rule(rule.name)
        unsubs = self._register_rule_on_bus(rule)
        with self._lock:
            self._rules[rule.name] = rule
            self._unsubs[rule.name] = unsubs
        return rule.name

    def remove_rule(self, name: str) -> bool:
        with self._lock:
            unsubs = self._unsubs.pop(name, [])
            removed = self._rules.pop(name, None) is not None
            for key in [k for k in self._state if k[0] == name]:
                self._state.pop(key, None)
        for unsub in unsubs:
            unsub()
        return removed

    def replace_rules(self, rules: Iterable[EventRule]) -> int:
        """Hot-reload the active rule set, removing stale rules without restarting."""
        incoming = list(rules)
        incoming_names = {r.name for r in incoming}
        for existing in list(self.active_rules()):
            if existing not in incoming_names:
                self.remove_rule(existing)
        for rule in incoming:
            self.add_rule(rule)
        return len(incoming)

    def active_rules(self) -> list[str]:
        with self._lock:
            return list(self._rules)

    def clear(self) -> None:
        for name in list(self.active_rules()):
            self.remove_rule(name)


def load_rules_from_config(raw_rules: Iterable[Mapping[str, Any]]) -> list[EventRule]:
    """Parse rule dictionaries into validated :class:`EventRule` definitions."""
    loaded: list[EventRule] = []
    for entry in raw_rules or ():
        if not isinstance(entry, Mapping):
            continue
        name = str(entry.get("name") or "").strip()
        raw_types = entry.get("event_types") or entry.get("events") or ()
        if isinstance(raw_types, str):
            raw_types = [raw_types]
        types = frozenset(str(t) for t in raw_types if str(t) in EVENTS)
        kind = str(entry.get("kind") or "notify")
        if not name or not types or kind not in {"notify", "gate", "transform"}:
            _log.warning("rules config: skipped invalid rule entry %r", entry)
            continue
        emit_spec = entry.get("emit_event")
        emit_event = None
        if isinstance(emit_spec, Mapping) and emit_spec.get("type") in EVENTS:
            emit_event = (str(emit_spec["type"]), dict(emit_spec.get("payload") or {}))
        max_fires = entry.get("max_fires_per_session")
        loaded.append(EventRule(
            name=name,
            event_types=types,
            kind=kind,  # type: ignore[arg-type]
            priority=int(entry["priority"]) if entry.get("priority") is not None else 100,
            match=dict(entry.get("match") or entry.get("when") or {}),
            cooldown_s=max(0.0, float(entry.get("cooldown_s", 0.0))),
            max_fires_per_session=int(max_fires) if max_fires is not None else None,
            fail_closed=bool(entry.get("fail_closed", False)),
            deny_reason=str(entry["deny_reason"]) if entry.get("deny_reason") is not None else None,
            emit_event=emit_event,
        ))
    return loaded


__all__ = [
    "EventRule",
    "ProactiveRuleEngine",
    "load_rules_from_config",
    "matches_condition",
]
