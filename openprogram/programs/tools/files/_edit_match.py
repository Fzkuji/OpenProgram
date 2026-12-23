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

import difflib
import io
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
_IDENT_RE = re.compile(r"[A-Za-z0-9_]{3,}")

_MAX_DIAG_FILE_LINES = 8000
_MAX_DIAG_FILE_CHARS = 512_000
_MAX_DIAG_NEEDLE_LINES = 80
_MAX_DIAG_NEEDLE_CHARS = 8192
_TOP_K_CANDIDATES = 24
_MIN_SIMILARITY_RATIO = 0.45


@dataclass
class EditMatch:
    """Outcome of :func:`plan_edit`."""

    status: str                      # "matched" | "not_found" | "ambiguous"
    new_text: str | None = None
    count: int = 0
    normalizations: list[str] = field(default_factory=list)
    line_numbers: list[int] = field(default_factory=list)

    def note(self) -> str:
        """``"; matched after normalizing X and Y"`` or ``""``."""
        if not self.normalizations:
            return ""
        return "; matched after normalizing " + " and ".join(self.normalizations)


def _line_numbers_for_offsets(
    text: str, offsets: list[int], *, limit: int = 10,
) -> list[int]:
    """Return 1-based line numbers for up to ``limit`` character offsets."""
    return [text.count("\n", 0, pos) + 1 for pos in offsets[:limit]]


def format_line_list(line_numbers: list[int], total_count: int) -> str:
    """Format ambiguous match line numbers as a concise parenthetical list."""
    if not line_numbers:
        return ""
    joined = ", ".join(str(n) for n in line_numbers)
    ellipsis = ", ..." if total_count > len(line_numbers) else ""
    return f" (at lines {joined}{ellipsis})"


def plan_edit(text: str, old: str, new: str, replace_all: bool = False) -> EditMatch:
    """Return the edited text, or why ``old`` has no single target."""
    count = text.count(old) if old else 0
    if count:
        if count > 1 and not replace_all:
            offsets = _find_all(text, old)
            return EditMatch(
                "ambiguous",
                count=count,
                line_numbers=_line_numbers_for_offsets(text, offsets),
            )
        if "\n" not in old and line_ending(text) == "\r\n":
            # Lines added to a CRLF file end as its other lines do. An ``old``
            # with line ends of its own says what they are, so ``new`` may
            # change them.
            new = new.replace("\r\n", "\n").replace("\n", "\r\n")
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
            line_numbers = _line_numbers_for_offsets(work, [s for s, _ in spans])
            return EditMatch(
                "ambiguous",
                count=len(spans),
                normalizations=notes,
                line_numbers=line_numbers,
            )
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


def split_lines(text: str) -> list[tuple[str, str]]:
    """``(line, its own terminator)`` for every line; joined, they are ``text``.

    ``\\n``, ``\\r\\n`` and a lone ``\\r`` end a line, as in the page ``read``
    shows. ``str.splitlines`` also breaks at a form feed, U+2028 and others,
    which are content.
    """
    rows = []
    for row in io.StringIO(text, newline=""):
        line = row.removesuffix("\n").removesuffix("\r")
        rows.append((line, row[len(line):]))
    return rows


def line_texts(text: str) -> list[str]:
    """The lines of :func:`split_lines` without their terminators."""
    return [line for line, _end in split_lines(text)]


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


# ---- bounded closest-match diagnostics (never auto-applied) ---------------


