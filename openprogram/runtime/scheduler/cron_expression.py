"""Cron expressions: parsing one and finding the times it matches."""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace


_MACRO_EXPANSIONS = {
    "@yearly":   "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly":  "0 0 1 * *",
    "@weekly":   "0 0 * * 0",
    "@daily":    "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly":   "0 * * * *",
}


#: How far ahead a recurring expression is searched for its next firing:
#: four years, so a 29 February still has one.
_SEARCH_DAYS = 4 * 366


def _expand(expr: str) -> str | None:
    """Expand a macro to 5 fields. Returns None for ``@reboot``."""
    e = expr.strip().lower()
    if e == "@reboot":
        return None
    return _MACRO_EXPANSIONS.get(e, expr)


def valid_cron(expr: str) -> bool:
    """Return whether the worker can parse and execute an expression."""
    expanded = _expand(expr)
    if expanded is None:
        return expr.strip().lower() == "@reboot"
    parts = expanded.split()
    if len(parts) != 5:
        return False
    try:
        values = (
            _parse_field(parts[0], 0, 59),
            _parse_field(parts[1], 0, 23),
            _parse_field(parts[2], 1, 31),
            _parse_field(parts[3], 1, 12),
            _parse_field(parts[4], 0, 7),
        )
    except (ValueError, IndexError):
        return False
    return all(values)


def _parse_field(field: str, low: int, high: int) -> set[int]:
    """Parse one cron field into the set of ints it matches.

    Supports ``*``, ``N``, ``N-M``, ``*/S``, ``N-M/S``, and comma lists
    of these. ``low`` and ``high`` are inclusive bounds for the field.
    """
    out: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        step = 1
        base = part
        if "/" in part:
            base, step_s = part.split("/", 1)
            step = int(step_s)
            if step <= 0:
                raise ValueError(f"step must be positive: {part!r}")
        if base in ("*", ""):
            start, end = low, high
        elif "-" in base:
            a, b = base.split("-", 1)
            start, end = int(a), int(b)
        else:
            v = int(base)
            start = end = v
        for n in range(start, end + 1, step):
            if low <= n <= high:
                out.add(n)
    return out


def _parsed(expr: str) -> SimpleNamespace | None:
    """The sets of values an expression allows; ``None`` for ``@reboot`` or a bad one."""
    expanded = _expand(expr)
    if expanded is None:
        return None
    parts = expanded.split()
    if len(parts) != 5:
        return None
    m_f, h_f, dom_f, mo_f, dow_f = parts
    try:
        minutes = _parse_field(m_f,   0, 59)
        hours   = _parse_field(h_f,   0, 23)
        doms    = _parse_field(dom_f, 1, 31)
        months  = _parse_field(mo_f,  1, 12)
        dows    = _parse_field(dow_f, 0, 7)  # allow 7 as Sunday
    except (ValueError, IndexError):
        return None
    if 7 in dows:
        dows = (dows - {7}) | {0}
    return SimpleNamespace(
        minutes=minutes, hours=hours, doms=doms, months=months, dows=dows,
        dom_wild=dom_f.strip() == "*", dow_wild=dow_f.strip() == "*",
    )


def _day_matches(fields: SimpleNamespace, day: dt.date) -> bool:
    # Python: Mon=0..Sun=6. Cron: Sun=0..Sat=6. Convert.
    cron_dow = (day.weekday() + 1) % 7
    dom_ok = day.day in fields.doms
    dow_ok = cron_dow in fields.dows
    if not fields.dom_wild and not fields.dow_wild:
        day_ok = dom_ok or dow_ok  # Vixie cron OR semantics
    else:
        day_ok = (fields.dom_wild or dom_ok) and (fields.dow_wild or dow_ok)
    return day.month in fields.months and day_ok


def match(expr: str, now: dt.datetime) -> bool:
    """Return True if ``now`` (minute precision) matches ``expr``.

    Returns False for ``@reboot`` — that's handled separately by the
    worker's first tick, not by clock-matching.
    """
    fields = _parsed(expr)
    if fields is None:
        return False
    return now.minute in fields.minutes and now.hour in fields.hours and _day_matches(fields, now.date())


def _next_match(expr: str, after: dt.datetime) -> dt.datetime | None:
    """The earliest clock reading after ``after`` that ``expr`` names, to the minute."""
    fields = _parsed(expr)
    if fields is None:
        return None
    day = after.date()
    for _ in range(_SEARCH_DAYS):
        if _day_matches(fields, day):
            for hour in sorted(fields.hours):
                for minute in sorted(fields.minutes):
                    candidate = dt.datetime.combine(day, dt.time(hour, minute))
                    if candidate > after:
                        return candidate
        day += dt.timedelta(days=1)
    return None


def _latest_match(expr: str, after: dt.datetime, before: dt.datetime) -> dt.datetime | None:
    """The latest clock reading strictly between two others that ``expr`` names.

    Plain wall-clock readings, so a time the clocks jumped over at
    spring-forward still counts as having been scheduled.
    """
    fields = _parsed(expr)
    if fields is None:
        return None
    day = before.date()
    while day >= after.date():
        if _day_matches(fields, day):
            for hour in sorted(fields.hours, reverse=True):
                for minute in sorted(fields.minutes, reverse=True):
                    candidate = dt.datetime.combine(day, dt.time(hour, minute))
                    if candidate >= before:
                        continue
                    return candidate if candidate > after else None
        day -= dt.timedelta(days=1)
    return None
