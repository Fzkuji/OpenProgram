"""Helpers shared by the three LSP tools.

The tools speak 1-based line and column numbers because that is what
every editor, traceback and `file:line:col` string the model has ever
read uses. LSP is 0-based on both axes, so the conversion happens here
and nowhere else.
"""
from __future__ import annotations

import os
import re

from openprogram.host._platform.filesystem import drive_path
from openprogram.host.lsp import ServerUnavailable, get_server
from openprogram.host.lsp.client import LanguageServer, uri_to_path

# Enough locations to see the shape of a symbol's use without burying
# the turn. Beyond this the model should narrow the question.
MAX_LOCATIONS = 50
MAX_DIAGNOSTICS = 50

_IDENT_RE = re.compile(r"(?:[^\W\d]|[$_])[\w$]*", re.UNICODE)
_TRAILING_ATTACH_CHARS = frozenset("(),;:")
_DECL_KEYWORDS = frozenset({
    "async", "await", "class", "const", "def", "default", "enum", "export",
    "extern", "fn", "from", "func", "function", "impl", "import", "interface",
    "let", "mod", "private", "protected", "pub", "public", "return", "static",
    "struct", "trait", "type", "unsafe", "use", "var",
})


def prepare(file_path: str) -> tuple[LanguageServer | None, str, str]:
    """Resolve the file, start/reuse its server, and open the current text.

    The tools pass ``drive_path(file)`` and use that spelling throughout.

    Returns ``(server, uri, error)``. When ``error`` is non-empty the
    server is None and the string is the tool result to hand back.
    """
    if not os.path.isabs(file_path):
        return None, "", f"Error: file must be an absolute path, got {file_path!r}"
    if not os.path.isfile(file_path):
        return None, "", f"Error: file not found: {file_path}"
    try:
        server = get_server(file_path)
        uri = server.open_file(file_path)
    except ServerUnavailable as exc:
        return None, "", str(exc)
    except Exception as exc:
        return None, "", f"Error: {type(exc).__name__}: {exc}"
    return server, uri, ""


def _line(file_path: str, line_index: int) -> str:
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as handle:
            for index, text in enumerate(handle):
                if index == line_index:
                    return text
    except OSError:
        pass
    return ""


def _utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def position(file_path: str, line: int, column: int) -> dict:
    """1-based code-point coordinates to 0-based LSP UTF-16 coordinates."""
    line_index = max(1, line) - 1
    character_index = max(1, column) - 1
    text = _line(file_path, line_index)
    return {
        "line": line_index,
        "character": _utf16_units(text[:character_index]),
    }


def _find_symbol_offsets(text: str, symbol: str) -> list[int]:
    """Return 0-based code-point start offsets of ``symbol`` within ``text``."""
    sym = symbol.strip()
    if not sym:
        return []
    short_sym = sym.rsplit(".", 1)[-1].rsplit("::", 1)[-1].strip() or sym

    # 1. Qualified name (e.g. ``obj.method`` or ``mod::fn``): match full expression
    #    first and point at its leaf identifier to disambiguate same-named methods.
    if short_sym != sym:
        qual_hits = [
            m.end() - len(short_sym)
            for m in re.finditer(rf"(?<![\w$]){re.escape(sym)}(?![\w$])", text)
        ]
        if qual_hits:
            return qual_hits

    # 2. Whole-identifier match for the leaf symbol name.
    word_hits = [
        m.start()
        for m in re.finditer(rf"(?<![\w$]){re.escape(short_sym)}(?![\w$])", text)
    ]
    if word_hits:
        return word_hits

    # 3. Substring fallback for non-identifier / operator tokens.
    hits: list[int] = []
    pos = 0
    while True:
        idx = text.find(short_sym, pos)
        if idx < 0:
            break
        hits.append(idx)
        pos = idx + max(1, len(short_sym))
    return hits


