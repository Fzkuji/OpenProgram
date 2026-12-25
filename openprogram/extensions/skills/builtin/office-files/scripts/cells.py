"""Changes the cells of a workbook that exists: the other cells, the formats and the drawings stay as they are."""
from __future__ import annotations

import datetime
from html import unescape
import re

import formulas
from markup import Element, Part, decoded, fragment
from ooxml import esc
import paragraphs
from recalculate import _CELL, _FORMULA, _given, _relations

_ROW = re.compile(r"<(?P<p>(?:\w+:)?)row\b(?P<given>[^<>]*?)(?:/>|>(?P<held>.*?)</(?P=p)row>)", re.DOTALL)
_REF = re.compile(r"\$?([A-Za-z]{1,3})\$?(\d{1,7})")
_DATES = frozenset({*range(14, 23), *range(27, 37), 45, 46, 47, *range(50, 59)})
#: The names of a table's columns in a formula, such as ``Sales[[#Totals],[Region]]``.
_TABLE = r"""(?P<text>"(?:[^"]|"")*")|(?<![\w.])(?P<name>{})(?P<held>\[(?:[^\[\]']|'.|\[(?:[^\[\]']|'.)*\])*\])"""


def corner(ref: str) -> tuple[int, int]:
    """``(row, column)`` of ``B2``."""
    match = _REF.fullmatch(ref.strip())
    if match is None:
        raise ValueError(f"not a cell: {ref!r}")
    return int(match[2]), formulas.column_number(match[1])


def area(ref: str) -> tuple[int, int, int, int]:
    """``(first row, first column, last row, last column)`` of ``B2`` or ``B2:D9``."""
    first, _, last = ref.partition(":")
    top, left = corner(first)
    bottom, right = corner(last or first)
    return min(top, bottom), min(left, right), max(top, bottom), max(left, right)


def name(row: int, column: int) -> str:
    return f"{formulas.letters(column)}{row}"


