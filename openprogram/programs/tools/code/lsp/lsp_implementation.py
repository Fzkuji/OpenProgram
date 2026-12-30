"""lsp_implementation — concrete implementations of an interface, trait, or abstract symbol."""
from __future__ import annotations

from openprogram.host._platform.filesystem import drive_path
from openprogram.programs._host.runtime import function
from openprogram.programs.tools.code.lsp.shared import (
    MAX_LOCATIONS,
    format_location,
    prepare,
    read_line,
    resolve_position,
    truncate,
)
from openprogram.runtime.permissions import tool_profiles


def _implementation_impl(
    file: str,
    line: int,
    column: int | None = None,
    symbol: str = "",
) -> str:
    """Locate concrete implementations of the symbol at ``file:line``."""
    file = drive_path(file)
    server, uri, error = prepare(file)
    if error:
        return error
    assert server is not None

    pos, resolved_col, pos_err = resolve_position(file, line, column=column, symbol=symbol)
    if pos_err or pos is None:
        return pos_err

    try:
        locations = server.implementation(uri, pos)
    except Exception as exc:
        return f"Error: {type(exc).__name__}: {exc}"

    if not locations:
        return f"No implementations found for the symbol at {file}:{line}:{resolved_col}"

    root = server.workspace
    entries: list[str] = []
    for location in locations:
        if not isinstance(location, dict):
            continue
        text = read_line(location)
        suffix = f"  {text}" if text else ""
        entries.append(f"{format_location(location, root)}{suffix}")

    if not entries:
        return f"No implementations found for the symbol at {file}:{line}:{resolved_col}"

    header = f"{len(entries)} implementation{'s' if len(entries) != 1 else ''}"
    return header + "\n" + truncate(entries, MAX_LOCATIONS, "implementations")


tool_profiles.register(
    "lsp_implementation",
    tool_profiles.ToolProfile(
        capability=lambda _args: "fs.read",
        reads_only=lambda _args: True,
        runs_beside_others=lambda _args: True,
    ),
)


@function(
    name="lsp_implementation",
    defer=True,
    accept_edits_safe=True,
    search_hint="lsp implementation interface abstract trait subclass concrete override",
    description=(
        "LSP implementations.\n"
        "Locates concrete implementations of an interface, trait, or abstract symbol at `file:line` "
        "(1-based); `symbol` snaps UTF-16 column automatically."
    ),
    toolset=["core"],
    path_params={"file": "read"},
)
def lsp_implementation(
    file: str,
    line: int,
    column: int | None = None,
    symbol: str = "",
) -> str:
    """Find concrete implementations of the symbol at file:line.

    Args:
        file: Absolute file path.
        line: 1-based line number.
        column: Optional 1-based column.
        symbol: Optional symbol name on `line` for automatic UTF-16 column snap.
    """
    return _implementation_impl(file, line, column=column, symbol=symbol)


__all__ = ["_implementation_impl", "lsp_implementation"]
