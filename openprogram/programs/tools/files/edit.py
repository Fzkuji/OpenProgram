"""edit function — string-replace inside an existing file."""

from __future__ import annotations

import codecs
import logging
import os
from pathlib import Path
import re
import stat

from openprogram.programs._host.runtime import function
from openprogram.host._platform.filesystem import filesystem_path, past_max_path
from openprogram.state.files.text_encoding import BYTE_ORDER_MARKS
from openprogram.state.store.snapshot.checkpoint.helpers import (
    checkpoint_abort_edit,
    checkpoint_after_edit,
    checkpoint_before_edit,
)
from openprogram.state.worktree.path_resolve import resolve_path

_log = logging.getLogger(__name__)

_PEP263_ENCODING_RE = re.compile(rb"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)", re.MULTILINE)
_XML_ENCODING_RE = re.compile(rb"""<\?xml[^>]+encoding=["']([-\w.]+)["']""", re.IGNORECASE)
_META_CHARSET_RE = re.compile(rb"""<meta[^>]+charset=["']?([-\w.]+)["']?""", re.IGNORECASE)


def _detect_declared_encoding(header: bytes) -> str | None:
    lines = header.splitlines()[:2]
    first_two = b"\n".join(lines)
    for pattern in (_PEP263_ENCODING_RE, _XML_ENCODING_RE):
        m = pattern.search(first_two)
        if m:
            candidate = m.group(1).decode("ascii", errors="ignore").strip()
            try:
                return codecs.lookup(candidate).name
            except LookupError:
                return None
    m_meta = _META_CHARSET_RE.search(header[:2048])
    if m_meta:
        candidate = m_meta.group(1).decode("ascii", errors="ignore").strip()
        try:
            return codecs.lookup(candidate).name
        except LookupError:
            return None
    return None


def _read_text_preserving_encoding(file_path: str) -> tuple[str | None, str, bytes, str | None]:
    """Read *file_path* without lossy replacement characters.

    Returns ``(text, encoding_name, bom_bytes, error_message)``.
    """
    try:
        with open(filesystem_path(file_path), "rb") as bf:
            raw = bf.read()
    except Exception as e:
        return None, "utf-8", b"", f"Error reading {file_path}: {type(e).__name__}: {e}"

    for bom, enc in BYTE_ORDER_MARKS:
        if raw.startswith(bom):
            try:
                return raw[len(bom) :].decode(enc), enc, bom, None
            except UnicodeDecodeError as exc:
                return (
                    None,
                    enc,
                    bom,
                    f"Error: {file_path} has a {enc} BOM but contains invalid {enc} byte sequences ({exc}); refusing to overwrite with corrupted text.",
                )

    if b"\x00" in raw[:8192]:
        return (
            None,
            "utf-8",
            b"",
            f"Error: {file_path} appears to be a binary file (contains NUL bytes) and cannot be edited as text.",
        )

    try:
        return raw.decode("utf-8"), "utf-8", b"", None
    except UnicodeDecodeError as utf8_exc:
        declared = _detect_declared_encoding(raw[:4096])
        if declared:
            try:
                return raw.decode(declared), declared, b"", None
            except UnicodeDecodeError as decl_exc:
                return (
                    None,
                    declared,
                    b"",
                    f"Error: {file_path} could not be decoded using its declared encoding {declared!r} ({decl_exc}).",
                )
        return (
            None,
            "utf-8",
            b"",
            f"Error: {file_path} is not valid UTF-8 ({utf8_exc}) and declares no text encoding; refusing to edit to avoid corrupting non-UTF-8 characters.",
        )


def _write_encoded_checked(file_path: str, new_text: str, encoding: str, bom: bytes, payload: bytes) -> None:
    from openprogram.runtime.permissions.approvals.file_state import (
        current_files,
        validate,
        write_checked,
        write_checked_atomic,
    )

    if encoding == "utf-8" and not bom:
        write_checked(file_path, new_text)
        return
    files = current_files()
    abs_key = os.path.abspath(file_path)
    expected = files.get(abs_key)
    native = filesystem_path(file_path)
    if expected is None:
        Path(native).write_bytes(payload)
        return
    info = os.lstat(native) if os.path.lexists(native) else None
    if info is not None and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        write_checked_atomic(file_path, payload, expected_state=expected, source_state={})
        return
    validate({file_path: expected})
    Path(native).write_bytes(payload)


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
    if not os.path.exists(filesystem_path(file_path)):
        return f"Error: file not found: {file_path}"
    if not target_symbol and old_string == new_string:
        return "Error: old_string and new_string are identical — nothing to change"

    # Read-before-edit freshness gate (Claude-Code-style): refuse to edit
    # a file the agent never read, or one that changed on disk since it
    # last saw it — so a concurrent user edit is never silently
    # overwritten. No-op outside a dispatcher turn.
    try:
        from openprogram.state.store.snapshot import read_tracking as _rt
        _fresh = _rt.check_fresh(file_path)
        if _fresh in (_rt.NEVER_READ, _rt.STALE):
            return _rt.stale_message(file_path, _fresh)
    except Exception:
        # Fail open: a tracking failure must not block the edit.
        _log.debug("freshness check unavailable for %s", file_path, exc_info=True)

    text, file_encoding, file_bom, read_err = _read_text_preserving_encoding(file_path)
    if read_err is not None:
        return read_err
    assert text is not None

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
        encoded_payload = file_bom + new_text.encode(file_encoding)
    except UnicodeEncodeError as enc_err:
        return (
            f"Error: replacement text cannot be encoded using {file_path}'s encoding "
            f"({file_encoding}): {enc_err}"
        )

    # Back up pre-edit state for turn-scoped revert.
    try:
        prepared = checkpoint_before_edit(file_path)
    except Exception as e:
        return f"Error: mutation journal preparation failed for {file_path}: {e}"
    try:
        _write_encoded_checked(file_path, new_text, file_encoding, file_bom, encoded_payload)
    except Exception as e:
        if prepared:
            checkpoint_abort_edit(file_path, str(e))
        return f"Error writing {file_path}: {type(e).__name__}: {e}"
    try:
        checkpoint_after_edit(file_path, "edit")
    except Exception as e:
        return f"Error: mutation journal commit failed for {file_path}: {e}"

    # Refresh the baseline to what we just wrote, so the agent can edit
    # this file again without re-reading.
    try:
        from openprogram.state.store.snapshot import read_tracking as _rt
        _rt.mark_seen(file_path)
    except Exception:
        # The read baseline is bookkeeping; without it a later edit asks for a re-read.
        _log.debug("read baseline not recorded for %s", file_path, exc_info=True)

    # 事件层 tap：写成功才发。
    from openprogram.runtime.events import emit_safe
    from ._post_edit_sync import sync_after_file_mutation

    emit_safe("file.changed", "tool", {"path": file_path, "op": "edit"})
    diag_note = sync_after_file_mutation(file_path, op="edit", content=new_text)

    msg = (f"Edited {file_path} ({replaced} replacement{'s' if replaced != 1 else ''}"
           f"{match_note})")
    if outside_warning:
        msg = f"{outside_warning}\n{msg}"
    if diag_note:
        msg = f"{msg}\n{diag_note}"
    return msg
