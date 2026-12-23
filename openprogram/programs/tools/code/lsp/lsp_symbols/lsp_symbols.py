"""lsp_symbols — list document outline or search workspace symbols."""
from __future__ import annotations

import os
from typing import Any

from openprogram.host._platform.filesystem import drive_path
from openprogram.host.lsp.client import uri_to_path
from openprogram.programs._host.runtime import function
from openprogram.programs.tools.code.lsp.shared import MAX_LOCATIONS, mesh_lsp_query, prepare, truncate

_SYMBOL_KIND = {
    1: "File", 2: "Module", 3: "Namespace", 4: "Package", 5: "Class",
    6: "Method", 7: "Property", 8: "Field", 9: "Constructor", 10: "Enum",
    11: "Interface", 12: "Function", 13: "Variable", 14: "Constant",
    15: "String", 16: "Number", 17: "Boolean", 18: "Array", 19: "Object",
    20: "Key", 21: "Null", 22: "EnumMember", 23: "Struct", 24: "Event",
    25: "Operator", 26: "TypeParameter",
}


def _flatten_doc_symbols(items: list[dict[str, Any]], *, depth: int = 0) -> list[str]:
    lines: list[str] = []
    indent = "  " * depth
    for sym in items:
        if not isinstance(sym, dict):
            continue
        name = str(sym.get("name") or "?")
        kind = _SYMBOL_KIND.get(int(sym.get("kind") or 0), "Symbol")
        if "selectionRange" in sym or "range" in sym:
            span = sym.get("selectionRange") or sym.get("range") or {}
            line_num = int((span.get("start") or {}).get("line", 0)) + 1
            detail = f" — {sym['detail']}" if sym.get("detail") else ""
            lines.append(f"{indent}[{kind}] {name} (line {line_num}){detail}")
            children = sym.get("children") or []
            if isinstance(children, list) and children:
                lines.extend(_flatten_doc_symbols(children, depth=depth + 1))
        else:
            loc = sym.get("location") or {}
            line_num = int(((loc.get("range") or {}).get("start") or {}).get("line", 0)) + 1
            lines.append(f"[{kind}] {name} (line {line_num})")
    return lines


def _symbols_impl(file: str, query: str = "") -> str:
    mesh_res = mesh_lsp_query("symbols", file, query=query)
    if mesh_res is not None:
        return mesh_res
    file = drive_path(file)
    server, uri, error = prepare(file)
    if error:
        return error
    assert server is not None
    try:
        if query.strip():
            raw = server.workspace_symbols(query.strip())
            if not raw:
                return f"No workspace symbols matching {query!r}"
            entries: list[str] = []
            for sym in raw:
                if not isinstance(sym, dict):
                    continue
                kind = _SYMBOL_KIND.get(int(sym.get("kind") or 0), "Symbol")
                name = str(sym.get("name") or "?")
                loc = sym.get("location") or {}
                uri_str = str(loc.get("uri") or "")
                line_num = int(((loc.get("range") or {}).get("start") or {}).get("line", 0)) + 1
                if uri_str.startswith("file:"):
                    rel = uri_to_path(uri_str)
                    try:
                        rel = os.path.relpath(rel, server.workspace)
                    except ValueError:
                        pass
                else:
                    rel = uri_str or "?"
                entries.append(f"[{kind}] {name} — {rel}:{line_num}")
            return truncate(entries, MAX_LOCATIONS, "symbols")

        raw = server.document_symbols(uri)
        if not raw:
            return f"No symbols found in {file}"
        return truncate(_flatten_doc_symbols(raw), MAX_LOCATIONS, "symbols")
    except Exception as exc:
        return f"Error: {type(exc).__name__}: {exc}"


@function(
    name="lsp_symbols",
    accept_edits_safe=True,
    description=(
        "List hierarchical document symbols in `file`, or pass `query` to search "
        "symbols across the file's LSP workspace."
    ),
    toolset=["core"],
)
def lsp_symbols(file: str, query: str = "") -> str:
    """List file symbols or search workspace symbols."""
    return _symbols_impl(file, query=query)


__all__ = ["_symbols_impl", "lsp_symbols"]
