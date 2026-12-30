"""Opt-in hash-anchored line addressing (``hashline``) for ``read`` and ``edit``.

When enabled via ``OPENPROGRAM_EDIT_MODE=hashline``, :func:`edit_mode_context`,
or explicit per-call arguments, ``read`` formats every line with a compact
2-character content hash::

    L42#a7: def compute(x):

``edit`` can then target exact line spans by anchor (``anchor_start="42#a7"``,
``anchor_end="45#f2"``), by anchor-range ``old_string`` (``"42#a7..45#f2"`` or
``"L42#a7..L45#f2"``), or by hash-anchored lines copied from ``read``
(``"L42#a7: def compute(x):\\nL43#1c:     return x"``). Every referenced anchor's
2-character content hash is verified against the current file on disk; any stale
hash or out-of-range line number is strictly refused without fuzzy fallback.

Default behavior when opt-in mode is inactive is 100% unchanged.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import io
import os
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

EDIT_MODE_ENV = "OPENPROGRAM_EDIT_MODE"
HASHLINE_MODE = "hashline"
MAX_HASH_LINE_CHARS = 2000

_EDIT_MODE_OVERRIDE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_openprogram_edit_mode_override",
    default=None,
)

# Single anchor for explicit anchor_start/anchor_end: "42#a7", "L42#a7", "L42#a7:"
_ANCHOR_RE = re.compile(r"^\s*[Ll]?(\d+)#([0-9a-fA-F]{2}):?\s*$")
# Single anchor inside old_string (no colon — "L2#8f: " is an explicit empty line, never a bare anchor)
_SINGLE_RANGE_ANCHOR_RE = re.compile(r"^\s*[Ll]?(\d+)#([0-9a-fA-F]{2})\s*$")
# Anchor range: "42#a7..45#f2", "L42#a7..L45#f2", "42#a7-45#f2"
_RANGE_RE = re.compile(
    r"^\s*[Ll]?(\d+)#([0-9a-fA-F]{2})\s*(?:\.\.|-)\s*[Ll]?(\d+)#([0-9a-fA-F]{2})\s*$"
)
# Hash-anchored line from read output: "L42#a7: <content>" (group 3 is str, incl. "" for "L42#a7: ")
# or anchor-only "L42#a7:" (group 3 is None).
_HASHLINE_PREFIX_RE = re.compile(r"^[Ll]?(\d+)#([0-9a-fA-F]{2}):(?: (.*))?$")
# Strict form carrying leading "L" (unambiguous even when global mode is off)
_STRICT_HASHLINE_PREFIX_RE = re.compile(r"^L(\d+)#([0-9a-fA-F]{2}):(?: (.*))?$")
_STRICT_RANGE_RE = re.compile(
    r"^\s*L(\d+)#([0-9a-fA-F]{2})\s*\.\.\s*L(\d+)#([0-9a-fA-F]{2})\s*$"
)


@dataclass(frozen=True)
class HashlineEditResult:
    """Outcome of :func:`plan_hashline_edit`."""

    status: str  # "matched" | "stale" | "invalid" | "noop"
    new_text: str | None = None
    start_line: int = 0
    end_line: int = 0
    error: str | None = None


@contextlib.contextmanager
def edit_mode_context(mode: str | None) -> Iterator[None]:
    """Temporarily override the active edit mode for the current context."""
    token = _EDIT_MODE_OVERRIDE.set(mode)
    try:
        yield
    finally:
        _EDIT_MODE_OVERRIDE.reset(token)


def current_edit_mode(explicit: str | None = None) -> str:
    """Active edit mode (``"hashline"`` or ``""`` for default)."""
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip().lower()
    override = _EDIT_MODE_OVERRIDE.get()
    if override is not None:
        return override.strip().lower()
    return os.environ.get(EDIT_MODE_ENV, "").strip().lower()


def is_hashline_enabled(
    *,
    edit_mode: str | None = None,
    hashline: bool | None = None,
) -> bool:
    """Whether ``hashline`` mode is active for the current call."""
    if hashline is not None:
        return bool(hashline)
    return current_edit_mode(edit_mode) == HASHLINE_MODE


def line_hash(line: str) -> str:
    """Return a deterministic 2-char lowercase hex content hash for one line."""
    clean = line.rstrip("\r\n")[:MAX_HASH_LINE_CHARS]
    return hashlib.blake2s(clean.encode("utf-8"), digest_size=2).hexdigest()[:2]


def format_line(
    lineno: int,
    raw_line: str,
    *,
    display_line: str | None = None,
) -> str:
    """Format a 1-based line as ``L<lineno>#<hh>: <content>``."""
    shown = raw_line if display_line is None else display_line
    return f"L{lineno}#{line_hash(raw_line)}: {shown}"


