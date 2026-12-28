"""workbench tool — create, inspect, and edit JSON Canvas 1.0 `.canvas` boards.

Operates on workspace `.canvas` workbench files using the shared helpers in
``openprogram.host.resources.workbench_files``. All unknown fields are
preserved, writes are atomic (temp file + ``os.replace``), and every path
passes the host sandbox checks before reading or writing.
"""

from __future__ import annotations

import json
import os
from typing import Any

from openprogram.host._platform.filesystem import drive_path
from openprogram.host.resources.workbench_files import (
    add_canvas_edges,
    add_canvas_nodes,
    auto_layout_canvas,
    canvas_summary,
    empty_canvas,
    find_workbenches,
    read_canvas_file,
    read_canvas_with_mtime,
    remove_canvas_edges,
    remove_canvas_nodes,
    update_canvas_nodes,
    workbench_lock,
    write_canvas_atomic,
)
from openprogram.programs._authoring.helpers import read_string_param
from openprogram.programs._host.runtime import ToolReturn, function
from openprogram.runtime.permissions import refusal, tool_profiles

NAME = "workbench"

DESCRIPTION = (
    "Create, inspect, and edit JSON Canvas 1.0 `.canvas` workbench files in the "
    "workspace. Supports listing workbenches, creating boards, reading summaries "
    "or full JSON, adding/updating/removing nodes (text, file, folder, link, "
    "group, session, terminal) with default sizes and non-overlapping placement, "
    "adding/removing edges, and auto-laying out cards. Writes are atomic and "
    "preserve unknown fields."
)

_ACTIONS = (
    "list_workbenches",
    "create",
    "read",
    "add_nodes",
    "update_nodes",
    "remove_nodes",
    "add_edges",
    "remove_edges",
    "auto_layout",
)

_WRITE_ACTIONS = frozenset({
    "create",
    "add_nodes",
    "update_nodes",
    "remove_nodes",
    "add_edges",
    "remove_edges",
    "auto_layout",
})

SPEC: dict[str, Any] = {
    "name": NAME,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(_ACTIONS),
                "description": "Operation to perform on a `.canvas` workbench.",
            },
            "path": {
                "type": "string",
                "description": (
                    "Absolute or relative path to the `.canvas` file (for all actions "
                    "except `list_workbenches`). For `create`, `.canvas` is appended if omitted."
                ),
            },
            "root": {
                "type": "string",
                "description": "Directory to scan for `list_workbenches` (defaults to current working directory).",
            },
            "detail": {
                "type": "string",
                "enum": ["summary", "full"],
                "description": "For `read`: return a concise summary (default) or the full JSON Canvas document.",
            },
            "overwrite": {
                "type": "boolean",
                "description": "For `create`: allow replacing an existing `.canvas` file (default false).",
            },
            "nodes": {
                "type": "array",
                "items": {"type": "object"},
                "description": (
                    "For `create`/`add_nodes`: node objects (type: text/file/folder/link/group/session/terminal; "
                    "`session` requires `sessionId` and accepts optional `title`; "
                    "`terminal` accepts optional `cwd`, `label`, and `terminalId`; "
                    "width/height/x/y/id are auto-filled if omitted). "
                    "For `update_nodes`: patch objects each containing `id` and fields to update."
                ),
            },
            "edges": {
                "type": "array",
                "items": {"type": "object"},
                "description": (
                    "For `create`/`add_edges`: edge objects with `fromNode`, `toNode`, and optional "
                    "`fromSide`, `toSide`, `fromEnd`, `toEnd`, `color`, `label`."
                ),
            },
            "ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "For `remove_nodes` / `remove_edges`: IDs of nodes or edges to remove.",
            },
            "gap": {
                "type": "integer",
                "description": "For `auto_layout`: spacing in pixels between cards (default 32).",
            },
            "cols": {
                "type": "integer",
                "description": "For `auto_layout`: optional grid column count.",
            },
        },
        "required": ["action"],
    },
}


