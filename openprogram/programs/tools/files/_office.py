"""The text of a Word, Excel or PowerPoint file, for the ``read`` tool.

The three formats are ZIP archives of XML parts (Office Open XML), so the
standard library reads them. A part's elements are told apart by their local
names: a file saved as "Strict Open XML" has other namespaces and the same
names.

* Word: Markdown lines (headings, lists, tables, footnotes, comments, text of
  headers and footers), paged by ``offset`` and ``limit`` like a text file.
* PowerPoint: one block per slide in presentation order, with its speaker
  notes. ``offset`` and ``limit`` count slides.
* Excel: tab-separated rows with their row numbers and column letters. A cell
  shows its saved value and its formula. ``cells`` names a sheet, a range or
  both; ``offset`` and ``limit`` count rows from the start of that range.
"""
from __future__ import annotations

from collections.abc import Iterator
import datetime
import io
import mimetypes
import os
import posixpath
import re
from typing import Any
import xml.etree.ElementTree as ET
import zipfile
import zlib

WORD = frozenset({".docx", ".docm", ".dotx", ".dotm"})
EXCEL = frozenset({".xlsx", ".xlsm", ".xltx", ".xltm"})
POWERPOINT = frozenset({".pptx", ".pptm", ".potx", ".potm", ".ppsx", ".ppsm"})

#: A part that is parsed whole; its tree takes about ten times this in memory.
MAX_PART_BYTES = 32 * 1024 * 1024
#: A part that is read as a stream: a sheet's cells and the shared strings.
MAX_STREAM_BYTES = 512 * 1024 * 1024
#: A longer paragraph continues on the next line, within ``read``'s line length.
LINE_CHARS = 1500
CELL_CHARS = 1000
CHART_POINTS = 40

NO_CELLS = "Error: cells names a part of an Excel workbook, and {} is not one"


class Unreadable(Exception):
    """Why a file gives no text, worded to follow "its text cannot be read:"."""


