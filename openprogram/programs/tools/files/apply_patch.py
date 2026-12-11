"""apply_patch tool — multi-file structured patches in Codex / OpenClaw format.

Format::

    *** Begin Patch
    *** Add File: /abs/path/new.py
    +line one
    +line two
    *** Update File: /abs/path/existing.py
    @@ optional context line
     unchanged context
    -old line
    +new line
    @@ another hunk
    -other old
    +other new
    *** Delete File: /abs/path/gone.py
    *** End Patch

Rules:
- All paths must be absolute.
- ``Update File`` blocks contain one or more ``@@`` hunks. Within a hunk:
    prefix ``-`` = line to remove
    prefix ``+`` = line to add
    prefix `` `` = context (must match file)
- A hunk's "before" text (context + ``-`` lines, in order) must appear
  contiguously in the target file exactly once per hunk application. When
  no line window matches exactly, ``read`` line-number prefixes, trailing
  whitespace and curly quotes are normalized (``_edit_match``), still
  requiring a single window; the file's line endings are kept.
"""

from __future__ import annotations

import os
from typing import Any

from openprogram.programs._host.runtime import function
from openprogram.runtime.permissions import tool_profiles
from openprogram.state.store.snapshot.checkpoint.helpers import (
    checkpoint_abort_edit,
    checkpoint_after_edit,
    checkpoint_before_edit,
)
import logging

_log = logging.getLogger(__name__)


NAME = "apply_patch"

DESCRIPTION = (
    "Apply a structured multi-file patch (Add / Update / Delete). Use for "
    "edits that span multiple files or multiple locations. For a single exact "
    "replacement use `edit` instead; for creating/overwriting one file use `write`.\n"
    "\n"
    "Patch envelope:\n"
    "  *** Begin Patch\n"
    "  *** Update File: /absolute/path.py\n"
    "  @@ context\n"
    "   unchanged\n"
    "  -old\n"
    "  +new\n"
    "  *** End Patch\n"
)

SPEC: dict[str, Any] = {
    "name": NAME,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "patch": {
                "type": "string",
                "description": "Full patch text including *** Begin Patch / *** End Patch markers.",
            },
        },
        "required": ["patch"],
    },
}


def _parse_sections(patch: str) -> list[tuple[str, str, list[str]]]:
    """Return a list of (op, path, body_lines) tuples."""
    lines = patch.splitlines()
    if not lines or lines[0].strip() != "*** Begin Patch":
        raise ValueError("patch must start with '*** Begin Patch'")
    if lines[-1].strip() != "*** End Patch":
        raise ValueError("patch must end with '*** End Patch'")
    body = lines[1:-1]

    sections: list[tuple[str, str, list[str]]] = []
    cur_op: str | None = None
    cur_path: str | None = None
    cur_body: list[str] = []

    def flush() -> None:
        if cur_op is not None:
            sections.append((cur_op, cur_path or "", cur_body[:]))

    for ln in body:
        if ln.startswith("*** Add File: "):
            flush()
            cur_op, cur_path, cur_body[:] = "add", ln[len("*** Add File: "):].strip(), []
        elif ln.startswith("*** Update File: "):
            flush()
            cur_op, cur_path, cur_body[:] = "update", ln[len("*** Update File: "):].strip(), []
        elif ln.startswith("*** Delete File: "):
            flush()
            cur_op, cur_path, cur_body[:] = "delete", ln[len("*** Delete File: "):].strip(), []
        else:
            if cur_op is None:
                continue  # blank leading line
            cur_body.append(ln)
    flush()
    return sections


def _emit_file_changed(path: str, op: str, *, content: str | None = None) -> str:
    # 事件层 tap：改动成功才调。懒 import 防循环依赖。
    # emit_safe swallows its own failures.
    from openprogram.runtime.events import emit_safe
    from ._post_edit_sync import sync_after_file_mutation

    emit_safe("file.changed", "tool", {"path": path, "op": op})
    return sync_after_file_mutation(path, op=op, content=content)