def _resolve_path(path: str) -> str:
    return os.path.abspath(drive_path(path))


def _ensure_canvas_ext(path: str) -> str:
    return path if path.lower().endswith(".canvas") else f"{path}.canvas"


def _json_reply(payload: dict[str, Any]) -> ToolReturn:
    return ToolReturn(text=json.dumps(payload, indent=2, ensure_ascii=False))


def _error(message: str) -> ToolReturn:
    return ToolReturn(text=f"Error: {message}", is_error=True)


def _check_sandbox(path: str, *, write: bool) -> None:
    from openprogram.host.sandbox import validate_read_path, validate_write_path

    violation = validate_read_path(path)
    if violation:
        raise refusal.sandbox(NAME, violation)
    if write:
        violation = validate_write_path(path)
        if violation:
            raise refusal.sandbox(NAME, violation)


def _execute_result(
    action: str | None = None,
    path: str | None = None,
    root: str | None = None,
    detail: str | None = None,
    overwrite: bool = False,
    nodes: list[dict[str, Any]] | None = None,
    edges: list[dict[str, Any]] | None = None,
    ids: list[str] | None = None,
    gap: int | None = None,
    cols: int | None = None,
    **kw: Any,
) -> ToolReturn:
    action = (action or read_string_param(kw, "action", "op", "mode") or "").strip().lower()
    if not action:
        return _error(f"`action` is required (one of {', '.join(_ACTIONS)}).")
    if action not in _ACTIONS:
        return _error(f"unknown action {action!r}. Expected one of {', '.join(_ACTIONS)}.")

    if action == "list_workbenches":
        scan_root = _resolve_path(root or read_string_param(kw, "root", "dir", "directory") or ".")
        _check_sandbox(scan_root, write=False)
        if not os.path.isdir(scan_root):
            return _error(f"directory does not exist: {scan_root}")
        listing = find_workbenches(scan_root)
        return _json_reply({"root": scan_root, **listing})

    path_arg = path or read_string_param(kw, "path", "file", "workbench_path")
    if not path_arg:
        return _error(f"`path` is required for action {action!r}.")

    resolved = _resolve_path(_ensure_canvas_ext(path_arg) if action == "create" else path_arg)
    is_write = action in _WRITE_ACTIONS
    _check_sandbox(resolved, write=is_write)

    try:
        if action == "create":
            with workbench_lock(resolved):
                if os.path.exists(resolved) and not overwrite:
                    return _error(f"workbench already exists at `{resolved}`. Pass overwrite=true to replace it.")
                doc = empty_canvas()
                added_node_ids: list[str] = []
                added_edge_ids: list[str] = []
                skipped_edges: list[str] = []
                if nodes:
                    doc, added_node_ids = add_canvas_nodes(doc, nodes)
                if edges:
                    doc, added_edge_ids, skipped_edges = add_canvas_edges(doc, edges)
                write_canvas_atomic(resolved, doc)
            return _json_reply({
                "ok": True,
                "path": resolved,
                "node_ids": added_node_ids,
                "edge_ids": added_edge_ids,
                "skipped_edges": skipped_edges,
            })

        if action == "read":
            if not os.path.isfile(resolved):
                return _error(f"workbench file not found: `{resolved}`.")
            doc = read_canvas_file(resolved)
            mode = (detail or read_string_param(kw, "detail", "view") or "summary").strip().lower()
            if mode == "full":
                return _json_reply({"path": resolved, "document": doc})
            if mode != "summary":
                return _error(f"invalid detail {mode!r}. Expected 'summary' or 'full'.")
            return _json_reply({"path": resolved, **canvas_summary(doc)})

        with workbench_lock(resolved):
            if not os.path.isfile(resolved):
                return _error(f"workbench file not found: `{resolved}`.")
            doc, mtime = read_canvas_with_mtime(resolved)

            if action == "add_nodes":
                if not nodes:
                    return _error("`nodes` must be a non-empty array for `add_nodes`.")
                next_doc, added_ids = add_canvas_nodes(doc, nodes)
                write_canvas_atomic(resolved, next_doc, expected_mtime=mtime)
                return _json_reply({"ok": True, "path": resolved, "added_ids": added_ids, "node_count": len(next_doc["nodes"])})

            if action == "update_nodes":
                if not nodes:
                    return _error("`nodes` must be a non-empty array of patch objects for `update_nodes`.")
                next_doc, updated_ids, missing_ids = update_canvas_nodes(doc, nodes)
                write_canvas_atomic(resolved, next_doc, expected_mtime=mtime)
                return _json_reply({"ok": True, "path": resolved, "updated_ids": updated_ids, "missing_ids": missing_ids})

            if action == "remove_nodes":
                if not ids:
                    return _error("`ids` must be a non-empty array for `remove_nodes`.")
                next_doc, removed_ids, removed_edges = remove_canvas_nodes(doc, ids)
                write_canvas_atomic(resolved, next_doc, expected_mtime=mtime)
                return _json_reply({
                    "ok": True,
                    "path": resolved,
                    "removed_ids": removed_ids,
                    "removed_edges": removed_edges,
                })

            if action == "add_edges":
                if not edges:
                    return _error("`edges` must be a non-empty array for `add_edges`.")
                next_doc, added_ids, skipped = add_canvas_edges(doc, edges)
                write_canvas_atomic(resolved, next_doc, expected_mtime=mtime)
                return _json_reply({"ok": True, "path": resolved, "added_ids": added_ids, "skipped": skipped})

            if action == "remove_edges":
                if not ids:
                    return _error("`ids` must be a non-empty array for `remove_edges`.")
                next_doc, removed_ids = remove_canvas_edges(doc, ids)
                write_canvas_atomic(resolved, next_doc, expected_mtime=mtime)
                return _json_reply({"ok": True, "path": resolved, "removed_ids": removed_ids})

            # auto_layout
            layout_gap = 32 if gap is None else max(8, int(gap))
            next_doc = auto_layout_canvas(doc, gap=layout_gap, cols=cols)
            write_canvas_atomic(resolved, next_doc, expected_mtime=mtime)
            return _json_reply({"ok": True, "path": resolved, **canvas_summary(next_doc)})
    except ValueError as exc:
        return _error(str(exc))
    except OSError as exc:
        return _error(str(exc))


