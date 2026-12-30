"""edit function — string-replace inside an existing file."""

from __future__ import annotations

import os
import sys
from typing import Any

from openprogram.programs._host.runtime import function
from openprogram.state.files.text_encoding import UndecodableText, UnwritableText, file_text, holds_text


_DESCRIPTION = (
    "Replace exact text or an AST `symbol` in an existing file (`file_path` MUST be absolute). "
    "`old_string` must match uniquely (EOL, `read` line prefixes, trailing spaces, curly quotes normalize when unique); "
    "else add context, scope via `symbol`, or pass `replace_all=true`. Use `write` for new/full rewrites."
)

# Explicit resident schema keeps opt-in hashline arguments out of the default
# tool prefix (zero prompt-snapshot token regression).
_EDIT_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "file_path": {"type": "string", "description": "Absolute path."},
        "old_string": {"type": "string", "description": "Exact text (empty with `symbol` replaces whole symbol)."},
        "new_string": {"type": "string", "description": "Replacement text."},
        "replace_all": {"type": "boolean", "description": "Replace all occurrences."},
        "symbol": {"type": "string", "description": "Symbol or `Class.method` scope/target."},
    },
    "required": ["file_path"],
}


def _hashline_mode_active(edit_mode: str = "") -> bool:
    if edit_mode and str(edit_mode).strip():
        return str(edit_mode).strip().lower() == "hashline"
    mod = sys.modules.get("openprogram.programs.tools.files.hashline")
    if mod is not None:
        return mod.is_hashline_enabled()
    return os.environ.get("OPENPROGRAM_EDIT_MODE", "").strip().lower() == "hashline"


