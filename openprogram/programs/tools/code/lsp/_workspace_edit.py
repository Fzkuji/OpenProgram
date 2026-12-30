"""Transactional LSP WorkspaceEdit validation, preview, and commit via ``changing.py``.

Imported lazily by ``lsp_rename`` and ``lsp_code_actions`` so importing the
LSP tool package adds zero startup modules.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import difflib
import os
from pathlib import Path
import re
import stat
from typing import Any, Mapping

from openprogram.host._platform.filesystem import drive_path, filesystem_path
from openprogram.host.lsp.client import uri_to_path
from openprogram.programs.tools.files.changing import (
    THIS_COMPUTER,
    Change,
    Refused,
    as_bytes,
    carry_out,
)
from openprogram.state.files.text_encoding import (
    FileText,
    UndecodableText,
    UnwritableText,
    file_text,
    holds_text,
)

MAX_PREVIEW_CHARS = 16_000
MAX_FILES_LISTED = 50
_LSP_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\n|\r|$)")


class WorkspaceEditError(Exception):
    """Raised when an LSP WorkspaceEdit is invalid, unsafe, or cannot be applied."""


@dataclass
class _VirtualFile:
    path: str
    before: bytes | None
    after: bytes | None
    text: FileText | None = None
    mode: int | None = None
    respelled: str = ""
    edits: int = 0
    created: bool = False
    deleted: bool = False
    renamed_from: str = ""


@dataclass(frozen=True)
class WorkspaceEditOutcome:
    summary: str
    files_changed: int
    total_edits: int
    diagnostics: str = ""
    dry_run: bool = False


def _split_lsp_lines(text: str) -> list[str]:
    """Split text using LSP line endings (``\\r\\n``, ``\\n``, ``\\r``) only."""
    if not text:
        return []
    parts = _LSP_LINE_RE.findall(text)
    if parts and parts[-1] == "":
        parts.pop()
    return parts


def _utf16_pos_to_offset(lines: list[str], line_starts: list[int], total_len: int, pos: Mapping[str, Any]) -> int:
    """Convert an LSP 0-based ``{line, character}`` UTF-16 position to a Python str offset."""
    if not isinstance(pos, Mapping):
        raise WorkspaceEditError(f"invalid LSP position: {pos!r}")
    raw_line = pos.get("line", 0)
    raw_char = pos.get("character", 0)
    if isinstance(raw_line, bool) or not isinstance(raw_line, int) or raw_line < 0:
        raise WorkspaceEditError(f"invalid LSP line number: {raw_line!r}")
    if isinstance(raw_char, bool) or not isinstance(raw_char, int) or raw_char < 0:
        raise WorkspaceEditError(f"invalid LSP character offset: {raw_char!r}")

    if raw_line >= len(lines):
        return total_len

    raw_line_text = lines[raw_line]
    content = raw_line_text.rstrip("\r\n")
    units = 0
    idx = 0
    for idx, ch in enumerate(content):
        if units >= raw_char:
            return line_starts[raw_line] + idx
        units += 2 if ord(ch) > 0xFFFF else 1
    return line_starts[raw_line] + len(content)


def apply_text_edits(text: str, edits: list[dict[str, Any]]) -> tuple[str, int]:
    """Apply a batch of LSP ``TextEdit`` items to ``text`` using UTF-16 coordinates.

    Validates non-overlapping spans and applies in reverse offset order so
    offsets never shift while preserving order for same-point insertions.
    """
    if not edits:
        return text, 0

    lines = _split_lsp_lines(text)
    line_starts: list[int] = []
    offset = 0
    for chunk in lines:
        line_starts.append(offset)
        offset += len(chunk)
    total_len = len(text)

    resolved: list[tuple[int, int, int, str]] = []
    for index, edit in enumerate(edits):
        if not isinstance(edit, Mapping):
            raise WorkspaceEditError(f"invalid TextEdit entry: {edit!r}")
        rng = edit.get("range")
        if not isinstance(rng, Mapping) or "start" not in rng or "end" not in rng:
            raise WorkspaceEditError(f"TextEdit missing range: {edit!r}")
        new_text = edit.get("newText")
        if not isinstance(new_text, str):
            raise WorkspaceEditError("TextEdit missing string newText")
        start = _utf16_pos_to_offset(lines, line_starts, total_len, rng["start"])
        end = _utf16_pos_to_offset(lines, line_starts, total_len, rng["end"])
        if end < start:
            raise WorkspaceEditError(f"TextEdit range end precedes start ({start} > {end})")
        resolved.append((start, end, index, new_text))

    resolved.sort(key=lambda item: (item[0], item[1], item[2]))
    for prev, cur in zip(resolved, resolved[1:]):
        if prev[1] > cur[0]:
            raise WorkspaceEditError(
                f"overlapping TextEdits at offsets [{prev[0]}, {prev[1]}) and [{cur[0]}, {cur[1]})"
            )

    out = text
    for start, end, _index, new_text in reversed(resolved):
        out = out[:start] + new_text + out[end:]
    return out, len(resolved)


def _is_within_root(target: Path, root: Path) -> bool:
    try:
        target.relative_to(root)
        return True
    except ValueError:
        return False


def _validate_target_uri(
    uri: str,
    *,
    workspace_real: Path,
    tool_name: str,
    creates: bool,
    place: Any,
    turn_req: Any,
) -> tuple[str, str]:
    """Validate an LSP ``file://`` URI against workspace, sandbox, and file safety policies.

    Returns ``(file_key, abs_path)``.
    """
    if not isinstance(uri, str) or not uri.startswith("file:"):
        raise WorkspaceEditError(f"unsupported non-file URI in WorkspaceEdit: {uri!r}")

    raw_path = drive_path(uri_to_path(uri))
    if not raw_path or not os.path.isabs(raw_path) or "\x00" in raw_path:
        raise WorkspaceEditError(f"WorkspaceEdit URI did not resolve to a valid absolute path: {uri!r}")

    raw_segments = [seg for seg in re.split(r"[/\\]+", raw_path) if seg]
    if ".." in raw_segments:
        raise WorkspaceEditError(
            f"refused WorkspaceEdit URI containing parent traversal segments: {uri!r}"
        )

    # 1. Workspace containment (resolving symlinks AND collapsing dot segments on non-existent suffixes).
    target_real = Path(os.path.realpath(os.path.normpath(raw_path)))
    if not _is_within_root(target_real, workspace_real):
        raise WorkspaceEditError(
            f"refused WorkspaceEdit target outside workspace {str(workspace_real)!r}: {raw_path!r}"
        )

    # 2. Sandbox write policy via changing.py's place.locate() on the normalized target path.
    abs_path, _outside = place.locate(str(target_real), tool_name, creates=creates)
    if not _is_within_root(Path(os.path.realpath(abs_path)), workspace_real):
        raise WorkspaceEditError(
            f"refused WorkspaceEdit target outside workspace {str(workspace_real)!r}: {abs_path!r}"
        )

    # 3. Dangerous files / directories (.git, .ssh, shell profiles, Windows bypasses).
    from openprogram.runtime.permissions.file_safety import dangerous_path, turn_dirs

    within = [str(workspace_real)]
    if turn_req is not None:
        within.extend(turn_dirs(turn_req))
    danger = dangerous_path(abs_path, within)
    if danger:
        raise WorkspaceEditError(f"refused protected WorkspaceEdit target {abs_path!r}: {danger}")

    # 4. Read-only directory references when a turn request is bound.
    if turn_req is not None:
        from openprogram.state.directory_references import read_only_refusal

        ro_reason = read_only_refusal(abs_path, turn_dirs(turn_req))
        if ro_reason:
            raise WorkspaceEditError(f"refused read-only reference target {abs_path!r}: {ro_reason}")

    return place.file_named(abs_path), abs_path


def _read_disk_bytes(path: str) -> bytes | None:
    native = filesystem_path(path)
    try:
        st = os.lstat(native)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise WorkspaceEditError(f"Error reading {path}: {type(exc).__name__}: {exc}") from exc
    if stat.S_ISDIR(st.st_mode):
        raise WorkspaceEditError(f"refused WorkspaceEdit on directory: {path}")
    try:
        real_st = os.stat(native)
        if not stat.S_ISREG(real_st.st_mode):
            raise WorkspaceEditError(f"refused WorkspaceEdit on non-regular file: {path}")
        with open(native, "rb") as handle:
            return handle.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise WorkspaceEditError(f"Error reading {path}: {type(exc).__name__}: {exc}") from exc


def _plan_workspace_edit(
    workspace_edit: Mapping[str, Any],
    *,
    workspace: str,
    tool_name: str,
    place: Any,
    turn_req: Any,
) -> list[_VirtualFile]:
    if not isinstance(workspace_edit, Mapping):
        raise WorkspaceEditError("LSP returned an invalid WorkspaceEdit payload")

    workspace_real = Path(os.path.realpath(drive_path(workspace)))
    files: dict[str, _VirtualFile] = {}

    def load_entry(key: str, abs_path: str) -> _VirtualFile:
        entry = files.get(key)
        if entry is None:
            raw = _read_disk_bytes(abs_path)
            entry = _VirtualFile(path=abs_path, before=raw, after=raw)
            files[key] = entry
        return entry

    def apply_doc_edits(uri: str, edits: list[dict[str, Any]]) -> None:
        if not edits:
            return
        key, abs_path = _validate_target_uri(
            uri,
            workspace_real=workspace_real,
            tool_name=tool_name,
            creates=False,
            place=place,
            turn_req=turn_req,
        )
        entry = load_entry(key, abs_path)
        if entry.after is None:
            raise WorkspaceEditError(f"WorkspaceEdit target file not found: {abs_path}")
        if not holds_text(entry.after):
            raise WorkspaceEditError(f"WorkspaceEdit target appears to be binary: {abs_path}")
        try:
            ft = entry.text or file_text(entry.after)
        except UndecodableText as exc:
            raise WorkspaceEditError(f"{abs_path}: {exc}") from exc
        new_text, count = apply_text_edits(ft.text, edits)
        try:
            encoded = as_bytes(place, entry.path, ft.encoded(new_text))
        except UnwritableText as exc:
            raise WorkspaceEditError(f"{abs_path}: {exc}") from exc
        entry.after = encoded
        entry.text = replace(ft, text=new_text)
        entry.edits += count

    doc_changes = workspace_edit.get("documentChanges")
    if isinstance(doc_changes, list) and doc_changes:
        for item in doc_changes:
            if not isinstance(item, Mapping):
                raise WorkspaceEditError(f"invalid documentChanges item: {item!r}")
            kind = str(item.get("kind") or "").strip().lower()
            if kind == "create":
                uri = str(item.get("uri") or "")
                opts = item.get("options") if isinstance(item.get("options"), Mapping) else {}
                overwrite = bool(opts.get("overwrite"))
                ignore_if_exists = bool(opts.get("ignoreIfExists"))
                key, abs_path = _validate_target_uri(
                    uri,
                    workspace_real=workspace_real,
                    tool_name=tool_name,
                    creates=True,
                    place=place,
                    turn_req=turn_req,
                )
                entry = load_entry(key, abs_path)
                if entry.after is not None:
                    if overwrite:
                        entry.after = b""
                        entry.text = FileText(b"", "")
                        entry.created = True
                        entry.deleted = False
                    elif not ignore_if_exists:
                        raise WorkspaceEditError(f"CreateFile target already exists: {abs_path}")
                else:
                    entry.after = b""
                    entry.text = FileText(b"", "")
                    entry.created = True
                    entry.deleted = False
            elif kind == "delete":
                uri = str(item.get("uri") or "")
                opts = item.get("options") if isinstance(item.get("options"), Mapping) else {}
                ignore_missing = bool(opts.get("ignoreIfNotExists"))
                key, abs_path = _validate_target_uri(
                    uri,
                    workspace_real=workspace_real,
                    tool_name=tool_name,
                    creates=False,
                    place=place,
                    turn_req=turn_req,
                )
                entry = load_entry(key, abs_path)
                if entry.after is None:
                    if not ignore_missing:
                        raise WorkspaceEditError(f"DeleteFile target not found: {abs_path}")
                else:
                    entry.after = None
                    entry.text = None
                    entry.deleted = True
            elif kind == "rename":
                old_uri = str(item.get("oldUri") or "")
                new_uri = str(item.get("newUri") or "")
                opts = item.get("options") if isinstance(item.get("options"), Mapping) else {}
                overwrite = bool(opts.get("overwrite"))
                ignore_if_exists = bool(opts.get("ignoreIfExists"))
                old_key, old_path = _validate_target_uri(
                    old_uri,
                    workspace_real=workspace_real,
                    tool_name=tool_name,
                    creates=False,
                    place=place,
                    turn_req=turn_req,
                )
                new_key, new_path = _validate_target_uri(
                    new_uri,
                    workspace_real=workspace_real,
                    tool_name=tool_name,
                    creates=True,
                    place=place,
                    turn_req=turn_req,
                )
                src = load_entry(old_key, old_path)
                if src.after is None:
                    raise WorkspaceEditError(f"RenameFile source not found: {old_path}")
                if new_key == old_key:
                    if new_path != src.path:
                        src.respelled = src.respelled or src.path
                        src.path = new_path
                        src.renamed_from = old_path
                else:
                    dst = load_entry(new_key, new_path)
                    if dst.after is not None:
                        if not overwrite:
                            if ignore_if_exists:
                                continue
                            raise WorkspaceEditError(f"RenameFile destination already exists: {new_path}")
                    mode = src.mode
                    if mode is None and src.before is not None:
                        mode = place.mode(src.respelled or src.path)
                    dst.after = src.after
                    dst.text = src.text
                    dst.mode = mode
                    dst.edits += src.edits
                    dst.renamed_from = old_path
                    dst.deleted = False
                    src.after = None
                    src.text = None
                    src.edits = 0
                    src.deleted = True
            else:
                td = item.get("textDocument")
                uri = str(td.get("uri") or "") if isinstance(td, Mapping) else ""
                raw_edits = item.get("edits")
                edits = [e for e in raw_edits if isinstance(e, dict)] if isinstance(raw_edits, list) else []
                apply_doc_edits(uri, edits)
    else:
        raw_changes = workspace_edit.get("changes")
        if isinstance(raw_changes, Mapping):
            for uri, raw_edits in raw_changes.items():
                edits = [e for e in raw_edits if isinstance(e, dict)] if isinstance(raw_edits, list) else []
                apply_doc_edits(str(uri), edits)

    return [
        entry
        for entry in files.values()
        if entry.after != entry.before or bool(entry.respelled)
    ]


def _rel(path: str, workspace: str) -> str:
    try:
        return os.path.relpath(path, workspace)
    except ValueError:
        return path


def _render_preview(entries: list[_VirtualFile], workspace: str) -> str:
    chunks: list[str] = []
    used = 0
    truncated = False
    for entry in entries:
        rel = _rel(entry.path, workspace)
        old_text = entry.before.decode("utf-8", errors="replace") if entry.before is not None else ""
        new_text = entry.after.decode("utf-8", errors="replace") if entry.after is not None else ""
        diff_lines = list(
            difflib.unified_diff(
                old_text.splitlines(),
                new_text.splitlines(),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
                lineterm="",
                n=2,
            )
        )
        block = "\n".join(diff_lines) if diff_lines else f"(renamed {rel})"
        if used + len(block) + 2 > MAX_PREVIEW_CHARS:
            remaining = MAX_PREVIEW_CHARS - used
            if remaining > 120:
                chunks.append(block[:remaining] + "\n... [preview truncated]")
            truncated = True
            break
        chunks.append(block)
        used += len(block) + 2
    if truncated:
        chunks.append(f"... preview truncated ({len(entries)} file(s) total)")
    return "\n\n".join(chunks)


def apply_workspace_edit(
    workspace_edit: Mapping[str, Any] | None,
    *,
    workspace: str,
    tool_name: str,
    dry_run: bool = False,
    place: Any = None,
) -> WorkspaceEditOutcome:
    """Validate and transactionally apply (or preview) an LSP ``WorkspaceEdit``.

    All filesystem mutations go through ``openprogram.programs.tools.files.changing.carry_out``
    for optimistic version checks, atomic multi-file rollback, Undo/Rewind checkpoints,
    read-baseline updates, and post-edit diagnostics/LSP/index synchronization.
    """
    if not workspace_edit:
        return WorkspaceEditOutcome(summary="No edits returned.", files_changed=0, total_edits=0, dry_run=dry_run)

    eff_place = THIS_COMPUTER if place is None else place
    turn_req = None
    try:
        from openprogram.runtime.agent.turns.request import get_turn_request

        turn_req = get_turn_request()
    except Exception:
        turn_req = None

    if not dry_run and turn_req is not None and getattr(turn_req, "permission_mode", None) == "plan":
        from openprogram.runtime.permissions import refusal

        raise refusal.plan_write(tool_name, {"workspace": workspace})

    try:
        entries = _plan_workspace_edit(
            workspace_edit,
            workspace=workspace,
            tool_name=tool_name,
            place=eff_place,
            turn_req=turn_req,
        )
    except Refused as exc:
        raise WorkspaceEditError(str(exc)) from exc
    if not entries:
        return WorkspaceEditOutcome(summary="No changes required.", files_changed=0, total_edits=0, dry_run=dry_run)

    total_edits = sum(e.edits for e in entries)
    file_lines: list[str] = []
    for entry in entries[:MAX_FILES_LISTED]:
        rel = _rel(entry.path, workspace)
        if entry.before is None:
            tag = "create"
        elif entry.after is None:
            tag = "delete"
        elif entry.renamed_from:
            tag = f"rename from {_rel(entry.renamed_from, workspace)}"
        else:
            tag = f"{entry.edits} edit{'s' if entry.edits != 1 else ''}"
        file_lines.append(f"  - {rel} ({tag})")
    if len(entries) > MAX_FILES_LISTED:
        file_lines.append(f"  ... and {len(entries) - MAX_FILES_LISTED} more file(s)")

    if dry_run:
        header = (
            f"Dry run ({tool_name}): would modify {len(entries)} file{'s' if len(entries) != 1 else ''}"
            + (f" ({total_edits} edit{'s' if total_edits != 1 else ''})" if total_edits else "")
            + ":"
        )
        preview = _render_preview(entries, workspace)
        summary = "\n".join([header, *file_lines, "", preview]) if preview else "\n".join([header, *file_lines])
        return WorkspaceEditOutcome(
            summary=summary,
            files_changed=len(entries),
            total_edits=total_edits,
            dry_run=True,
        )

    changes: list[Change] = []
    for entry in entries:
        if entry.after is None:
            op = "delete"
        elif entry.before is None or entry.respelled:
            op = "add"
        else:
            op = "edit"
        changes.append(
            Change(
                path=entry.path,
                before=entry.before,
                after=entry.after,
                op=op,
                text=entry.text.text if entry.text is not None else None,
                mode=entry.mode,
                respelled=entry.respelled,
            )
        )

    try:
        diag_note = carry_out(eff_place, changes)
    except Refused as exc:
        raise WorkspaceEditError(str(exc)) from exc

    header = (
        f"Applied {len(entries)} file{'s' if len(entries) != 1 else ''}"
        + (f" ({total_edits} edit{'s' if total_edits != 1 else ''})" if total_edits else "")
        + ":"
    )
    parts = [header, *file_lines]
    if diag_note:
        parts.append(diag_note)
    return WorkspaceEditOutcome(
        summary="\n".join(parts),
        files_changed=len(entries),
        total_edits=total_edits,
        diagnostics=diag_note,
        dry_run=False,
    )


__all__ = [
    "WorkspaceEditError",
    "WorkspaceEditOutcome",
    "apply_text_edits",
    "apply_workspace_edit",
]