def _apply_add(path: str, body: list[str]) -> str:
    if os.path.exists(path):
        return f"Error: Add File target already exists: {path}"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    content = _add_content(body)
    prepared = checkpoint_before_edit(path)
    try:
        from openprogram.runtime.permissions.approvals.file_state import write_checked
        write_checked(path, content)
    except Exception as exc:
        if prepared:
            checkpoint_abort_edit(path, str(exc))
        raise
    checkpoint_after_edit(path, "add")
    # Baseline the new file so a later Update in the same session doesn't
    # trip the "never read" gate (the agent just created it).
    try:
        from openprogram.state.store.snapshot import read_tracking as _rt
        _rt.mark_seen(path)
    except Exception:
        # The read baseline is bookkeeping; without it a later edit asks for a re-read.
        _log.debug("read baseline not recorded for %s", path, exc_info=True)
    diag_note = _emit_file_changed(path, "add", content=content)
    msg = f"Added {path} ({len(body)} lines)"
    return f"{msg}\n{diag_note}" if diag_note else msg


def _apply_delete(path: str) -> str:
    if not os.path.exists(path):
        return f"Error: Delete File target not found: {path}"
    prepared = checkpoint_before_edit(path)
    try:
        from openprogram.runtime.permissions.approvals.file_state import check_current
        check_current(path)
        os.remove(path)
    except Exception as exc:
        if prepared:
            checkpoint_abort_edit(path, str(exc))
        raise
    checkpoint_after_edit(path, "delete")
    _emit_file_changed(path, "delete")
    return f"Deleted {path}"


def _replace_line_span(
    text: str, before_lines: list[str], after_lines: list[str],
    context_of: list[int | None] | None = None,
) -> tuple[int, str, list[str], list[int]]:
    """Replace one consecutive line sequence. Mid-line substrings do not match.

    Exact lines first, then the deterministic fallbacks of
    ``_edit_match.find_line_window``; the file's line endings are kept.
    """
    from ._edit_match import find_line_window, line_ending
    lines = text.splitlines()
    trailing = text.endswith("\n")
    eol = line_ending(text) or "\n"
    n = len(before_lines)
    if n == 0:
        return 0, text, [], []
    hits, after_lines, notes = find_line_window(lines, before_lines, after_lines)
    if len(hits) != 1:
        hit_lines = [h + 1 for h in hits[:10]] if len(hits) > 1 else []
        return len(hits), text, notes, hit_lines
    i = hits[0]
    if context_of is not None:
        after_lines = [lines[i + c] if c is not None else a
                       for a, c in zip(after_lines, context_of)]
    lines[i:i + n] = after_lines
    if not lines:
        return 1, eol if trailing else "", notes, []
    out = eol.join(lines)
    return 1, out + (eol if trailing else ""), notes, []


def _apply_hunks_to_text(
    text: str, body: list[str], path: str,
) -> tuple[str | None, str | None, int, list[str]]:
    """Apply update hunks in memory.

    Returns (new_text, error, applied, normalizations used by any hunk).
    """
    from ._edit_match import format_line_list, format_line_window_diagnostic

    hunks: list[list[str]] = []
    current: list[str] = []
    started = False
    for ln in body:
        if ln.startswith("@@"):
            if started and current:
                hunks.append(current)
            current = []
            started = True
            continue
        if started:
            current.append(ln)
    if started and current:
        hunks.append(current)
    if not started:
        hunks = [body]

    applied = 0
    used: list[str] = []
    for idx, hunk in enumerate(hunks):
        before_lines: list[str] = []
        after_lines: list[str] = []
        context_of: list[int | None] = []
        for ln in hunk:
            if not ln:
                context_of.append(len(before_lines))
                before_lines.append("")
                after_lines.append("")
                continue
            tag, rest = ln[0], ln[1:]
            if tag == " ":
                context_of.append(len(before_lines))
                before_lines.append(rest)
                after_lines.append(rest)
            elif tag == "-":
                before_lines.append(rest)
            elif tag == "+":
                context_of.append(None)
                after_lines.append(rest)
        if not "\n".join(before_lines):
            return None, (
                f"Error: hunk #{idx + 1} in {path} has no context or removal lines"
            ), applied, used
        count, text, notes, hit_lines = _replace_line_span(
            text, before_lines, after_lines, context_of,
        )
        if count == 0:
            diag = format_line_window_diagnostic(text.splitlines(), before_lines)
            base_err = f"Error: hunk #{idx + 1} not found in {path}"
            return None, f"{base_err}\n{diag}" if diag else base_err, applied, used
        if count > 1:
            where = f" after normalizing {' and '.join(notes)}" if notes else ""
            at_lines = format_line_list(hit_lines, count)
            return None, (
                f"Error: hunk #{idx + 1} matches {count} locations in {path}{at_lines}{where}; "
                "add more context so the match is unique"
            ), applied, used
        used.extend(x for x in notes if x not in used)
        applied += 1
    return text, None, applied, used


