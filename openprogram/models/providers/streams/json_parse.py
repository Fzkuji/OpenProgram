"""
Partial JSON parsing for streaming tool arguments — mirrors packages/ai/src/utils/json-parse.ts
"""
from __future__ import annotations

import json
from typing import Any


def parse_streaming_json(text: str) -> dict[str, Any]:
    """
    Parse potentially incomplete JSON from a streaming response.
    Returns empty dict {} on failure (mirrors TS behavior).
    """
    result = parse_partial_json(text)
    return result if result is not None else {}  # Return {} instead of None


def parse_partial_json(text: str) -> dict[str, Any] | None:
    """
    Parse potentially incomplete JSON from a streaming response.

    Tries exact parse first, then attempts to fix common truncation issues.
    Returns None if the text cannot be parsed even partially.
    """
    if not text or not text.strip():
        return None

    # Try exact parse first
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # Try to complete truncated JSON by closing open structures
    fixed = _try_fix_json(text)
    if fixed is not None:
        return fixed

    return None


def _try_fix_json(text: str) -> dict[str, Any] | None:
    """Attempt to fix truncated JSON by closing unclosed delimiters."""
    stripped = text.strip()

    # Must start with {
    if not stripped.startswith("{"):
        return None

    # Count open/close braces and brackets, handle strings
    stack: list[str] = []
    in_string = False
    escape_next = False

    for char in stripped:
        if escape_next:
            escape_next = False
            continue
        if char == "\\" and in_string:
            escape_next = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if char == "{":
            stack.append("}")
        elif char == "[":
            stack.append("]")
        elif char in ("}",  "]"):
            if stack and stack[-1] == char:
                stack.pop()

    # Close unclosed string literal (dropping a dangling trailing escape)
    if in_string:
        if escape_next and stripped.endswith("\\"):
            stripped = stripped[:-1]
        stripped += '"'

    # Close unclosed structures
    closing = "".join(reversed(stack))
    candidate = stripped + closing

    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        return None


class StreamingJsonAccumulator:
    """Amortized O(N) accumulator and partial parser for streamed tool arguments."""

    def __init__(self, parse_interval_bytes: int = 256) -> None:
        self._chunks: list[str] = []
        self._last_parsed: dict[str, Any] = {}
        self._bytes_since_parse = 0
        self._total_chars = 0
        self._parse_interval_bytes = parse_interval_bytes
        self._depth = 0
        self._in_string = False
        self._escape_next = False
        self._dirty = False

    @property
    def raw_text(self) -> str:
        """Return the concatenated JSON text received so far."""
        if len(self._chunks) > 1:
            joined = "".join(self._chunks)
            self._chunks[:] = [joined]
        return self._chunks[0] if self._chunks else ""

    def feed(self, delta: str) -> dict[str, Any]:
        """Append a JSON delta and return the latest parsed argument dict."""
        if not delta:
            return self._last_parsed
        self._chunks.append(delta)
        self._bytes_since_parse += len(delta)
        self._total_chars += len(delta)
        self._dirty = True
        for char in delta:
            if self._escape_next:
                self._escape_next = False
                continue
            if char == "\\" and self._in_string:
                self._escape_next = True
                continue
            if char == '"':
                self._in_string = not self._in_string
                continue
            if self._in_string:
                continue
            if char in ("{", "["):
                self._depth += 1
            elif char in ("}", "]") and self._depth > 0:
                self._depth -= 1

        balanced_root = not self._in_string and self._depth == 0
        if balanced_root or (self._total_chars <= 512 and len(self._chunks) <= 8) or (
            self._bytes_since_parse >= self._parse_interval_bytes
        ):
            self._reparse()
        return self._last_parsed

    def _reparse(self) -> None:
        text = "".join(self._chunks)
        if len(self._chunks) > 1:
            self._chunks[:] = [text]
        parsed = parse_partial_json(text)
        if isinstance(parsed, dict):
            self._last_parsed = parsed
        self._bytes_since_parse = 0
        self._dirty = False

    def finalize(self, raw_text: str | None = None) -> dict[str, Any]:
        """Return the final parsed JSON dict (or ``{}`` if invalid)."""
        if raw_text is not None:
            return parse_streaming_json(raw_text)
        if not self._chunks:
            return {}
        if self._dirty:
            self._reparse()
        return self._last_parsed