def execute(
    action: str | None = None,
    path: str | None = None,
    root: str | None = None,
    detail: str | None = None,
    overwrite: bool = False,
    nodes: list[dict[str, Any]] | None = None,
    edges: list[dict[str, Any]] | None = None,
    ids: list[str] | None = None,
    gap: int | None = None,
    cols: int | None = None,
    **kw: Any,
) -> str:
    """Keep plain calls returning text; registered calls preserve failure signals."""
    return _execute_result(
        action=action,
        path=path,
        root=root,
        detail=detail,
        overwrite=overwrite,
        nodes=nodes,
        edges=edges,
        ids=ids,
        gap=gap,
        cols=cols,
        **kw,
    ).text or ""


def _written_paths(args: Any) -> list[str]:
    if not isinstance(args, dict):
        return []
    action = str(args.get("action") or args.get("op") or args.get("mode") or "").strip().lower()
    if action not in _WRITE_ACTIONS:
        return []
    raw = args.get("path") or args.get("file") or args.get("workbench_path")
    if not isinstance(raw, str) or not raw.strip():
        return []
    return [_ensure_canvas_ext(raw) if action == "create" else raw]


function(
    name=NAME,
    description=DESCRIPTION,
    parameters=SPEC["parameters"],
    toolset=["core"],
    path_params={"path": "read", "root": "read"},
)(_execute_result)

tool_profiles.register(NAME, tool_profiles.ToolProfile(written_paths=_written_paths))

__all__ = ["NAME", "SPEC", "execute", "DESCRIPTION"]