@function(
    name="edit",
    accept_edits_safe=True,   # acceptEdits 档下自动放行（改文件——acceptEdits 自动批）
    description=_DESCRIPTION,
    parameters=_EDIT_PARAMETERS,
    toolset=["core"],
    unsafe_in=["plan"],
    path_params={"file_path": "write"},
)
def edit(file_path: str,
         old_string: str = "",
         new_string: str = "",
         replace_all: bool = False,
         symbol: str = "",
         *,
         anchor_start: str = "",
         anchor_end: str = "",
         edit_mode: str = "") -> str:
    """Replace `old_string` (or `symbol` span) with `new_string` inside `file_path`.

    Args:
        file_path: Absolute path.
        old_string: Exact text (empty with `symbol` replaces whole symbol).
        new_string: Replacement text.
        replace_all: Replace all occurrences.
        symbol: Symbol or `Class.method` scope/target.
    """
    target_symbol = str(symbol or "").strip()
    has_explicit_anchor = bool(str(anchor_start or "").strip() or str(anchor_end or "").strip())
    if not target_symbol and not old_string and not has_explicit_anchor:
        return "Error: specify old_string (or symbol for structural AST symbol editing)"
    # An SSH conversation edits the remote disk.
    from . import _remote
    from .changing import Change, Refused, as_bytes, carry_out
    place = _remote.place(file_path)
    shown = file_path
    try:
        # A relative path is one of the worktree bound to the current context; an
        # absolute one outside it gets a warning and is edited (D6 — warn, don't block).
        path, outside_warning = place.locate(file_path, "edit")
        shown = place.shown(path)
        if not target_symbol and not has_explicit_anchor and old_string == new_string:
            return "Error: old_string and new_string are identical — nothing to change"
        data = place.read_seen(path)
        if data is None:
            return f"Error: file not found: {shown}"
        if not holds_text(data):
            return f"Error: {shown} appears to be a binary file (contains NUL bytes) and cannot be edited as text."
        before = file_text(data)
    except Refused as exc:
        return str(exc)
    except UndecodableText as exc:
        return f"Error: {shown} {exc}"
    text = before.text

    mode_active = _hashline_mode_active(edit_mode)
    use_hashline = has_explicit_anchor
    if not use_hashline and not target_symbol and old_string:
        if mode_active or (old_string.startswith("L") and "#" in old_string.splitlines()[0] and old_string not in text):
            from .hashline import looks_hash_anchored

            use_hashline = looks_hash_anchored(old_string, mode_active=mode_active)

    if use_hashline:
        if target_symbol:
            return "Error: cannot combine symbol with hashline anchors"
        from .hashline import plan_hashline_edit

        hl_match = plan_hashline_edit(
            text,
            anchor_start=anchor_start,
            anchor_end=anchor_end,
            old_string=old_string,
            new_string=new_string,
            mode_active=mode_active,
        )
        if hl_match.status != "matched" or hl_match.new_text is None:
            return f"Error: {hl_match.error or 'hashline edit failed'}"
        new_text = hl_match.new_text
        replaced = 1
        span_label = (
            f"line {hl_match.start_line}"
            if hl_match.start_line == hl_match.end_line
            else f"lines {hl_match.start_line}-{hl_match.end_line}"
        )
        match_note = f"; hashline {span_label}"
    else:
        from ._edit_match import format_line_list, format_not_found_diagnostic, plan_edit, split_lines

        prefix, body, suffix = "", text, ""
        first_line = 1
        where, symbol_note = f"in {shown}", ""
        if target_symbol:
            from openprogram.state.code_index import find_symbol_span, list_file_symbol_names, source_lines

            try:
                span = find_symbol_span(path, target_symbol, content=text)
            except ValueError as exc:
                return f"Error: {exc} in {shown}. Specify a unique qualified symbol name or use old_string."
            if span is None:
                known = list_file_symbol_names(path, content=text, limit=15)
                hint = f" Known symbols: {', '.join(known)}" if known else ""
                return f"Error: symbol {target_symbol!r} not found in {shown}.{hint}"
            first_line, e_line, qualname = span
            lines = source_lines(path, text)
            prefix = "".join(lines[: first_line - 1])
            body = "".join(lines[first_line - 1 : e_line])
            suffix = "".join(lines[e_line:])
            where = f"inside symbol {qualname!r} (lines {first_line}-{e_line}) of {shown}"
            symbol_note = f" in AST symbol {qualname}"
        if target_symbol and not old_string:
            if not new_string and not body:
                return f"Error: replacement for symbol {qualname!r} is empty and nothing would change"
            ends = [end for _line, end in split_lines(body)] or [""]
            eol = ends[0] or "\n"
            repl = new_string.replace("\r\n", "\n").replace("\n", eol)
            if ends[-1] and repl and not repl.endswith(eol):
                repl += ends[-1]
            if repl == body:
                return f"Error: symbol {qualname!r} already matches new_string — nothing to change"
            replaced, match_note = 1, f" (AST symbol {qualname} lines {first_line}-{e_line})"
        else:
            match = plan_edit(body, old_string, new_string, replace_all)
            if match.status == "not_found":
                diag = format_not_found_diagnostic(body, old_string)
                base_err = f"Error: old_string not found {where}"
                return f"{base_err}\n{diag}" if diag else base_err
            if match.status == "ambiguous":
                after = (f" after normalizing {' and '.join(match.normalizations)}"
                         if match.normalizations else "")
                at_lines = format_line_list([first_line + ln - 1 for ln in match.line_numbers], match.count)
                return (
                    f"Error: old_string occurs {match.count} times {where}{at_lines}{after}. "
                    "Add surrounding context to make it unique, or set replace_all=true."
                )
            assert match.new_text is not None
            repl, replaced, match_note = match.new_text, match.count, match.note() + symbol_note
        new_text = prefix + repl + suffix
    try:
        diag_note = carry_out(place, [Change(path, data, as_bytes(place, path, before.encoded(new_text)), "edit", new_text)])
    except UnwritableText as exc:
        return f"Error: {shown} {exc}"
    except Refused as exc:
        return str(exc)

    msg = (f"Edited {shown} ({replaced} replacement{'s' if replaced != 1 else ''}"
           f"{match_note}{before.written_note(new_text)})")
    if outside_warning:
        msg = f"{outside_warning}\n{msg}"
    if diag_note:
        msg = f"{msg}\n{diag_note}"
    return msg
