"""The ``when`` conditions of a configured hook: predicates over an event's fields."""
from __future__ import annotations

import fnmatch
import re
from typing import Any, Mapping

from openprogram.runtime.events.bus import Event

_MISSING = object()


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


__all__ = ["matches_condition"]
