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
import stat
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from openprogram.host._platform.filesystem import filesystem_path, past_max_path, renamed_by_windows
from openprogram.programs._host.runtime import function
from openprogram.runtime.permissions import tool_profiles
from openprogram.state.files.text_encoding import FileText, UndecodableText, UnwritableText, file_text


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
    # Any other character ``str.splitlines`` breaks at belongs to a patch line.
    lines = [line.removesuffix("\r") for line in patch.removesuffix("\n").split("\n")]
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
                if ln.strip():
                    raise ValueError(f"unexpected line outside file section: {ln!r}")
                continue  # blank leading line
            cur_body.append(ln)
    flush()
    return sections


def _extract_move_target(body: list[str], path: str) -> tuple[str | None, list[str]]:
    """Extract an optional ``*** Move to: <dest>`` header from an ``update`` section."""
    move_to: str | None = None
    remaining: list[str] = []
    seen_hunk_content = False
    for ln in body:
        if ln.startswith("*** Move to:"):
            if move_to is not None:
                raise ValueError(f"duplicate '*** Move to:' in Update File section for {path}")
            if seen_hunk_content:
                raise ValueError(f"'*** Move to:' must appear before hunk lines in {path}")
            dest = ln[len("*** Move to:") :].strip()
            if not dest:
                raise ValueError(f"empty '*** Move to:' destination in {path}")
            move_to = dest
            continue
        if ln.strip():
            seen_hunk_content = True
        remaining.append(ln)
    return move_to, remaining


def _read_patch(patch: str) -> list[tuple[str, str, str | None, list[str]]]:
    """``(op, path, move target, body)`` of every section; ``ValueError`` when malformed.

    The permission checks learn the files a patch changes from here too, so
    a header one of them accepts is one the other sees.
    """
    parsed: list[tuple[str, str, str | None, list[str]]] = []
    for op, path, body in _parse_sections(patch):
        if op == "update":
            move_to, body = _extract_move_target(body, path)
            parsed.append((op, path, move_to, body))
            continue
        if any(ln.startswith("*** Move to:") for ln in body):
            raise ValueError(f"'*** Move to:' is only valid inside '*** Update File:' ({path})")
        parsed.append((op, path, None, body))
    return parsed


def _apply_add(path: str, body: list[str]) -> str:
    from .changing import Change, as_bytes, carry_out

    content = _add_content(body)
    diag_note = carry_out([Change(path, None, as_bytes(path, content), "add", content)])
    msg = f"Added {path} ({len(body)} lines)"
    return f"{msg}\n{diag_note}" if diag_note else msg


def _held(path: str, op: str) -> bytes:
    from .changing import Refused, read_seen

    data = read_seen(path)
    if data is None:
        raise Refused(f"Error: {op} File target not found: {path}")
    return data


def _apply_delete(path: str) -> str:
    from .changing import Change, carry_out

    carry_out([Change(path, _held(path, "Delete"), None, "delete")])
    return f"Deleted {path}"


def _replace_line_span(
    text: str, before_lines: list[str], after_lines: list[str],
    context_of: list[int | None],
) -> tuple[int, str, list[str], list[int]]:
    """Replace one consecutive line sequence. Mid-line substrings do not match.
    ``context_of`` names, for each after-line, the before-line it repeats.

    Exact lines first, then the deterministic fallbacks of
    ``_edit_match.find_line_window``. Every line outside the span keeps its
    bytes, and a new line ends as the line it replaces or follows does.
    """
    from ._edit_match import find_line_window, line_ending, split_lines
    rows = split_lines(text)
    lines = [line for line, _end in rows]
    n = len(before_lines)
    if n == 0:
        return 0, text, [], []
    hits, after_lines, notes = find_line_window(lines, before_lines, after_lines)
    if len(hits) != 1:
        hit_lines = [h + 1 for h in hits[:10]] if len(hits) > 1 else []
        return len(hits), text, notes, hit_lines
    i = hits[0]
    span = rows[i:i + n]
    new_rows: list[tuple[str, str]] = []
    at = 0  # The span's line that the next added line replaces.
    for line, kept in zip(after_lines, context_of):
        if kept is not None:
            new_rows.append(span[kept])
            at = kept
        else:
            new_rows.append((line, span[min(at, n - 1)][1]))
        at += 1
    if new_rows and context_of[-1] is None and i + n == len(rows):
        # The file still ends with a line break, or without one, as before.
        new_rows[-1] = (new_rows[-1][0], span[-1][1])
    out = rows[:i] + new_rows + rows[i + n:]
    for index in range(i, i + len(new_rows)):
        # The file's last line had no terminator, and a line follows it now.
        if index < len(out) - 1 and not out[index][1]:
            near = out[index - 1][1] if index else ""
            out[index] = (out[index][0], near or line_ending(text) or "\n")
    return 1, "".join(line + end for line, end in out), notes, []