def _apply_update(path: str, body: list[str]) -> str:
    if not os.path.exists(path):
        return f"Error: Update File target not found: {path}"

    # Read-before-edit gate: updating an existing file the agent never
    # read, or one changed on disk since, is refused (Claude-Code-style)
    # so a concurrent user change isn't clobbered. No-op outside a turn.
    try:
        from openprogram.state.store.snapshot import read_tracking as _rt
        _fresh = _rt.check_fresh(path)
        if _fresh in (_rt.NEVER_READ, _rt.STALE):
            return _rt.stale_message(path, _fresh)
    except Exception:
        # Fail open: a tracking failure must not block the edit.
        _log.debug("freshness check unavailable for %s", path, exc_info=True)

    with open(path, "r", encoding="utf-8", newline="") as f:
        text = f.read()

    text, err, applied, used = _apply_hunks_to_text(text, body, path)
    if err:
        return err

    prepared = checkpoint_before_edit(path)
    try:
        from openprogram.runtime.permissions.approvals.file_state import write_checked
        write_checked(path, text)
    except Exception as exc:
        if prepared:
            checkpoint_abort_edit(path, str(exc))
        raise
    checkpoint_after_edit(path, "update")
    try:
        from openprogram.state.store.snapshot import read_tracking as _rt
        _rt.mark_seen(path)
    except Exception:
        # The read baseline is bookkeeping; without it a later edit asks for a re-read.
        _log.debug("read baseline not recorded for %s", path, exc_info=True)
    diag_note = _emit_file_changed(path, "update", content=text)
    note = f"; matched after normalizing {' and '.join(used)}" if used else ""
    msg = f"Updated {path} ({applied} hunk{'s' if applied != 1 else ''}{note})"
    return f"{msg}\n{diag_note}" if diag_note else msg


def _add_content(body: list[str]) -> str:
    content = "\n".join(l[1:] if l.startswith("+") else l for l in body)
    return content + ("" if content.endswith("\n") else "\n")


