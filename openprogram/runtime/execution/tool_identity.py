"""Call identifiers shared by execution journal validation and tool dispatch."""
from __future__ import annotations

from collections.abc import Iterable


def validate_call_ids(values: Iterable[object]) -> None:
    """A decision must map each tool receipt to exactly one requested call."""
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str) or not value.strip() or value in seen:
            raise ValueError("each tool call ID must be non-empty and unique within a decision")
        seen.add(value)
