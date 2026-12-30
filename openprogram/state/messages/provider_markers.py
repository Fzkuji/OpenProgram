"""Strip model-emitted Private Use Area control markers from display text.

OpenAI Responses / Codex models occasionally leak Private Use Area citation
and UI control envelopes (such as ``\\ue200cite\\ue202turn1view0\\ue201`` or
``\\ue200visualize\\ue202{...}\\ue201``) directly into assistant text.

Stored ``part.text`` must stay untouched so prompt-cache replay sends the
exact bytes the provider produced. This module cleans flat display text
(``reply_text``, stored row ``content``, CLI ``--print``, channels, ACP,
OpenAI-compatible streams, search snippets) while preserving fenced code
blocks and inline code spans — matching
``apps/web/lib/chat/markdown/provider-markers.ts``.
"""
from __future__ import annotations

import json
import re

_HAS_PUA_MARKER = re.compile(r"[\ue200-\ue206]")
_FENCE_OPEN = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
# Complete ``\ue200<tag>(?:\ue202<payload>)?\ue201`` envelopes.
_COMPLETE_ENVELOPE = re.compile(r"\ue200([a-z0-9_-]+)(?:\ue202([^\ue201]*))?\ue201", re.IGNORECASE)
# Incomplete trailing envelope at the end of a streaming chunk before ``\ue201`` arrives.
_TRAILING_OPEN_ENVELOPE = re.compile(r"\ue200(?:[a-z0-9_-]*(?:\ue202[^\ue201]*)?)?$", re.IGNORECASE)
# Standalone PUA highlight/turn delimiters occasionally emitted around cited spans.
_STRAY_PUA = re.compile(r"[\ue203\ue204\ue206]")
# Hard upper bound on a buffered unclosed envelope or inline span in streaming mode.
_MAX_PENDING_ENVELOPE = 4096


def has_provider_markers(src: str) -> bool:
    """Fast check for any OpenAI Private Use Area control marker."""
    return bool(src and _HAS_PUA_MARKER.search(src))


def _replace_envelope(match: re.Match[str]) -> str:
    tag = match.group(1).lower()
    payload = match.group(2)
    # ``\ue200entity\ue202["type","Display Name",...]\ue201`` wraps a human noun;
    # keep its display name so stripping the envelope never drops words.
    if tag == "entity" and payload:
        try:
            parsed = json.loads(payload)
            if isinstance(parsed, list) and len(parsed) > 1 and isinstance(parsed[1], str):
                return parsed[1]
        except ValueError:
            pass
    return ""


def _strip_segment(segment: str, *, strip_trailing_open: bool) -> str:
    if not _HAS_PUA_MARKER.search(segment):
        return segment
    cleaned = _COMPLETE_ENVELOPE.sub(_replace_envelope, segment)
    if strip_trailing_open:
        cleaned = _TRAILING_OPEN_ENVELOPE.sub("", cleaned)
    return _STRAY_PUA.sub("", cleaned)


def _find_closing_ticks(line: str, start: int, count: int) -> int:
    i, n = start, len(line)
    while i < n:
        if line[i] == "`":
            run = 1
            while i + run < n and line[i + run] == "`":
                run += 1
            if run == count:
                return i
            i += run
            continue
        i += 1
    return -1


def _strip_line(line: str, *, strip_trailing_open: bool) -> str:
    if not _HAS_PUA_MARKER.search(line):
        return line
    out: list[str] = []
    i, seg_start, n = 0, 0, len(line)
    while i < n:
        if line[i] == "`":
            ticks = 1
            while i + ticks < n and line[i + ticks] == "`":
                ticks += 1
            close = _find_closing_ticks(line, i + ticks, ticks)
            if close != -1:
                if i > seg_start:
                    out.append(_strip_segment(line[seg_start:i], strip_trailing_open=False))
                out.append(line[i:close + ticks])
                i = seg_start = close + ticks
                continue
            i += ticks
            continue
        i += 1
    if seg_start < n:
        out.append(_strip_segment(line[seg_start:], strip_trailing_open=strip_trailing_open))
    return "".join(out)


def _is_fence_close(line: str, fence_char: str, fence_len: int) -> bool:
    trimmed = line.strip()
    return (
        len(trimmed) >= fence_len
        and trimmed.startswith(fence_char * fence_len)
        and all(ch == fence_char for ch in trimmed)
    )


def strip_provider_markers(src: str, *, strip_trailing_open: bool = True) -> str:
    """Remove OpenAI PUA citation/control markers outside fenced and inline code."""
    if not src or not _HAS_PUA_MARKER.search(src):
        return src
    lines = src.split("\n")
    out: list[str] = []
    fence_char, fence_len, last_idx = "", 0, len(lines) - 1

    for idx, line in enumerate(lines):
        if fence_char:
            out.append(line)
            if _is_fence_close(line, fence_char, fence_len):
                fence_char, fence_len = "", 0
            continue
        if opened := _FENCE_OPEN.match(line):
            marker = opened.group(1)
            fence_char, fence_len = marker[0], len(marker)
            out.append(line)
            continue
        out.append(_strip_line(line, strip_trailing_open=strip_trailing_open and idx == last_idx))
    return "\n".join(out)


