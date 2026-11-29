"""Deterministic matching for ``edit`` and ``apply_patch``.

An exact match is always tried first. When it fails, a short chain of
normalizations is tried in order; each one removes a difference that cannot
change which text the model meant:

1. line endings — the file's CRLF/LF style, applied to old and new text;
2. line-number prefixes — the ``"{n:>6}\\t"`` prefixes our ``read`` prints,
   copied into ``old_string`` (and into ``new_string`` when every line of it
   carries one);
3. trailing whitespace — spaces and tabs at the end of each line;
4. typographic quotes — curly and straight quotes compared as equal; the
   replacement is written in the quote style of the matched file text.

Every fallback still needs exactly one target (or ``replace_all``); more
than one is refused just like an ambiguous exact match. There is no
similarity scoring and no model repair call. The chain follows ZCode's
``edit-matchers.ts`` and Maka's ``edit-replace.ts`` but keeps only their
deterministic, lossless steps.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

LINE_ENDINGS = "line endings"
LINE_NUMBERS = "line-number prefixes"
TRAILING_WHITESPACE = "trailing whitespace"
QUOTES = "typographic quotes"

_LEFT_SINGLE, _RIGHT_SINGLE = "‘", "’"
_LEFT_DOUBLE, _RIGHT_DOUBLE = "“", "”"
_STRAIGHTEN = str.maketrans({
    _LEFT_SINGLE: "'", _RIGHT_SINGLE: "'",
    _LEFT_DOUBLE: '"', _RIGHT_DOUBLE: '"',
})
# The prefix ``read`` writes before every line: right-aligned number, tab.
_READ_PREFIX = re.compile(r"^ *\d+\t")
_OPENING_CONTEXT = set(" \t\n\r([{—–")


@dataclass
class EditMatch:
    """Outcome of :func:`plan_edit`."""

    status: str                      # "matched" | "not_found" | "ambiguous"
    new_text: str | None = None
    count: int = 0
    normalizations: list[str] = field(default_factory=list)

    def note(self) -> str:
        """``"; matched after normalizing X and Y"`` or ``""``."""
        if not self.normalizations:
            return ""
        return "; matched after normalizing " + " and ".join(self.normalizations)


def plan_edit(text: str, old: str, new: str, replace_all: bool = False) -> EditMatch:
    """Return the edited text, or why ``old`` has no single target."""
    count = text.count(old) if old else 0
    if count:
        if count > 1 and not replace_all:
            return EditMatch("ambiguous", count=count)
        out = text.replace(old, new) if replace_all else text.replace(old, new, 1)
        return EditMatch("matched", out, count if replace_all else 1)
    if not old:
        return EditMatch("not_found")

    eol = line_ending(text)
    work, old_w, new_w, base = text, old, new, []
    if eol is not None:
        if eol == "\r\n":
            work = text.replace("\r\n", "\n")
        old_w = old.replace("\r\n", "\n")
        new_w = new.replace("\r\n", "\n")
        if old_w != old or (eol == "\r\n" and "\n" in old_w):
            base = [LINE_ENDINGS]

    def finish(out: str) -> str:
        return out.replace("\n", "\r\n") if eol == "\r\n" else out

    strategies = [
        (None, _exact_spans),
        (LINE_NUMBERS, _prefix_spans),
        (TRAILING_WHITESPACE, _trailing_ws_spans),
        (QUOTES, _quote_spans),
    ]
    for name, find in strategies:
        if name is None and not base:
            continue  # identical to the raw exact match already tried
        spans, replacement = find(work, old_w, new_w)
        if not spans:
            continue
        notes = base + ([name] if name else [])
        if len(spans) > 1 and not replace_all:
            return EditMatch("ambiguous", count=len(spans), normalizations=notes)
        if not replace_all:
            spans = spans[:1]
        out = work
        for start, end in reversed(spans):
            out = out[:start] + replacement(out[start:end]) + out[end:]
        return EditMatch("matched", finish(out), len(spans), notes)
    return EditMatch("not_found")


def line_ending(text: str) -> str | None:
    """``"\\r\\n"`` or ``"\\n"`` when the file is consistent, else ``None``."""
    crlf = text.count("\r\n")
    if not crlf:
        return "\n"
    return "\r\n" if crlf == text.count("\n") else None


# ---- strategies: return (spans in ``work``, replacement for a span) -------

def _find_all(hay: str, needle: str) -> list[int]:
    hits, pos = [], 0
    while needle:
        i = hay.find(needle, pos)
        if i < 0:
            break
        hits.append(i)
        pos = i + len(needle)
    return hits


def _exact_spans(work: str, old: str, new: str):
    return [(i, i + len(old)) for i in _find_all(work, old)], lambda _s: new


def strip_read_prefixes(value: str) -> str | None:
    """Drop ``read``'s line-number prefixes when every line has one."""
    lines = value.split("\n")
    body = lines[:-1] if lines and lines[-1] == "" else lines
    if not body or not all(_READ_PREFIX.match(line) for line in body):
        return None
    return "\n".join(_READ_PREFIX.sub("", line, count=1) for line in lines)


