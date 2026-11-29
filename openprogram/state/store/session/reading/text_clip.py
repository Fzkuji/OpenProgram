"""Cut text to a character budget for prompts, previews and labels."""
from __future__ import annotations

from typing import Any


def clip_with_count(text: Any, limit: int) -> str:
    """``text`` stripped and cut to ``limit`` characters, naming how many were dropped."""
    s = "" if text is None else str(text)
    s = s.strip()
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n… [+{len(s) - limit} chars truncated]"


def shorten(text: Any, limit: int, *, fold_whitespace: bool = True) -> str:
    """``text`` in at most ``limit`` characters, ending with ``…`` when it was cut.

    ``fold_whitespace`` puts the text on one line with single spaces;
    otherwise only the ends are stripped.
    """
    s = "" if text is None else str(text)
    s = " ".join(s.split()) if fold_whitespace else s.strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"