def resolve_position(
    file_path: str,
    line: int,
    column: int | None = None,
    symbol: str = "",
) -> tuple[dict[str, int] | None, int, str]:
    """Resolve 1-based ``(line, column, symbol)`` into ``(lsp_position, display_col, error)``.

    - When ``symbol`` is non-empty, locates it on ``line`` (picking the
      occurrence nearest ``column`` when both are given) and converts its
      code-point offset to LSP UTF-16 code units.
    - When ``symbol`` is empty and ``column`` lands on an identifier, keeps
      ``column`` verbatim; when ``column`` lands on whitespace or punctuation,
      snaps to the adjacent identifier on ``line``.
    - When both ``symbol`` and ``column`` are omitted, snaps to the first
      non-keyword identifier on ``line`` (falling back to the first identifier
      or column 1).
    """
    line_index = max(1, int(line)) - 1
    raw_line = _line(file_path, line_index)
    text = raw_line.rstrip("\r\n")
    sym = str(symbol or "").strip()

    if sym:
        offsets = _find_symbol_offsets(text, sym)
        if offsets:
            if column is not None:
                target_idx = max(1, int(column)) - 1
                char_idx = min(offsets, key=lambda idx: (abs(idx - target_idx), idx))
            else:
                char_idx = offsets[0]
            return (
                {"line": line_index, "character": _utf16_units(text[:char_idx])},
                char_idx + 1,
                "",
            )
        if column is None:
            return (
                None,
                1,
                f"Error: symbol {sym!r} not found on line {max(1, int(line))} of {file_path}",
            )

    spans = [(m.start(), m.end(), m.group(0)) for m in _IDENT_RE.finditer(text)]
    if column is not None:
        char_idx = max(1, int(column)) - 1
        if any(start <= char_idx < end for start, end, _tok in spans):
            resolved_idx = char_idx
        elif spans:
            ch = text[char_idx] if 0 <= char_idx < len(text) else ""
            prefer_preceding = ch in _TRAILING_ATTACH_CHARS

            def _snap_key(span: tuple[int, int, str]) -> tuple[int, int, int, int, int]:
                start, end, tok = span
                dist = (start - char_idx) if char_idx < start else (char_idx - (end - 1))
                is_kw = 1 if tok in _DECL_KEYWORDS else 0
                attach_rank = 0 if (prefer_preceding and char_idx == end) else (1 if prefer_preceding else 0)
                forward_rank = 0 if start >= char_idx else 1
                return (dist, is_kw, attach_rank, forward_rank, start)

            resolved_idx = min(spans, key=_snap_key)[0]
        else:
            resolved_idx = char_idx
    elif spans:
        non_kw = [start for start, _end, tok in spans if tok not in _DECL_KEYWORDS]
        resolved_idx = non_kw[0] if non_kw else spans[0][0]
    else:
        stripped = text.lstrip(" \t")
        resolved_idx = len(text) - len(stripped) if stripped else 0

    return (
        {"line": line_index, "character": _utf16_units(text[:resolved_idx])},
        resolved_idx + 1,
        "",
    )


def display_column(file_path: str, line_index: int, character: int) -> int:
    """Convert a 0-based LSP UTF-16 offset to a 1-based code-point column."""
    units = 0
    text = _line(file_path, line_index)
    for index, value in enumerate(text):
        if units >= character:
            return index + 1
        units += _utf16_units(value)
    return len(text) + 1


def format_location(location: dict, root: str) -> str:
    """One ``path:line:col`` line from an LSP Location or LocationLink."""
    uri = location.get("uri") or location.get("targetUri") or ""
    span = (location.get("range") or location.get("targetSelectionRange")
            or location.get("targetRange") or {})
    start = span.get("start") or {}
    path = uri_to_path(uri)
    line = start.get("line", 0)
    column = display_column(path, line, start.get("character", 0))
    try:
        path = os.path.relpath(path, root)
    except ValueError:
        pass
    return f"{path}:{line + 1}:{column}"


def read_line(location: dict) -> str:
    """The source text at a location, stripped — context for a bare path."""
    uri = location.get("uri") or location.get("targetUri") or ""
    span = (location.get("range") or location.get("targetSelectionRange")
            or location.get("targetRange") or {})
    line_number = (span.get("start") or {}).get("line", 0)
    try:
        with open(uri_to_path(uri), "r", encoding="utf-8", errors="replace") as fh:
            for index, text in enumerate(fh):
                if index == line_number:
                    return text.strip()[:200]
    except OSError:
        pass
    return ""


def truncate(lines: list[str], limit: int, noun: str) -> str:
    if len(lines) <= limit:
        return "\n".join(lines)
    remainder = len(lines) - limit
    return "\n".join(lines[:limit] + [f"... {remainder} more {noun} not shown"])


_MESH_SYMBOL_KIND = {
    1: "File", 2: "Module", 3: "Namespace", 4: "Package", 5: "Class",
    6: "Method", 7: "Property", 8: "Field", 9: "Constructor", 10: "Enum",
    11: "Interface", 12: "Function", 13: "Variable", 14: "Constant",
    15: "String", 16: "Number", 17: "Boolean", 18: "Array", 19: "Object",
    20: "Key", 21: "Null", 22: "EnumMember", 23: "Struct", 24: "Event",
    25: "Operator", 26: "TypeParameter",
}
_MESH_SEVERITY = {1: "error", 2: "warning", 3: "info", 4: "hint"}


