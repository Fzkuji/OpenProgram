"""What a plan-limit message says in words: that a plan's allowance is used
up, which window it was, and when it resets.

Outside agents (Claude Code, Codex, Gemini CLI, Antigravity, Cursor) end a
turn with a sentence, not a status code:

* ``Claude AI usage limit reached|1760000000`` (Unix seconds);
* ``You've hit your weekly limit · resets Oct 9 at 5pm (Europe/Berlin)``;
* ``You've hit your usage limit. ... try again in 3 days 4 hours`` or
  ``... try again at 3:05 PM``;
* ``You have exhausted your capacity on this model. Your quota will reset
  after 3h46m55s.``;
* ``You have reached your specified API usage limits. You will regain access
  on 2026-11-01 at 00:00 UTC.``

Pure functions: the text and the current time in, no provider state read.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, tzinfo
from typing import Optional

#: A shorter wait is a request rate, which the retry path waits out itself.
SHORT_WAIT_S = 120.0

_PLAN_LIMIT = re.compile(
    r"\b(?:hit|reached|exceeded) (?:your|the) (?P<name>(?:[\w.\-]+ ){0,3})limits?\b"
    r"|\b(?:usage|session|weekly|monthly|daily|plan|opus|sonnet|5-hour|five-hour) limit reached\b"
    r"|\bexhausted your capacity\b"
    r"|\bquota will reset\b"
    r"|\bquota (?:reached|exhausted)\b",
    re.IGNORECASE,
)
#: Limits of one request, not of a plan ("exceeded the context limit").
_REQUEST_LIMIT = re.compile(r"\b(?:rate|context|token|tokens|output|input|size|length|request|requests|time|turn)\b",
                            re.IGNORECASE)

_EPOCH = re.compile(r"limit reached\|(\d{10,13})\b", re.IGNORECASE)
_REGAIN = re.compile(r"\bregain access on (\d{4}-\d{2}-\d{2}) at (\d{2}:\d{2}) UTC\b", re.IGNORECASE)
_UNIT = r"(?:days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-z])"
_RELATIVE = re.compile(
    rf"\b(?:resets?|try again|retry)\s+(?:in|after)\s+((?:\d+(?:\.\d+)?\s*{_UNIT}[\s,]*(?:and\s+)?)+)", re.IGNORECASE)
_PART = re.compile(rf"(\d+(?:\.\d+)?)\s*({_UNIT})", re.IGNORECASE)
_UNIT_SECONDS = {"d": 86400.0, "h": 3600.0, "m": 60.0, "s": 1.0}

_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_ABSOLUTE = re.compile(
    r"\b(?:resets?|try again)\s+(?:at\s+|on\s+)?"
    rf"(?:(?P<weekday>{'|'.join(_DAYS)})[a-z]*[,\s]+"
    rf"|(?P<month>{'|'.join(_MONTHS)})[a-z]*\.?\s+(?P<day>\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(?P<year>\d{{4}}))?[,\s]+)?"
    r"(?:at\s+)?(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<half>[ap]\.?m\b\.?)?"
    r"(?:\s*\((?P<zone>[A-Za-z0-9_+\-/]+)\))?",
    re.IGNORECASE,
)


def is_plan_limit(text: str) -> bool:
    """Whether a message says a plan's allowance is used up."""
    for match in _PLAN_LIMIT.finditer((text or "").replace("’", "'")):
        if not _REQUEST_LIMIT.search(match.group("name") or ""):
            return True
    return False


def limit_name(text: str) -> Optional[str]:
    """The window a message names, in the words the quota rows use, or None."""
    low = (text or "").lower()
    if re.search(r"\b(?:session|5-hour|five-hour|5h) limit", low):
        return "5h"
    for word, label in (("weekly", "Weekly"), ("daily", "Daily"), ("monthly", "Monthly")):
        if re.search(rf"\b{word} (?:usage )?limit", low):
            return label
    return None


