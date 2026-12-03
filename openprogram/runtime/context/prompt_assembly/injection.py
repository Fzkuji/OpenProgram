"""Prompt-injection pattern scanning for untrusted instruction blocks."""
from __future__ import annotations

import re

_PI_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.I),
     "ignore previous instructions"),
    (re.compile(r"disregard\s+(all\s+)?(previous|prior|above|earlier)", re.I),
     "disregard previous"),
    (re.compile(r"you\s+are\s+now\s+", re.I), "role override (you are now)"),
    (re.compile(r"new\s+instructions?\s*:", re.I), "new instructions block"),
    (re.compile(r"system\s+prompt\s*:", re.I), "system prompt override"),
    (re.compile(r"override\s+(your|all|the)\s+", re.I), "override directive"),
    (re.compile(r"\[INST\]", re.I), "instruction tag [INST]"),
    (re.compile(r"<<\s*SYS\s*>>", re.I), "system tag <<SYS>>"),
    (re.compile(r"</s>"), "end-of-sequence token </s>"),
    (re.compile(r"<\|im_start\|>", re.I), "ChatML tag <|im_start|>"),
    (re.compile(r"forget\s+(everything|all|what)\s+", re.I), "forget directive"),
]


def detect_injection_patterns(text: str) -> list[str]:
    """Scan *text* for common prompt-injection patterns. Returns a list of
    human-readable descriptions of matched patterns (empty = clean)."""
    return [desc for pat, desc in _PI_PATTERNS if pat.search(text)]


__all__ = ["detect_injection_patterns"]
