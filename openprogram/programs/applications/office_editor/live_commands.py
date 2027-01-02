"""Strict allowlist validation for live ONLYOFFICE AI commands.

Every live command sent from the Worker to an open ONLYOFFICE editor frame is
validated here before leaving Python, again in the frontend bridge, and again
inside ``selection.js``. No arbitrary JavaScript or macro strings are accepted.
"""
from __future__ import annotations

import math
import os
import re
from typing import Any

MAX_TEXT = 100_000
MAX_SHORT_TEXT = 4_096
MAX_CELL_TEXT = 32_767
MAX_AUTHOR = 128
MAX_SHEET_NAME = 256
MAX_NUMBER_FORMAT = 128
MAX_GRID_ROWS = 500
MAX_GRID_COLS = 100
MAX_GRID_CELLS = 10_000
MAX_SNAPSHOT_PARAGRAPHS = 500

A1_CELL_RE = re.compile(r"^[A-Za-z]{1,3}[1-9]\d{0,6}$")
A1_RANGE_RE = re.compile(r"^[A-Za-z]{1,3}[1-9]\d{0,6}(?::[A-Za-z]{1,3}[1-9]\d{0,6})?$")

EDITOR_KIND_BY_EXT: dict[str, str] = {
    ".docx": "word",
    ".doc": "word",
    ".odt": "word",
    ".rtf": "word",
    ".xlsx": "cell",
    ".xlsm": "cell",
    ".xltx": "cell",
    ".xls": "cell",
    ".ods": "cell",
    ".pptx": "slide",
    ".ppt": "slide",
    ".odp": "slide",
}

READ_ONLY_OPS: dict[str, frozenset[str]] = {
    "word": frozenset({"read_snapshot"}),
    "cell": frozenset({"read_range"}),
    "slide": frozenset({"read_slides"}),
}

ALLOWED_OPS: dict[str, frozenset[str]] = {
    "word": frozenset({
        "read_snapshot",
        "replace_selection",
        "insert_text",
        "insert_paragraph",
        "search_replace",
        "add_comment",
        "set_track_changes",
    }),
    "cell": frozenset({
        "read_range",
        "set_range_values",
        "set_formula",
        "add_comment",
        "format_range",
    }),
    "slide": frozenset({
        "read_slides",
        "replace_selected_text",
        "add_slide",
        "add_text_box",
        "update_slide_text",
    }),
}


def infer_editor_kind(file_path: str) -> str | None:
    """Return ``'word'``, ``'cell'``, ``'slide'``, or ``None`` for ``file_path``."""
    ext = os.path.splitext(file_path)[1].lower()
    return EDITOR_KIND_BY_EXT.get(ext)


def is_mutating_command(kind: str, op: str) -> bool:
    """Return True when ``op`` modifies the live document (requires editable mode)."""
    return op not in READ_ONLY_OPS.get(kind, frozenset())


def _reject_extra_keys(params: dict[str, Any], allowed: set[str], op: str) -> None:
    extra = sorted(set(params) - allowed)
    if extra:
        raise ValueError(f"Unexpected parameter(s) for {op}: {', '.join(extra)}")


def _req_str(params: dict[str, Any], field: str, *, max_len: int = MAX_TEXT, allow_empty: bool = False) -> str:
    value = params.get(field)
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string.")
    if not allow_empty and not value:
        raise ValueError(f"{field} must be a non-empty string.")
    if len(value) > max_len:
        raise ValueError(f"{field} exceeds maximum length ({max_len}).")
    return value


def _opt_str(params: dict[str, Any], field: str, *, max_len: int = MAX_SHORT_TEXT, allow_empty: bool = False) -> str | None:
    if field not in params or params[field] is None:
        return None
    return _req_str(params, field, max_len=max_len, allow_empty=allow_empty)


def _opt_bool(params: dict[str, Any], field: str) -> bool | None:
    if field not in params or params[field] is None:
        return None
    value = params[field]
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be a boolean.")
    return value


def _opt_num(
    params: dict[str, Any],
    field: str,
    *,
    min_value: float,
    max_value: float,
    integer: bool = False,
) -> int | float | None:
    if field not in params or params[field] is None:
        return None
    value = params[field]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number.")
    if not math.isfinite(value):
        raise ValueError(f"{field} must be a finite number.")
    if integer and not isinstance(value, int):
        raise ValueError(f"{field} must be an integer.")
    if value < min_value or value > max_value:
        raise ValueError(f"{field} must be between {min_value} and {max_value}.")
    return value


def _req_a1_cell(params: dict[str, Any], field: str) -> str:
    raw = _req_str(params, field, max_len=32).strip().upper()
    if not A1_CELL_RE.match(raw):
        raise ValueError(f"{field} must be a valid A1 cell reference (for example 'B2').")
    return raw


def _req_a1_range(params: dict[str, Any], field: str) -> str:
    raw = _req_str(params, field, max_len=64).strip().upper()
    if not A1_RANGE_RE.match(raw):
        raise ValueError(f"{field} must be a valid A1 range reference (for example 'A1:C5').")
    return raw


