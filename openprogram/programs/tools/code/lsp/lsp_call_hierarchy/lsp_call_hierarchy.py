"""lsp_call_hierarchy — incoming callers and outgoing callees of a symbol."""
from __future__ import annotations

import os
from typing import Literal

from openprogram.host._platform.filesystem import drive_path
from openprogram.host.lsp.client import uri_to_path
from openprogram.programs._host.runtime import function
from openprogram.programs.tools.code.lsp.shared import MAX_LOCATIONS, position, prepare, truncate


def _call_hierarchy_impl(
    file: str,
    line: int,
    column: int,
    direction: Literal["incoming", "outgoing"] = "incoming",
) -> str:
    if direction not in ("incoming", "outgoing"):
        return f"Error: direction must be 'incoming' or 'outgoing', got {direction!r}"
    file = drive_path(file)
    server, uri, error = prepare(file)
    if error:
        return error
    assert server is not None
    try:
        calls = server.call_hierarchy(uri, position(file, line, column), direction=direction)
    except Exception as exc:
        return f"Error: {type(exc).__name__}: {exc}"
    if not calls:
        return f"No {direction} calls found at {file}:{line}:{column}"

    root = server.workspace
    key = "from" if direction == "incoming" else "to"
    entries: list[str] = []
    for entry in calls:
        target = entry.get(key) or {}
        name = str(target.get("name") or "?")
        target_uri = str(target.get("uri") or "")
        span = target.get("selectionRange") or target.get("range") or {}
        start_line = int((span.get("start") or {}).get("line", 0)) + 1
        if target_uri.startswith("file:"):
            path = uri_to_path(target_uri)
            try:
                path = os.path.relpath(path, root) if path else "?"
            except ValueError:
                pass
        else:
            path = target_uri or "?"
        entries.append(f"{name} ({path}:{start_line})")
    return truncate(entries, MAX_LOCATIONS, f"{direction} calls")


@function(
    name="lsp_call_hierarchy",
    accept_edits_safe=True,
    description=(
        "Trace incoming callers (`direction='incoming'`) or outgoing callees "
        "(`direction='outgoing'`) for the symbol at `file:line:column` (1-based)."
    ),
    toolset=["core"],
)
def lsp_call_hierarchy(
    file: str,
    line: int,
    column: int,
    direction: Literal["incoming", "outgoing"] = "incoming",
) -> str:
    """Inspect incoming or outgoing call hierarchy entries for a symbol."""
    return _call_hierarchy_impl(file, line, column, direction=direction)
