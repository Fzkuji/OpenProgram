"""OpenDocument files (.odt, .ods, .odp), as LibreOffice and other programs write them.

A file is a ZIP archive with the content in ``content.xml`` and shared
styles, headers and footers in ``styles.xml``. Elements are told apart by
their local names, as in ``_office``.
"""
from __future__ import annotations

from collections.abc import Iterator
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile

from ._office import (
    PASSWORD,
    Block,
    Cell,
    Document,
    Extras,
    Picture,
    Sheet,
    Slide,
    Unreadable,
    _all,
    _attr,
    _child,
    _children,
    _counted,
    _LAST_COLUMN,
    _name,
    _number,
    _Package,
    _table_lines,
    chart_text,
    elapsed_text,
    flat,
    one_line,
)

_OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
_FORMS = {"1": "decimal", "a": "lowerLetter", "A": "upperLetter", "i": "lowerRoman", "I": "upperRoman"}
#: A repeated row or cell that has a value is written this often at most.
_REPEATED = 1000


def from_opendocument(archive: zipfile.ZipFile) -> Document | _Sheets | _Pages:
    package = _Package(archive)
    if any(True for _ in _all(package.tree("META-INF/manifest.xml"), "encryption-data")):
        raise Unreadable(PASSWORD, "password")
    kind = next((_name(node) for event, node in package.events("content.xml") if event == "start"
                 and node.tag in {_OFFICE + name for name in ("text", "spreadsheet", "presentation")}), "")
    if kind == "text":
        return _Text(package).document()
    if kind == "spreadsheet":
        return _Sheets(package)
    if kind == "presentation":
        return _Pages(package)
    raise Unreadable("it holds no document, workbook or presentation")