def format_lines(lines: Sequence[str], *, start_line: int = 1) -> list[str]:
    """Format a sequence of lines with 1-based ``L<n>#<hh>: `` prefixes."""
    return [format_line(start_line + idx, line) for idx, line in enumerate(lines)]


def parse_anchor(token: str) -> tuple[int, str]:
    """Parse ``"42#a7"`` or ``"L42#a7"`` into ``(42, "a7")``; raises ``ValueError``."""
    if not isinstance(token, str):
        raise ValueError(f"invalid hashline anchor {token!r}; expected '<line>#<2-hex>' (e.g. '42#a7')")
    match = _ANCHOR_RE.match(token)
    if not match:
        raise ValueError(f"invalid hashline anchor {token!r}; expected '<line>#<2-hex>' (e.g. '42#a7')")
    lineno = int(match.group(1))
    if lineno < 1:
        raise ValueError(f"invalid hashline line number {lineno}; lines are 1-based")
    return lineno, match.group(2).lower()


def parse_anchor_range(
    spec: str,
    *,
    strict_prefix: bool = False,
) -> tuple[tuple[int, str], tuple[int, str]] | None:
    """Parse ``"42#a7..45#f2"`` / ``"L42#a7..L45#f2"`` / ``"42#a7"`` into ``((s, hs), (e, he))``."""
    if not isinstance(spec, str) or "\n" in spec or "\r" in spec:
        return None
    if strict_prefix:
        match = _STRICT_RANGE_RE.match(spec)
        if not match:
            return None
        s_ln, s_h, e_ln, e_h = int(match.group(1)), match.group(2).lower(), int(match.group(3)), match.group(4).lower()
        if s_ln < 1 or e_ln < 1:
            return None
        return (s_ln, s_h), (e_ln, e_h)
    match = _RANGE_RE.match(spec)
    if match:
        s_ln, s_h, e_ln, e_h = int(match.group(1)), match.group(2).lower(), int(match.group(3)), match.group(4).lower()
        if s_ln < 1 or e_ln < 1:
            return None
        return (s_ln, s_h), (e_ln, e_h)
    single = _SINGLE_RANGE_ANCHOR_RE.match(spec)
    if single:
        ln, h = int(single.group(1)), single.group(2).lower()
        if ln < 1:
            return None
        return (ln, h), (ln, h)
    return None


def parse_hashlined_lines(
    value: str,
    *,
    strict_prefix: bool = False,
) -> list[tuple[int, str, str | None]] | None:
    """Parse a block of ``L42#a7: <content>`` lines into ``[(lineno, hash, text_or_none), ...]``.

    Preserves the distinction between an explicit empty line ``"L42#a7: "``
    (``text == ""``) and an anchor-only prefix ``"L42#a7:"`` (``text is None``)
    so empty-line hash collisions cannot silently bypass content verification.
    """
    if not isinstance(value, str) or not value:
        return None
    raw_lines = value.replace("\r\n", "\n").split("\n")
    body = raw_lines[:-1] if len(raw_lines) > 1 and raw_lines[-1] == "" else raw_lines
    if not body:
        return None
    pattern = _STRICT_HASHLINE_PREFIX_RE if strict_prefix else _HASHLINE_PREFIX_RE
    parsed: list[tuple[int, str, str | None]] = []
    for line in body:
        match = pattern.match(line)
        if not match:
            return None
        lineno = int(match.group(1))
        if lineno < 1:
            return None
        parsed.append((lineno, match.group(2).lower(), match.group(3)))
    return parsed


def looks_hash_anchored(old_string: str, *, mode_active: bool) -> bool:
    """Whether ``old_string`` uses hashline anchor syntax."""
    if not old_string:
        return False
    if mode_active:
        return (
            parse_anchor_range(old_string, strict_prefix=False) is not None
            or parse_hashlined_lines(old_string, strict_prefix=False) is not None
        )
    return (
        parse_anchor_range(old_string, strict_prefix=True) is not None
        or parse_hashlined_lines(old_string, strict_prefix=True) is not None
    )


