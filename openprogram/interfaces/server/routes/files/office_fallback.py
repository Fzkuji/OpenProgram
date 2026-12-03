"""Lightweight stdlib read-only preview extraction for Office/ODF documents.

Used as a fallback in the UI when ONLYOFFICE is not installed or is disabled,
never replacing full ONLYOFFICE rendering or editing.
"""
from __future__ import annotations

import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_XML_BYTES = 8 * 1024 * 1024
MAX_ITEMS = 500

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_ODF_TEXT = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
_ODF_TABLE = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"


class OfficeFallbackError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _read_xml(archive: zipfile.ZipFile, member: str) -> ET.Element | None:
    try:
        info = archive.getinfo(member)
    except KeyError:
        return None
    if info.file_size > MAX_XML_BYTES:
        raise OfficeFallbackError("Document XML exceeds preview limit", 413)
    with archive.open(info, "r") as stream:
        raw = stream.read(MAX_XML_BYTES + 1)
    if len(raw) > MAX_XML_BYTES:
        raise OfficeFallbackError("Document XML exceeds preview limit", 413)
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise OfficeFallbackError(f"Invalid document XML: {exc}", 422) from exc


def _all_text(elem: ET.Element) -> str:
    return "".join(elem.itertext()).strip()


def _extract_docx(archive: zipfile.ZipFile) -> dict:
    root = _read_xml(archive, "word/document.xml")
    if root is None:
        raise OfficeFallbackError("Missing word/document.xml", 422)
    body = root.find(f"{{{_W}}}body")
    if body is None:
        return {"kind": "docx", "blocks": []}
    blocks: list[dict] = []
    for child in body:
        if len(blocks) >= MAX_ITEMS:
            break
        if child.tag == f"{{{_W}}}p":
            text = "".join(node.text or "" for node in child.iter(f"{{{_W}}}t")).strip()
            if not text:
                continue
            p_style = child.find(f".//{{{_W}}}pStyle")
            style_val = p_style.attrib.get(f"{{{_W}}}val", "") if p_style is not None else ""
            is_heading = style_val.lower().startswith(("heading", "title"))
            blocks.append({"type": "heading" if is_heading else "paragraph", "text": text})
        elif child.tag == f"{{{_W}}}tbl":
            rows: list[list[str]] = []
            for tr in child.findall(f"{{{_W}}}tr")[:100]:
                row = [
                    " ".join(t.text or "" for t in tc.iter(f"{{{_W}}}t")).strip()
                    for tc in tr.findall(f"{{{_W}}}tc")
                ]
                rows.append(row)
            if rows:
                blocks.append({"type": "table", "rows": rows})
    return {"kind": "docx", "blocks": blocks}


def _col_index(cell_ref: str) -> int | None:
    match = re.match(r"([A-Za-z]+)", cell_ref or "")
    if not match:
        return None
    idx = 0
    for ch in match.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _extract_xlsx(archive: zipfile.ZipFile) -> dict:
    shared_strings: list[str] = []
    sst = _read_xml(archive, "xl/sharedStrings.xml")
    if sst is not None:
        for si in sst.findall(f"{{{_S}}}si"):
            shared_strings.append("".join(t.text or "" for t in si.iter(f"{{{_S}}}t")))

    wb = _read_xml(archive, "xl/workbook.xml")
    rels = _read_xml(archive, "xl/_rels/workbook.xml.rels")
    rel_map: dict[str, str] = {}
    if rels is not None:
        for rel in rels:
            rid = rel.attrib.get("Id")
            target = rel.attrib.get("Target", "")
            if rid and target:
                clean = target.lstrip("/")
                if not clean.startswith("xl/"):
                    clean = f"xl/{clean}"
                rel_map[rid] = clean

    sheet_entries: list[tuple[str, str]] = []
    if wb is not None:
        for sheet in wb.findall(f".//{{{_S}}}sheet")[:20]:
            name = sheet.attrib.get("name", "Sheet")
            rid = sheet.attrib.get(f"{{{_R}}}id", "")
            target = rel_map.get(rid)
            if target:
                sheet_entries.append((name, target))
    if not sheet_entries:
        for name in sorted(archive.namelist()):
            if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name):
                sheet_entries.append((Path(name).stem, name))

    sheets: list[dict] = []
    for name, member in sheet_entries[:20]:
        root = _read_xml(archive, member)
        if root is None:
            continue
        rows: list[list[str]] = []
        for row_el in root.findall(f".//{{{_S}}}row")[:MAX_ITEMS]:
            cells: list[str] = []
            for cell in row_el.findall(f"{{{_S}}}c"):
                col = _col_index(cell.attrib.get("r", ""))
                if col is None:
                    col = len(cells)
                if col > 200:
                    continue
                while len(cells) <= col:
                    cells.append("")
                ctype = cell.attrib.get("t", "")
                if ctype == "inlineStr":
                    val = "".join(t.text or "" for t in cell.iter(f"{{{_S}}}t"))
                else:
                    v = cell.find(f"{{{_S}}}v")
                    raw_val = v.text if v is not None and v.text is not None else ""
                    if ctype == "s" and raw_val.isdigit():
                        idx = int(raw_val)
                        val = shared_strings[idx] if 0 <= idx < len(shared_strings) else raw_val
                    else:
                        val = raw_val
                cells[col] = val
            rows.append(cells)
        sheets.append({"name": name, "rows": rows})
    return {"kind": "xlsx", "sheets": sheets}