class _Reader:
    """The paragraphs, lists and tables of a file. Text of a tracked deletion is left out."""

    _SKIPPED = frozenset({"tracked-changes", "sequence-decls", "variable-decls", "user-field-decls", "forms", "note",
                          "annotation", "annotation-end", "bookmark", "soft-page-break", "ruby-text", "desc", "title",
                          "table-column", "table-columns", "table-header-columns", "index-title-template"})

    def __init__(self, package: _Package):
        self.package = package
        self.content = package.tree("content.xml")
        self.shared = package.tree("styles.xml")
        self.lists: dict[str, dict[int, ET.Element]] = {}
        self.styles: dict[str, ET.Element] = {}
        for root in (self.shared, self.content):
            for style in _all(root, "list-style"):
                self.lists[_attr(style, "name")] = {_number(_attr(level, "level"), 1): level for level in style}
            for style in _all(root, "style"):
                self.styles[_attr(style, "name")] = style
        self.counts: dict[str, list[int | None]] = {}
        self.notes: list[str] = []
        self.tracked = any(True for _ in _all(self.content, "changed-region"))

    def _based(self, name: str) -> Iterator[ET.Element]:
        """A style and those it is based on."""
        for _ in range(12):
            style = self.styles.get(name)
            if style is None:
                return
            yield style
            name = _attr(style, "parent-style-name")

    def text(self, element: ET.Element) -> str:
        """The text in a paragraph; a line break in it is a newline."""
        out = [self._spaces(element.text)]
        for node in element:
            name = _name(node)
            if name == "s":
                out.append(" " * min(_number(_attr(node, "c"), 1), 100))
            elif name == "tab":
                out.append("\t")
            elif name == "line-break":
                out.append("\n")
            elif name == "note":
                out.append(self._note(node))
            elif name == "annotation":
                out.append(self._comment(node))
            elif name == "a":
                said, link = self.text(node), _attr(node, "href")
                out.append(f"[{said}]({link})" if link and link != said else said)
            elif name == "frame":
                out.append(" ".join(self.frame(node)))
            elif name in ("custom-shape", "rect", "ellipse", "polygon", "g"):
                out.append(f"[text box: {said}]" if (said := flat(self.blocks(node))) else "")
            elif name not in self._SKIPPED:
                out.append(self.text(node))
            out.append(self._spaces(node.tail))
        return "".join(out)

    @staticmethod
    def _spaces(text: str | None) -> str:
        return re.sub(r"[ \t\r\n]+", " ", text or "")

    def _note(self, node: ET.Element) -> str:
        mark = _said_in(node, "note-citation")
        kind = "e" if _attr(node, "note-class") == "endnote" else ""
        body = _child(node, "note-body")
        self.notes.append(f"[^{kind}{mark}]: {flat(self.blocks(body)) if body is not None else ''}")
        return f"[^{kind}{mark}]"

    @staticmethod
    def said(node: ET.Element) -> str:
        """An annotation: who wrote it, and the text."""
        who = _said_in(node, "creator")
        text = " / ".join("".join(p.itertext()).strip() for p in _all(node, "p"))
        return f"{who}: {text}" if who else text

    def _comment(self, node: ET.Element) -> str:
        number = sum(note.startswith("[comment ") for note in self.notes) + 1
        self.notes.append(f"[comment {number}] {self.said(node)}")
        return f"[comment {number}]"

    def frame(self, node: ET.Element) -> list[str]:
        """A picture, a text box, or a chart with its values."""
        found = []
        label = _said_in(node, "desc") or _said_in(node, "title")
        for held in node:
            name = _name(held)
            if name == "text-box":
                if said := flat(self.blocks(held)):
                    found.append(f"[text box: {said}]")
            elif name == "object":
                if chart := self._chart(posixpath.normpath(_attr(held, "href"))):
                    return [*found, chart]
            elif name == "image" and not found and _child(node, "object") is None:
                found.append(f"[image: {label or _attr(node, 'name')}]" if label or _attr(node, "name") else "[image]")
        return found

    def pictures(self, element: ET.Element) -> tuple[Picture, ...]:
        """The pictures the file holds itself in ``element``, in their order, each once."""
        found: dict[Picture, None] = {}
        for frame in _all(element, "frame"):
            held = [posixpath.normpath(_attr(node, "href")) for node in frame if _name(node) == "image"]
            # A drawing is there a second time as a picture of points, and a chart with a picture of itself.
            drawn = [part for part in held if not part.lower().endswith(".svg")] or held
            found |= {Picture(part): None for part in drawn
                      if part in self.package.archive.NameToInfo and not part.startswith("ObjectReplacements/")}
        return tuple(found)

    def member(self, part: str) -> bytes:
        return self.package.member(part)

    def _chart(self, part: str) -> str:
        # The body's part for charts has the same local name as the chart in it.
        chart = next((node for node in _all(self.package.tree(f"{part}/content.xml"), "chart") if _child(node, "chart") is None), None)
        if chart is None:
            return ""
        title = _said_in(chart, "title")
        rows = [[self._cell_text(cell) for cell in row if _name(cell) == "table-cell"]
                for table in _all(chart, "table") for row in _all(table, "table-row")]
        if not rows:
            return chart_text(title, [])
        labels = {str(n): row[0] for n, row in enumerate(rows[1:]) if row and row[0]}
        return chart_text(title, [(name, labels, {str(n): row[at] for n, row in enumerate(rows[1:]) if len(row) > at})
                                  for at, name in enumerate(rows[0]) if at])

    @staticmethod
    def _cell_text(cell: ET.Element) -> str:
        return _attr(cell, "value") or " ".join("".join(p.itertext()) for p in _all(cell, "p"))

    def blocks(self, element: ET.Element, style: str = "", level: int = 0) -> list[Block]:
        """The paragraphs and tables in ``element``; ``style`` and ``level`` are those of the list it is in."""
        out: list[Block] = []
        for node in element:
            name = _name(node)
            if name in ("p", "h"):
                heading = min(_number(_attr(node, "outline-level"), 1), 9) if name == "h" else 0
                if not heading and any(_attr(held, "name") == "Title" for held in self._based(_attr(node, "style-name"))):
                    heading = 1
                text = self.text(node).strip(" ").rstrip()
                if text:
                    out.append(Block(text, heading, pictures=self.pictures(node)))
            elif name == "list":
                own = _attr(node, "style-name") or style
                if level == 0 and _attr(node, "continue-numbering") != "true" and not _attr(node, "continue-list"):
                    self.counts.pop(own, None)
                out += self._list(node, own, level + 1)
            elif name == "table":
                out.append(Block(rows=self.rows(node), pictures=self.pictures(node)))
            elif name == "frame":
                found = [Block(text) for text in self.frame(node)]
                if found:
                    found[-1].pictures = self.pictures(node)
                out += found
            elif name == "annotation":
                self._comment(node)
            elif name not in self._SKIPPED:
                out += self.blocks(node, style, level)
        return out

    def _list(self, element: ET.Element, style: str, level: int) -> list[Block]:
        out: list[Block] = []
        for item in element:
            if _name(item) not in ("list-item", "list-header"):
                continue
            held = self.blocks(item, style, level)
            own = next((n for n, block in enumerate(held) if block.rows is None), None)
            first = next((node for node in item if _name(node) in ("p", "h", "list")), None)
            if _name(item) == "list-item" and own is not None and first is not None and _name(first) != "list":
                held[own].label, held[own].indent = self._label(style, level, _attr(item, "start-value")), level - 1
                for block in held[own + 1:]:
                    if not block.label and block.rows is None and not block.heading:
                        block.indent = level
            out += held
        return out

    def _label(self, style: str, level: int, anew: str) -> str:
        levels = self.lists.get(style, {})
        rule = levels.get(level)
        if rule is None or _name(rule) != "list-level-style-number" or not _attr(rule, "num-format"):
            return "-"
        counts = self.counts.setdefault(style, [None] * 11)
        held = counts[level]
        counts[level] = _number(anew) if anew else _number(_attr(rule, "start-value"), 1) if held is None else held + 1
        counts[level + 1:] = [None] * (10 - level)
        shown = [_counted(counts[of] or 1, _FORMS.get(_attr(levels.get(of), "num-format"), "decimal"))
                 for of in range(max(1, level + 1 - _number(_attr(rule, "display-levels"), 1)), level + 1)]
        return f"{_attr(rule, 'num-prefix')}{'.'.join(shown)}{_attr(rule, 'num-suffix')}".strip()

    def rows(self, table: ET.Element) -> list[list[str]]:
        out = []
        for row in _inside(table, "table-row"):
            cells: list[str] = []
            for cell in row:
                if _name(cell) in ("table-cell", "covered-table-cell"):
                    said = flat(self.blocks(cell)) if _name(cell) == "table-cell" else ""
                    cells += [said] * min(_number(_attr(cell, "number-columns-repeated"), 1), 64)
            out += [cells] * (min(_number(_attr(row, "number-rows-repeated"), 1), _REPEATED) if any(cells) else 1)
        return out


