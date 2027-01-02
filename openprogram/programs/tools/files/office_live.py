"""office_live_edit tool — safe, undo-integrated live commands on open ONLYOFFICE documents."""
from __future__ import annotations

from collections.abc import Mapping
import json
import os
from typing import Any

from openprogram.programs._host import services as _services
from openprogram.programs._host.runtime import ToolReturn, function
from openprogram.runtime.permissions import refusal, tool_profiles

NAME = "office_live_edit"
DESCRIPTION = (
    "Run a safe, allowlisted live command on a Word (.docx/.odt), Excel (.xlsx/.ods), or PowerPoint (.pptx/.odp) "
    "document currently open in OpenProgram's ONLYOFFICE editor. Changes apply directly inside the live editor with "
    "full native Undo (Cmd+Z) and formula recalculation. Never accepts arbitrary JavaScript. "
    "Word ops: read_snapshot, replace_selection, insert_text, insert_paragraph, search_replace, add_comment, set_track_changes. "
    "Excel ops: read_range, set_range_values, set_formula, add_comment, format_range. "
    "PowerPoint ops: read_slides, replace_selected_text, add_slide, add_text_box, update_slide_text. "
    "If the file is not currently open in ONLYOFFICE, use the office-files skill to edit it on disk instead."
)

_READ_ONLY_OPS = frozenset({"read_snapshot", "read_range", "read_slides"})

_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "file_path": {
            "type": "string",
            "description": "Absolute local path to the Office document currently open in ONLYOFFICE.",
        },
        "op": {
            "type": "string",
            "description": (
                "Allowlisted live command name: "
                "Word (read_snapshot, replace_selection, insert_text, insert_paragraph, search_replace, add_comment, set_track_changes); "
                "Excel (read_range, set_range_values, set_formula, add_comment, format_range); "
                "PowerPoint (read_slides, replace_selected_text, add_slide, add_text_box, update_slide_text)."
            ),
        },
        "params": {
            "type": "object",
            "description": "JSON parameters for the selected allowlisted command.",
        },
        "save": {
            "type": "boolean",
            "description": "Flush/save the edited document through the open editor controller after applying (default true; native Undo remains available).",
        },
    },
    "required": ["file_path", "op"],
}


def _resolve_local_path(file_path: str) -> str:
    from openprogram.host._platform.filesystem import drive_path
    from openprogram.state.worktree.path_resolve import resolve_path

    resolved = resolve_path(drive_path(file_path))[0]
    if not os.path.isabs(resolved):
        raise ValueError(f"file_path must be absolute, got {file_path!r}")
    return resolved


def _written_paths(args: Mapping[str, Any]) -> list[str]:
    op = str(args.get("op") or "").strip()
    if op in _READ_ONLY_OPS:
        return []
    raw_path = str(args.get("file_path") or "").strip()
    if not raw_path:
        return []
    try:
        return [_resolve_local_path(raw_path)]
    except (OSError, ValueError):
        return []


tool_profiles.register(NAME, tool_profiles.ToolProfile(
    written_paths=_written_paths,
    file_changes=lambda args: [tool_profiles.FileChange("modify", path) for path in _written_paths(args)],
))


@function(
    name=NAME,
    description=DESCRIPTION,
    parameters=_PARAMETERS,
    toolset=["core"],
    unsafe_in=["plan"],
    accept_edits_safe=True,
    path_params={"file_path": "write"},
    url_params=[],
)
def office_live_edit(
    file_path: str,
    op: str,
    params: dict[str, Any] | None = None,
    save: bool = True,
) -> ToolReturn:
    """Execute one allowlisted live command on an open ONLYOFFICE document."""
    from ._remote import remote_target

    if remote_target() is not None:
        return ToolReturn(
            text="Error: office_live_edit only operates on documents open in the local ONLYOFFICE editor.",
            is_error=True,
        )

    try:
        resolved = _resolve_local_path(file_path)
    except ValueError as exc:
        return ToolReturn(text=f"Error: {exc}", is_error=True)

    from openprogram.host._platform.filesystem import past_max_path
    from openprogram.host.sandbox import validate_read_path, validate_write_path

    is_read = str(op or "").strip() in _READ_ONLY_OPS
    violation = (
        validate_read_path(past_max_path(resolved))
        if is_read
        else validate_write_path(past_max_path(resolved))
    )
    if violation:
        raise refusal.sandbox(NAME, violation)

    office = _services.lookup("office_editor")
    if office is None:
        return ToolReturn(
            text=(
                "Error: the built-in ONLYOFFICE application is turned off. "
                "Enable ONLYOFFICE in Applications or edit the document on disk with the office-files skill."
            ),
            is_error=True,
        )

    reply = office.execute_live_command(
        resolved,
        str(op or "").strip(),
        params if isinstance(params, dict) else (None if params is None else {"_invalid": params}),
        save=bool(save),
    )
    if not reply.get("ok"):
        code = reply.get("reason_code") or "live_command_failed"
        message = reply.get("error") or "The live Office command failed."
        return ToolReturn(text=f"Error ({code}): {message}", is_error=True)

    result = reply.get("result")
    if isinstance(result, dict) and result.get("applied") is False:
        reason = result.get("reason") or "not_applied"
        message = result.get("error") or "The command could not be applied."
        return ToolReturn(text=f"Error ({reason}): {message}", is_error=True)

    summary: dict[str, Any] = {
        "ok": True,
        "file_path": resolved,
        "result": result if isinstance(result, dict) else {},
    }
    if "saved" in reply:
        summary["saved"] = reply["saved"]
    return ToolReturn(text=json.dumps(summary, ensure_ascii=False))


__all__ = ["DESCRIPTION", "NAME", "office_live_edit"]
