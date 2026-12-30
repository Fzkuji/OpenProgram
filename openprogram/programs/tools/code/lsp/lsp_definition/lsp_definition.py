"""lsp_definition — where the symbol at a position is actually defined."""
from __future__ import annotations

from openprogram.host._platform.filesystem import drive_path
from openprogram.programs._host.runtime import function
from openprogram.programs.tools.code.lsp.shared import (
    MAX_LOCATIONS,
    format_location,
    mesh_lsp_query,
    prepare,
    read_line,
    resolve_position,
    truncate,
)


def _definition_impl(
    file: str,
    line: int,
    column: int | None = None,
    symbol: str = "",
) -> str:
    """The tool's body, callable as plain Python (the @function wrapper
    below is the LLM-facing dispatch surface)."""
    mesh_res = mesh_lsp_query("definition", file, line=line, column=column or 1)
    if mesh_res is not None:
        return mesh_res
    file = drive_path(file)
    server, uri, error = prepare(file)
    if error:
        return error
    assert server is not None

    pos, resolved_col, pos_err = resolve_position(file, line, column=column, symbol=symbol)
    if pos_err or pos is None:
        return pos_err

    try:
        result = server.request("textDocument/definition", {
            "textDocument": {"uri": uri},
            "position": pos,
        })
    except Exception as exc:
        return f"Error: {type(exc).__name__}: {exc}"

    if isinstance(result, dict):
        locations = [result]
    else:
        locations = result or []
    if not locations:
        return f"No definition found for the symbol at {file}:{line}:{resolved_col}"

    root = server.workspace
    entries = []
    for location in locations:
        text = read_line(location)
        suffix = f"  {text}" if text else ""
        entries.append(f"{format_location(location, root)}{suffix}")

    return truncate(entries, MAX_LOCATIONS, "definitions")


@function(
    name="lsp_definition",
    accept_edits_safe=True,   # read-only analysis
    description=(
        "The true definition site of the symbol at a position, across "
        "files and installed packages.\n"
        "\n"
        "- Follows imports, re-exports and aliases to the real "
        "declaration, including into site-packages and node_modules.\n"
        "- `line` is 1-based. Supply `symbol` (recommended) and/or 1-based "
        "`column`; when `symbol` is given (or `column` lands on whitespace/"
        "punctuation), the column snaps to the symbol on `line`.\n"
        "- Output is one `path:line:col  source text` per definition; "
        "more than one appears for overloads and union types.\n"
        "\n"
        "Args:\n"
        "  file: absolute path to the file containing the symbol.\n"
        "  line: 1-based line number of the symbol.\n"
        "  column: optional 1-based column of the symbol (snaps to adjacent identifier if off by 1-2 chars).\n"
        "  symbol: optional symbol name on `line` to resolve its exact UTF-16 column automatically."
    ),
    toolset=["core"],
)
def lsp_definition(
    file: str,
    line: int,
    column: int | None = None,
    symbol: str = "",
) -> str:
    """Locate the definition of the symbol at file:line (by symbol name and/or column)."""
    return _definition_impl(file, line, column=column, symbol=symbol)