def _leading_ws(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def _indentation_hint(file_slice: list[str], needle_lines: list[str]) -> str:
    """Describe leading-whitespace mismatch between matching stripped lines."""
    for f_ln, n_ln in zip(file_slice, needle_lines):
        if not f_ln.strip() and not n_ln.strip():
            continue
        f_ws, n_ws = _leading_ws(f_ln), _leading_ws(n_ln)
        if f_ws == n_ws:
            continue
        if ("\t" in f_ws) != ("\t" in n_ws):
            kind = "tabs" if "\t" in f_ws else "spaces"
            return f"indentation differs: file uses {kind}"
        return (
            f"indentation differs: file has {len(f_ws)} leading "
            f"char{'s' if len(f_ws) != 1 else ''}, expected {len(n_ws)}"
        )
    return "indentation differs"


def _first_diff_hint(
    file_slice: list[str], needle_lines: list[str], start_idx: int,
) -> str:
    """Return a concise root-cause hint comparing the closest window vs needle."""
    window_joined = "\n".join(file_slice)
    needle_joined = "\n".join(needle_lines)
    if needle_joined.lower() == window_joined.lower():
        return "case differs"
    for offset, n_ln in enumerate(needle_lines):
        if offset >= len(file_slice):
            return f"missing trailing lines near line {start_idx + len(file_slice)}"
        if file_slice[offset] != n_ln:
            return f"first difference at line {start_idx + offset + 1}"
    if len(file_slice) > len(needle_lines):
        return f"extra lines around line {start_idx + len(needle_lines) + 1}"
    return ""


def _format_preview_block(
    lines: list[str],
    start: int,
    end: int,
    header: str,
    *,
    max_preview_lines: int,
    max_preview_chars: int,
) -> str:
    """Render a read-style numbered snippet bounded by lines and chars."""
    out = [header]
    used_chars = len(header)
    shown = 0
    total = end - start
    for idx in range(start, end):
        if shown >= max_preview_lines:
            break
        formatted = f"{idx + 1:>6}\t{lines[idx]}"
        if len(formatted) > 220:
            formatted = formatted[:217] + "..."
        if shown > 0 and used_chars + len(formatted) + 1 > max_preview_chars:
            break
        out.append(formatted)
        used_chars += len(formatted) + 1
        shown += 1
    if shown < total:
        out.append(f"... ({total - shown} more line{'s' if total - shown != 1 else ''})")
    return "\n".join(out)


def _strip_edge_blanks(lines: list[str]) -> list[str]:
    lo, hi = 0, len(lines)
    while lo < hi and not lines[lo].strip():
        lo += 1
    while hi > lo and not lines[hi - 1].strip():
        hi -= 1
    return lines[lo:hi]


def _candidate_windows(lines: list[str], needle_lines: list[str]) -> list[tuple[int, int]]:
    """Select up to ``_TOP_K_CANDIDATES * 2`` candidate (start, length) windows."""
    n_lines = len(lines)
    m = min(len(needle_lines), n_lines)
    lengths = [m]
    if m >= 2:
        lengths.append(m - 1)
    if m + 1 <= n_lines:
        lengths.append(m + 1)

    anchors = _strip_edge_blanks(needle_lines) or needle_lines
    needle_tokens = set(_IDENT_RE.findall("\n".join(anchors).lower()))
    needle_stripped = {ln.strip().lower() for ln in anchors if ln.strip()}

    if n_lines <= 300 and m == n_lines:
        return [(0, m)]

    scores: list[int] = [0] * n_lines
    best_line_idx = -1
    best_line_score = 0
    for idx, line in enumerate(lines):
        stripped = line.strip().lower()
        score = 3 if stripped in needle_stripped else 0
        if needle_tokens and stripped:
            line_tokens = set(_IDENT_RE.findall(stripped))
            if line_tokens:
                score += min(6, len(needle_tokens & line_tokens))
        scores[idx] = score
        if score > best_line_score:
            best_line_score = score
            best_line_idx = idx

    candidates: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    max_candidates = _TOP_K_CANDIDATES * 2

    def _add(start: int, wlen: int) -> None:
        if len(candidates) >= max_candidates:
            return
        start = max(0, min(start, n_lines - wlen))
        key = (start, wlen)
        if key not in seen:
            seen.add(key)
            candidates.append(key)

    if best_line_score > 0:
        ranked: list[tuple[int, int]] = []
        win_sum = sum(scores[:m])
        if win_sum > 0:
            ranked.append((win_sum, 0))
        for start in range(1, n_lines - m + 1):
            win_sum += scores[start + m - 1] - scores[start - 1]
            if win_sum > 0:
                ranked.append((win_sum, start))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        top_starts = [start for _score, start in ranked[:_TOP_K_CANDIDATES]]
        if best_line_idx >= 0:
            top_starts.insert(0, max(0, min(best_line_idx, n_lines - m)))
        for start in top_starts:
            for wlen in lengths:
                _add(start, wlen)
                if start > 0 and wlen != m:
                    _add(start - 1, wlen)
    elif n_lines <= 200:
        max_start = max(0, n_lines - m)
        step = max(1, (max_start + 1) // max(1, _TOP_K_CANDIDATES))
        for start in range(0, max_start + 1, step):
            _add(start, m)

    return candidates


def format_line_window_diagnostic(
    lines: list[str],
    before_lines: list[str],
    *,
    max_preview_lines: int = 12,
    max_preview_chars: int = 1200,
) -> str:
    """Locate the closest matching window in ``lines`` for diagnostic display."""
    max_preview_lines = max(1, int(max_preview_lines))
    max_preview_chars = max(120, int(max_preview_chars))
    if not lines or not before_lines:
        return ""
    if len(lines) > _MAX_DIAG_FILE_LINES or len(before_lines) > _MAX_DIAG_NEEDLE_LINES:
        return ""
    if (
        sum(len(ln) + 1 for ln in lines) > _MAX_DIAG_FILE_CHARS
        or sum(len(ln) + 1 for ln in before_lines) > _MAX_DIAG_NEEDLE_CHARS
    ):
        return ""

    needle_lines = list(before_lines)
    if all(_READ_PREFIX.match(ln) for ln in needle_lines if ln):
        needle_lines = [_READ_PREFIX.sub("", ln, count=1) for ln in needle_lines]
    if not any(ln.strip() for ln in needle_lines):
        return ""

    # Fast Path A: deterministic indentation-only mismatch.
    m = len(needle_lines)
    if m <= len(lines):
        needle_stripped = [ln.strip() for ln in needle_lines]
        file_stripped = [ln.strip() for ln in lines]
        for start in range(len(lines) - m + 1):
            if file_stripped[start : start + m] == needle_stripped:
                end = start + m
                ratio = difflib.SequenceMatcher(
                    None, "\n".join(needle_lines), "\n".join(lines[start:end]),
                ).ratio()
                hint = _indentation_hint(lines[start:end], needle_lines)
                header = (
                    f"Closest match in file (lines {start + 1}-{end}, "
                    f"{round(ratio * 100)}% similar; {hint}):"
                )
                return _format_preview_block(
                    lines, start, end, header,
                    max_preview_lines=max_preview_lines,
                    max_preview_chars=max_preview_chars,
                )

    # Fast Path B: bounded two-stage similarity search.
    needle_joined = "\n".join(needle_lines)
    best_ratio = 0.0
    best_start = -1
    best_end = -1
    for start, wlen in _candidate_windows(lines, needle_lines):
        end = start + wlen
        ratio = difflib.SequenceMatcher(
            None, needle_joined, "\n".join(lines[start:end]),
        ).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_start = start
            best_end = end

    if best_start < 0 or best_ratio < _MIN_SIMILARITY_RATIO:
        return ""

    hint = _first_diff_hint(lines[best_start:best_end], needle_lines, best_start)
    hint_suffix = f"; {hint}" if hint else ""
    header = (
        f"Closest match in file (lines {best_start + 1}-{best_end}, "
        f"{round(best_ratio * 100)}% similar{hint_suffix}):"
    )
    return _format_preview_block(
        lines, best_start, best_end, header,
        max_preview_lines=max_preview_lines,
        max_preview_chars=max_preview_chars,
    )


def format_not_found_diagnostic(
    text: str,
    needle: str,
    *,
    max_preview_lines: int = 12,
    max_preview_chars: int = 1200,
) -> str:
    """Locate the closest matching snippet for a failed ``edit`` target."""
    if not text or not needle:
        return ""
    if len(text) > _MAX_DIAG_FILE_CHARS or len(needle) > _MAX_DIAG_NEEDLE_CHARS:
        return ""
    lines = text.replace("\r\n", "\n").split("\n")
    needle_lf = needle.replace("\r\n", "\n")
    needle_lines = needle_lf.split("\n")
    if needle_lf.endswith("\n") and len(needle_lines) > 1:
        needle_lines = needle_lines[:-1]
    return format_line_window_diagnostic(
        lines,
        needle_lines,
        max_preview_lines=max_preview_lines,
        max_preview_chars=max_preview_chars,
    )