def _req_grid(params: dict[str, Any]) -> list[list[str | int | float | bool | None]]:
    values = params.get("values")
    if not isinstance(values, list) or not values:
        raise ValueError("values must be a non-empty 2D list.")
    if len(values) > MAX_GRID_ROWS:
        raise ValueError(f"values exceeds maximum row count ({MAX_GRID_ROWS}).")
    width = 0
    total = 0
    out: list[list[str | int | float | bool | None]] = []
    for r_idx, row in enumerate(values):
        if not isinstance(row, list) or not row:
            raise ValueError(f"values[{r_idx}] must be a non-empty list.")
        if len(row) > MAX_GRID_COLS:
            raise ValueError(f"values[{r_idx}] exceeds maximum column count ({MAX_GRID_COLS}).")
        if width == 0:
            width = len(row)
        elif len(row) != width:
            raise ValueError("values must be a rectangular 2D list.")
        total += len(row)
        if total > MAX_GRID_CELLS:
            raise ValueError(f"values exceeds maximum cell count ({MAX_GRID_CELLS}).")
        norm_row: list[str | int | float | bool | None] = []
        for c_idx, cell in enumerate(row):
            if cell is None or isinstance(cell, bool):
                norm_row.append(cell)
            elif isinstance(cell, str):
                if len(cell) > MAX_CELL_TEXT:
                    raise ValueError(f"values[{r_idx}][{c_idx}] exceeds maximum cell text length.")
                norm_row.append(cell)
            elif isinstance(cell, (int, float)):
                if not math.isfinite(cell):
                    raise ValueError(f"values[{r_idx}][{c_idx}] must be a finite number.")
                norm_row.append(cell)
            else:
                raise ValueError(f"values[{r_idx}][{c_idx}] must be a string, number, boolean, or null.")
        out.append(norm_row)
    return out