def _said_in(element: ET.Element, name: str) -> str:
    """The text of the first child of that name, or ""."""
    held = _child(element, name)
    return "".join(held.itertext()).strip() if held is not None else ""


def _inside(element: ET.Element, name: str) -> Iterator[ET.Element]:
    """The rows of a table, also those in a group or among the header rows; not those of a table inside it."""
    for node in element:
        if _name(node) == name:
            yield node
        elif _name(node) in ("table-header-rows", "table-rows", "table-row-group"):
            yield from _inside(node, name)


class _Text(_Reader):
    def document(self) -> Document:
        body = _child(self.content, "body", "text")
        if body is None:
            raise Unreadable("it has no text")
        blocks = self.blocks(body)
        notes = sorted(self.notes, key=lambda note: (note.startswith("[comment"), note.startswith("[^e")))
        self.notes = []
        for kind in ("header", "footer"):
            texts = [flat(self.blocks(edge)) for page in _all(self.shared, "master-page")
                     for name in (kind, f"{kind}-left", f"{kind}-first") if (edge := _child(page, name)) is not None]
            notes += [f"[page {kind}] {text}" for text in dict.fromkeys(texts) if text]
        if self.tracked:
            notes.append("[the document has tracked changes; the text above reads as if all are accepted]")
        return Document("OpenDocument text", blocks, notes, member=self.package.member)


