"""lsp_hover — type signature and documentation at a symbol position."""
from __future__ import annotations

from typing import Any

from openprogram.host._platform.filesystem import drive_path
from openprogram.programs._host.runtime import function
from openprogram.programs.tools.code.lsp.shared import mesh_lsp_query, position, prepare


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


def _hover_impl(file: str, line: int, column: int) -> str:
    mesh_res = mesh_lsp_query("hover", file, line=line, column=column)
    if mesh_res is not None:
        return mesh_res
    file = drive_path(file)
    server, uri, error = prepare(file)
    if error:
        return error
    assert server is not None
    try:
        result = server.hover(uri, position(file, line, column))
    except Exception as exc:
        return f"Error: {type(exc).__name__}: {exc}"
    if not isinstance(result, dict):
        return f"No hover info at {file}:{line}:{column}"
    text = _format_hover_contents(result.get("contents"))
    if not text:
        return f"No hover info at {file}:{line}:{column}"
    return text


@function(
    name="lsp_hover",
    accept_edits_safe=True,
    description=(
        "Get resolved type signature and docstring info for the symbol at "
        "`file:line:column` (1-based coordinates)."
    ),
    toolset=["core"],
)
def lsp_hover(file: str, line: int, column: int) -> str:
    """Return hover documentation and type signature for a symbol."""
    return _hover_impl(file, line, column)