class Book:
    """The parts of a workbook while its cells are changed. ``parts`` holds the result."""

    def __init__(self, parts: dict[str, bytes]):
        self.parts = dict(parts)
        links = _relations(parts, "")
        self.main = next((target for kind, target in links.values() if kind == "officeDocument"), "xl/workbook.xml")
        self.links = _relations(parts, self.main)
        self.text = decoded(parts[self.main])
        #: The part of each worksheet by its name, in the order of the workbook.
        self.sheets: dict[str, str] = {}
        for match in re.finditer(r"<(?:\w+:)?sheet\b([^<>]*?)/?>", self.text):
            kind, part = self.links.get(_given(match[1], r"\w+:id"), ("", ""))
            if kind == "worksheet":
                self.sheets[_given(match[1], "name")] = part
        self._strings: list[Element] | None = None
        self._dates: list[bool] | None = None
        #: The style a cell gets that the file does not have yet.
        self._styled = ""

    def sheet(self, wanted: str) -> str:
        """The name of a sheet as the workbook writes it."""
        for held in self.sheets:
            if held.casefold() == wanted.casefold():
                return held
        raise ValueError(f"there is no sheet {wanted!r}; the sheets are {', '.join(self.sheets)}")

    def string(self, index: int) -> Element:
        """A shared text."""
        if self._strings is None:
            part = next((target for kind, target in self.links.values() if kind == "sharedStrings"), "")
            self._strings = Part(self.parts[part]).root.children() if part in self.parts else []
        return self._strings[index]

    def dated(self, style: str) -> bool:
        """Whether a cell of that style shows its number as a date."""
        if self._dates is None:
            part = next((target for kind, target in self.links.values() if kind == "styles"), "")
            root = Part(self.parts[part]).root if part in self.parts else Element("styleSheet")
            own = {node.get("numFmtId"): re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', "", node.get("formatCode")).replace("General", "")
                   for node in root.walk() if node.local == "numFmt"}
            known = {str(number) for number in _DATES} | {number for number, code in own.items() if re.search("[dmyhs]", code, re.IGNORECASE)}
            styles = root.child("cellXfs")
            self._dates = [node.get("numFmtId") in known for node in styles.children()] if styles is not None else []
        number = int(style or 0)
        return number < len(self._dates) and self._dates[number]

    # ---- reading

    def cell(self, sheet: str, row: int, column: int) -> str:
        """What the cell says: its formula with ``=``, its text, or its number as the file has it."""
        xml = decoded(self.parts[self.sheets[self.sheet(sheet)]])
        match = re.search(rf"""<(?P<p>(?:\w+:)?)c\b(?P<given>(?=[^<>]*\sr\s*=\s*["']{name(row, column)}["'])[^<>]*?)(?:/>|>(?P<held>.*?)</(?P=p)c>)""", xml, re.DOTALL)
        return self._said(match) if match else ""

    def _said(self, match: re.Match) -> str:
        held = match["held"] or ""
        if formula := _FORMULA.search(held):
            return "=" + re.sub(r"_xl(?:fn|ws|udf)\.", "", unescape(formula["text"] or ""))
        content = self._content(match)
        if content is not None:
            return paragraphs.text(content)
        value = re.search(r"<(?:\w+:)?v>([^<]*)<", held)
        said = unescape(value[1]) if value else ""
        return {"1": "TRUE", "0": "FALSE"}.get(said, said) if _given(match["given"], "t") == "b" else said

    def _content(self, match: re.Match) -> Element | None:
        """The text of a cell with its formats, or None for a number or an empty cell."""
        kind, held = _given(match["given"], "t"), match["held"] or ""
        if kind == "s" and (value := re.search(r"<(?:\w+:)?v>\s*(\d+)\s*<", held)):
            return self.string(int(value[1])).copy()
        if kind == "inlineStr":
            return next((node for node in fragment(held) if node.local == "is"), None)
        return None

    def said(self, sheet: str, top: int, left: int, bottom: int, right: int) -> dict[tuple[int, int], str]:
        """What the cells of a range say, as :meth:`cell` gives it; an empty cell is not among them."""
        xml = decoded(self.parts[self.sheets[self.sheet(sheet)]])
        found = {}
        shared: dict[str, tuple[str, int, int]] = {}
        for match in _CELL.finditer(xml):
            ref = _given(match["given"], "r")
            if not ref:
                continue
            row, column = corner(ref)
            if formula := _FORMULA.search(match["held"] or ""):
                number, how = _given(formula["given"], "si"), _given(formula["given"], "t")
                if how == "shared" and formula["text"]:
                    shared[number] = unescape(formula["text"]), row, column
            if not (top <= row <= bottom and left <= column <= right):
                continue
            if formula and how == "shared" and not formula["text"] and number in shared:
                text, first, start = shared[number]
                found[row, column] = "=" + re.sub(r"_xl(?:fn|ws|udf)\.", "", formulas.moved(text, row - first, column - start))
            elif text := self._said(match):
                found[row, column] = text
        return found

    # ---- writing

    def change(self, sheet: str, values: dict[tuple[int, int], object]) -> None:
        """Gives the cells ``(row, column)`` of a sheet other values: a number, a text, True or False, a date, a formula with ``=``,
        an :class:`Element` that is a text with formats, or None for an empty cell."""
        title = self.sheet(sheet)
        part = self.sheets[title]
        xml = decoded(self.parts[part])
        start, end = re.search(r"<((?:\w+:)?)sheetData\b[^<>]*?(/?)>", xml), re.search(r"</(?:\w+:)?sheetData>", xml)
        if start is None:
            raise ValueError(f"the sheet {title!r} has no cells")
        self._allowed(title, xml, values)
        p = start[1]
        held = "" if start[2] else xml[start.end():end.start()]
        held = self._own_formulas(held, values)
        rows = [(int(_given(match["given"], "r") or 0), match) for match in _ROW.finditer(held)]
        if any(not number for number, _match in rows):
            raise ValueError("the rows of the sheet do not say where they are; open and save the file in Excel or LibreOffice first")
        wanted: dict[int, dict[int, object]] = {}
        for (row, column), value in values.items():
            wanted.setdefault(row, {})[column] = value
        out, waiting = [], sorted(wanted)
        for number, match in rows:
            while waiting and waiting[0] < number:
                out.append(self._row(p, waiting[0], None, wanted[waiting.pop(0)]))
            if waiting and waiting[0] == number:
                out.append(self._row(p, number, match, wanted[waiting.pop(0)]))
            else:
                out.append(match[0])
        out += [self._row(p, number, None, wanted[number]) for number in waiting]
        opened = start[0][:-2].rstrip() + ">" if start[2] else start[0]
        closed = f"</{p}sheetData>" if start[2] else xml[end.start():end.end()]
        xml = xml[:start.start()] + opened + "".join(out) + closed + xml[start.end() if start[2] else end.end():]
        self.parts[part] = _with_dimension(xml, values).encode("utf-8")
        self._without_chain()
        self._headers(title, values)

    def _allowed(self, title: str, xml: str, values: dict[tuple[int, int], object]) -> None:
        if self._styled:  # another look has no value to lose
            return
        for ref in re.findall(r"""<(?:\w+:)?mergeCell\s[^<>]*?\bref\s*=\s*["']([^"']+)["']""", xml):
            top, left, bottom, right = area(ref)
            for row, column in values:
                if top <= row <= bottom and left <= column <= right and (row, column) != (top, left):
                    raise ValueError(f"{title}!{name(row, column)} is part of the merged cells {ref}; change {name(top, left)}")
        for match in re.finditer(r"""<(?:\w+:)?f\b(?=[^<>]*\bt\s*=\s*["']array["'])[^<>]*?\bref\s*=\s*["']([^"']+)["']""", xml):
            top, left, bottom, right = area(match[1])
            for row, column in values:
                if top <= row <= bottom and left <= column <= right:
                    raise ValueError(f"{title}!{name(row, column)} belongs to the array formula of {match[1]}, which is changed only as a whole")

    def _own_formulas(self, held: str, values: dict[tuple[int, int], object]) -> str:
        """The cells with formulas of their own where the shared formula they follow is about to go."""
        masters: dict[str, tuple[str, int, int]] = {}
        for match in _CELL.finditer(held):
            formula = _FORMULA.search(match["held"] or "")
            if formula and _given(formula["given"], "t") == "shared" and formula["text"]:
                row, column = corner(_given(match["given"], "r"))
                if (row, column) in values:
                    masters[_given(formula["given"], "si")] = unescape(formula["text"]), row, column
        if not masters:
            return held

        def own(match: re.Match) -> str:
            formula = _FORMULA.search(match["held"] or "")
            if not formula or _given(formula["given"], "t") != "shared" or _given(formula["given"], "si") not in masters:
                return match[0]
            text, first, left = masters[_given(formula["given"], "si")]
            row, column = corner(_given(match["given"], "r"))
            p = match["p"]
            return match[0].replace(formula[0], f"<{p}f>{esc(formulas.moved(text, row - first, column - left))}</{p}f>", 1)

        return _CELL.sub(own, held)

    def _row(self, p: str, number: int, match: re.Match | None, wanted: dict[int, object]) -> str:
        cells: list[tuple[int, re.Match]] = []
        for cell in _CELL.finditer(match["held"] or "") if match else ():
            ref = _given(cell["given"], "r")
            cells.append((corner(ref)[1] if ref else (cells[-1][0] + 1 if cells else 1), cell))
        out, waiting = [], sorted(wanted)
        for column, cell in cells:
            while waiting and waiting[0] < column:
                first = waiting.pop(0)
                out.append(self._cell(p, number, first, None, wanted[first]))
            if waiting and waiting[0] == column:
                out.append(self._cell(p, number, waiting.pop(0), cell, wanted[column]))
            else:
                out.append(cell[0])
        out += [self._cell(p, number, column, None, wanted[column]) for column in waiting]
        given = re.sub(r"""\sspans\s*=\s*(?:"[^"]*"|'[^']*')""", "", match["given"]).rstrip() if match else f' r="{number}"'
        return f"<{p}row{given}>{''.join(out)}</{p}row>"

    def _cell(self, p: str, row: int, column: int, old: re.Match | None, value: object) -> str:
        style = _given(old["given"], "s") if old else self._styled
        look = f' s="{style}"' if style else ""
        head = f'<{p}c r="{name(row, column)}"{look}'
        if value is None or value == "":
            return f"{head}/>"
        if isinstance(value, bool):
            return f'{head} t="b"><{p}v>{int(value)}</{p}v></{p}c>'
        if isinstance(value, (datetime.date, datetime.datetime)):
            if not self.dated(style):
                raise ValueError(f"{name(row, column)} does not show its number as a date; give the date as text, such as "
                                 f"{value.isoformat()!r}, or change a cell that has a date format")
            value = formulas.serial(value)
        if isinstance(value, (int, float)):
            return f"{head}><{p}v>{value!r}</{p}v></{p}c>"
        if isinstance(value, str) and value.startswith("=") and len(value) > 1:
            return f"{head}><{p}f>{esc(formulas.written(value[1:], list(self.sheets)))}</{p}f></{p}c>"
        if isinstance(value, Element):
            content = value
        else:
            text = str(value)
            text = text[1:] if text.startswith(("'=", "'+", "'-", "'@")) else text
            content = self._content(old) if old and not _FORMULA.search(old["held"] or "") else None
            if content is None:
                content = Element(f"{p}is", "", [Element(f"{p}t")])
            paragraphs.write(content, text)
        return f'{head} t="inlineStr">{Element(f"{p}is", "", content.held).xml()}</{p}c>'

    # ---- formats

    def format(self, sheet: str, box: tuple[int, int, int, int], look: dict) -> None:
        """Another look for the cells of a range: ``bold``, ``italic``, ``underline``, ``color``, ``size``, ``font``, ``fill``,
        ``align`` and ``number``. A cell keeps everything else its style has."""
        part = next((target for kind, target in self.links.values() if kind == "styles"), "")
        if part not in self.parts:
            raise ValueError("the workbook has no styles; open and save it in Excel or LibreOffice first")
        styles = Part(self.parts[part])
        lists = {name: styles.root.child(name) for name in ("fonts", "fills", "cellXfs")}
        if any(held is None for held in lists.values()):
            raise ValueError("the workbook's styles are incomplete; open and save it in Excel or LibreOffice first")
        p = styles.root.prefix
        numbers = _format_number(styles.root, look["number"]) if "number" in look else 0
        made: dict[str, str] = {}

        def added(name: str, node: Element) -> int:
            held, xml = lists[name], node.xml()
            for index, other in enumerate(held.children()):
                if other.xml() == xml:
                    return index
            held.held.append(node)
            held.set("count", str(len(held.children())))
            return len(held.children()) - 1

        def style(old: str) -> str:
            if old not in made:
                given = lists["cellXfs"].children()
                own = given[int(old or 0)].copy() if int(old or 0) < len(given) else Element(p + "xf")
                if {"bold", "italic", "underline", "color", "size", "font"} & set(look):
                    fonts = lists["fonts"].children()
                    font = fonts[int(own.get("fontId", "0"))].copy() if fonts else Element(p + "font")
                    own.set("fontId", str(added("fonts", _font(font, look))))
                    own.set("applyFont", "1")
                if "fill" in look:
                    fill = Element(p + "fill", "", [Element(p + "patternFill", ' patternType="solid"', [
                        Element(p + "fgColor", f' rgb="FF{look["fill"].upper()}"'), Element(p + "bgColor", ' indexed="64"')])])
                    own.set("fillId", str(added("fills", fill)))
                    own.set("applyFill", "1")
                if "number" in look:
                    own.set("numFmtId", str(numbers))
                    own.set("applyNumberFormat", "1")
                if "align" in look:
                    if own.child("alignment") is None:
                        own.held.insert(0, Element(p + "alignment"))
                    own.child("alignment").set("horizontal", look["align"])
                    own.set("applyAlignment", "1")
                made[old] = str(added("cellXfs", own))
            return made[old]

        title = self.sheet(sheet)
        xml = decoded(self.parts[self.sheets[title]])
        top, left, bottom, right = box
        if (bottom - top + 1) * (right - left + 1) > 100_000:
            raise ValueError("the range has more than 100,000 cells; name the cells that are used")
        held = {}

        def cell(match: re.Match) -> str:
            ref = _given(match["given"], "r")
            row, column = corner(ref) if ref else (0, 0)
            if not (top <= row <= bottom and left <= column <= right):
                return match[0]
            held[row, column] = True
            old = _given(match["given"], "s")
            given = re.sub(r"""\ss\s*=\s*(?:"[^"]*"|'[^']*')""", "", match["given"]).rstrip()
            rest = "/>" if match["held"] is None else f">{match['held']}</{match['p']}c>"
            return f'<{match["p"]}c{given} s="{style(old)}"{rest}'

        self.parts[self.sheets[title]] = _CELL.sub(cell, xml).encode("utf-8")
        empty = {(row, column): None for row in range(top, bottom + 1) for column in range(left, right + 1) if (row, column) not in held}
        if empty:
            self._styled = style("")
            try:
                self.change(title, empty)
            finally:
                self._styled = ""
        self.parts[part] = styles.data()

    def _without_chain(self) -> None:
        """Takes away the order in which Excel calculated the formulas: a cell in it that has none makes Excel repair the file."""
        for kind, part in self.links.values():
            if kind != "calcChain" or part not in self.parts:
                continue
            del self.parts[part]
            folder, _, file = self.main.rpartition("/")
            rels = f"{folder}/_rels/{file}.rels".lstrip("/")
            self.parts[rels] = re.sub(r"""<(?:\w+:)?Relationship\b(?=[^<>]*/calcChain["'])[^<>]*/>""", "", decoded(self.parts[rels])).encode("utf-8")
            types = "[Content_Types].xml"
            self.parts[types] = re.sub(rf"""<(?:\w+:)?Override\b(?=[^<>]*["']/{re.escape(part)}["'])[^<>]*/>""", "", decoded(self.parts[types])).encode("utf-8")

    def _headers(self, title: str, values: dict[tuple[int, int], object]) -> None:
        """The columns of a table are named as its first row says, also in the formulas that use them; Excel repairs a file where they differ."""
        for kind, part in _relations(self.parts, self.sheets[title]).values():
            if kind != "table" or part not in self.parts:
                continue
            table = Part(self.parts[part])
            if table.root.get("headerRowCount", "1") == "0":
                continue
            top, left, _bottom, _right = area(table.root.get("ref"))
            columns = table.root.child("tableColumns")
            renamed: dict[str, str] = {}
            taken = [node.get("name") for node in columns.children()] if columns is not None else []
            for index, node in enumerate(columns.children() if columns is not None else []):
                if (top, left + index) not in values:
                    continue
                said = self.cell(title, top, left + index)
                if not said or said.startswith("="):
                    raise ValueError(f"{title}!{name(top, left + index)} is the name of a table's column and must be a text")
                if said.casefold() in (other.casefold() for at, other in enumerate(taken) if at != index):
                    raise ValueError(f"{title}!{name(top, left + index)}: the table has a column {said!r} already")
                renamed[node.get("name").replace("_x000a_", "\n").casefold()] = said
                taken[index] = said
                node.set("name", said.replace("\n", "_x000a_"))
            if renamed:
                self.parts[part] = table.data()
                self._rename(table.root.get("displayName") or table.root.get("name"), renamed)

    def _rename(self, table: str, renamed: dict[str, str]) -> None:
        pattern = re.compile(_TABLE.format(re.escape(table)), re.IGNORECASE)

        def column(match: re.Match) -> str:
            said = re.sub(r"'(.)", r"\1", match[1])
            new = renamed.get(said.casefold())
            return match[0] if new is None else "[" + re.sub(r"(['\[\]#@])", r"'\1", new) + "]"

        def formula(match: re.Match) -> str:
            text = unescape(match[2])
            changed = pattern.sub(lambda found: found[0] if found["text"] else found["name"] + (
                re.sub(r"\[((?:[^\[\]']|'.)*)\]", column, found["held"]) if "[" not in found["held"][1:]
                else "[" + re.sub(r"\[((?:[^\[\]']|'.)*)\]", column, found["held"][1:-1]) + "]"), text)
            return match[0] if changed == text else f"{match[1]}{esc(changed)}{match[3]}"

        holding = r"(<(?:\w+:)?(?:f|formula|formula1|formula2|definedName|calculatedColumnFormula|totalsRowFormula)\b[^<>]*>)([^<]*\[[^<]*)(</)"
        for part, data in list(self.parts.items()):
            if part == self.main or part.startswith(("xl/worksheets/sheet", "xl/tables/", "xl/charts/")) and part.endswith(".xml"):
                self.parts[part] = re.sub(holding, formula, decoded(data)).encode("utf-8")


