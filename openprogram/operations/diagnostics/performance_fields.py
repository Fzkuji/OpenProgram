"""What a line of the performance log may hold, by kind.

Every line passes :func:`safe_fields` when it is written and again when the
report reads it, so neither a caller nor an old or edited line brings in what
a person wrote. A number is a number; a string is a name from the code (an
action, a call in a stack, a pattern of a route), a digest, or one of a few
words. Whatever has another form is left out or folded to ``:id`` or
``other``: titles, messages, paths of a person's files and text of errors
have no field to be in.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from openprogram.host._platform.background_passes import NAME

_MOST = 2**53 - 1
_DIGEST = re.compile("[0-9a-f]{20}")
_TURN_IDS = ("task", "turn", "execution", "attempt")
_EXTRA_IDS = {
    "turn_attempt": (),
    "turn_context": ("model",),
    "turn_model": ("request", "model", "trace"),
    "turn_tool": ("request", "tool", "occurrence"),
    "turn_delivery": (),
}
#: What an attempt's line adds up over its steps, beside its own times.
ATTEMPT_TIMES = ("ack_ms", "request_ms", "start_ms", "message_ms", "bind_ms", "resolve_ms", "context_ms", "send_ms",
                 "frame_ms", "tool_ms", "compaction_ms", "cpu_ms", "process_cpu_ms")
_STATUSES = frozenset({
    "completed", "cancelled", "failed", "handoff", "incomplete", "not_started", "unknown",
})
_REASONS = frozenset({
    "stop", "length", "toolUse", "error", "aborted", "agent_runner_error", "system_access_unavailable",
    "cancelled", "cancel.user", "cancel.parent", "cancel.session", "cancel.timeout", "time_limit",
    "worker_stopping", "budget.runtime_exhausted", "error.worker_lost", "interrupted", "other",
})


def turn_fields(kind: str, fields: dict[str, Any]) -> dict[str, Any] | None:
    """Project a stage to bounded counters, timings, digests and finite categories."""
    if kind not in _EXTRA_IDS:
        return None
    row: dict[str, Any] = {}
    for name in _TURN_IDS + _EXTRA_IDS[kind]:
        value = fields.get(name)
        if type(value) is str and _DIGEST.fullmatch(value):
            row[name] = value
    required = ("turn",) if kind == "turn_delivery" else _TURN_IDS
    if not all(name in row for name in required):
        return None
    if kind == "turn_model" and "request" not in row:
        return None
    if kind == "turn_tool" and not ("occurrence" in row and "tool" in row):
        return None
    for name in ("ms", "queue_ms", "finish_ms", "first_token_ms", "first_text_ms", "load", *ATTEMPT_TIMES):
        value = fields.get(name)
        if type(value) in (float, int) and 0 <= value <= _MOST:
            row[name] = value
    if "ms" not in row:
        return None
    if type(fields.get("reused")) is bool:
        row["reused"] = fields["reused"]
    for name in ("bytes", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "retries",
                 "steps", "tools"):
        value = fields.get(name)
        if type(value) is int and 0 <= value <= _MOST:
            row[name] = value
    if kind == "turn_delivery" and "bytes" not in row:
        return None
    status = fields.get("status")
    row["status"] = status if type(status) is str and status in _STATUSES else "unknown"
    reason = fields.get("reason")
    if type(reason) is str:
        row["reason"] = reason if reason in _REASONS else "other"
    reasons = fields.get("retry_reasons")
    if kind == "turn_model" and type(reasons) is dict and reasons:
        from openprogram.runtime.events.turn_performance import RETRY_REASONS
        row["retry_reasons"] = {
            key: count for key in RETRY_REASONS
            if type(count := reasons.get(key)) is int and 0 < count <= _MOST
        }
    return row


# -- One field ------------------------------------------------------------

_Check = Callable[[Any], Any]


def _number(value: Any) -> float | int | None:
    return value if type(value) in (float, int) and 0 <= value <= _MOST else None


def _flag(value: Any) -> bool | None:
    return value if type(value) is bool else None


def _like(pattern: str, otherwise: str | None = None) -> _Check:
    whole = re.compile(pattern)
    return lambda value: value if type(value) is str and whole.fullmatch(value) else otherwise if value else None


def _each(check: _Check, most: int) -> _Check:
    def several(value: Any) -> list[Any] | None:
        kept = [one for one in map(check, value[:most]) if one is not None and one != {}] if type(value) is list else []
        return kept or None
    return several


def _counts(value: Any) -> dict[str, float | int] | None:
    """Numbers by a name from the code."""
    if type(value) is not dict:
        return None
    return {name: number for name, number in list(value.items())[:64]
            if type(name) is str and NAME.fullmatch(name) and _number(number) is not None}


def _fields(**checks: _Check) -> Callable[[Any], dict[str, Any] | None]:
    def row(value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        kept = {name: check(value.get(name)) for name, check in checks.items()}
        return {name: field for name, field in kept.items() if field is not None}
    return row


_name = _like(NAME.pattern)
#: As in ``_name``, with the capitals of an error's code or of its class.
_token = _like(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
#: A file is named from its package: a whole path would name the person's folders.
_CALL = r"(?:(?!/)[\w./<>$@+-]{1,200}|<frozen [\w.]{1,100}>):\d+ [\w<>.]{1,100}"
_call = _like(_CALL, "(other)")
_THREADS = re.compile(rf"[\w.-]{{1,60}}(?: and \d+ more)? in {_CALL}")
_WORD_SEGMENT = re.compile(r"[._]?[a-z][a-z0-9_.-]{0,63}|v\d+|\{[a-z_]+(?::[a-z]+)?\}|:id|")
_ID_SEGMENT = re.compile(r"\d+|[0-9a-f]{12,}|[0-9a-f-]{20,}")


def _threads(value: Any) -> str | None:
    """``pool and 2 more in x.py:3 hash; …``, each part of it a thread's name in the code and its call."""
    if type(value) is not str:
        return None
    return "; ".join(part for part in value.split("; ") if _THREADS.fullmatch(part)) or "none"