def execute(patch: str, **_: Any) -> str:
    try:
        sections = _parse_sections(patch)
    except ValueError as e:
        return f"Error parsing patch: {e}"
    if not sections:
        return "Error: patch contains no file operations"

    # An SSH conversation patches the remote disk.
    from ._remote import is_mesh_uri, remote_target
    _remote_fs = remote_target()
    if _remote_fs is not None:
        from . import _remote
        return _remote.apply_patch(_remote_fs, sections)

    _non_empty_paths = [_path for _op, _path, _body in sections if _path]
    _mesh_flags = [is_mesh_uri(_p) for _p in _non_empty_paths]
    if any(_mesh_flags):
        if not all(_mesh_flags):
            return "Error: apply_patch cannot mix local paths and mesh:// URIs in one patch"
        from . import _remote
        return _remote.mesh_apply_patch(sections)

    # Relative paths resolve against the bound worktree, as for write and
    # edit; with none bound they stay relative and are refused below.
    from openprogram.state.worktree.path_resolve import resolve_path
    outside: list[str] = []
    resolved_sections = []
    for _op, _path, _body in sections:
        _abs, _warn = resolve_path(_path) if _path else (_path, None)
        if _warn:
            outside.append(_warn)
        resolved_sections.append((_op, _abs, _body))
    sections = resolved_sections

    # Validate the complete patch before changing its first file; a later
    # denied path must not leave an earlier section partially applied.
    from openprogram.host.sandbox import validate_write_path
    for _op, path, _body in sections:
        if os.path.isabs(path):
            violation = validate_write_path(path)
            if violation:
                from openprogram.runtime.permissions import refusal
                raise refusal.sandbox("apply_patch", violation)

    # Apply every section in memory first so a later failure does not
    # leave an earlier file already written.
    drafts: dict[str, str | None] = {}
    fresh_ok: set[str] = set()
    errors: list[str] = []

    def _draft(path: str) -> str | None:
        if path not in drafts:
            if os.path.exists(path):
                with open(path, encoding="utf-8", newline="") as f:
                    drafts[path] = f.read()
            else:
                drafts[path] = None
        return drafts[path]

    for op, path, body in sections:
        if not os.path.isabs(path):
            errors.append(f"Error: path must be absolute: {path}")
            continue
        try:
            if op == "add":
                if _draft(path) is not None:
                    errors.append(f"Error: Add File target already exists: {path}")
                else:
                    drafts[path] = _add_content(body)
                    fresh_ok.add(path)
            elif op == "update":
                text = _draft(path)
                if text is None:
                    errors.append(f"Error: Update File target not found: {path}")
                    continue
                if path not in fresh_ok:
                    try:
                        from openprogram.state.store.snapshot import read_tracking as _rt
                        _fresh = _rt.check_fresh(path)
                        if _fresh in (_rt.NEVER_READ, _rt.STALE):
                            errors.append(_rt.stale_message(path, _fresh))
                            continue
                    except Exception:
                        # Fail open: a tracking failure must not block the edit.
                        _log.debug("freshness check unavailable for %s", path, exc_info=True)
                new_text, err, _applied, _used = _apply_hunks_to_text(text, body, path)
                if err:
                    errors.append(err)
                else:
                    drafts[path] = new_text
                    fresh_ok.add(path)
            elif op == "delete":
                if _draft(path) is None:
                    errors.append(f"Error: Delete File target not found: {path}")
                else:
                    drafts[path] = None
            else:
                errors.append(f"Error: unknown op {op!r} for {path}")
        except Exception as e:
            errors.append(f"Error applying {op} to {path}: {type(e).__name__}: {e}")
    if errors:
        return "\n".join(errors)

    prepared_paths: list[str] = []
    try:
        for _op, path, _body in sections:
            if path in prepared_paths:
                continue
            checkpoint_before_edit(path)
            prepared_paths.append(path)
    except Exception as exc:
        for prepared_path in prepared_paths:
            checkpoint_abort_edit(prepared_path, str(exc))
        return f"Error: mutation journal preparation failed: {exc}"

    results: list[str] = []
    for op, path, body in sections:
        if op == "add":
            results.append(_apply_add(path, body))
        elif op == "update":
            results.append(_apply_update(path, body))
        else:
            results.append(_apply_delete(path))
    return "\n".join(outside + results)


# The files a patch writes, whose state an approval of it pins.
tool_profiles.register(NAME, tool_profiles.ToolProfile(
    written_paths=lambda args: [path for _, path, _ in _parse_sections(str(args["patch"]))],
))


# Register as an AgentTool. ``execute`` stays a plain callable so any
# existing import-and-call sites keep working; the return value (an
# AgentTool) is discarded — it's already in the registry.
function(
    name=NAME,
    description=DESCRIPTION,
    parameters=SPEC["parameters"],
    toolset=['core'],
    unsafe_in=["plan"],
    # Exempt: paths are parsed out of the patch text, not a path/file_path
    # argument. execute() already validate_write_path's each target.
    path_params={},
    url_params=[],
)(execute)