def _apply_hunks_to_text(
    text: str, body: list[str], path: str,
) -> tuple[str | None, str | None, int, list[str]]:
    """Apply update hunks in memory.

    Returns (new_text, error, applied, normalizations used by any hunk).
    """
    from ._edit_match import format_line_list, format_line_window_diagnostic, line_texts

    # A byte order mark is no part of the first line, for the patch as for the reader.
    mark = "\ufeff" if text.startswith("\ufeff") else ""
    text = text[len(mark):]
    hunks: list[list[str]] = []
    current: list[str] = []
    started = False
    pre_hunk_nonempty: list[str] = []
    for ln in body:
        if ln.startswith("@@"):
            if not started and pre_hunk_nonempty:
                return None, (
                    f"Error: unexpected content before first '@@' hunk header in {path}: {pre_hunk_nonempty[0]!r}"
                ), 0, []
            if started and current:
                hunks.append(current)
            current = []
            started = True
            continue
        if started:
            current.append(ln)
        elif ln.strip():
            pre_hunk_nonempty.append(ln)
    if started and current:
        hunks.append(current)
    if not started:
        if not body:
            return None, f"Error: Update File section for {path} contains no hunks", 0, []
        hunks = [body]

    applied = 0
    used: list[str] = []
    for idx, hunk in enumerate(hunks):
        before_lines: list[str] = []
        after_lines: list[str] = []
        context_of: list[int | None] = []
        for ln in hunk:
            if ln == "*** End of File":
                continue
            if not ln:
                context_of.append(len(before_lines))
                before_lines.append("")
                after_lines.append("")
                continue
            tag, rest = ln[0], ln[1:].removeprefix("\ufeff") if mark else ln[1:]
            if tag == " ":
                context_of.append(len(before_lines))
                before_lines.append(rest)
                after_lines.append(rest)
            elif tag == "-":
                before_lines.append(rest)
            elif tag == "+":
                context_of.append(None)
                after_lines.append(rest)
            else:
                return None, (
                    f"Error: malformed hunk line in {path} (expected ' ', '+', or '-' prefix): {ln!r}"
                ), applied, used
        if not "\n".join(before_lines):
            return None, (
                f"Error: hunk #{idx + 1} in {path} has no context or removal lines"
            ), applied, used
        count, text, notes, hit_lines = _replace_line_span(
            text, before_lines, after_lines, context_of,
        )
        if count == 0:
            diag = format_line_window_diagnostic(line_texts(text), before_lines)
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
    return mark + text, None, applied, used


def _patched(before: FileText, body: list[str], path: str) -> tuple[str | None, str | None, int, list[str]]:
    """:func:`_apply_hunks_to_text` on the file's text. The new text has no byte order mark."""
    mark = "\ufeff" if before.mark else ""
    text, err, applied, used = _apply_hunks_to_text(mark + before.text, body, path)
    return text.removeprefix(mark) if text else text, err, applied, used


def _one_file(path: str, other: str) -> bool:
    try:
        return os.path.samefile(filesystem_path(path), filesystem_path(other))
    except OSError:
        return False


def _apply_update(path: str, body: list[str], *, move_to: str | None = None) -> str:
    from .changing import Change, Refused, as_bytes, carry_out

    data = _held(path, "Update")
    after, text, detail = data, None, ""
    if move_to is None or any(ln.strip() for ln in body):
        before = file_text(data)
        text, err, applied, used = _patched(before, body, path)
        if text is None:
            raise Refused(err)
        after = as_bytes(move_to or path, before.encoded(text))
        note = f"; matched after normalizing {' and '.join(used)}" if used else ""
        detail = f" ({applied} hunk{'s' if applied != 1 else ''}{note}{before.written_note(text)})"
    if move_to is None or move_to == path:
        changes = [Change(path, data, after, "update", text)]
    elif _one_file(path, move_to):
        changes = [Change(move_to, data, after, "add", text, respelled=path)]
    else:
        mode = stat.S_IMODE(os.stat(filesystem_path(path)).st_mode)
        changes = [Change(move_to, None, after, "add", text, mode=mode), Change(path, data, None, "delete")]
    diag_note = carry_out(changes)
    msg = f"Moved {path} -> {move_to}{detail}" if move_to and move_to != path else f"Updated {path}{detail}"
    return f"{msg}\n{diag_note}" if diag_note else msg


