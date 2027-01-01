"""Streaming parser for inline ``<think>...</think>`` and ``<thought>...</thought>`` tags.

Some local inference servers (llama.cpp without ``--reasoning-format``, custom
OpenAI-compatible gateways, or quantized templates) emit reasoning inline inside
``delta.content`` wrapped in ``<think>...</think>`` or ``<thought>...</thought>``
rather than in a structured ``reasoning_content`` field.

Safety invariants:
1. Only recognizes an opening tag at the start of the assistant's text stream
   (ignoring leading whitespace) or immediately after a closed thinking block
   before any normal answer text has been emitted.
2. Once normal answer text starts, transitions permanently to passthrough so
   literal ``<think>`` mentions inside markdown code blocks or prose are never
   misparsed as reasoning blocks.
3. Buffers only the minimal trailing prefix that could complete an open/close
   tag across arbitrary SSE chunk boundaries (e.g. ``"<th"`` + ``"ink>"``).
4. ``flush()`` drains every buffered character on stream end/abort so unclosed
   thinking blocks or partial tag-like suffixes are never lost.
"""
from __future__ import annotations

from typing import Literal

ChunkKind = Literal["thinking", "text"]

_OPEN_TAGS: tuple[tuple[str, str], ...] = (
    ("<think>", "</think>"),
    ("<thought>", "</thought>"),
)
_MAX_OPEN_LEN = max(len(open_tag) for open_tag, _ in _OPEN_TAGS)


def _trailing_prefix_len(text: str, targets: tuple[str, ...]) -> int:
    """Length of the longest suffix of ``text`` that is a proper prefix of any target."""
    low = text.lower()
    best = 0
    for target in targets:
        limit = min(len(low), len(target) - 1)
        for length in range(limit, best, -1):
            if low.endswith(target[:length]):
                best = length
                break
    return best


class InlineThinkStreamParser:
    """Incremental parser splitting leading inline thinking tags from text deltas."""

    def __init__(self) -> None:
        # "start": before any visible text (may open a thinking tag after whitespace)
        # "in_think": currently inside an open tag waiting for ``_close_tag``
        # "passthrough": normal answer text has started; emit everything verbatim
        self._state: Literal["start", "in_think", "passthrough"] = "start"
        self._buf: str = ""
        self._close_tag: str = ""
        self._had_think: bool = False

    def disable(self) -> None:
        """Force passthrough (e.g. when structured reasoning_content is already present)."""
        self._state = "passthrough"

    def feed(self, chunk: str) -> list[tuple[ChunkKind, str]]:
        if not chunk:
            return []
        if self._state == "passthrough" and not self._buf:
            return [("text", chunk)]

        out: list[tuple[ChunkKind, str]] = []
        self._buf += chunk

        while self._buf:
            if self._state == "start":
                stripped = self._buf.lstrip()
                if not stripped:
                    # Wait for the first non-whitespace token before deciding.
                    break
                low = stripped.lower()
                matched_open: tuple[str, str] | None = None
                for open_tag, close_tag in _OPEN_TAGS:
                    if low.startswith(open_tag):
                        matched_open = (open_tag, close_tag)
                        break
                if matched_open is not None:
                    open_tag, close_tag = matched_open
                    self._buf = stripped[len(open_tag):]
                    self._close_tag = close_tag
                    self._state = "in_think"
                    self._had_think = True
                    continue
                # Could ``stripped`` still become one of the opening tags?
                if any(open_tag.startswith(low) for open_tag, _ in _OPEN_TAGS):
                    break
                # Normal answer text started — switch permanently to passthrough.
                emit = stripped if self._had_think else self._buf
                self._buf = ""
                self._state = "passthrough"
                if emit:
                    out.append(("text", emit))
                break

            if self._state == "in_think":
                low = self._buf.lower()
                idx = low.find(self._close_tag)
                if idx != -1:
                    if idx > 0:
                        out.append(("thinking", self._buf[:idx]))
                    self._buf = self._buf[idx + len(self._close_tag):]
                    self._close_tag = ""
                    self._state = "start"
                    continue
                hold = _trailing_prefix_len(self._buf, (self._close_tag,))
                emit_len = len(self._buf) - hold
                if emit_len > 0:
                    out.append(("thinking", self._buf[:emit_len]))
                    self._buf = self._buf[emit_len:]
                break

            # passthrough
            out.append(("text", self._buf))
            self._buf = ""
            break

        return out

    def flush(self) -> list[tuple[ChunkKind, str]]:
        """Flush any buffered text at stream completion or cancellation."""
        if not self._buf:
            return []
        buf = self._buf
        self._buf = ""
        if self._state == "in_think":
            return [("thinking", buf)]
        if self._state == "start" and self._had_think and not buf.strip():
            # Discard pure whitespace left between </think> and EOF.
            return []
        return [("text", buf)]