def strip_hashline_prefixes(value: str) -> str:
    """Strip ``L<n>#<hh>: `` prefixes from ``value`` when every content line carries one."""
    if not value:
        return value
    raw_lines = value.replace("\r\n", "\n").split("\n")
    trailing_empty = len(raw_lines) > 1 and raw_lines[-1] == ""
    body = raw_lines[:-1] if trailing_empty else raw_lines
    if not body:
        return value
    stripped: list[str] = []
    for line in body:
        match = _HASHLINE_PREFIX_RE.match(line)
        if not match:
            return value
        stripped.append(match.group(3) if match.group(3) is not None else "")
    if trailing_empty:
        stripped.append("")
    return "\n".join(stripped)


def _split_lines_preserving_ends(text: str) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for row in io.StringIO(text, newline=""):
        line = row.removesuffix("\n").removesuffix("\r")
        rows.append((line, row[len(line):]))
    return rows


def _verify_anchor(
    rows: list[tuple[str, str]],
    lineno: int,
    expected_hash: str,
) -> str | None:
    """Return ``None`` if ``(lineno, expected_hash)`` matches ``rows``, else an error message."""
    total = len(rows)
    if lineno < 1 or lineno > total:
        return f"anchor L{lineno}#{expected_hash} is out of range (file has {total} line{'s' if total != 1 else ''})"
    actual_line = rows[lineno - 1][0]
    actual_hash = line_hash(actual_line)
    if actual_hash != expected_hash:
        preview = actual_line if len(actual_line) <= 120 else actual_line[:117] + "..."
        return (
            f"stale hash anchor at line {lineno}: expected {lineno}#{expected_hash}, "
            f"current is L{lineno}#{actual_hash}: {preview} — re-read the file before editing"
        )
    return None


def _dominant_eol(rows: list[tuple[str, str]]) -> str:
    for _line, end in rows:
        if end:
            return end
    return "\n"


def _apply_span_replacement(
    rows: list[tuple[str, str]],
    start_line: int,
    end_line: int,
    new_string: str,
) -> str:
    cleaned_new = strip_hashline_prefixes(new_string)
    prefix = "".join(line + end for line, end in rows[: start_line - 1])
    suffix = "".join(line + end for line, end in rows[end_line:])
    if cleaned_new == "":
        return prefix + suffix
    eol = _dominant_eol(rows)
    repl = cleaned_new.replace("\r\n", "\n").replace("\n", eol)
    end_term = rows[end_line - 1][1]
    if end_term and not repl.endswith(eol):
        repl += end_term
    return prefix + repl + suffix