def _with_dimension(xml: str, values: dict[tuple[int, int], object]) -> str:
    match = re.search(r"""(<(?:\w+:)?dimension\b[^<>]*?\bref\s*=\s*["'])([A-Z]+\d+(?::[A-Z]+\d+)?)(["'])""", xml)
    if match is None or not values:
        return xml
    top, left, bottom, right = area(match[2])
    rows, columns = [row for row, _column in values], [column for _row, column in values]
    first, last = name(min(top, *rows), min(left, *columns)), name(max(bottom, *rows), max(right, *columns))
    return f"{xml[:match.start(2)]}{first if first == last else f'{first}:{last}'}{xml[match.end(2):]}"


_FONT_ORDER = ("b", "i", "strike", "condense", "extend", "outline", "shadow", "u", "vertAlign", "sz", "color", "name", "family", "charset", "scheme")


def _font(font: Element, look: dict) -> Element:
    p = font.prefix
    given = {name: ("" if look[key] else None) for key, name in (("bold", "b"), ("italic", "i"), ("underline", "u")) if key in look}
    if "color" in look:
        given["color"] = f' rgb="FF{look["color"].upper()}"'
    if "size" in look:
        given["sz"] = f' val="{float(look["size"]):g}"'
    if "font" in look:
        given |= {"name": f' val="{esc(look["font"])}"', "scheme": None, "family": None, "charset": None}
    rows = [node for node in font.children() if node.local not in given]
    rows += [Element(p + name, value) for name, value in given.items() if value is not None]
    return Element(font.name, font.given, sorted(rows, key=lambda node: _FONT_ORDER.index(node.local) if node.local in _FONT_ORDER else 99))


_BUILT_IN = {"General": 0, "0": 1, "0.00": 2, "#,##0": 3, "#,##0.00": 4, "0%": 9, "0.00%": 10, "0.00E+00": 11, "@": 49}


def _format_number(styles: Element, code: str) -> int:
    """The number of a number format, which is added to the styles when it is new."""
    if code in _BUILT_IN:
        return _BUILT_IN[code]
    held = styles.child("numFmts")
    if held is None:
        held = Element(styles.prefix + "numFmts", ' count="0"')
        styles.held.insert(0, held)
    for node in held.children():
        if node.get("formatCode") == code:
            return int(node.get("numFmtId"))
    number = max([163, *(int(node.get("numFmtId", "0")) for node in held.children())]) + 1
    held.held.append(Element(styles.prefix + "numFmt", f' numFmtId="{number}" formatCode="{esc(code)}"'))
    held.set("count", str(len(held.children())))
    return number
