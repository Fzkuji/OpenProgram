"""A read-only view of documents, workbooks and presentations, for the file viewer.

The viewer shows it where the ONLYOFFICE editor is turned off, not installed
or cannot open the file, and for the formats the editor does not take. The
files are read by the readers of the ``read`` tool
(``programs/tools/files/_office``), so the viewer and the agent see the same
content.
"""
from __future__ import annotations

from pathlib import Path

MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_BLOCKS, MAX_ROWS, MAX_COLUMNS, MAX_SHEETS, MAX_SLIDES = 2000, 500, 100, 50, 300


class OfficeFallbackError(Exception):
    """``code`` names the reason for the viewer: ``damaged``, ``password``, ``too_large``, ``needs_program``,
    ``not_found`` or ``unsupported``."""

    def __init__(self, message: str, status_code: int = 422, code: str = "damaged"):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _chart(text: str) -> dict | None:
    """The values of a chart as a table: a row for each point, a column for each series."""
    from openprogram.programs.tools.files._office import Chart

    if not isinstance(text, Chart):
        return None
    points = list(dict.fromkeys(point for _name, _labels, values in text.series for point in values))[:MAX_ROWS]
    labels = {point: label for _name, held, _values in reversed(text.series) for point, label in held.items()}
    return {"title": text.title, "series": [name for name, _labels, _values in text.series[:MAX_COLUMNS]],
            "rows": [[labels.get(point, str(number)), *(values.get(point, "") for _name, _labels, values in text.series[:MAX_COLUMNS])]
                     for number, point in enumerate(points, 1)]}


def _blocks(blocks) -> list[dict]:
    out: list[dict] = []
    for block in blocks[:MAX_BLOCKS]:
        if block.rows is None and (chart := _chart(block.text)):
            out.append({"type": "chart", "chart": chart})
        elif block.rows is not None:
            out.append({"type": "table", "rows": [row[:MAX_COLUMNS] for row in block.rows[:MAX_ROWS]]})
        elif block.heading:
            out.append({"type": "heading", "level": min(block.heading, 6), "text": f"{block.label} {block.text}".strip()})
        else:
            out.append({"type": "paragraph", "text": block.text, "indent": block.indent,
                        **({"label": block.label} if block.label else {})})
    return out


def _document(document) -> dict:
    return {"kind": "docx", "blocks": _blocks(document.blocks), "notes": document.notes[:MAX_BLOCKS],
            "truncated": len(document.blocks) > MAX_BLOCKS or len(document.notes) > MAX_BLOCKS}


def _workbook(book) -> dict:
    from openprogram.programs.tools.files._office import _range

    sheets = []
    for sheet in book.sheets[:MAX_SHEETS]:
        rows, truncated = [], False
        for number, cells in book.rows(sheet.key):
            if len(rows) >= MAX_ROWS:
                truncated = True
                break
            wide = max(cells)
            truncated = truncated or wide > MAX_COLUMNS
            rows.append({"row": number, "cells": [
                {"text": cell.value, **({"formula": cell.formula} if cell.formula else {})} if (cell := cells.get(column)) else None
                for column in range(1, min(wide, MAX_COLUMNS) + 1)]})
        extras = book.extras(sheet.key)
        last = rows[-1]["row"] if truncated else None
        sheets.append({
            "name": sheet.name, "hidden": sheet.hidden, "rows": rows, "truncated": truncated,
            "merged": [{"row": top, "column": left, "rows": bottom - top + 1, "columns": right - left + 1}
                       for top, left, bottom, right in extras.merged if last is None or top <= last],
            "comments": [{"cell": _range((row, column, row, column)), "text": text} for row, column, text in extras.comments[:MAX_ROWS]],
            "charts": [_chart(text) or text for _row, _column, text in extras.charts[:MAX_SHEETS]]})
    return {"kind": "xlsx", "sheets": sheets, "truncated": len(book.sheets) > MAX_SHEETS}


def _presentation(deck) -> dict:
    slides = []
    for number in range(1, min(deck.count, MAX_SLIDES) + 1):
        slide = deck.slide(number)
        title = next((block for block in slide.blocks if block.heading), None)
        slides.append({"index": number, "title": title.text if title else "", "hidden": slide.hidden, "notes": slide.notes,
                       "blocks": _blocks([block for block in slide.blocks if block is not title])})
    return {"kind": "pptx", "slides": slides, "truncated": deck.count > MAX_SLIDES}


def extract_office_preview(target: Path | str | bytes, name: str = "") -> dict:
    """The content of a file: ``target`` is its path, or its bytes with the file's ``name``."""
    import zlib

    from openprogram.host._platform.filesystem import filesystem_path
    from openprogram.programs.tools.files import _office

    source: str | bytes
    if isinstance(target, bytes):
        source, size = target, len(target)
    else:
        target = Path(target)
        if not target.is_file():
            raise OfficeFallbackError("Document not found", 404, "not_found")
        source, name, size = filesystem_path(str(target)), name or target.name, target.stat().st_size
    if size > MAX_FILE_BYTES:
        raise OfficeFallbackError(f"The document is larger than {MAX_FILE_BYTES // 1024 // 1024} MiB", 413, "too_large")
    if not _office.is_office(name, source):
        raise OfficeFallbackError(f"Not an Office document: {name}", 415, "unsupported")
    try:
        with _office.opened(source, name) as reader:
            if isinstance(reader, _office.Document):
                return _document(reader)
            return _presentation(reader) if hasattr(reader, "count") else _workbook(reader)
    except _office.Unreadable as exc:
        raise OfficeFallbackError(str(exc), 413 if exc.code == "too_large" else 422, exc.code) from exc
    except (OSError, RuntimeError, SyntaxError, ValueError, EOFError, IndexError, zlib.error) as exc:
        # SyntaxError is what the XML parser's own error is.
        raise OfficeFallbackError(str(exc) or type(exc).__name__) from exc