def plan_hashline_edit(
    text: str,
    *,
    anchor_start: str = "",
    anchor_end: str = "",
    old_string: str = "",
    new_string: str = "",
    mode_active: bool = False,
) -> HashlineEditResult:
    """Verify hash anchors against ``text`` and produce the edited text."""
    rows = _split_lines_preserving_ends(text)
    if not rows:
        return HashlineEditResult("invalid", error="cannot apply hashline edit to an empty file")

    has_explicit_anchor = bool(str(anchor_start or "").strip() or str(anchor_end or "").strip())
    if has_explicit_anchor:
        raw_start = str(anchor_start or "").strip()
        raw_end = str(anchor_end or "").strip()
        if not raw_start:
            return HashlineEditResult("invalid", error="anchor_end requires anchor_start")
        try:
            s_ln, s_hash = parse_anchor(raw_start)
            e_ln, e_hash = parse_anchor(raw_end) if raw_end else (s_ln, s_hash)
        except ValueError as exc:
            return HashlineEditResult("invalid", error=str(exc))
        if e_ln < s_ln:
            return HashlineEditResult(
                "invalid",
                error=f"anchor_end line {e_ln} precedes anchor_start line {s_ln}",
            )
        if err := _verify_anchor(rows, s_ln, s_hash):
            return HashlineEditResult("stale", error=err)
        if (e_ln, e_hash) != (s_ln, s_hash):
            if err := _verify_anchor(rows, e_ln, e_hash):
                return HashlineEditResult("stale", error=err)

        if old_string:
            parsed_old = parse_hashlined_lines(old_string, strict_prefix=False)
            if parsed_old is not None:
                expected_nums = list(range(s_ln, e_ln + 1))
                got_nums = [ln for ln, _h, _txt in parsed_old]
                if got_nums != expected_nums:
                    return HashlineEditResult(
                        "invalid",
                        error=f"old_string lines {got_nums[0]}..{got_nums[-1]} do not match anchor span {s_ln}..{e_ln}",
                    )
                for ln, h, expected_txt in parsed_old:
                    if err := _verify_anchor(rows, ln, h):
                        return HashlineEditResult("stale", error=err)
                    if expected_txt is not None and rows[ln - 1][0] != expected_txt:
                        return HashlineEditResult(
                            "stale",
                            error=f"content mismatch at line {ln}: file text changed — re-read the file before editing",
                        )
            else:
                span_lf = "\n".join(line for line, _end in rows[s_ln - 1 : e_ln])
                old_lf = old_string.replace("\r\n", "\n")
                if old_lf.endswith("\n") and not span_lf.endswith("\n"):
                    old_lf = old_lf[:-1]
                if old_lf != span_lf:
                    return HashlineEditResult(
                        "stale",
                        error=f"old_string does not match anchored lines {s_ln}-{e_ln} — re-read the file before editing",
                    )

        new_text = _apply_span_replacement(rows, s_ln, e_ln, new_string)
        if new_text == text:
            return HashlineEditResult(
                "noop",
                start_line=s_ln,
                end_line=e_ln,
                error=f"anchored span lines {s_ln}-{e_ln} already matches new_string — nothing to change",
            )
        return HashlineEditResult("matched", new_text=new_text, start_line=s_ln, end_line=e_ln)

    # Mode 2: hash-anchored old_string (anchor range or L<n>#<hh>: lines)
    anchor_range = parse_anchor_range(old_string, strict_prefix=not mode_active)
    if anchor_range is not None:
        (s_ln, s_hash), (e_ln, e_hash) = anchor_range
        if e_ln < s_ln:
            return HashlineEditResult(
                "invalid",
                error=f"anchor range end line {e_ln} precedes start line {s_ln}",
            )
        if err := _verify_anchor(rows, s_ln, s_hash):
            return HashlineEditResult("stale", error=err)
        if (e_ln, e_hash) != (s_ln, s_hash):
            if err := _verify_anchor(rows, e_ln, e_hash):
                return HashlineEditResult("stale", error=err)
        new_text = _apply_span_replacement(rows, s_ln, e_ln, new_string)
        if new_text == text:
            return HashlineEditResult(
                "noop",
                start_line=s_ln,
                end_line=e_ln,
                error=f"anchored span lines {s_ln}-{e_ln} already matches new_string — nothing to change",
            )
        return HashlineEditResult("matched", new_text=new_text, start_line=s_ln, end_line=e_ln)

    parsed_lines = parse_hashlined_lines(old_string, strict_prefix=not mode_active)
    if parsed_lines is None:
        return HashlineEditResult("invalid", error="old_string is not hash-anchored")

    # Verify strict contiguity: n, n+1, n+2, ...
    start_ln = parsed_lines[0][0]
    for offset, (ln, _h, _txt) in enumerate(parsed_lines):
        if ln != start_ln + offset:
            return HashlineEditResult(
                "invalid",
                error=f"non-contiguous hashline anchors in old_string (expected line {start_ln + offset}, got {ln})",
            )
    end_ln = parsed_lines[-1][0]

    for ln, expected_hash, expected_txt in parsed_lines:
        if err := _verify_anchor(rows, ln, expected_hash):
            return HashlineEditResult("stale", error=err)
        actual_txt = rows[ln - 1][0]
        if expected_txt is not None and actual_txt != expected_txt:
            return HashlineEditResult(
                "stale",
                error=f"content mismatch at line {ln}: expected {expected_txt!r}, found {actual_txt!r} — re-read the file before editing",
            )

    new_text = _apply_span_replacement(rows, start_ln, end_ln, new_string)
    if new_text == text:
        return HashlineEditResult(
            "noop",
            start_line=start_ln,
            end_line=end_ln,
            error=f"anchored span lines {start_ln}-{end_ln} already matches new_string — nothing to change",
        )
    return HashlineEditResult("matched", new_text=new_text, start_line=start_ln, end_line=end_ln)


__all__ = [
    "EDIT_MODE_ENV",
    "HASHLINE_MODE",
    "HashlineEditResult",
    "MAX_HASH_LINE_CHARS",
    "current_edit_mode",
    "edit_mode_context",
    "format_line",
    "format_lines",
    "is_hashline_enabled",
    "line_hash",
    "looks_hash_anchored",
    "parse_anchor",
    "parse_anchor_range",
    "parse_hashlined_lines",
    "plan_hashline_edit",
    "strip_hashline_prefixes",
]
