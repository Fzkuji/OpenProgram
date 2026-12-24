"""edit function — string-replace inside an existing file."""

from __future__ import annotations

import os

from openprogram.programs._host.runtime import function
from openprogram.host._platform.filesystem import past_max_path
from openprogram.state.files.text_encoding import UndecodableText, UnwritableText, file_text, holds_text
from openprogram.state.worktree.path_resolve import resolve_path


_DESCRIPTION = (
    "Replace an exact string or a named structural AST symbol in an existing file.\n"
    "\n"
    "- Paths MUST be absolute.\n"
    "- `old_string` must match the target text exactly, including indentation. "
    "Line endings, `read` line-number prefixes, trailing spaces and curly quotes "
    "are forgiven when the match stays unique. If it isn't unique in the file, "
    "add more surrounding context, scope via `symbol`, or pass `replace_all=true`.\n"
    "- Pass `symbol` (e.g. `MyClass.my_method` or `helper_fn`) with empty `old_string` "
    "to replace the entire function/class body structurally, or with non-empty "
    "`old_string` to scope replacement inside that symbol.\n"
    "- Use `write` instead when creating a new file or completely rewriting one."
)


@function(
    name="edit",
    accept_edits_safe=True,   # acceptEdits 档下自动放行（改文件——acceptEdits 自动批）
    description=_DESCRIPTION,
    toolset=["core"],
    unsafe_in=["plan"],
    path_params={"file_path": "write"},
)
def edit(file_path: str,
         old_string: str = "",
         new_string: str = "",
         replace_all: bool = False,
         symbol: str = "") -> str:
    """Replace `old_string` (or `symbol` span) with `new_string` inside `file_path`.

    Args:
        file_path: Absolute path of the file to edit.
        old_string: Text to find (exact, up to normalizations; may be empty when `symbol` is given).
        new_string: Replacement text (must differ from old_string when replacing exact text).
        replace_all: Replace every occurrence of old_string. Default false.
        symbol: Optional symbol name or Class.method to replace whole-body or scope `old_string`.
    """
    target_symbol = str(symbol or "").strip()
    if not target_symbol and not old_string:
        return "Error: specify old_string (or symbol for structural AST symbol editing)"
    # An SSH conversation edits the remote disk.
    from ._remote import is_mesh_uri, mesh_edit, remote_target
    _remote_fs = remote_target()
    if _remote_fs is not None:
        if target_symbol and not old_string:
            return "Error: structural symbol-only replacement is only supported on local workspace files; pass old_string for remote targets"
        from . import _remote
        return _remote.edit(_remote_fs, file_path, old_string, new_string, replace_all)
    if is_mesh_uri(file_path):
        if target_symbol and not old_string:
            return "Error: structural symbol-only replacement requires old_string on mesh:// URIs"
        return mesh_edit(file_path, old_string, new_string, replace_all)

    # Worktree-aware resolution: if an agent worktree is bound to the
    # current context, treat a relative path as relative to the
    # worktree root; if the LLM passed an absolute path outside the
    # worktree, surface a soft warning but still proceed (D6 — warn,
    # don't block).
    resolved_path, outside_warning = resolve_path(file_path)
    file_path = resolved_path
    if not os.path.isabs(file_path):
        return f"Error: file_path must be absolute, got {file_path!r}"
    from openprogram.host.sandbox import validate_write_path
    violation = validate_write_path(past_max_path(file_path))
    if violation:
        from openprogram.runtime.permissions import refusal
        raise refusal.sandbox("edit", violation)
    if not target_symbol and old_string == new_string:
        return "Error: old_string and new_string are identical — nothing to change"

    from .changing import Change, Refused, as_bytes, carry_out, read_seen
    try:
        data = read_seen(file_path)
        if data is None:
            return f"Error: file not found: {file_path}"
        if not holds_text(data):
            return f"Error: {file_path} appears to be a binary file (contains NUL bytes) and cannot be edited as text."
        before = file_text(data)
    except Refused as exc:
        return str(exc)
    except UndecodableText as exc:
        return f"Error: {file_path} {exc}"
    text = before.text

    from ._edit_match import format_line_list, format_not_found_diagnostic, plan_edit, split_lines

    replaced = 1
    match_note = ""
    if target_symbol:
        from openprogram.state.code_index import find_symbol_span, list_file_symbol_names, source_lines

        try:
            span = find_symbol_span(file_path, target_symbol, content=text)
        except ValueError as exc:
            return f"Error: {exc} in {file_path}. Specify a unique qualified symbol name or use old_string."
        if span is None:
            known = list_file_symbol_names(file_path, content=text, limit=15)
            hint = f" Known symbols: {', '.join(known)}" if known else ""
            return f"Error: symbol {target_symbol!r} not found in {file_path}.{hint}"
        s_line, e_line, qualname = span
        lines = source_lines(file_path, text)
        prefix = "".join(lines[: s_line - 1])
        body = "".join(lines[s_line - 1 : e_line])
        suffix = "".join(lines[e_line:])
        if not old_string:
            if not new_string and not body:
                return f"Error: replacement for symbol {qualname!r} is empty and nothing would change"
            ends = [end for _line, end in split_lines(body)] or [""]
            eol = ends[0] or "\n"
            repl = new_string.replace("\r\n", "\n").replace("\n", eol)
            if ends[-1] and repl and not repl.endswith(eol):
                repl += ends[-1]
            if repl == body:
                return f"Error: symbol {qualname!r} already matches new_string — nothing to change"
            new_text = prefix + repl + suffix
            match_note = f" (AST symbol {qualname} lines {s_line}-{e_line})"
        else:
            match = plan_edit(body, old_string, new_string, replace_all)
            if match.status == "not_found":
                diag = format_not_found_diagnostic(body, old_string)
                base_err = f"Error: old_string not found inside symbol {qualname!r} (lines {s_line}-{e_line}) of {file_path}"
                return f"{base_err}\n{diag}" if diag else base_err
            if match.status == "ambiguous":
                where = (f" after normalizing {' and '.join(match.normalizations)}"
                         if match.normalizations else "")
                at_lines = format_line_list([s_line + ln - 1 for ln in match.line_numbers], match.count)
                return (
                    f"Error: old_string occurs {match.count} times inside {qualname!r} of {file_path}{at_lines}{where}. "
                    "Add surrounding context or set replace_all=true."
                )
            assert match.new_text is not None
            new_text = prefix + match.new_text + suffix
            replaced = match.count
            match_note = f"{match.note()} in AST symbol {qualname}"
    else:
        match = plan_edit(text, old_string, new_string, replace_all)
        if match.status == "not_found":
            diag = format_not_found_diagnostic(text, old_string)
            base_err = f"Error: old_string not found in {file_path}"
            return f"{base_err}\n{diag}" if diag else base_err
        if match.status == "ambiguous":
            where = (f" after normalizing {' and '.join(match.normalizations)}"
                     if match.normalizations else "")
            at_lines = format_line_list(match.line_numbers, match.count)
            return (
                f"Error: old_string occurs {match.count} times in {file_path}{at_lines}{where}. "
                "Add surrounding context to make it unique, or set replace_all=true."
            )
        new_text = match.new_text
        assert new_text is not None
        replaced = match.count
        match_note = match.note()
    try:
        diag_note = carry_out([Change(file_path, data, as_bytes(file_path, before.encoded(new_text)), "edit", new_text)])
    except UnwritableText as exc:
        return f"Error: {file_path} {exc}"
    except Refused as exc:
        return str(exc)

    msg = (f"Edited {file_path} ({replaced} replacement{'s' if replaced != 1 else ''}"
           f"{match_note}{before.written_note(new_text)})")
    if outside_warning:
        msg = f"{outside_warning}\n{msg}"
    if diag_note:
        msg = f"{msg}\n{diag_note}"
    return msg