def _route(value: Any) -> str | None:
    """A route's pattern or path; a segment that is no word of the code is ``:id``."""
    if type(value) is not str:
        return None
    if re.fullmatch(r"\([a-z ]{1,40}\)", value):
        return value
    return "/".join(part if _WORD_SEGMENT.fullmatch(part) and not _ID_SEGMENT.fullmatch(part) else ":id"
                    for part in value[:300].split("/")[:12]) or "/"


#: The pages that have pages below them; below any other comes the name or the id of what it shows.
_PAGES_WITH_PAGES = frozenset({"settings", "menu-overlay"})


def _page(value: Any) -> str | None:
    """The route of a page: a name somebody gave a program or a skill can look like a word of the code."""
    route = _route(value)
    first, *below = (route or "").strip("/").split("/")
    if not below or first in _PAGES_WITH_PAGES:
        return route
    return "/".join(["", first, ":id", *(below[1:] if first == "s" else [":id"] * len(below[1:]))])


_KINDS: dict[str, Callable[[Any], dict[str, Any] | None]] = {
    "lag": _fields(ms=_number, looks=_each(_fields(
        at_ms=_number, stack=_each(_call, 10), waiting=_flag, others=_threads), 5)),
    "gc": _fields(ms=_number, generation=_number, collected=_number),
    "http": _fields(ms=_number, route=_route, method=_like("[A-Z]{1,10}", "other"), status=_number),
    "ws": _fields(ms=_number, action=_like(NAME.pattern, "other"), side=_flag),
    "ws_load": _fields(
        ms=_number, snapshot_sent_ms=_number, protocol=_number, page=_flag, cold=_flag, stages=_counts,
        lane_wait_ms=_number, executor_wait_ms=_number, lane_depth_max=_number, pool_threads_max=_number,
        bytes=_number, turns=_number, rows=_number, request_id=_like(r"[\w-]{1,64}"), cancelled=_flag, error=_token),
    "job": _fields(name=_name, place=_name, scheduled=_flag, outcome=_name, wait_ms=_number, ms=_number,
                   cpu_ms=_number, peak_mb=_number),
    "computer_use": _fields(
        form=_name, family=_name, target=_name, actions=_each(_name, 20), steps=_number, ok=_flag, sent=_flag,
        ms=_number, lock_ms=_number, read_ms=_number, code=_token, cause=_name, stage=_name, recovered=_like("[a-z_,]{1,200}"),
        delivery=_name),
    "background": _fields(owner=_name, thread=_name, count=_number, ms=_number, cpu_ms=_number, reasons=_counts),
    "background_total": _fields(ms=_number, cpu_ms=_number, passes_cpu_ms=_number, rest_cpu_ms=_number, load=_number),
}