def _flatten_mesh_doc_symbols(items: list[dict], *, depth: int = 0) -> list[str]:
    lines: list[str] = []
    indent = "  " * depth
    for sym in items:
        if not isinstance(sym, dict):
            continue
        name = str(sym.get("name") or "?")
        kind = _MESH_SYMBOL_KIND.get(int(sym.get("kind") or 0), "Symbol")
        if "selectionRange" in sym or "range" in sym:
            span = sym.get("selectionRange") or sym.get("range") or {}
            line_num = int((span.get("start") or {}).get("line", 0)) + 1
            detail = f" — {sym['detail']}" if sym.get("detail") else ""
            lines.append(f"{indent}[{kind}] {name} (line {line_num}){detail}")
            children = sym.get("children") or []
            if isinstance(children, list) and children:
                lines.extend(_flatten_mesh_doc_symbols(children, depth=depth + 1))
        else:
            loc = sym.get("location") or {}
            line_num = int(((loc.get("range") or {}).get("start") or {}).get("line", 0)) + 1
            lines.append(f"[{kind}] {name} (line {line_num})")
    return lines


def mesh_lsp_query(
    lsp_action: str,
    file_uri: str,
    *,
    line: int = 1,
    column: int = 1,
    query: str = "",
) -> str | None:
    """Execute an LSP query over a ``mesh://`` URI via the remote node's warm LanguageServer."""
    if not isinstance(file_uri, str) or not file_uri.strip().startswith("mesh://"):
        return None
    from openprogram.host.backend.mesh import format_mesh_uri
    from openprogram.programs.tools.files._remote import _mesh_backend

    try:
        backend, target, canon = _mesh_backend(file_uri)
        if not target.rel_path:
            return f"Error: mesh LSP URI must include a file path: {file_uri!r}"
        res = backend.lsp_query(
            lsp_action,
            target.rel_path,
            line=line,
            column=column,
            query=query,
        )
    except (ValueError, PermissionError, FileNotFoundError, ConnectionError, RuntimeError) as exc:
        return f"Error: {exc}"

    if res.get("unavailable"):
        return str(res["unavailable"])

    act = str(lsp_action).strip().lower()
    if act in {"definition", "references"}:
        locs = res.get("locations") or []
        if not locs:
            noun = "definition" if act == "definition" else "references"
            return f"No {noun} found for the symbol at {canon}:{line}:{column}"
        rows: list[str] = []
        for loc in locs:
            if not isinstance(loc, dict):
                continue
            rel = str(loc.get("path") or "").strip()
            if rel.startswith("external:"):
                loc_str = f"[{rel}]"
            else:
                try:
                    loc_str = format_mesh_uri(target.node_id, target.project_id, rel) if rel else "?"
                except ValueError:
                    loc_str = rel or "?"
            rows.append(f"{loc_str}:{int(loc.get('line') or 1)}:{int(loc.get('column') or 1)}")
        if act == "references":
            hdr = f"{len(rows)} reference{'s' if len(rows) != 1 else ''}"
            return hdr + "\n" + truncate(rows, MAX_LOCATIONS, "references")
        return truncate(rows, MAX_LOCATIONS, "definitions")

    if act == "diagnostics":
        diags = res.get("diagnostics") or []
        name = os.path.basename(target.rel_path) or target.rel_path
        if not diags:
            return f"No diagnostics for {name}"
        lines = []
        for d in diags:
            if not isinstance(d, dict):
                continue
            sev = _MESH_SEVERITY.get(int(d.get("severity") or 1), "error")
            src = str(d.get("source") or "").strip()
            suffix = f" [{src}]" if src else ""
            lines.append(
                f"{int(d.get('line') or 1)}:{int(d.get('column') or 1)} "
                f"{sev}: {str(d.get('message') or '')}{suffix}"
            )
        hdr = f"{name}: {len(lines)} diagnostic{'s' if len(lines) != 1 else ''}"
        return hdr + "\n" + truncate(lines, MAX_DIAGNOSTICS, "diagnostics")

    if act == "hover":
        txt = str(res.get("hover") or "").strip()
        return txt if txt else f"No hover info at {canon}:{line}:{column}"

    if str(query or "").strip():
        syms = res.get("symbols") or []
        if not syms:
            return f"No workspace symbols matching {query!r}"
        entries = []
        for s in syms:
            if not isinstance(s, dict):
                continue
            kind = _MESH_SYMBOL_KIND.get(int(s.get("kind") or 0), "Symbol")
            entries.append(f"[{kind}] {s.get('name') or '?'} — {s.get('path') or '?'}:{int(s.get('line') or 1)}")
        return truncate(entries, MAX_LOCATIONS, "symbols")

    doc_syms = res.get("document_symbols") or []
    if not doc_syms:
        return f"No symbols found in {canon}"
    return truncate(_flatten_mesh_doc_symbols(doc_syms), MAX_LOCATIONS, "symbols")