class ProviderMarkerStreamFilter:
    """Stateful streaming filter stripping OpenAI PUA markers across deltas.

    Normal prose emits immediately with zero buffering. Only an unclosed
    ``\\ue200...`` envelope (or the remainder of a line where a PUA marker
    appears after an unmatched backtick) is held until closed, terminated by a
    newline/cap, or :meth:`flush` is called.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._fence_char: str = ""
        self._fence_len: int = 0
        self._line_head: str = ""
        self._open_ticks: int = 0
        self._tail_ticks: int = 0
        self._pending_envelope: str = ""
        self._inline_buf: str = ""

    def _record_head(self, text: str) -> None:
        if len(self._line_head) < 32:
            self._line_head += text[:32 - len(self._line_head)]

    def _commit_tail_ticks(self) -> None:
        if not self._tail_ticks:
            return
        ticks, self._tail_ticks = self._tail_ticks, 0
        if self._open_ticks == 0:
            self._open_ticks = ticks
        elif ticks == self._open_ticks:
            self._open_ticks = 0

    def _flush_buffers(self, *, strip_trailing_open: bool) -> str:
        out: list[str] = []
        if self._pending_envelope:
            out.append(_strip_segment(self._pending_envelope, strip_trailing_open=strip_trailing_open))
            self._pending_envelope = ""
        if self._inline_buf:
            ticks = self._open_ticks
            cleaned = _strip_line("`" * ticks + self._inline_buf, strip_trailing_open=strip_trailing_open)
            out.append(cleaned[ticks:])
            self._inline_buf = ""
        return "".join(out)

    def _finish_line(self) -> None:
        if self._fence_char:
            if _is_fence_close(self._line_head, self._fence_char, self._fence_len):
                self._fence_char, self._fence_len = "", 0
        elif opened := _FENCE_OPEN.match(self._line_head):
            marker = opened.group(1)
            self._fence_char, self._fence_len = marker[0], len(marker)
        self._line_head = ""
        self._open_ticks = 0
        self._tail_ticks = 0

    def feed(self, chunk: str) -> str:
        """Clean one streamed text chunk and return text ready to emit."""
        if not chunk:
            return ""
        # Fast path: no open state and no PUA / fence / inline-code characters.
        if (
            not self._pending_envelope
            and not self._inline_buf
            and not self._tail_ticks
            and not self._open_ticks
            and not self._fence_char
            and not _HAS_PUA_MARKER.search(chunk)
            and "`" not in chunk
            and "~" not in chunk
            and "\n" not in chunk
        ):
            self._record_head(chunk)
            return chunk

        out: list[str] = []
        i, n = 0, len(chunk)

        while i < n:
            ch = chunk[i]
            if self._tail_ticks and ch != "`":
                self._commit_tail_ticks()

            if ch == "\n":
                out.append(self._flush_buffers(strip_trailing_open=False))
                self._finish_line()
                out.append("\n")
                i += 1
                continue

            if self._fence_char:
                nl = chunk.find("\n", i)
                part = chunk[i:] if nl == -1 else chunk[i:nl]
                self._record_head(part)
                out.append(part)
                i = n if nl == -1 else nl
                continue

            if self._inline_buf:
                nl = chunk.find("\n", i)
                stop = n if nl == -1 else nl
                part = chunk[i:stop]
                self._inline_buf += part
                self._record_head(part)
                i = stop
                if len(self._inline_buf) > _MAX_PENDING_ENVELOPE:
                    out.append(self._flush_buffers(strip_trailing_open=False))
                    self._open_ticks = 0
                continue

            if self._pending_envelope:
                end = chunk.find("\ue201", i)
                nl = chunk.find("\n", i)
                if end != -1 and (nl == -1 or end < nl):
                    part = chunk[i:end + 1]
                    self._pending_envelope += part
                    self._record_head(part)
                    out.append(self._flush_buffers(strip_trailing_open=False))
                    i = end + 1
                    continue
                stop = n if nl == -1 else nl
                part = chunk[i:stop]
                self._pending_envelope += part
                self._record_head(part)
                i = stop
                if len(self._pending_envelope) > _MAX_PENDING_ENVELOPE:
                    out.append(self._flush_buffers(strip_trailing_open=False))
                continue

            if ch == "`":
                j = i
                while j < n and chunk[j] == "`":
                    j += 1
                run = chunk[i:j]
                self._record_head(run)
                out.append(run)
                self._tail_ticks += j - i
                if j < n:
                    self._commit_tail_ticks()
                i = j
                continue

            if "\ue200" <= ch <= "\ue206":
                self._record_head(ch)
                if self._open_ticks > 0:
                    self._inline_buf = ch
                elif ch == "\ue200":
                    self._pending_envelope = ch
                elif ch not in ("\ue203", "\ue204", "\ue206"):
                    out.append(ch)
                i += 1
                continue

            j = i + 1
            while j < n and chunk[j] != "\n" and chunk[j] != "`" and not ("\ue200" <= chunk[j] <= "\ue206"):
                j += 1
            part = chunk[i:j]
            self._record_head(part)
            out.append(part)
            i = j

        return "".join(out)

    def flush(self) -> str:
        """Flush any buffered tail at block/turn end, dropping incomplete envelopes."""
        flushed = self._flush_buffers(strip_trailing_open=True)
        self._open_ticks = 0
        self._tail_ticks = 0
        return flushed


__all__ = [
    "ProviderMarkerStreamFilter",
    "has_provider_markers",
    "strip_provider_markers",
]