class _Sheets(_Reader):
    form = "OpenDocument spreadsheet"
    remark = ""

    def __init__(self, package: _Package):
        super().__init__(package)
        self.tables = [node for node in _children(_child(self.content, "body", "spreadsheet")) if _name(node) == "table"]
        self.sheets = [Sheet(_attr(table, "name"), number, self._hidden(table)) for number, table in enumerate(self.tables)]

    def _hidden(self, table: ET.Element) -> bool:
        return any(_attr(_child(style, "table-properties"), "display") == "false" for style in self._based(_attr(table, "style-name")))

    def dimension(self, key: int) -> str:
        return ""

    def _value(self, cell: ET.Element) -> str:
        kind = _attr(cell, "value-type")
        if kind in ("float", "currency", "percentage"):
            try:
                return format(float(_attr(cell, "value")), ".15g")
            except ValueError:
                return _attr(cell, "value")
        if kind == "date":
            return re.sub(r"T00:00:00(\.0+)?$", "", _attr(cell, "date-value")).replace("T", " ")
        if kind == "time" and (match := re.fullmatch(r"(-?)PT(\d+)H(\d+)M([\d.]+)S", _attr(cell, "time-value"))):
            seconds = int(match[2]) * 3600 + int(match[3]) * 60 + float(match[4])
            return elapsed_text(-seconds if match[1] else seconds)
        if kind == "boolean":
            return _attr(cell, "boolean-value").upper()
        return "\n".join(self.text(p) for p in cell if _name(p) == "p")

    def rows(self, key: int) -> Iterator[tuple[int, dict[int, Cell]]]:  # type: ignore[override]
        number = 0
        for row in _inside(self.tables[key], "table-row"):
            cells: dict[int, Cell] = {}
            column = 0
            for cell in row:
                if _name(cell) not in ("table-cell", "covered-table-cell"):
                    continue
                repeated = max(1, _number(_attr(cell, "number-columns-repeated"), 1))
                formula = _formula(_attr(cell, "formula"))
                value = self._value(cell)
                if value or formula:
                    held = Cell(value, formula, bool(value) or bool(_attr(cell, "value-type")))
                    for at in range(column + 1, min(column + min(repeated, _REPEATED), _LAST_COLUMN) + 1):
                        cells[at] = held
                column += repeated
            repeated = max(1, _number(_attr(row, "number-rows-repeated"), 1))
            if cells:
                for at in range(number + 1, number + min(repeated, _REPEATED) + 1):
                    yield at, cells
            number += repeated

    def extras(self, key: int) -> Extras:
        found = Extras()
        number = 0
        for row in _inside(self.tables[key], "table-row"):
            column = 0
            for cell in row:
                if _name(cell) not in ("table-cell", "covered-table-cell"):
                    continue
                wide = _number(_attr(cell, "number-columns-spanned"), 1)
                high = _number(_attr(cell, "number-rows-spanned"), 1)
                if wide > 1 or high > 1:
                    found.merged.append((number + 1, column + 1, number + high, column + wide))
                found.comments += [(number + 1, column + 1, one_line(self.said(note))) for note in cell if _name(note) == "annotation"]
                found.charts += [(number + 1, column + 1, text) for frame in cell if _name(frame) == "frame" for text in self.frame(frame)]
                found.pictures += [(number + 1, picture) for picture in self.pictures(cell)]
                column += max(1, _number(_attr(cell, "number-columns-repeated"), 1))
            number += max(1, _number(_attr(row, "number-rows-repeated"), 1))
        for shapes in _children(self.tables[key]):
            if _name(shapes) == "shapes":
                found.charts += [(1, 1, text) for frame in _all(shapes, "frame") for text in self.frame(frame)]
                found.pictures += [(1, picture) for picture in self.pictures(shapes)]
        return found


def _formula(text: str) -> str:
    """``of:=SUM([.B2:.B3])`` as a spreadsheet program shows it: ``SUM(B2:B3)``."""
    text = re.sub(r"^\w+:", "", text)

    def shown(match: re.Match[str]) -> str:
        first, _colon, last = match[1].partition(":.")
        sheet, _dot, cell = first.rpartition(".")
        sheet = sheet.removeprefix("$")
        return (f"{sheet}!" if sheet else "") + cell + (f":{last}" if last else "")

    return re.sub(r"\[([^\]]+)\]", shown, text.removeprefix("="))


class _Pages(_Reader):
    form = "OpenDocument presentation"

    def __init__(self, package: _Package):
        super().__init__(package)
        self.pages = [node for node in _children(_child(self.content, "body", "presentation")) if _name(node) == "page"]
        self.count = len(self.pages)

    def slide(self, number: int) -> Slide:
        page = self.pages[number - 1]
        blocks = self._shapes(page)
        notes = _child(page, "notes")
        said = "\n".join(block.text for frame in _children(notes) if _attr(frame, "class") == "notes"
                         for box in frame if _name(box) == "text-box" for block in self.blocks(box))
        hidden = any(_attr(_child(style, "drawing-page-properties"), "visibility") == "hidden"
                     for style in self._based(_attr(page, "style-name")))
        shown = [picture for node in page if _name(node) != "notes" for picture in self.pictures(node)]
        return Slide(blocks, said, hidden, pictures=tuple(dict.fromkeys(shown)))

    def _shapes(self, element: ET.Element) -> list[Block]:
        out: list[Block] = []
        for node in element:
            name = _name(node)
            if name in ("notes", "forms") or _attr(node, "class") in ("page-number", "date-time", "footer", "header"):
                continue
            if name == "frame":
                table, box = _child(node, "table"), _child(node, "text-box")
                if table is not None:
                    out.append(Block(rows=self.rows(table)))
                elif box is not None:
                    held = self.blocks(box)
                    if _attr(node, "class") == "title" and held:
                        out.append(Block(" ".join(flat([block]) for block in held), heading=1))
                    else:
                        out += held
                else:
                    out += [Block(text) for text in self.frame(node)]
            elif name == "g":
                out += self._shapes(node)
            elif name == "annotation":
                out.append(Block(f"[comment] {self.said(node)}"))
            elif name in ("custom-shape", "rect", "ellipse", "circle", "polygon", "path", "line", "connector"):
                out += self.blocks(node)
        return out


__all__ = ["from_opendocument"]
