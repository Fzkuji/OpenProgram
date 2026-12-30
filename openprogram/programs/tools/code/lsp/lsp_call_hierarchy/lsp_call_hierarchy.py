"""lsp_call_hierarchy — incoming callers and outgoing callees of a symbol."""
from __future__ import annotations

import os
from typing import Literal

from openprogram.host._platform.filesystem import drive_path
from openprogram.host.lsp.client import uri_to_path
from openprogram.programs._host.runtime import function
from openprogram.programs.tools.code.lsp.shared import (
    MAX_LOCATIONS,
    prepare,
    resolve_position,
    truncate,
)


def _call_hierarchy_impl(
    file: str,
    line: int,
    column: int | None = None,
    direction: Literal["incoming", "outgoing"] = "incoming",
    symbol: str = "",
) -> str:
    if direction not in ("incoming", "outgoing"):
        return f"Error: direction must be 'incoming' or 'outgoing', got {direction!r}"
    file = drive_path(file)
    server, uri, error = prepare(file)
    if error:
        return error
    assert server is not None

    pos, resolved_col, pos_err = resolve_position(file, line, column=column, symbol=symbol)
    if pos_err or pos is None:
        return pos_err

    try:
        calls = server.call_hierarchy(uri, pos, direction=direction)
    except Exception as exc:
        return f"Error: {type(exc).__name__}: {exc}"
    if not calls:
        return f"No {direction} calls found at {file}:{line}:{resolved_col}"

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
        "(`direction='outgoing'`) for the symbol on `file:line` (1-based). "
        "Supply `symbol` (recommended) and/or 1-based `column`; the column snaps "
        "automatically when `symbol` is provided or `column` lands on whitespace/"
        "punctuation.\n"
        "\n"
        "Args:\n"
        "  file: absolute path to the file containing the symbol.\n"
        "  line: 1-based line number of the symbol.\n"
        "  column: optional 1-based column of the symbol.\n"
        "  direction: 'incoming' callers or 'outgoing' callees.\n"
        "  symbol: optional symbol name on `line` to resolve its exact UTF-16 column automatically."
    ),
    toolset=["core"],
)
def lsp_call_hierarchy(
    file: str,
    line: int,
    column: int | None = None,
    direction: Literal["incoming", "outgoing"] = "incoming",
    symbol: str = "",
) -> str:
    """Inspect incoming or outgoing call hierarchy entries for a symbol."""
    return _call_hierarchy_impl(file, line, column=column, direction=direction, symbol=symbol)