def is_office(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in WORD | EXCEL | POWERPOINT


def read_office(source: str | bytes, size: int, offset: int, limit: int, cells: str | None = None,
                *, shown: str, path: str, warning: str | None = None) -> str:
    """One read's page of the file ``source`` (a path of this system, or the bytes).

    ``shown`` is the name in the header and ``path`` what a further read takes.
    """
    suffix = os.path.splitext(path)[1].lower()
    if cells and suffix not in EXCEL:
        return NO_CELLS.format(shown)
    lead = f"{warning}\n" if warning else ""
    try:
        with zipfile.ZipFile(io.BytesIO(source) if isinstance(source, bytes) else source) as archive:
            package = _Package(archive)
            if suffix in WORD:
                return _word_page(package, offset, limit, shown, path, warning)
            if suffix in POWERPOINT:
                return lead + _slides_page(package, offset, limit, shown)
            return lead + _workbook_page(package, offset, limit, cells, shown)
    except zipfile.BadZipFile:
        reason = "it is not an Office Open XML file"
        if _is_compound_file(source):
            reason = "it is protected by a password, or it is in the older binary format"
    except ET.ParseError as exc:
        reason = f"its XML is damaged ({exc})"
    except (Unreadable, OSError, RuntimeError, ValueError, EOFError, zlib.error) as exc:
        reason = str(exc) or type(exc).__name__
    media = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return f"{lead}# {shown} (binary, {size} bytes, {media})\nIts text cannot be read: {reason}."


def _is_compound_file(source: str | bytes) -> bool:
    try:
        if isinstance(source, bytes):
            head = source[:8]
        else:
            with open(source, "rb") as stream:
                head = stream.read(8)
    except OSError:
        return False
    return head == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


# ---- parts of the archive -------------------------------------------------


def _name(element: ET.Element) -> str:
    return element.tag.rpartition("}")[2] if isinstance(element.tag, str) else ""


def _attr(element: ET.Element | None, name: str, default: str = "") -> str:
    """An attribute by its local name; one without a namespace is preferred."""
    if element is None:
        return default
    if name in element.attrib:
        return element.attrib[name]
    return next((value for key, value in element.attrib.items() if key.endswith("}" + name)), default)


def _child(element: ET.Element | None, *path: str) -> ET.Element | None:
    for name in path:
        if element is None:
            return None
        element = next((child for child in element if _name(child) == name), None)
    return element


def _children(element: ET.Element | None) -> list[ET.Element]:
    return list(element) if element is not None else []


def _has(element: ET.Element, name: str) -> bool:
    return next(_all(element, name), None) is not None


def _all(element: ET.Element | None, name: str) -> Iterator[ET.Element]:
    return (node for node in element.iter() if _name(node) == name) if element is not None else iter(())


def _number(text: str, default: int = 0) -> int:
    try:
        return int(text)
    except ValueError:
        return default


class _Package:
    """The archive, its parts and the relationships between them."""

    def __init__(self, archive: zipfile.ZipFile):
        self.archive = archive
        self._relations: dict[str, dict[str, tuple[str, str]]] = {}

    def tree(self, part: str) -> ET.Element | None:
        """A part's XML, or None when the file has no such part."""
        try:
            info = self.archive.getinfo(part)
        except KeyError:
            return None
        with self.archive.open(info) as stream:
            data = stream.read(MAX_PART_BYTES + 1)
        if len(data) > MAX_PART_BYTES:
            raise Unreadable(f"its part {part} is larger than {MAX_PART_BYTES // 1024 // 1024} MiB")
        return ET.fromstring(data)

    def events(self, part: str) -> Iterator[tuple[str, ET.Element]]:
        """The start and end of each element of a part, without its whole tree in memory."""
        try:
            info = self.archive.getinfo(part)
        except KeyError:
            return
        if info.file_size > MAX_STREAM_BYTES:
            raise Unreadable(f"its part {part} is larger than {MAX_STREAM_BYTES // 1024 // 1024} MiB")
        with self.archive.open(info) as stream:
            yield from ET.iterparse(stream, events=("start", "end"))

    def relations(self, part: str) -> dict[str, tuple[str, str]]:
        """``{id: (kind, target)}``; a target is a part's name, or the address of a link."""
        if part not in self._relations:
            folder, name = posixpath.split(part)
            found: dict[str, tuple[str, str]] = {}
            for link in _children(self.tree(f"{folder}/_rels/{name}.rels".lstrip("/"))):
                target = _attr(link, "Target")
                if _attr(link, "TargetMode") != "External":
                    target = posixpath.normpath(posixpath.join("/", folder, target)).lstrip("/")
                found[_attr(link, "Id")] = (_attr(link, "Type").rpartition("/")[2], target)
            self._relations[part] = found
        return self._relations[part]

    def target(self, part: str, relation: str) -> str:
        return self.relations(part).get(relation, ("", ""))[1]

    def of_kind(self, part: str, kind: str) -> list[str]:
        return [target for found, target in self.relations(part).values() if found == kind]

    def main(self, default: str) -> str:
        """The document, workbook or presentation part."""
        return next(iter(self.of_kind("", "officeDocument")), default)


# ---- shared content: tables, charts, diagrams -----------------------------


def _table_lines(rows: list[list[str]]) -> list[str]:
    width = max((len(row) for row in rows), default=0)
    lines = []
    for index, row in enumerate(rows):
        texts = [text.replace("|", "\\|") for text in row] + [""] * (width - len(row))
        lines.append("| " + " | ".join(texts) + " |")
        if index == 0:
            lines.append("|" + " --- |" * width)
    return lines


def _chart(package: _Package, part: str) -> str:
    """A chart's title and the values it was saved with."""
    chart = _child(package.tree(part), "chart")
    title = "".join(node.text or "" for node in _all(_child(chart, "title"), "t")).strip()
    found = [f"chart: {title}" if title else "chart"]

    def points(element: ET.Element | None) -> dict[str, str]:
        return {_attr(point, "idx"): (value.text or "" if (value := _child(point, "v")) is not None else "")
                for point in _all(element, "pt")}

    for series in _all(chart, "ser"):
        name = "".join(points(_child(series, "tx")).values())
        labels = points(_child(series, "cat")) or points(_child(series, "xVal"))
        values = points(_child(series, "val")) or points(_child(series, "yVal"))
        shown = [f"{labels.get(index, index)}={value}" for index, value in list(values.items())[:CHART_POINTS]]
        more = ", …" if len(values) > CHART_POINTS else ""
        found.append(f"{name or 'series'}: {', '.join(shown)}{more}")
    return "[" + "; ".join(found) + "]"


def _graphic(package: _Package, part: str, element: ET.Element) -> list[str]:
    """What a drawing holds besides pictures and text: charts and SmartArt diagrams."""
    found = []
    for data in _all(element, "graphicData"):
        for node in data:
            if _name(node) == "chart" and (target := package.target(part, _attr(node, "id"))):
                found.append(_chart(package, target))
            elif _name(node) == "relIds" and (target := package.target(part, _attr(node, "dm"))):
                texts = ["".join(t.text or "" for t in _all(point, "t")) for point in _all(package.tree(target), "pt")]
                found.append("[diagram: " + "; ".join(text for text in texts if text.strip()) + "]")
    return found


# ---- Word -----------------------------------------------------------------


def _roman(number: int) -> str:
    out = ""
    for value, digits in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
                          (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
        while number >= value:
            out, number = out + digits, number - value
    return out


def _counted(number: int, form: str) -> str:
    """A list number in its format; one without a rule here is written in digits."""
    if form in ("lowerLetter", "upperLetter") and number > 0:
        text = chr(97 + (number - 1) % 26) * ((number - 1) // 26 + 1)
    elif form in ("lowerRoman", "upperRoman") and 0 < number < 4000:
        text = _roman(number)
    else:
        return f"{number:02d}" if form == "decimalZero" else str(number)
    return text.upper() if form.startswith("upper") else text


class _Word:
    """A document's lines. Changes that are tracked read as if accepted."""

    _SKIPPED = frozenset({"pPr", "rPr", "sdtPr", "sdtEndPr", "delText", "instrText", "delInstrText", "rt",
                          "fldData", "tblPr", "tblGrid", "trPr", "tcPr", "sectPr"})

    def __init__(self, package: _Package):
        self.package = package
        self.part = package.main("word/document.xml")
        self.tracked = False
        self.styles: dict[str, ET.Element] = {}
        for part in package.of_kind(self.part, "styles"):
            self.styles = {_attr(style, "styleId"): style for style in _all(package.tree(part), "style")}
        self.levels: dict[str, tuple[str, dict[int, ET.Element]]] = {}
        self.counts: dict[str, dict[int, int]] = {}
        #: Per ``numId``, the levels it starts anew at its first paragraph there, with the number.
        self.restarts: dict[str, dict[int, int]] = {}
        for part in package.of_kind(self.part, "numbering"):
            self._read_numbering(package.tree(part))

    def _read_numbering(self, root: ET.Element | None) -> None:
        lists = {_attr(item, "abstractNumId"): {_number(_attr(level, "ilvl")): level for level in _all(item, "lvl")}
                 for item in _all(root, "abstractNum")}
        for number in _all(root, "num"):
            abstract = _attr(_child(number, "abstractNumId"), "val")
            self.levels[_attr(number, "numId")] = (abstract, lists.get(abstract, {}))
            self.restarts[_attr(number, "numId")] = {
                _number(_attr(item, "ilvl")): _number(_attr(anew, "val", "1"), 1)
                for item in _all(number, "lvlOverride") if (anew := _child(item, "startOverride")) is not None}

    def _properties(self, paragraph: ET.Element) -> list[ET.Element]:
        """The paragraph's properties, then those of its style and the styles that one is based on."""
        own = _child(paragraph, "pPr")
        found = [own] if own is not None else []
        style = self.styles.get(_attr(_child(own, "pStyle"), "val"))
        for _ in range(12):
            if style is None:
                break
            if (properties := _child(style, "pPr")) is not None:
                found.append(properties)
            style = self.styles.get(_attr(_child(style, "basedOn"), "val"))
        return found

    def _heading(self, paragraph: ET.Element, properties: list[ET.Element]) -> int:
        """The heading level, or 0. A style's id is translated in some languages; its name is not."""
        identifier = _attr(_child(paragraph, "pPr", "pStyle"), "val")
        for _ in range(12):
            style = self.styles.get(identifier)
            name = (_attr(_child(style, "name"), "val") or identifier).lower()
            if name == "title":
                return 1
            if match := re.fullmatch(r"heading ?([1-9])", name):
                return int(match[1])
            identifier = _attr(_child(style, "basedOn"), "val")
            if not identifier:
                break
        for item in properties:
            if (level := _child(item, "outlineLvl")) is not None:
                return (_number(_attr(level, "val"), 9) + 1) % 10
        return 0

    def _label(self, properties: list[ET.Element]) -> tuple[int, str]:
        """The list level and what stands before the paragraph ("-", "2.", "(a)"), or ``(0, "")``."""
        found = [item for item in (_child(p, "numPr") for p in properties) if item is not None]
        number = next((_attr(n, "val") for item in found if (n := _child(item, "numId")) is not None), "")
        level = next((_number(_attr(n, "val")) for item in found if (n := _child(item, "ilvl")) is not None), 0)
        abstract, levels = self.levels.get(number, ("", {}))
        if level not in levels:
            return 0, ""
        form = _attr(_child(levels[level], "numFmt"), "val", "decimal")
        if form == "none":
            return level, ""
        if form == "bullet":
            return level, "-"
        counts = self.counts.setdefault(abstract, {})

        def start(of: int) -> int:
            return _number(_attr(_child(levels.get(of), "start"), "val", "1"), 1)

        anew = self.restarts.get(number, {}).pop(level, None)
        counts[level] = anew if anew is not None else counts[level] + 1 if level in counts else start(level)
        for deeper in [key for key in counts if key > level]:
            del counts[deeper]

        def value(match: re.Match[str]) -> str:
            of = int(match[1]) - 1
            kind = _attr(_child(levels.get(of), "numFmt"), "val", "decimal")
            return _counted(counts.get(of, start(of)), kind)

        text = _attr(_child(levels[level], "lvlText"), "val")
        return level, re.sub(r"%([1-9])", value, text).strip() or f"{counts[level]}."

    def text(self, element: ET.Element, part: str) -> str:
        """The text inside ``element``; a line break in it is a newline."""
        out = []
        for node in element:
            name = _name(node)
            if name in self._SKIPPED:
                continue
            if name == "t":
                out.append(node.text or "")
            elif name in ("tab", "ptab"):
                out.append("\t")
            elif name in ("br", "cr"):
                out.append("\n" if _attr(node, "type") != "page" else "")
            elif name == "noBreakHyphen":
                out.append("-")
            elif name in ("del", "moveFrom"):
                self.tracked = True
            elif name == "footnoteReference":
                out.append(f"[^{_attr(node, 'id')}]")
            elif name == "endnoteReference":
                out.append(f"[^e{_attr(node, 'id')}]")
            elif name == "commentReference":
                out.append(f"[comment {_attr(node, 'id')}]")
            elif name == "hyperlink":
                text = self.text(node, part)
                link = self.package.target(part, _attr(node, "id")) if _attr(node, "id") else ""
                out.append(f"[{text}]({link})" if link and link != text else text)
            elif name == "AlternateContent":
                # The same content twice, for newer and for older versions of Word.
                chosen = _child(node, "Choice")
                chosen = _child(node, "Fallback") if chosen is None else chosen
                out.append(self.text(chosen, part) if chosen is not None else "")
            elif name in ("drawing", "pict", "object"):
                out.append(self._drawing(node, part))
            else:
                if name in ("ins", "moveTo"):
                    self.tracked = True
                out.append(self.text(node, part))
                if name == "p":
                    out.append("\n")
        return "".join(out)

    def _drawing(self, element: ET.Element, part: str) -> str:
        boxes = [" / ".join(self.blocks(box, part)) for box in _all(element, "txbxContent")]
        found = [f"[text box: {text}]" for text in boxes if text.strip()] + _graphic(self.package, part, element)
        if not found and (_has(element, "pic") or _has(element, "imagedata")):
            label = next(_all(element, "docPr"), None)
            text = _attr(label, "descr") or _attr(label, "title") or _attr(label, "name")
            found.append(f"[image: {text}]" if text else "[image]")
        return " ".join(found)

    def blocks(self, element: ET.Element, part: str) -> list[str]:
        """The lines of the paragraphs and tables in ``element``."""
        out: list[str] = []
        for node in element:
            name = _name(node)
            if name == "p":
                out += self._paragraph(node, part)
            elif name == "tbl":
                out += ["", *_table_lines(self._rows(node, part)), ""]
            elif name not in self._SKIPPED and name not in ("del", "moveFrom"):
                out += self.blocks(node, part)
        return out

    def _paragraph(self, node: ET.Element, part: str) -> list[str]:
        properties = self._properties(node)
        heading = self._heading(node, properties)
        level, label = self._label(properties)
        texts = [line.rstrip() for line in self.text(node, part).split("\n")]
        while texts and not texts[-1]:
            texts.pop()
        if not texts:
            return []
        if heading:
            return ["", "#" * min(heading, 6) + " " + " ".join([label, *texts]).strip()]
        if label:
            indent = "  " * level
            return [f"{indent}{label} {texts[0]}", *(f"{indent}  {text}" for text in texts[1:])]
        return texts

    def _rows(self, table: ET.Element, part: str) -> list[list[str]]:
        rows = []
        for row in self._inside(table, "tr"):
            cells: list[str] = []
            for cell in self._inside(row, "tc"):
                merged = _child(cell, "tcPr", "vMerge")
                below = merged is not None and _attr(merged, "val", "continue") != "restart"
                cells.append("" if below else " / ".join(line for line in self.blocks(cell, part) if line))
                cells += [""] * (_number(_attr(_child(cell, "tcPr", "gridSpan"), "val"), 1) - 1)
            rows.append(cells)
        return rows

    def _inside(self, element: ET.Element, name: str) -> Iterator[ET.Element]:
        """The rows of a table or the cells of a row, those in a content control too."""
        for node in element:
            if _name(node) == name:
                yield node
            elif _name(node) in ("sdt", "sdtContent", "customXml", "ins"):
                yield from self._inside(node, name)

    def _notes(self, kind: str, item: str) -> Iterator[tuple[ET.Element, str]]:
        for part in self.package.of_kind(self.part, kind):
            for node in _all(self.package.tree(part), item):
                if _attr(node, "type") in ("", "normal"):
                    yield node, " / ".join(line for line in self.blocks(node, part) if line)

    def lines(self) -> list[str]:
        root = self.package.tree(self.part)
        body = _child(root, "body")
        if body is None:
            raise Unreadable("it has no document part")
        lines = self.blocks(body, self.part)
        notes = [f"[^{_attr(node, 'id')}]: {text}" for node, text in self._notes("footnotes", "footnote")]
        notes += [f"[^e{_attr(node, 'id')}]: {text}" for node, text in self._notes("endnotes", "endnote")]
        notes += [f"[comment {_attr(node, 'id')}] {_attr(node, 'author')}: {text}"
                  for node, text in self._notes("comments", "comment")]
        for kind in ("header", "footer"):
            texts = []
            for part in self.package.of_kind(self.part, kind):
                tree = self.package.tree(part)
                texts.append(" / ".join(line for line in self.blocks(tree, part) if line) if tree is not None else "")
            notes += [f"[page {kind}] {text}" for text in dict.fromkeys(texts) if text]
        if self.tracked:
            notes.append("[the document has tracked changes; the text above reads as if all are accepted]")
        return [*lines, "", *notes] if notes else lines


def _wrapped(line: str) -> list[str]:
    out = []
    while len(line) > LINE_CHARS:
        cut = line.rfind(" ", LINE_CHARS // 2, LINE_CHARS) + 1 or LINE_CHARS
        out.append(line[:cut])
        line = line[cut:]
    return [*out, line]


def _word_page(package: _Package, offset: int, limit: int, shown: str, path: str, warning: str | None) -> str:
    from .read import numbered_page

    lines: list[str] = []
    for line in _Word(package).lines():
        if line or (lines and lines[-1]):  # one empty line at most between two blocks
            lines += _wrapped(line)
    return numbered_page(lines, offset, limit, shown=f"{shown} (Word document as Markdown)", path=path,
                         warning=warning)


# ---- PowerPoint -----------------------------------------------------------


def _shape_paragraphs(shape: ET.Element) -> list[str]:
    out = []
    for paragraph in _all(_child(shape, "txBody"), "p"):
        text = "".join(" " if _name(node) == "br" else node.text or "" for node in paragraph.iter()
                       if _name(node) in ("t", "br")).strip()
        if text:
            out.append("  " * _number(_attr(_child(paragraph, "pPr"), "lvl")) + text)
    return out


def _slide_lines(package: _Package, part: str, tree: ET.Element) -> list[str]:
    out: list[str] = []
    for node in tree:
        name = _name(node)
        if name == "sp":
            kind = _attr(_child(node, "nvSpPr", "nvPr", "ph"), "type")
            if kind in ("sldNum", "dt", "ftr"):
                continue
            texts = _shape_paragraphs(node)
            if kind in ("title", "ctrTitle") and texts:
                out.append("# " + " ".join(text.strip() for text in texts))
            else:
                out += texts
        elif name == "pic":
            label = _child(node, "nvPicPr", "cNvPr")
            out.append(f"[image: {_attr(label, 'descr') or _attr(label, 'name')}]")
        elif name == "graphicFrame":
            for table in _all(node, "tbl"):
                out += _table_lines([[" / ".join(text.strip() for text in _shape_paragraphs(cell))
                                      for cell in row if _name(cell) == "tc"]
                                     for row in table if _name(row) == "tr"])
            out += _graphic(package, part, node)
        elif name in ("grpSp", "AlternateContent", "Choice"):
            out += _slide_lines(package, part, node)
    return out


def _slides_page(package: _Package, offset: int, limit: int, shown: str) -> str:
    from .read import _page_quarters
    from openprogram.state.store.session.weight import quarters

    main = package.main("ppt/presentation.xml")
    root = package.tree(main)
    if root is None:
        raise Unreadable("it has no presentation part")
    slides = [package.target(main, _relation(item)) for item in _all(_child(root, "sldIdLst"), "sldId")]
    total, first = len(slides), max(1, offset)
    if first > total:
        return f"# {shown} (PowerPoint, {total} slides)\n(empty range: offset {offset} is past the last slide)"
    last = min(total, first - 1 + max(1, limit))

    def header(end: int) -> str:
        return f"# {shown} (PowerPoint, slides {first}-{end} of {total}; offset/limit are slides)"

    def note(end: int) -> str:
        return (f"\n\n…[stops after slide {end}: the rest does not fit one read's length — "
                f"use offset={end + 1} to continue]")

    budget = _page_quarters() - quarters(header(total) + "\n" + note(total))
    chunks: list[str] = []
    for index in range(first, last + 1):
        part = slides[index - 1]
        slide = package.tree(part)
        hidden = ", hidden" if _attr(slide, "show") in ("0", "false") else ""
        tree = _child(slide, "cSld", "spTree")
        lines = _slide_lines(package, part, tree) if tree is not None else []
        for notes in package.of_kind(part, "notesSlide"):
            for shape in _all(package.tree(notes), "sp"):
                if _attr(_child(shape, "nvSpPr", "nvPr", "ph"), "type") == "body":
                    if texts := _shape_paragraphs(shape):
                        lines.append("Speaker notes: " + "\n".join(texts))
        chunk = "\n".join([f"[slide {index}{hidden}]", *(lines or ["(no text on this slide)"])])
        budget -= quarters(chunk) + 8
        if chunks and budget < 0:
            return header(index - 1) + "\n" + "\n\n".join(chunks) + note(index - 1)
        chunks.append(chunk)
    return header(last) + "\n" + "\n\n".join(chunks)


def _relation(element: ET.Element) -> str:
    """The relationship an element names. ``p:sldId`` and ``x:sheet`` have an ``id`` of their own beside it."""
    return next((value for key, value in element.attrib.items() if key.endswith("}id")), "")


# ---- Excel ----------------------------------------------------------------

_LAST_ROW, _LAST_COLUMN = 1_048_576, 16_384
#: Built-in number formats that show a date or a time.
_DATE_FORMATS = frozenset({*range(14, 23), *range(27, 37), *range(45, 48), *range(50, 59)})
_RANGE = re.compile(r"\$?([A-Z]{1,3})?\$?([0-9]{1,7})?(?::\$?([A-Z]{1,3})?\$?([0-9]{1,7})?)?", re.IGNORECASE)


def _column(letters: str) -> int:
    number = 0
    for letter in letters.upper():
        number = number * 26 + ord(letter) - 64
    return number


def _letters(number: int) -> str:
    out = ""
    while number:
        number, rest = divmod(number - 1, 26)
        out = chr(65 + rest) + out
    return out


def _box(text: str) -> tuple[int, int, int, int] | None:
    """``(first row, first column, last row, last column)`` of ``B2:D9``, ``B:D``, ``2:9`` or ``B2``."""
    match = _RANGE.fullmatch(text.strip())
    if not match or not any(match.groups()):
        return None
    left, top, right, bottom = match.groups()
    if ":" not in text:
        right, bottom = left, top
    return (int(top or 1), _column(left) if left else 1,
            int(bottom or _LAST_ROW), _column(right) if right else _LAST_COLUMN)


class _Workbook:
    def __init__(self, package: _Package):
        self.package = package
        main = package.main("xl/workbook.xml")
        root = package.tree(main)
        if root is None:
            raise Unreadable("it has no workbook part")
        base1904 = _attr(_child(root, "workbookPr"), "date1904") in ("1", "true")
        self.epoch = datetime.datetime(1904, 1, 1) if base1904 else datetime.datetime(1899, 12, 30)
        #: (name, part, hidden) of every sheet with cells.
        self.sheets: list[tuple[str, str, bool]] = []
        for sheet in _all(_child(root, "sheets"), "sheet"):
            kind, part = package.relations(main).get(_relation(sheet), ("", ""))
            if kind == "worksheet":
                self.sheets.append((_attr(sheet, "name"), part, _attr(sheet, "state") in ("hidden", "veryHidden")))
        self._strings: list[str] | None = None
        self._string_parts = package.of_kind(main, "sharedStrings")
        self.dates: set[int] = set()
        for part in package.of_kind(main, "styles"):
            self._read_formats(package.tree(part))

    def _read_formats(self, root: ET.Element | None) -> None:
        dated = set(_DATE_FORMATS)
        for item in _all(_child(root, "numFmts"), "numFmt"):
            # Quoted text, escaped characters and [colours] are not part of the pattern;
            # an elapsed time ([h]:mm) is a number of days and is shown as one.
            pattern = re.sub(r'"[^"]*"|\\.|_.|\*.', "", _attr(item, "formatCode"))
            elapsed = re.search(r"\[(h+|m+|s+)\]", pattern, re.IGNORECASE)
            pattern = re.sub(r"\[[^\]]*\]", "", pattern)
            number = _number(_attr(item, "numFmtId"), -1)
            if not elapsed and re.search(r"[dmyhs]", pattern.replace("General", ""), re.IGNORECASE):
                dated.add(number)
            else:
                dated.discard(number)
        self.dates = {index for index, item in enumerate(_children(_child(root, "cellXfs")))
                      if _number(_attr(item, "numFmtId")) in dated}

    @staticmethod
    def _rich(element: ET.Element) -> str:
        """The text of a string item; its phonetic guides are left out."""
        texts = [node for node in element if _name(node) == "t"]
        texts += [t for run in element if _name(run) == "r" for t in run if _name(t) == "t"]
        return "".join(node.text or "" for node in texts)

    def string(self, index: int) -> str:
        if self._strings is None:
            self._strings = []
            for part in self._string_parts:
                for event, node in self.package.events(part):
                    if event == "end" and _name(node) == "si":
                        self._strings.append(self._rich(node))
                        node.clear()
        return self._strings[index] if 0 <= index < len(self._strings) else ""

    def value(self, cell: ET.Element) -> str:
        kind = _attr(cell, "t", "n")
        if kind == "inlineStr":
            inline = _child(cell, "is")
            text = self._rich(inline) if inline is not None else ""
        else:
            node = _child(cell, "v")
            text = (node.text or "") if node is not None else ""
            if kind == "s" and text:
                text = self.string(_number(text, -1))
            elif kind == "b":
                text = {"1": "TRUE", "0": "FALSE"}.get(text, text)
            elif kind == "n" and text:
                text = self._numeric(text, _number(_attr(cell, "s")))
        formula = _child(cell, "f")
        if formula is not None and formula.text:
            text = f"{text} (={formula.text})" if text else f"={formula.text}"
        text = re.sub(r"\s*[\r\n]+\s*", " / ", text).replace("\t", " ").strip()
        return text if len(text) <= CELL_CHARS else text[:CELL_CHARS] + "…[truncated]"

    def _numeric(self, text: str, style: int) -> str:
        try:
            number = float(text)
        except ValueError:
            return text
        if style in self.dates and 0 <= number < 2_958_466:
            if number < 1:
                moment = datetime.datetime(1900, 1, 1) + datetime.timedelta(seconds=round(number * 86400))
                return moment.time().isoformat()
            # Excel counts a 29 February 1900 that did not exist.
            early = 1 if number < 60 and self.epoch.year == 1899 else 0
            moment = self.epoch + datetime.timedelta(days=int(number) + early,
                                                     seconds=round(number % 1 * 86400))
            return moment.date().isoformat() if moment.time() == datetime.time() else moment.isoformat(" ")
        return format(number, ".15g") if "." in text or "e" in text.lower() else text

    def dimension(self, part: str) -> str:
        """The range the sheet says it uses, or ""."""
        for event, node in self.package.events(part):
            if event == "start" and _name(node) == "dimension":
                return _attr(node, "ref")
            if event == "start" and _name(node) == "sheetData":
                break
        return ""

    def rows(self, part: str) -> Iterator[tuple[int, dict[int, str]]]:
        """``(row number, {column number: text})`` for each row that has a value."""
        data = None
        row_number = 0
        for event, node in self.package.events(part):
            name = _name(node)
            if event == "start":
                data = node if name == "sheetData" else data
                continue
            if name == "sheetData":
                return
            if name != "row":
                continue
            row_number = _number(_attr(node, "r"), row_number + 1)
            cells: dict[int, str] = {}
            column = 0
            for cell in node:
                if _name(cell) != "c":
                    continue
                letters = re.match(r"[A-Za-z]+", _attr(cell, "r"))
                column = _column(letters[0]) if letters else column + 1
                if text := self.value(cell):
                    cells[column] = text
            if data is not None:
                data.clear()
            if cells:
                yield row_number, cells


def _sheet_and_box(workbook: _Workbook, cells: str) -> tuple[int | None, tuple[int, int, int, int] | None]:
    """The sheet's index and the range that ``cells`` names; None for a part it leaves out."""
    names = {name.casefold(): index for index, (name, _part, _hidden) in enumerate(workbook.sheets)}

    def known(text: str) -> int | None:
        text = text.strip()
        if len(text) > 1 and text[0] == text[-1] == "'":
            text = text[1:-1].replace("''", "'")
        return names.get(text.casefold())

    if (index := known(cells)) is not None:
        return index, None
    sheet, separator, box = cells.rpartition("!")
    index = known(sheet) if separator else None
    area = _box(box)
    if area is None or (separator and index is None):
        listed = ", ".join(f'"{name}"' for name, _part, _hidden in workbook.sheets)
        raise _BadCells(f"Error: cells={cells!r} names no sheet or range; write \"Sheet1\", \"A1:F40\" or "
                        f"\"Sheet1!A1:F40\". The sheets are {listed}.")
    return index, area


class _BadCells(Exception):
    pass


def _workbook_page(package: _Package, offset: int, limit: int, cells: str | None, shown: str) -> str:
    from .read import _page_quarters
    from openprogram.state.store.session.weight import quarters

    workbook = _Workbook(package)
    if not workbook.sheets:
        raise Unreadable("it has no sheet with cells")
    index, box = None, None
    if cells and cells.strip():
        try:
            index, box = _sheet_and_box(workbook, cells)
        except _BadCells as exc:
            return str(exc)
        if index is None:
            index = next((i for i, sheet in enumerate(workbook.sheets) if not sheet[2]), 0)
    listed = []
    for name, part, hidden in workbook.sheets:
        listed.append(" ".join(filter(None, [f'"{name}"', workbook.dimension(part), "(hidden)" if hidden else ""])))
    count = len(listed)
    head = f"# {shown} (Excel, {count} sheet{'s' if count != 1 else ''}: {', '.join(listed)})"
    top, left, bottom, right = box or (1, 1, _LAST_ROW, _LAST_COLUMN)
    first = top + max(1, offset) - 1
    last = min(bottom, first + max(1, limit) - 1)

    def note(sheet: str, row: int, column: int) -> str:
        quoted = "'" + sheet.replace("'", "''") + "'"
        area = f"{_letters(left)}{row}:{_letters(right if box else column)}{bottom if box else row + max(1, limit) - 1}"
        return f'…[stops before row {row}; use cells="{quoted}!{area}" to continue]'

    out = [head]
    # The longest note, twice: one for the rows and one for the sheets that follow.
    budget = _page_quarters() - quarters(head) - 2 * quarters(note(workbook.sheets[-1][0], _LAST_ROW, _LAST_COLUMN)) - 400
    chosen = range(count) if index is None else [index]
    for position, sheet in enumerate(chosen):
        name, part, _hidden = workbook.sheets[sheet]
        rows: list[tuple[int, str]] = []
        widest, stopped = left, 0
        for number, values in workbook.rows(part):
            if number < first:
                continue
            values = {column: text for column, text in values.items() if left <= column <= right}
            if number > bottom or not values:
                if number > bottom:
                    break
                continue
            line = f"{number}\t" + "\t".join(values.get(column, "") for column in range(left, max(values) + 1))
            weight = quarters(line) + 1
            if number > last or (weight > budget and (rows or position)):
                stopped = number
                break
            if weight > budget:  # one row alone is longer than a read
                line = line[:max(200, budget // 4)] + "…[truncated]"
            budget -= weight
            widest = max(widest, max(values))
            rows.append((number, line))
        out.append(f'\n[sheet "{name}"]')
        if rows:
            letters = "\t".join(_letters(column) for column in range(left, widest + 1))
            budget -= quarters(letters) + 20
            out += [f"\t{letters}", *(line for _row, line in rows)]
        elif not stopped:
            out.append("(no values in this range)")
        if stopped:
            out.append(note(name, stopped, widest))
            rest = [f'"{workbook.sheets[other][0]}"' for other in list(chosen)[position + 1:]]
            if budget < 4000 and rest:
                out.append(f"…[not shown: {', '.join(rest)}; name one in cells]")
                break
    return "\n".join(out)


__all__: list[Any] = ["NO_CELLS", "Unreadable", "is_office", "read_office"]
