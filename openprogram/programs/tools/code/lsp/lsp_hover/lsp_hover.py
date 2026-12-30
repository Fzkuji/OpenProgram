"""lsp_hover — type signature and documentation at a symbol position."""
from __future__ import annotations

from typing import Any

from openprogram.host._platform.filesystem import drive_path
from openprogram.programs._host.runtime import function
from openprogram.programs.tools.code.lsp.shared import (
    mesh_lsp_query,
    prepare,
    resolve_position,
)


def _format_hover_contents(contents: Any) -> str:
    if isinstance(contents, str):
        return contents.strip()
    if isinstance(contents, dict):
        val = contents.get("value")
        return str(val or "").strip()
    if isinstance(contents, list):
        parts = [_format_hover_contents(item) for item in contents]
        return "\n\n".join(p for p in parts if p)
    return ""


def _hover_impl(
    file: str,
    line: int,
    column: int | None = None,
    symbol: str = "",
) -> str:
    mesh_res = mesh_lsp_query("hover", file, line=line, column=column or 1)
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
        result = server.hover(uri, pos)
    except Exception as exc:
        return f"Error: {type(exc).__name__}: {exc}"
    if not isinstance(result, dict):
        return f"No hover info at {file}:{line}:{resolved_col}"
    text = _format_hover_contents(result.get("contents"))
    if not text:
        return f"No hover info at {file}:{line}:{resolved_col}"
    return text


@function(
    name="lsp_hover",
    accept_edits_safe=True,
    description=(
        "Get resolved type signature and docstring info for the symbol on "
        "`file:line` (1-based). Supply `symbol` (recommended) and/or 1-based "
        "`column`; the column snaps automatically when `symbol` is provided or "
        "`column` lands on whitespace/punctuation.\n"
        "\n"
        "Args:\n"
        "  file: absolute path to the file containing the symbol.\n"
        "  line: 1-based line number of the symbol.\n"
        "  column: optional 1-based column of the symbol.\n"
        "  symbol: optional symbol name on `line` to resolve its exact UTF-16 column automatically."
    ),
    toolset=["core"],
)
def lsp_hover(
    file: str,
    line: int,
    column: int | None = None,
    symbol: str = "",
) -> str:
    """Return hover documentation and type signature for a symbol."""
    return _hover_impl(file, line, column=column, symbol=symbol)
