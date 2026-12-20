"""Shared JSON, error, and table formatting helpers for OpenProgram CLI."""
from __future__ import annotations

import json
import sys
from typing import Any

from openprogram.interfaces.cli import terminal


def emit_json(data: Any) -> None:
    """Print ``data`` to stdout as formatted UTF-8 JSON."""
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str))


def emit_error(message: str, *, as_json: bool = False, code: int = 1, hint: str = "") -> int:
    """Print an error message (JSON or plain text) and return exit code.

    ``hint`` is the command that gets past it."""
    if as_json:
        print(json.dumps({"error": message}, ensure_ascii=False))
    else:
        terminal.say("failed", message, hint=hint, stream=sys.stderr)
    return code


def format_table(headers: list[str], rows: list[list[str]]) -> str:
    """Render a clean aligned plain-text table."""
    return terminal.table(headers, rows)
