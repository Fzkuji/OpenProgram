"""Shared JSON, error, and table formatting helpers for OpenProgram CLI."""
from __future__ import annotations

import json
import sys
from typing import Any


def emit_json(data: Any) -> None:
    """Print ``data`` to stdout as formatted UTF-8 JSON."""
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str))


def emit_error(message: str, *, as_json: bool = False, code: int = 1) -> int:
    """Print an error message (JSON or plain text) and return exit code."""
    if as_json:
        print(json.dumps({"error": message}, ensure_ascii=False))
    else:
        print(f"Error: {message}", file=sys.stderr)
    return code


def format_table(headers: list[str], rows: list[list[str]]) -> str:
    """Render a clean aligned plain-text table."""
    if not rows:
        return ""
    widths = [len(h) for h in headers]
    str_rows: list[list[str]] = []
    for row in rows:
        cells = [str(cell) for cell in row]
        str_rows.append(cells)
        for idx, cell in enumerate(cells):
            if idx < len(widths) and len(cell) > widths[idx]:
                widths[idx] = len(cell)
    fmt = "  ".join(f"{{:{w}}}" for w in widths[:-1]) + ("  {}" if len(widths) > 1 else "{}")
    lines = [fmt.format(*headers).rstrip(), fmt.format(*("-" * w for w in widths)).rstrip()]
    for cells in str_rows:
        padded = cells + [""] * max(0, len(headers) - len(cells))
        lines.append(fmt.format(*padded[:len(headers)]).rstrip())
    return "\n".join(lines)