def _zone(name: Optional[str]) -> Optional[tzinfo]:
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - an unknown zone, or no zone data: this computer's time
        return None


def _relative(text: str, now: float) -> Optional[float]:
    match = _RELATIVE.search(text)
    if match is None:
        return None
    seconds = sum(float(value) * _UNIT_SECONDS[unit[0].lower()] for value, unit in _PART.findall(match.group(1)))
    return now + seconds if seconds > 0 else None


def _absolute(text: str, now: float) -> Optional[float]:
    for match in _ABSOLUTE.finditer(text):
        half = (match.group("half") or "")[:1].lower()
        if not half and match.group("minute") is None:
            continue  # "try again 3 times"
        hour, minute = int(match.group("hour")), int(match.group("minute") or 0)
        if half:
            if not 1 <= hour <= 12:
                continue
            hour = hour % 12 + (12 if half == "p" else 0)
        if hour > 23 or minute > 59:
            continue
        current = datetime.fromtimestamp(now, _zone(match.group("zone")))
        at = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if match.group("month"):
            try:
                at = at.replace(year=int(match.group("year") or current.year),
                                month=_MONTHS.index(match.group("month").lower()) + 1, day=int(match.group("day")))
                if match.group("year") is None and at < current - timedelta(days=1):
                    at = at.replace(year=at.year + 1)
            except ValueError:
                continue
        elif match.group("weekday"):
            at += timedelta(days=(_DAYS.index(match.group("weekday").lower()) - at.weekday()) % 7)
            if at <= current:
                at += timedelta(days=7)
        elif at <= current:
            at += timedelta(days=1)
        return at.timestamp()
    return None


def reset_from_text(text: str, now: float) -> Optional[float]:
    """When the limit a message names resets, in Unix seconds, or None.

    A clock time without a zone is this computer's; one that has passed
    today is tomorrow's.
    """
    text = text or ""
    epoch = _EPOCH.search(text)
    if epoch is not None:
        value = float(epoch.group(1))
        return value / 1000.0 if value > 1e11 else value
    regain = _REGAIN.search(text)
    if regain is not None:
        try:
            return datetime.fromisoformat(f"{regain.group(1)}T{regain.group(2)}:00+00:00").timestamp()
        except ValueError:
            return None
    return _relative(text, now) or _absolute(text, now)


def reset_time(row: dict, now: float) -> tuple[float, dict] | None:
    """``(reset, cause)`` when a failed reply's row names a limit that resets, else None."""
    cause = row.get("error_cause") if isinstance(row.get("error_cause"), dict) else {}
    if cause.get("cause") == "quota_exhausted":
        reset = cause.get("resets_at")
    elif cause.get("cause") == "credentials_unavailable":
        # Every key had met its limit before this call: the first one back answers again.
        pinned = cause.get("pinned")
        reset = min((float(key["back_at"]) for key in cause.get("credentials") or ()
                     if key.get("back_at") and key.get("state") in ("cooling", "quota") and pinned in (None, key.get("id"))),
                    default=None)
    elif not cause and row.get("error_reason") == "rate_limit":
        after = row.get("error_retry_after_s")
        reset = now + after if isinstance(after, (int, float)) and not isinstance(after, bool) else None
    else:
        return None
    if not isinstance(reset, (int, float)) or isinstance(reset, bool) or reset <= 0:
        return None
    return float(reset), cause


def is_for_the_person(row: dict) -> bool:
    """Whether the next message would fail as this reply did until the person signs in, tops up or picks another model."""
    cause = row.get("error_cause") if isinstance(row.get("error_cause"), dict) else {}
    return (row.get("status") in ("error", "failed")
            and cause.get("cause") in ("quota_exhausted", "invalid_key", "credentials_unavailable")
            and reset_time(row, 0.0) is None)


__all__ = ["SHORT_WAIT_S", "is_for_the_person", "is_plan_limit", "limit_name", "reset_from_text", "reset_time"]