def _prefix_spans(work: str, old: str, new: str):
    stripped = strip_read_prefixes(old)
    if stripped is None or not stripped:
        return [], None
    new_stripped = strip_read_prefixes(new)
    replacement = new if new_stripped is None else new_stripped
    return ([(i, i + len(stripped)) for i in _find_all(work, stripped)],
            lambda _s: replacement)


def _rstrip_lines(value: str) -> str:
    return "\n".join(line.rstrip(" \t") for line in value.split("\n"))


def _trailing_ws_spans(work: str, old: str, new: str):
    needle = _rstrip_lines(old)
    if not needle.strip("\n"):
        return [], None
    norm: list[str] = []
    index: list[int] = []
    pos = 0
    lines = work.split("\n")
    for n, line in enumerate(lines):
        kept = line.rstrip(" \t")
        norm.append(kept)
        index.extend(range(pos, pos + len(kept)))
        if n < len(lines) - 1:
            norm.append("\n")
            index.append(pos + len(line))
        pos += len(line) + 1
    hay = "".join(norm)
    spans = [(index[i], index[i + len(needle) - 1] + 1) for i in _find_all(hay, needle)]
    return spans, lambda _s: new


def _quote_spans(work: str, old: str, new: str):
    needle = old.translate(_STRAIGHTEN)
    hay = work.translate(_STRAIGHTEN)  # same length: offsets carry over
    if needle == old and hay == work:
        return [], None
    spans = [(i, i + len(needle)) for i in _find_all(hay, needle)]
    return spans, lambda actual: match_quote_style(actual, new)


def match_quote_style(actual: str, new: str) -> str:
    """Write ``new`` with the quote characters the file's ``actual`` uses."""
    new = new.translate(_STRAIGHTEN)
    if _LEFT_DOUBLE in actual or _RIGHT_DOUBLE in actual:
        new = _curl(new, '"', _LEFT_DOUBLE, _RIGHT_DOUBLE)
    if _LEFT_SINGLE in actual or _RIGHT_SINGLE in actual:
        new = _curl(new, "'", _LEFT_SINGLE, _RIGHT_SINGLE)
    return new


def _curl(value: str, straight: str, left: str, right: str) -> str:
    out = []
    for i, ch in enumerate(value):
        if ch != straight:
            out.append(ch)
            continue
        prev = value[i - 1] if i else ""
        nxt = value[i + 1] if i + 1 < len(value) else ""
        if straight == "'" and prev.isalpha() and nxt.isalpha():
            out.append(right)  # apostrophe: don’t
        elif i == 0 or prev in _OPENING_CONTEXT:
            out.append(left)
        else:
            out.append(right)
    return "".join(out)


# ---- line-window matching for apply_patch hunks ---------------------------

def find_line_window(
    lines: list[str], before: list[str], after: list[str],
) -> tuple[list[int], list[str], list[str]]:
    """Find ``before`` as consecutive whole lines in ``lines``.

    Returns (start indexes, the after-lines to write, normalizations). The
    first strategy with any hit decides; the caller requires exactly one.
    """
    n = len(before)

    def scan(key, wanted):
        return [i for i in range(len(lines) - n + 1)
                if [key(x) for x in lines[i:i + n]] == wanted]

    hits = scan(lambda x: x, before)
    if hits:
        return hits, after, []
    if all(_READ_PREFIX.match(x) for x in before if x):
        stripped = [_READ_PREFIX.sub("", x, count=1) for x in before]
        if stripped != before:
            hits = scan(lambda x: x, stripped)
            if hits:
                return hits, [_READ_PREFIX.sub("", x, count=1) for x in after], [LINE_NUMBERS]
    wanted = [x.rstrip(" \t") for x in before]
    hits = scan(lambda x: x.rstrip(" \t"), wanted)
    if hits:
        return hits, after, [TRAILING_WHITESPACE]
    wanted = [x.translate(_STRAIGHTEN) for x in before]
    hits = scan(lambda x: x.translate(_STRAIGHTEN), wanted)
    if hits:
        actual = "\n".join(lines[hits[0]:hits[0] + n])
        return hits, [match_quote_style(actual, x) for x in after], [QUOTES]
    return [], after, []
