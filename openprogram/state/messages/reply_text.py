"""A reply's flat text: its text passages, read in order.

A reply is a list of blocks (text, thinking, tool calls, steering messages).
The chat draws the blocks; everything else reads one string: the stored
row's ``content``, ``TurnResult.final_text``, CLI ``--print``, a channel
message, a search hit, a title, a copied message.

One rule builds that string, wherever it is built:

* text blocks that follow one another are one passage and are joined as
  they are, byte for byte (a provider splits one stream of text into
  blocks for citations, and a response continued after its output limit
  goes on mid-sentence);
* two passages that a shown block came between (a tool call, a steering
  message, reasoning with text) are separated by a blank line, unless the
  text on either side of the boundary already has whitespace there.

The separator depends only on text already written and on the first
character of the passage that follows, so a reply's flat text only ever
grows at its end while it streams: the stream tap stores the separator as
part of the appended tail, and names it on the frame of the delta that
opens the passage (``separator``) for clients that build the text from
deltas (:func:`stream_text`).
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping

from openprogram.state.messages.provider_markers import (
    ProviderMarkerStreamFilter,
    has_provider_markers,
    strip_provider_markers,
)

#: What separates two passages a shown block came between.
PASSAGE_BREAK = "\n\n"


def passage_separator(before: str, after: str) -> str:
    """What goes between ``before`` and a passage starting with ``after``
    when a shown block came between them."""
    if not before or not after or before[-1].isspace() or after[0].isspace():
        return ""
    return PASSAGE_BREAK


def _kind_and_text(block: Any) -> tuple[Any, str]:
    read = block.get if isinstance(block, Mapping) else lambda name: getattr(block, name, None)
    kind, text = read("type"), read("text")
    if kind == "thinking" and not text:
        # A provider's own reasoning block keeps its text under ``thinking``.
        text = read("thinking")
    return kind, text if isinstance(text, str) else ""


class ReplyText:
    """The flat text of the blocks added so far."""

    def __init__(self) -> None:
        self._closed: list[str] = []
        self._closed_last = ""
        self._open: list[str] = []
        self._open_pua = False
        self._open_emitted = ""
        self._interrupted = False

    def _open_text(self) -> str:
        if not self._open:
            return ""
        raw = "".join(self._open)
        return strip_provider_markers(raw) if self._open_pua else raw

    def _open_with_sep(self) -> str:
        clean = self._open_text()
        if not clean:
            return ""
        return (passage_separator(self._closed_last, clean) if self._closed_last else "") + clean

    def _close_open(self) -> None:
        if not self._open:
            return
        clean = self._open_text()
        self._open.clear()
        self._open_pua = False
        self._open_emitted = ""
        if clean:
            if self._closed_last:
                self._closed.append(passage_separator(self._closed_last, clean))
            self._closed.append(clean)
            self._closed_last = clean

    def _last_text(self) -> str:
        return self._open_text() or self._closed_last

    def add(self, block: Any) -> str:
        """Take the next block of the reply; returns what it appended.

        ``block`` is a stored block (``{"type", "text"}``) or a provider
        content block. Reasoning with no text and unshown runtime notes are
        not shown, so they do not end a passage.
        """
        kind, text = _kind_and_text(block)
        if kind == "note":
            return ""
        if kind != "text":
            if kind != "thinking" or text:
                self.interrupt()
            return ""
        if not text:
            return ""
        if self._interrupted:
            self._close_open()
            self._interrupted = False
        if not self._open_pua and not has_provider_markers(text):
            was_empty = not self._open
            self._open.append(text)
            return (passage_separator(self._closed_last, text) if (was_empty and self._closed_last) else "") + text
        if not self._open_pua:
            self._open_emitted = self._open_with_sep()
            self._open_pua = True
        self._open.append(text)
        now = self._open_with_sep()
        prev, self._open_emitted = self._open_emitted, now
        return now[len(prev):] if now.startswith(prev) else now

    def interrupt(self) -> None:
        """A shown block that is not text came next."""
        self._interrupted = True

    def extend(self, blocks: Iterable[Any]) -> "ReplyText":
        for block in blocks:
            self.add(block)
        return self

    @property
    def text(self) -> str:
        if len(self._closed) > 1:
            self._closed = ["".join(self._closed)]
        return (self._closed[0] if self._closed else "") + self._open_with_sep()


def reply_text(blocks: Iterable[Any] | str | None) -> str:
    """The flat text of a reply's blocks, or of one response's content."""
    if isinstance(blocks, str):
        return strip_provider_markers(blocks)
    return ReplyText().extend(blocks or ()).text


def opening_separator(blocks: list[dict], index: int, opening: str) -> str:
    """The separator before text block ``index`` when it opens with ``opening``.

    Empty unless the block starts a passage after a shown block: the stream
    tap asks this for the first text a block receives.
    """
    before = ReplyText().extend(blocks[:index])
    cleaned = strip_provider_markers(opening)
    return passage_separator(before._last_text(), cleaned or opening) if before._interrupted else ""


def stream_text(event: Mapping, *, marker_filter: ProviderMarkerStreamFilter | None = None) -> str:
    """The flat text a ``text`` stream event adds: its separator, then its delta.

    Pass a per-stream :class:`ProviderMarkerStreamFilter` so OpenAI PUA control
    markers split across deltas are stripped cleanly while fenced and inline
    code blocks remain intact. Without one, complete markers in ``event`` are
    stripped statelessly.
    """
    text = event.get("text")
    if not isinstance(text, str) or not text:
        return ""
    separator = event.get("separator")
    prefix = separator if isinstance(separator, str) else ""
    if marker_filter is not None:
        return marker_filter.feed(prefix + text)
    cleaned = strip_provider_markers(text, strip_trailing_open=False)
    return prefix + cleaned if cleaned else ""


class StreamText:
    """Per-stream flat-text extractor for ``stream_event`` payloads.

    Applies ``separator`` + ``text`` and strips OpenAI PUA markers across split
    deltas, flushing buffered tails at tool/retry boundaries and resetting on
    ``retry(restart=True)``.
    """

    def __init__(self) -> None:
        self._filter = ProviderMarkerStreamFilter()

    def event(self, event: Mapping) -> str:
        """Return any clean text emitted by one ``stream_event`` payload."""
        etype = event.get("type")
        if etype == "text":
            return stream_text(event, marker_filter=self._filter)
        if etype in ("tool_use", "tool_start"):
            return self._filter.flush()
        if etype == "retry":
            if event.get("restart"):
                self._filter.reset()
                return ""
            return self._filter.flush()
        return ""

    def flush(self) -> str:
        return self._filter.flush()

    def reset(self) -> None:
        self._filter.reset()
