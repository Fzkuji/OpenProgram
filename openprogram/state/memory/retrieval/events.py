"""The events of a memory: what a search ranks and returns.

An event is one cited claim of a block: a paragraph citing two things in two
places is two events, ``<block>:1`` and ``<block>:2``. A paragraph that cites
nothing (a person's note, a file another tool wrote) is one event under its
own ID, with no refs and its ``origin`` saying where it came from. Timeline
files are left out because they repeat the Topics, and the conversations a
Topic cites stay in the chat history.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from ..markdown.models import MemoryUnit

_TEMPORAL_VALUE_RE = re.compile(r"\d{4}(?:-\d{2}(?:-\d{2})?)?")
_COMMENT_RE = re.compile(r"<!--.*?-->")
_MARKDOWN_LINK_RE = re.compile(r"\[([^]]+)\]\(([^)]+)\)")


@dataclass(frozen=True)
class MemoryEvent:
    event_id: str
    path: str
    line: int
    headings: list[str]
    date: str
    dates: list[str]
    content: str
    refs: list[str]
    # ``cited``, ``person`` or ``outside``: see ``MemoryUnit.origin``.
    origin: str = "cited"


def _clean_markdown(text: str) -> str:
    text = _MARKDOWN_LINK_RE.sub(r"\1", text)
    text = _COMMENT_RE.sub(" ", text)
    return " ".join(text.split())


def temporal_bounds(value: str) -> tuple[date, date]:
    """Expand a year, month, or day to a half-open calendar interval."""
    value = str(value).strip()
    if not _TEMPORAL_VALUE_RE.fullmatch(value):
        raise ValueError(f"invalid temporal value: {value}")
    parts = value.split("-")
    year = int(parts[0])
    try:
        if len(parts) == 1:
            return date(year, 1, 1), date(year + 1, 1, 1)
        month = int(parts[1])
        start = date(year, month, int(parts[2]) if len(parts) == 3 else 1)
        if len(parts) == 3:
            return start, start + timedelta(days=1)
        end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
        return start, end
    except ValueError as error:
        raise ValueError(f"invalid temporal value: {value}") from error


def path_prefix_of(path_prefix: str) -> str:
    """Resolve a search prefix against the indexed roots.

    A prefix may name the root ("topics"), a path under it
    ("topics/tooling"), or a path relative to topics ("tooling"). Compare the
    bare root name, not the slash-stripped string: stripping "topics/" down to
    "topics" and then testing for a "topics/" prefix fails, which silently
    rewrote the most common query into "topics/topics" and matched nothing.
    """
    normalized = path_prefix.strip().strip("/")
    if not normalized:
        return ""
    head = normalized.split("/", 1)[0]
    if head == "topics":
        return normalized
    return f"topics/{normalized}"


def time_window(
    date_from: str | None, date_to: str | None
) -> tuple[date | None, date | None] | None:
    if not date_from and not date_to:
        return None
    try:
        start = temporal_bounds(date_from)[0] if date_from else None
    except ValueError as error:
        raise ValueError(f"invalid date_from: {date_from}") from error
    try:
        end = temporal_bounds(date_to)[1] if date_to else None
    except ValueError as error:
        raise ValueError(f"invalid date_to: {date_to}") from error
    if start is not None and end is not None and start >= end:
        raise ValueError("date_from must not be after date_to")
    return start, end


def unit_events(units: list[MemoryUnit]) -> list[MemoryEvent]:
    """Every paragraph of ``units`` as events: one per cited claim, or one
    for the whole paragraph when it cites nothing.

    Whatever a Topic file holds is memory and is found by search; whether
    it cites is said in the result, not decided by admission. A merged
    paragraph is one unit per absorbed ID; its events go under the last,
    its own.
    """
    own: dict[tuple[str, int], MemoryUnit] = {}
    for unit in units:
        own[(unit.topic_path, unit.created_order)] = unit
    events = []
    for unit in own.values():
        if not unit.source_refs:
            content = _clean_markdown(unit.content)
            if content:
                events.append(MemoryEvent(
                    event_id=unit.memory_id,
                    path=f"topics/{unit.topic_path}",
                    line=unit.line,
                    headings=list(unit.headings),
                    date="",
                    dates=[],
                    content=content,
                    refs=[],
                    origin=unit.origin,
                ))
            continue
        claims: dict[int, list] = {}
        for annotation in unit.evidence:
            claims.setdefault(annotation.claim, []).append(annotation)
        for claim, annotations in sorted(claims.items()):
            dates = list(dict.fromkeys(a.when for a in annotations if a.when))
            refs = list(dict.fromkeys(
                ref for a in annotations for ref in a.source_refs
            ))
            content = _clean_markdown(annotations[0].quote)
            if not content or not refs:
                continue
            if dates and not content.startswith("["):
                content = f"[{'; '.join(dates)}] {content}"
            events.append(MemoryEvent(
                event_id=f"{unit.memory_id}:{claim}",
                path=f"topics/{unit.topic_path}",
                line=unit.line,
                headings=list(unit.headings),
                date=dates[0] if dates else "",
                dates=dates,
                content=content,
                refs=refs,
            ))
    return events


__all__ = ["MemoryEvent", "path_prefix_of", "temporal_bounds", "time_window", "unit_events"]