def _extract_pptx(archive: zipfile.ZipFile) -> dict:
    slide_names = []
    for name in archive.namelist():
        match = re.fullmatch(r"ppt/slides/slide(\d+)\.xml", name)
        if match:
            slide_names.append((int(match.group(1)), name))
    slide_names.sort()
    slides: list[dict] = []
    for idx, member in slide_names[:200]:
        root = _read_xml(archive, member)
        if root is None:
            continue
        texts: list[str] = []
        for p in root.iter(f"{{{_A}}}p"):
            line = "".join(t.text or "" for t in p.iter(f"{{{_A}}}t")).strip()
            if line:
                texts.append(line)
        title = texts[0] if texts else f"Slide {idx}"
        body = texts[1:] if len(texts) > 1 else []
        slides.append({"index": idx, "title": title, "texts": body})
    return {"kind": "pptx", "slides": slides}


def _extract_odf(archive: zipfile.ZipFile, ext: str) -> dict:
    root = _read_xml(archive, "content.xml")
    if root is None:
        raise OfficeFallbackError("Missing content.xml", 422)
    if ext == "ods":
        sheets: list[dict] = []
        for tbl in root.iter(f"{{{_ODF_TABLE}}}table"):
            name = tbl.attrib.get(f"{{{_ODF_TABLE}}}name", f"Sheet {len(sheets) + 1}")
            rows: list[list[str]] = []
            for tr in tbl.findall(f"{{{_ODF_TABLE}}}table-row")[:MAX_ITEMS]:
                row = [_all_text(tc) for tc in tr.findall(f"{{{_ODF_TABLE}}}table-cell")]
                if any(row):
                    rows.append(row)
            sheets.append({"name": name, "rows": rows})
        return {"kind": "xlsx", "sheets": sheets}
    blocks: list[dict] = []
    for elem in root.iter():
        if len(blocks) >= MAX_ITEMS:
            break
        if elem.tag == f"{{{_ODF_TEXT}}}h":
            txt = _all_text(elem)
            if txt:
                blocks.append({"type": "heading", "text": txt})
        elif elem.tag == f"{{{_ODF_TEXT}}}p":
            txt = _all_text(elem)
            if txt:
                blocks.append({"type": "paragraph", "text": txt})
    return {"kind": "docx", "blocks": blocks}


def extract_office_preview(target: Path) -> dict:
    if not target.is_file():
        raise OfficeFallbackError("Document not found", 404)
    if target.stat().st_size > MAX_FILE_BYTES:
        raise OfficeFallbackError("Document exceeds 32 MiB preview limit", 413)
    ext = target.suffix.lower().lstrip(".")
    try:
        with zipfile.ZipFile(target) as archive:
            if ext == "docx":
                return _extract_docx(archive)
            if ext == "xlsx":
                return _extract_xlsx(archive)
            if ext == "pptx":
                return _extract_pptx(archive)
            if ext in {"odt", "ods", "odp"}:
                return _extract_odf(archive, ext)
    except zipfile.BadZipFile as exc:
        raise OfficeFallbackError("Invalid Office archive", 422) from exc
    raise OfficeFallbackError(f"Unsupported format: .{ext}", 415)