def _add_content(body: list[str]) -> str:
    content = "\n".join(l[1:] if l.startswith("+") else l for l in body)
    return content + ("" if content.endswith("\n") else "\n")


def execute(patch: str, **_: Any) -> str:
    try:
        parsed_ops = _read_patch(patch)
    except ValueError as e:
        return f"Error parsing patch: {e}"
    if not parsed_ops:
        return "Error: patch contains no file operations"
    sections = [(_op, _path, _body) for _op, _path, _move, _body in parsed_ops]

    # An SSH conversation patches the remote disk.
    from ._remote import is_mesh_uri, remote_target
    _remote_fs = remote_target()
    if _remote_fs is not None:
        if any(_m is not None for _, _, _m, _ in parsed_ops):
            return "Error: '*** Move to:' is only supported on local workspace files"
        from . import _remote
        return _remote.apply_patch(_remote_fs, sections)

    _non_empty_paths = [
        _p
        for _op, _path, _move, _body in parsed_ops
        for _p in ((_path, _move) if _move else (_path,))
        if _p
    ]
    _mesh_flags = [is_mesh_uri(_p) for _p in _non_empty_paths]
    if any(_mesh_flags):
        if not all(_mesh_flags):
            return "Error: apply_patch cannot mix local paths and mesh:// URIs in one patch"
        if any(_m is not None for _, _, _m, _ in parsed_ops):
            return "Error: '*** Move to:' is not supported on mesh:// URIs"
        from . import _remote
        return _remote.mesh_apply_patch(sections)

    # Relative paths resolve against the bound worktree, as for write and
    # edit; with none bound they stay relative and are refused below.
    from openprogram.state.worktree.path_resolve import resolve_path
    outside: list[str] = []
    resolved_ops: list[tuple[str, str, str | None, list[str]]] = []
    for _op, _path, _move, _body in parsed_ops:
        _abs, _warn = resolve_path(_path) if _path else (_path, None)
        if _warn and _warn not in outside:
            outside.append(_warn)
        _abs_move: str | None = None
        if _move is not None:
            _abs_move, _move_warn = resolve_path(_move) if _move else (_move, None)
            if _move_warn and _move_warn not in outside:
                outside.append(_move_warn)
        resolved_ops.append((_op, _abs, _abs_move, _body))

    # Validate the complete patch before changing its first file; a later
    # denied path must not leave an earlier section partially applied.
    from openprogram.host.sandbox import validate_write_path
    for _op, path, move_to, _body in resolved_ops:
        for candidate in ((path, move_to) if move_to else (path,)):
            if candidate and os.path.isabs(candidate):
                violation = validate_write_path(past_max_path(candidate))
                if violation:
                    from openprogram.runtime.permissions import refusal
                    raise refusal.sandbox("apply_patch", violation)

    from .changing import Refused, prepare, read_seen, take_back

    # Apply every section in memory first so a later failure does not
    # leave an earlier file already written. Track existence separately from
    # decoded text so deleting binary files or checking Add File collisions
    # never attempts to decode it.
    exists_state: dict[str, bool] = {}
    drafts: dict[str, str] = {}
    files: dict[str, FileText] = {}  # As on disk, for the encoding a draft is written in.
    moved_sources: dict[str, str] = {}
    fresh_ok: set[str] = set()
    errors: list[str] = []

    def _exists(p: str) -> bool:
        if p not in exists_state:
            exists_state[p] = os.path.lexists(filesystem_path(p))
        return exists_state[p]

    def _draft(p: str) -> FileText:
        if p not in drafts:
            files[p] = file_text(_held(moved_sources.get(p, p), "Update"))
            drafts[p] = files[p].text
        return replace(files[p], text=drafts[p]) if p in files else FileText(b"", drafts[p])

    for op, path, move_to, body in resolved_ops:
        if not path or not os.path.isabs(path):
            errors.append(f"Error: path must be absolute: {path}")
            continue
        if move_to is not None and (not move_to or not os.path.isabs(move_to)):
            errors.append(f"Error: Move to path must be absolute: {move_to}")
            continue
        try:
            if op == "add":
                renamed = renamed_by_windows(path)
                if renamed:
                    errors.append(f"Error: {renamed}")
                elif _exists(path):
                    errors.append(f"Error: Add File target already exists: {path}")
                else:
                    exists_state[path] = True
                    drafts[path] = _add_content(body)
                    files.pop(path, None)
                    moved_sources.pop(path, None)
                    fresh_ok.add(path)
            elif op == "update":
                renamed = renamed_by_windows(move_to) if move_to else None
                if renamed:
                    errors.append(f"Error: {renamed}")
                    continue
                if not _exists(path):
                    errors.append(f"Error: Update File target not found: {path}")
                    continue
                if path not in fresh_ok:
                    read_seen(path)
                dest = move_to if (move_to and move_to != path) else None
                if dest is not None and _exists(dest):
                    if {path, dest} & (drafts.keys() | moved_sources.keys()) or not _one_file(path, dest):
                        errors.append(f"Error: Move to target already exists: {dest}")
                        continue
                has_hunks = any(ln.strip() for ln in body)
                if dest is not None and not has_hunks:
                    if path in drafts:
                        drafts[dest] = drafts.pop(path)
                        files.pop(dest, None)
                        if path in files:
                            files[dest] = files.pop(path)
                        moved_sources.pop(dest, None)
                    else:
                        moved_sources[dest] = moved_sources.pop(path, path)
                    exists_state[path] = False
                    fresh_ok.discard(path)
                    exists_state[dest] = True
                    fresh_ok.add(dest)
                    continue
                try:
                    before = _draft(path)
                    new_text, err, _applied, _used = _patched(before, body, path)
                    if new_text is not None:
                        before.encoded(new_text)
                except (UndecodableText, UnwritableText) as exc:
                    errors.append(f"Error: {path} {exc}")
                    continue
                if err:
                    errors.append(err)
                else:
                    assert new_text is not None
                    if dest is not None:
                        exists_state[path] = False
                        drafts.pop(path, None)
                        moved_sources.pop(path, None)
                        fresh_ok.discard(path)
                        exists_state[dest] = True
                        drafts[dest] = new_text
                        files.pop(dest, None)
                        if path in files:
                            files[dest] = files.pop(path)
                        moved_sources.pop(dest, None)
                        fresh_ok.add(dest)
                    else:
                        drafts[path] = new_text
                        moved_sources.pop(path, None)
                        fresh_ok.add(path)
            elif op == "delete":
                if any(ln.strip() for ln in body):
                    errors.append(f"Error: Delete File section for {path} must not contain body lines")
                    continue
                if not _exists(path):
                    errors.append(f"Error: Delete File target not found: {path}")
                    continue
                if path not in fresh_ok:
                    read_seen(path)
                exists_state[path] = False
                drafts.pop(path, None)
                moved_sources.pop(path, None)
                fresh_ok.discard(path)
            else:
                errors.append(f"Error: unknown op {op!r} for {path}")
        except Refused as exc:
            errors.append(str(exc))
        except Exception as e:
            errors.append(f"Error applying {op} to {path}: {type(e).__name__}: {e}")
    if errors:
        return "\n".join(errors)

    results: list[str] = []
    try:
        # Files that cannot be recorded stop the patch before its first write.
        prepared = prepare(list(dict.fromkeys(
            target for _op, path, move_to, _body in resolved_ops for target in (path, move_to) if target)))
    except Refused as exc:
        return str(exc)
    try:
        for op, path, move_to, body in resolved_ops:
            if op == "add":
                results.append(_apply_add(path, body))
            elif op == "update":
                results.append(_apply_update(path, body, move_to=move_to))
            else:
                results.append(_apply_delete(path))
    except Exception as exc:
        take_back(prepared, str(exc))
        if not isinstance(exc, Refused):
            raise
        results.insert(0, str(exc))
    return "\n".join(outside + results)


def _file_changes(args: Mapping[str, Any]) -> list[tool_profiles.FileChange]:
    return [
        tool_profiles.FileChange(op, path, move_to)
        for op, path, move_to, _body in _read_patch(str(args.get("patch", "")))
    ]


def _written_paths(args: dict[str, Any]) -> list[str]:
    from openprogram.state.worktree.path_resolve import resolve_path

    try:
        changes = _file_changes(args)
    except ValueError:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for change in changes:
        for candidate in (change.path, change.moved_to):
            if not candidate:
                continue
            resolved = resolve_path(candidate)[0]
            resolved_abs = os.path.abspath(resolved)
            if resolved_abs not in seen:
                seen.add(resolved_abs)
                out.append(resolved_abs)
    return out


# The files a patch writes, whose state an approval of it pins, and what it
# does to each, which rules and the limits of outside turns are checked against.
tool_profiles.register(NAME, tool_profiles.ToolProfile(
    written_paths=_written_paths,
    file_changes=_file_changes,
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
