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
import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from openprogram.programs._host.runtime import function
from openprogram.runtime.permissions import tool_profiles
from openprogram.state.files.text_encoding import FileText, UnwritableText, file_text


NAME = "apply_patch"

DESCRIPTION = (
    "Apply multi-file patch (Add/Update/Delete); prefer `edit` for single edits, `write` for full files.\n"
    "  *** Begin Patch\n"
    "  *** Update File: /abs/path.py\n"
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
                "description": "Full patch text (*** Begin Patch ... *** End Patch).",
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


_UNIFIED_HUNK_RE = re.compile(r"^-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s+@@(.*)$")
_BLOCK_CLOSE_TOKENS = frozenset({"}", "};", "},", "});", "]", "],", ")", "),", "end"})
_BLOCK_CONTINUATION_PREFIXES = (
    "else:", "elif ", "except", "finally:", "} else", "} catch", "} finally",
)


def _parse_hunk_anchor(line: str) -> str:
    """Extract the optional context anchor from an ``@@`` hunk header line."""
    raw = line[2:].strip()
    if not raw:
        return ""
    match = _UNIFIED_HUNK_RE.match(raw)
    if match is not None:
        return match.group(1).strip()
    return raw


def _indent_width(line: str) -> int:
    width = 0
    for ch in line:
        if ch == " ":
            width += 1
        elif ch == "\t":
            width += 4
        else:
            break
    return width


def _anchor_block_end(lines: list[str], idx: int, limit: int) -> int:
    """Return the exclusive end line index of the block or section starting at ``idx``."""
    anchor_line = lines[idx]
    anchor_indent = _indent_width(anchor_line)
    anchor_stripped = anchor_line.strip()

    # Advance past multi-line header signatures (e.g. ``def foo(\n a,\n):``).
    paren_depth = (
        anchor_line.count("(") - anchor_line.count(")")
        + anchor_line.count("[") - anchor_line.count("]")
    )
    j = idx + 1
    while j < limit and paren_depth > 0:
        paren_depth += (
            lines[j].count("(") - lines[j].count(")")
            + lines[j].count("[") - lines[j].count("]")
        )
        j += 1
    while j < limit and not lines[j].strip():
        j += 1

    # Indented block header (Python def/class, brace-block function/class/impl, YAML map).
    if j < limit and _indent_width(lines[j]) > anchor_indent:
        for k in range(j + 1, limit):
            stripped = lines[k].strip()
            if not stripped:
                continue
            ind = _indent_width(lines[k])
            if ind < anchor_indent:
                return k
            if ind == anchor_indent:
                if stripped in _BLOCK_CLOSE_TOKENS:
                    return k + 1
                if stripped.startswith(_BLOCK_CONTINUATION_PREFIXES):
                    continue
                return k
        return limit

    # Flat comment / section header (e.g. ``# section A`` or ``[section]``).
    if anchor_stripped.startswith(("#", "//", "--", "[")):
        seen_body = False
        prev_blank = False
        for k in range(idx + 1, limit):
            stripped = lines[k].strip()
            if not stripped:
                prev_blank = True
                continue
            ind = _indent_width(lines[k])
            if ind < anchor_indent:
                return k
            is_marker = stripped.startswith(("#", "//", "--", "["))
            if seen_body and prev_blank and ind == anchor_indent and is_marker:
                return k
            if not is_marker:
                seen_body = True
            prev_blank = False
    return limit


def _narrow_regions_by_anchor(
    lines: list[str],
    regions: list[tuple[int, int]],
    anchor: str,
) -> list[tuple[int, int]]:
    """Narrow active ``(lo, hi)`` line intervals to blocks matching ``anchor``."""
    stripped_anchor = anchor.strip()
    if not stripped_anchor:
        return regions

    predicates = [
        lambda ln: ln == anchor,
        lambda ln: ln.strip() == stripped_anchor,
    ]
    if len(stripped_anchor) >= 2:
        predicates.append(lambda ln: stripped_anchor in ln.strip())

    for pred in predicates:
        next_regions: list[tuple[int, int]] = []
        seen_starts: set[int] = set()
        for lo, hi in regions:
            for idx in range(lo, hi):
                if idx in seen_starts:
                    continue
                if pred(lines[idx]):
                    seen_starts.add(idx)
                    next_regions.append((idx, _anchor_block_end(lines, idx, hi)))
        if next_regions:
            return next_regions
    return []


def _scope_hits_by_anchors(
    lines: list[str],
    hits: list[int],
    anchors: list[str],
) -> list[int] | None:
    """Filter multi-hit hunk indices to those falling inside stacked ``@@`` anchor regions."""
    if not anchors:
        return None
    regions: list[tuple[int, int]] = [(0, len(lines))]
    for anchor in anchors:
        regions = _narrow_regions_by_anchor(lines, regions, anchor)
        if not regions:
            return None
    return [h for h in hits if any(lo <= h < hi for lo, hi in regions)]


def _replace_line_span(
    text: str, before_lines: list[str], after_lines: list[str],
    context_of: list[int | None],
    anchors: list[str] | tuple[str, ...] = (),
) -> tuple[int, str, list[str], list[int]]:
    """Replace one consecutive line sequence. Mid-line substrings do not match.
    ``context_of`` names, for each after-line, the before-line it repeats.

    Exact lines first, then the deterministic fallbacks of
    ``_edit_match.find_line_window``. When multiple windows match and ``@@``
    context anchors were supplied, narrows matches to the anchor region(s),
    succeeding only when the narrowed target is unique. Every line outside the
    span keeps its bytes, and a new line ends as the line it replaces or
    follows does.
    """
    from ._edit_match import find_line_window, line_ending, split_lines
    rows = split_lines(text)
    lines = [line for line, _end in rows]
    n = len(before_lines)
    if n == 0:
        return 0, text, [], []
    hits, after_lines, notes = find_line_window(lines, before_lines, after_lines)
    if len(hits) > 1 and anchors:
        scoped = _scope_hits_by_anchors(lines, hits, list(anchors))
        if scoped:
            hits = scoped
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
    hunks: list[tuple[list[str], list[str]]] = []
    current_anchors: list[str] = []
    current: list[str] = []
    started = False
    pre_hunk_nonempty: list[str] = []
    for ln in body:
        if ln.startswith("@@"):
            if not started and pre_hunk_nonempty:
                return None, (
                    f"Error: unexpected content before first '@@' hunk header in {path}: {pre_hunk_nonempty[0]!r}"
                ), 0, []
            anchor = _parse_hunk_anchor(ln)
            if started and current:
                hunks.append((current_anchors, current))
                current_anchors = []
                current = []
            if anchor:
                current_anchors.append(anchor)
            started = True
            continue
        if started:
            current.append(ln)
        elif ln.strip():
            pre_hunk_nonempty.append(ln)
    if started and current:
        hunks.append((current_anchors, current))
    if not started:
        if not body:
            return None, f"Error: Update File section for {path} contains no hunks", 0, []
        hunks = [([], body)]

    applied = 0
    used: list[str] = []
    for idx, (anchors, hunk) in enumerate(hunks):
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
        if not before_lines:
            return None, (
                f"Error: hunk #{idx + 1} in {path} has no context or removal lines"
            ), applied, used
        count, text, notes, hit_lines = _replace_line_span(
            text, before_lines, after_lines, context_of, anchors=anchors,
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


def _add_content(body: list[str]) -> str:
    if not body:
        return ""
    content = "\n".join(l[1:] if l.startswith("+") else l for l in body)
    return content + ("" if content.endswith("\n") else "\n")


def _plan(place, sections: list[tuple[str, str, str | None, list[str]]]) -> tuple[list, list[str]]:
    """The changes a patch makes, one for each file, and what the result says of each section.

    A section is applied to what those before it leave. Nothing is written;
    ``Refused`` names everything that is wrong with the patch.
    """
    from .changing import Change, Refused, as_bytes

    files: dict[str, Change] = {}  # By the file, in the order of the last section of each.
    texts: dict[str, FileText | None] = {}
    said: list[str] = []
    errors: list[str] = []
    outside: list[str] = []

    def located(path: str, creates: bool) -> tuple[str, str, str]:
        path, warning = place.locate(path, "apply_patch", creates=creates)
        if warning and warning not in outside:
            outside.append(warning)
        return place.file_named(path), path, place.shown(path)

    def held(op: str, key: str, path: str) -> Change:
        if key not in files:
            data = place.read_seen(path)
            files[key] = Change(path, data, data, "")
        if files[key].after is None:
            raise Refused(f"Error: {op} File target not found: {place.shown(path)}")
        return files[key]

    def vacant(op: str, key: str, path: str) -> None:
        if files[key].after is not None if key in files else place.taken(path):
            raise Refused(f"Error: {op} target already exists: {place.shown(path)}")

    def leave(key: str, path: str, after: bytes | None, text: FileText | None = None, mode: int | None = None) -> None:
        was = files.pop(key, None) or Change(path, None, None, "")
        there = "" if was.before is None else was.respelled or was.path  # The name it has on the disk.
        if after is None:
            path = there or path
        respelled = there if there != path else ""
        op = "delete" if after is None else "add" if respelled or was.before is None else "update"
        files[key] = Change(path, was.before, after, op, text and text.text, mode, respelled=respelled)
        texts[key] = text

    for op, path, move_to, body in sections:
        shown = path
        try:
            key, path, shown = located(path, op == "add")
            target, new, new_shown = located(move_to, True) if move_to else (key, path, shown)
            has_body = any(ln.strip() for ln in body)
            if op == "add":
                vacant("Add File", key, path)
                content = _add_content(body)
                leave(key, path, as_bytes(place, path, content), FileText(b"", content))
                said.append(f"Added {shown} ({len(body)} lines)")
            elif op == "delete":
                if has_body:
                    raise Refused(f"Error: Delete File section for {shown} must not contain body lines")
                held("Delete", key, path)
                leave(key, path, None)
                said.append(f"Deleted {shown}")
            else:
                file = held("Update", key, path)
                if target != key:
                    vacant("Move to", target, new)
                after, text, mode, detail = file.after, texts.get(key), file.mode, ""
                if has_body or new == path:
                    before = text or file_text(after)
                    new_text, err, applied, used = _patched(before, body, shown)
                    if new_text is None:
                        raise Refused(err)
                    after = as_bytes(place, new, before.encoded(new_text))
                    text = replace(before, text=new_text)
                    note = f"; matched after normalizing {' and '.join(used)}" if used else ""
                    detail = f" ({applied} hunk{'s' if applied != 1 else ''}{note}{before.written_note(new_text)})"
                if target != key and mode is None and file.before is not None:
                    mode = place.mode(file.respelled or file.path)
                leave(target, new if move_to else file.path, after, text, mode)
                if target != key:
                    leave(key, path, None)
                said.append((f"Updated {shown}" if new == path else f"Moved {shown} -> {new_shown}") + detail)
        except Refused as exc:
            errors.append(str(exc))
            if isinstance(exc.__cause__, ConnectionError):
                break  # The machine does not answer; it is not asked again for each file.
        except UnwritableText as exc:
            errors.append(f"Error: {shown} {exc}")
        except (OSError, ValueError) as exc:
            errors.append(f"Error applying {op} to {shown}: {type(exc).__name__}: {exc}")
    if errors:
        raise Refused("\n".join(errors))
    return [file for file in files.values() if file.after != file.before or file.respelled], [*outside, *said]


def execute(patch: str, **_: Any) -> str:
    try:
        parsed_ops = _read_patch(patch)
    except ValueError as e:
        return f"Error parsing patch: {e}"
    if not parsed_ops:
        return "Error: patch contains no file operations"

    # An SSH conversation patches the remote disk.
    from . import _remote
    from .changing import THIS_COMPUTER, Refused, carry_out
    moves = [move_to for _op, _path, move_to, _body in parsed_ops if move_to]
    place = _remote.place(*(path for _op, path, _move, _body in parsed_ops), *moves)
    if moves and place is not THIS_COMPUTER:
        return "Error: '*** Move to:' is only supported on local workspace files"

    try:
        changes, said = _plan(place, parsed_ops)
        diag_note = carry_out(place, changes)
    except Refused as exc:
        return str(exc)
    return "\n".join([*said, *([diag_note] if diag_note else [])])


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
    accept_edits_safe=True,
    # Exempt: paths are parsed out of the patch text, not a path/file_path
    # argument. execute() already validate_write_path's each target.
    path_params={},
    url_params=[],
)(execute)