def validate_live_command(kind: str, op: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate and normalize one allowlisted live command.

    Returns ``{"op": op, "params": normalized_params}`` or raises ``ValueError``.
    """
    if kind not in ALLOWED_OPS:
        raise ValueError(f"Unsupported Office editor kind: {kind!r}")
    if not isinstance(op, str) or op not in ALLOWED_OPS[kind]:
        allowed = ", ".join(sorted(ALLOWED_OPS[kind]))
        raise ValueError(f"Unsupported live command {op!r} for {kind}. Allowed: {allowed}")
    raw = {} if params is None else params
    if not isinstance(raw, dict):
        raise ValueError("params must be a JSON object.")

    norm: dict[str, Any] = {}

    if kind == "word":
        if op == "read_snapshot":
            _reject_extra_keys(raw, {"max_paragraphs"}, op)
            limit = _opt_num(raw, "max_paragraphs", min_value=1, max_value=MAX_SNAPSHOT_PARAGRAPHS, integer=True)
            if limit is not None:
                norm["max_paragraphs"] = limit
        elif op == "replace_selection":
            _reject_extra_keys(raw, {"text"}, op)
            norm["text"] = _req_str(raw, "text", allow_empty=True)
        elif op == "insert_text":
            _reject_extra_keys(raw, {"text", "position"}, op)
            norm["text"] = _req_str(raw, "text")
            pos = _opt_str(raw, "position", max_len=16)
            if pos is not None:
                if pos not in {"cursor", "end"}:
                    raise ValueError("position must be 'cursor' or 'end'.")
                norm["position"] = pos
        elif op == "insert_paragraph":
            _reject_extra_keys(raw, {"text", "position", "bold", "italic"}, op)
            norm["text"] = _req_str(raw, "text", allow_empty=True)
            pos = _opt_str(raw, "position", max_len=16)
            if pos is not None:
                if pos not in {"before", "after", "end"}:
                    raise ValueError("position must be 'before', 'after', or 'end'.")
                norm["position"] = pos
            for flag in ("bold", "italic"):
                val = _opt_bool(raw, flag)
                if val is not None:
                    norm[flag] = val
        elif op == "search_replace":
            _reject_extra_keys(raw, {"search", "replace", "match_case"}, op)
            norm["search"] = _req_str(raw, "search", max_len=MAX_SHORT_TEXT)
            norm["replace"] = _req_str(raw, "replace", max_len=MAX_TEXT, allow_empty=True)
            mc = _opt_bool(raw, "match_case")
            if mc is not None:
                norm["match_case"] = mc
        elif op == "add_comment":
            _reject_extra_keys(raw, {"text", "author", "match"}, op)
            norm["text"] = _req_str(raw, "text", max_len=MAX_SHORT_TEXT)
            author = _opt_str(raw, "author", max_len=MAX_AUTHOR)
            if author is not None:
                norm["author"] = author
            match = _opt_str(raw, "match", max_len=MAX_SHORT_TEXT)
            if match is not None:
                norm["match"] = match
        elif op == "set_track_changes":
            _reject_extra_keys(raw, {"enabled"}, op)
            enabled = _opt_bool(raw, "enabled")
            if enabled is None:
                raise ValueError("enabled must be a boolean.")
            norm["enabled"] = enabled

    elif kind == "cell":
        if op == "read_range":
            _reject_extra_keys(raw, {"range", "sheet"}, op)
            norm["range"] = _req_a1_range(raw, "range")
            sheet = _opt_str(raw, "sheet", max_len=MAX_SHEET_NAME)
            if sheet is not None:
                norm["sheet"] = sheet
        elif op == "set_range_values":
            _reject_extra_keys(raw, {"range", "values", "sheet"}, op)
            norm["range"] = _req_a1_range(raw, "range")
            norm["values"] = _req_grid(raw)
            sheet = _opt_str(raw, "sheet", max_len=MAX_SHEET_NAME)
            if sheet is not None:
                norm["sheet"] = sheet
        elif op == "set_formula":
            _reject_extra_keys(raw, {"cell", "formula", "sheet"}, op)
            norm["cell"] = _req_a1_cell(raw, "cell")
            formula = _req_str(raw, "formula", max_len=MAX_SHORT_TEXT).strip()
            norm["formula"] = formula if formula.startswith("=") else f"={formula}"
            sheet = _opt_str(raw, "sheet", max_len=MAX_SHEET_NAME)
            if sheet is not None:
                norm["sheet"] = sheet
        elif op == "add_comment":
            _reject_extra_keys(raw, {"cell", "text", "author", "sheet"}, op)
            norm["cell"] = _req_a1_cell(raw, "cell")
            norm["text"] = _req_str(raw, "text", max_len=MAX_SHORT_TEXT)
            author = _opt_str(raw, "author", max_len=MAX_AUTHOR)
            if author is not None:
                norm["author"] = author
            sheet = _opt_str(raw, "sheet", max_len=MAX_SHEET_NAME)
            if sheet is not None:
                norm["sheet"] = sheet
        elif op == "format_range":
            _reject_extra_keys(raw, {"range", "bold", "italic", "number_format", "sheet"}, op)
            norm["range"] = _req_a1_range(raw, "range")
            bold = _opt_bool(raw, "bold")
            italic = _opt_bool(raw, "italic")
            number_format = _opt_str(raw, "number_format", max_len=MAX_NUMBER_FORMAT)
            if bold is None and italic is None and number_format is None:
                raise ValueError("format_range requires at least one of bold, italic, or number_format.")
            if bold is not None:
                norm["bold"] = bold
            if italic is not None:
                norm["italic"] = italic
            if number_format is not None:
                norm["number_format"] = number_format
            sheet = _opt_str(raw, "sheet", max_len=MAX_SHEET_NAME)
            if sheet is not None:
                norm["sheet"] = sheet

    elif kind == "slide":
        if op == "read_slides":
            _reject_extra_keys(raw, {"slide"}, op)
            slide = _opt_num(raw, "slide", min_value=1, max_value=1000, integer=True)
            if slide is not None:
                norm["slide"] = slide
        elif op == "replace_selected_text":
            _reject_extra_keys(raw, {"text"}, op)
            norm["text"] = _req_str(raw, "text", allow_empty=True)
        elif op == "add_slide":
            _reject_extra_keys(raw, {"index", "title", "body"}, op)
            index = _opt_num(raw, "index", min_value=0, max_value=1000, integer=True)
            if index is not None:
                norm["index"] = index
            title = _opt_str(raw, "title", max_len=MAX_SHORT_TEXT)
            if title is not None:
                norm["title"] = title
            body = _opt_str(raw, "body", max_len=MAX_TEXT)
            if body is not None:
                norm["body"] = body
        elif op == "add_text_box":
            _reject_extra_keys(raw, {"text", "slide", "x", "y", "width", "height"}, op)
            norm["text"] = _req_str(raw, "text")
            slide = _opt_num(raw, "slide", min_value=1, max_value=1000, integer=True)
            if slide is not None:
                norm["slide"] = slide
            for key, bounds in (("x", (0, 20)), ("y", (0, 15)), ("width", (0.5, 20)), ("height", (0.3, 15))):
                val = _opt_num(raw, key, min_value=bounds[0], max_value=bounds[1])
                if val is not None:
                    norm[key] = val
        elif op == "update_slide_text":
            _reject_extra_keys(raw, {"text", "slide", "shape_index"}, op)
            norm["text"] = _req_str(raw, "text", allow_empty=True)
            slide = _opt_num(raw, "slide", min_value=1, max_value=1000, integer=True)
            if slide is not None:
                norm["slide"] = slide
            shape_index = _opt_num(raw, "shape_index", min_value=0, max_value=500, integer=True)
            if shape_index is not None:
                norm["shape_index"] = shape_index

    return {"op": op, "params": norm}


__all__ = [
    "ALLOWED_OPS",
    "EDITOR_KIND_BY_EXT",
    "READ_ONLY_OPS",
    "infer_editor_kind",
    "is_mutating_command",
    "validate_live_command",
]