# -- Frames of the page ---------------------------------------------------

#: From this one, the parts of a frame are durations; before, ``render`` and ``style`` were offsets into it.
FRAME_FORMAT = 2
LONG_FRAME_MS = 50
MAX_SCRIPTS = 5
_SCRIPT_URL = _like(r"/(?:[\w.()~@/[\]-]|%5B|%5D){1,300}\.m?js|[a-z-]{1,40}:", "(other)")
_FUNCTION = re.compile(r"(?:(?:get|set|async|static|new) )?[\w$.#<>[\]]+")
_INVOKER = re.compile(r"[\w.:-]{1,100}")
#: How the scripts of a development build of the page are called.
_DEVELOPMENT = re.compile(r"\._\.js$|hmr-client|(?:\[|%5B)turbopack")


def _tenth(value: Any) -> float | None:
    number = _number(value)
    return None if number is None else round(float(number), 1)


def _function(value: Any) -> str | None:
    return value[:300] if type(value) is str and _FUNCTION.fullmatch(value) else None


def _invoker(value: Any) -> str | None:
    """What called a script, without an element's id or address: ``IMG[src=…].onload`` is ``IMG.onload``."""
    if type(value) is not str or not value:
        return None
    name = re.sub(r"[#[].*?(?=\.on[a-z]+$|$)", "", value, flags=re.S)
    return name if _INVOKER.fullmatch(name) else _SCRIPT_URL(value)


_script = _fields(url=_SCRIPT_URL, fn=_function, pos=_tenth, invoker=_invoker, type=_name, ms=_tenth)
_frame = _fields(
    v=_number, at=_tenth, ms=_tenth, blocking=_tenth, script=_tenth, forced=_tenth, style=_tenth, paint=_tenth,
    route=_page, entry=_name, control=_like("[a-z]+(?:-[a-z]+)*"), dev=_flag, scripts=_each(_script, MAX_SCRIPTS))


def frame_fields(raw: Any) -> dict[str, Any] | None:
    """One long frame of the page in today's form, or None when it is not one."""
    row = _frame(raw)
    if row is None or "ms" not in row:
        return None
    if row.get("v") != FRAME_FORMAT:
        row.pop("style", None)  # When it began says nothing of how long it took: scripts ran after it.
        row["v"] = FRAME_FORMAT
    if any(_DEVELOPMENT.search(script.get("url", "")) for script in row.get("scripts", ())):
        row["dev"] = True
    # A long task is one block, of which the first 50 ms do not count.
    row.setdefault("blocking", round(max(0.0, row["ms"] - LONG_FRAME_MS), 1) if row.get("entry") == "longtask" else 0.0)
    row.setdefault("route", "/")
    row.setdefault("entry", "long-animation-frame")
    return row


KINDS = frozenset({*_EXTRA_IDS, *_KINDS, "frame"})


def safe_fields(kind: str, fields: dict[str, Any]) -> dict[str, Any] | None:
    """``fields`` as a line of ``kind`` holds them, None for a line the log does not take."""
    if kind in _EXTRA_IDS:
        return turn_fields(kind, fields)
    if kind == "frame":
        return frame_fields(fields)
    check = _KINDS.get(kind)
    row = None if check is None else check(fields)
    if kind == "background" and row is not None and ("owner" in row) == ("thread" in row):
        return None
    return row if row and ("ms" in row or "cpu_ms" in row) else None


__all__ = ["ATTEMPT_TIMES", "FRAME_FORMAT", "KINDS", "LONG_FRAME_MS", "MAX_SCRIPTS", "frame_fields", "safe_fields", "turn_fields"]
