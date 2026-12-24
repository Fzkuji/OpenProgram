"""A chat's preview line: the words of its latest user message, as the
chat lists show them under the title. A list that shows who spoke last
shows the last reply's line too (``reply_preview``).

A message can carry wrapping that is not words the person wrote: the
envelope OpenProgram sends an outside agent the owner's words in, and the
``<pasted_content>`` tags an imported Claude conversation keeps around
pasted text. The preview shows the words alone, on one line, cut at 80
characters. A file is named only by a message without words."""

from __future__ import annotations

import re

from collections.abc import Iterable

from openprogram.state.authority import unwrap_owner_input

_PASTED_TAG = re.compile(r"</?pasted_content\b[^>]*>?")
_SPACES = re.compile(r"\s+")
# What Markdown writes around words: what begins a line, a fence, and the marks of bold, struck and code.
_LINE_MARK = re.compile(r"^[ \t]*(?:#{1,6}[ \t]+|>[ \t]?|[-*+][ \t]+|```.*$)", re.MULTILINE)
_MARK = re.compile(r"\*\*|~~|`")
_LINK = re.compile(r"!?\[([^\]\n]*)\]\([^)\n]*\)")


def message_preview(text: str) -> str:
    """The preview line for a user message's text (also safe to apply to
    a preview already made: it changes nothing then)."""
    words = unwrap_owner_input(str(text or ""))
    if "[attach" in words:      # what a marker begins with; nothing that starts the program needs the module
        from openprogram.state.messages.attachment_markers import markers_as_names, strip_markers
        words = strip_markers(words) if strip_markers(words).strip() else markers_as_names(words)
    words = _PASTED_TAG.sub(" ", words)
    words = _SPACES.sub(" ", words).strip()
    return (words[:77] + "…") if len(words) > 80 else words


def reply_preview(texts: Iterable[str]) -> str:
    """The line for a reply, given its passages: how the first with words
    begins, without the marks of its Markdown."""
    for text in texts:
        words = _LINK.sub(r"\1", _LINE_MARK.sub(" ", str(text or "")[:2000]))
        words = _SPACES.sub(" ", _MARK.sub("", words)).strip()
        if words:
            return (words[:77] + "…") if len(words) > 80 else words
    return ""
