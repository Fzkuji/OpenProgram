"""A read-only view of documents, workbooks and presentations, for the file viewer.

The viewer shows it where the ONLYOFFICE editor is turned off, not installed
or cannot open the file, and for the formats the editor does not take. The
files are read by the readers of the ``read`` tool
(``programs/tools/files/_office``), so the viewer and the agent see the same
content.
"""
from __future__ import annotations

from pathlib import Path

from openprogram.host._platform.language import tr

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
            out.append({"type": "table", "rows": [row[:MAX_COLUMNS] for row in block.rows[:MAX_ROWS]],
                        **({"places": [row[:MAX_COLUMNS] for row in block.places[:MAX_ROWS]]} if block.places else {})})
        elif block.heading:
            out.append({"type": "heading", "level": min(block.heading, 6), "text": f"{block.label} {block.text}".strip(), **_place(block)})
        else:
            out.append({"type": "paragraph", "text": block.text, "indent": block.indent, **_place(block),
                        **({"label": block.label} if block.label else {})})
    return out


def _place(block) -> dict:
    """Where the paragraph stands in the file; the viewer names it when the user asks for a change there."""
    return {"place": block.place} if block.place else {}


def _document(document) -> dict:
    return {"kind": "docx", "blocks": _blocks(document.blocks), "notes": document.notes[:MAX_BLOCKS],
            "note_places": document.note_places[:MAX_BLOCKS],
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
        slides.append({"index": number, "title": title.text if title else "", "title_place": title.place if title else "",
                       "hidden": slide.hidden, "notes": slide.notes, "notes_place": slide.notes_place,
                       "blocks": _blocks([block for block in slide.blocks if block is not title])})
    return {"kind": "pptx", "slides": slides, "truncated": deck.count > MAX_SLIDES}


_LOOKS = Path(__file__).resolve().parents[4] / "extensions" / "skills" / "builtin" / "office-files" / "scripts" / "places.py"


def _looks(source: str | bytes, suffix: str) -> dict[str, str]:
    """A code of the look of each place, with which the viewer finds the places whose text stayed and whose format changed.

    The ``office-files`` skill numbers the places, and its scripts run by
    themselves. {} when they cannot say it: the text is compared without it.
    """
    import json
    import os
    import subprocess
    import sys
    import tempfile

    from openprogram.host._platform.process_ownership import ProcessTreeOwner
    from openprogram.host.backend.process import run_command

    with tempfile.TemporaryDirectory(prefix="openprogram-looks-", ignore_cleanup_errors=True) as folder:
        copy = os.path.join(folder, "in" + suffix)
        Path(copy).write_bytes(source if isinstance(source, bytes) else Path(source).read_bytes())
        try:
            done = run_command([sys.executable, "-B", "-X", "utf8", str(_LOOKS), "looks", copy], tree=ProcessTreeOwner(), shell=False, timeout=60)
            return json.loads(done.stdout) if not done.returncode else {}
        except (OSError, ValueError, subprocess.SubprocessError):
            return {}


def _checked(target: Path | str | bytes, name: str) -> tuple[str | bytes, str]:
    """The path of this system or the bytes to read, and the file's name."""
    from openprogram.host._platform.filesystem import filesystem_path
    from openprogram.programs.tools.files import _office

    source: str | bytes
    if isinstance(target, bytes):
        source, size = target, len(target)
    else:
        target = Path(target)
        if not target.is_file():
            raise OfficeFallbackError(tr("Document not found", "没有这个文档"), 404, "not_found")
        source, name, size = filesystem_path(str(target)), name or target.name, target.stat().st_size
    if size > MAX_FILE_BYTES:
        raise OfficeFallbackError(tr(f"The document is larger than {MAX_FILE_BYTES // 1024 // 1024} MiB", f"文档大于 {MAX_FILE_BYTES // 1024 // 1024} MiB"), 413, "too_large")
    if not _office.is_office(name, source):
        raise OfficeFallbackError(tr(f"Not an Office document: {name}", f"不是 Office 文档：{name}"), 415, "unsupported")
    return source, name


def _changeable(source: str | bytes, name: str) -> bool:
    """The other formats are read here, and a change needs a file in the present one."""
    from openprogram.programs.tools.files import _office

    return Path(name).suffix.lower() in _office.WORD | _office.EXCEL | _office.POWERPOINT and _office._head(source).startswith(_office._ZIP)


def find_office_place(target: Path | str | bytes, name: str, selection: dict) -> dict:
    """The places of a file that what is selected in the ONLYOFFICE editor may be (``_office_lookup``).

    ``revision`` is the digest of the bytes looked at: the viewer compares it with those the editor shows.
    """
    import hashlib
    import io
    import zipfile

    from openprogram.programs.tools.files import _office, _office_lookup

    source, name = _checked(target, name)
    try:
        data = source if isinstance(source, bytes) else Path(source).read_bytes()
        out = {"revision": hashlib.sha256(data).hexdigest(), "changeable": _changeable(data, name), "places": [], "certain": False, "near": ""}
        if out["changeable"]:
            suffix = Path(name).suffix.lower()
            kind = "word" if suffix in _office.WORD else "cell" if suffix in _office.EXCEL else "slide"
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                out |= _office_lookup.find(_office._Package(archive), kind, selection)
        return out
    except _office.Unreadable as exc:
        raise OfficeFallbackError(str(exc), 413 if exc.code == "too_large" else 422, exc.code) from exc
    except (SyntaxError, zipfile.BadZipFile, *_office.DAMAGED) as exc:
        raise OfficeFallbackError(str(exc) or type(exc).__name__) from exc


def extract_office_preview(target: Path | str | bytes, name: str = "", looks: bool = False) -> dict:
    """The content of a file: ``target`` is its path, or its bytes with the file's ``name``.

    With ``looks`` the answer has the look of each place too, for a comparison with another state of the file.
    """
    from openprogram.programs.tools.files import _office

    source, name = _checked(target, name)
    try:
        with _office.opened(source, name) as reader:
            shown = _document(reader) if isinstance(reader, _office.Document) else (
                _presentation(reader) if hasattr(reader, "count") else _workbook(reader))
            changeable = _changeable(source, name)
            return {**shown, "changeable": changeable, **({"looks": _looks(source, Path(name).suffix.lower())} if looks and changeable else {})}
    except _office.Unreadable as exc:
        raise OfficeFallbackError(str(exc), 413 if exc.code == "too_large" else 422, exc.code) from exc
    except (SyntaxError, *_office.DAMAGED) as exc:
        # SyntaxError is what the XML parser's own error is.
        raise OfficeFallbackError(str(exc) or type(exc).__name__) from exc
