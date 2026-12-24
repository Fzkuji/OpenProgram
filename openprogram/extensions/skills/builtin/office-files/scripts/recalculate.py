"""Calculates the formulas of a workbook that exists already and stores their results in it.

    python recalculate.py in.xlsx out.xlsx      (prints how many formulas have a result now)

A workbook that ``ooxml.replace`` or openpyxl wrote has formulas without
results, or with results that are out of date. Every other part of the file
stays as it is. A formula with something ``formulas`` does not calculate is
left without a result, as are those that use it; the program that opens the
file calculates all of them again.
"""
from __future__ import annotations

from html import unescape
import posixpath
import re
import sys
import zipfile

import formulas
from ooxml import calculated_on_opening, esc, without_results

#: An element that may have a prefix, with its attributes and its content.
_CELL = re.compile(r"<(?P<p>(?:\w+:)?)c\b(?P<given>[^<>]*?)(?:/>|>(?P<held>.*?)</(?P=p)c>)", re.DOTALL)
_FORMULA = re.compile(r"<(?:\w+:)?f\b(?P<given>[^<>]*?)(?:/>|>(?P<text>[^<]*)</(?:\w+:)?f>)")
_VALUE = re.compile(r"<(?:\w+:)?v>([^<]*)</(?:\w+:)?v>")
_TEXT = re.compile(r"<(?:\w+:)?t\b[^<>]*>([^<]*)</(?:\w+:)?t>")
_GUIDE = re.compile(r"<((?:\w+:)?)rPh\b.*?</\1rPh>", re.DOTALL)
_CACHE = re.compile(r"(<(?P<p>(?:\w+:)?)f>(?P<ref>[^<]*)</(?P=p)f>\s*)<(?P=p)(?P<kind>num|str)Cache>(?P<held>.*?)</(?P=p)(?P=kind)Cache>", re.DOTALL)
#: A column of a table, as in ``Sales[Region]``, ``[@Region]`` or ``Sales[[#Totals],[Region]]``.
_COLUMN = re.compile(r"""(?P<text>"(?:[^"]|"")*"|'(?:[^']|'')*'!)|(?P<name>(?<![\w.\])])[^\W\d][\w.]*)?(?P<held>\[(?:[^\[\]']|'.|\[(?:[^\[\]']|'.)*\])*\])""")
#: What stands for a formula that is not calculated here, such as one that fills several cells.
_NOT_CALCULATED = "=UNKNOWN()"
_NO_CELLS: list = []


def _given(text: str, name: str) -> str:
    match = re.search(rf"""(?:^|\s){name}\s*=\s*(?:"([^"]*)"|'([^']*)')""", text)
    return unescape(match[1] or match[2] or "") if match else ""


def _said(held: str) -> str:
    return "".join(unescape(text) for text in _TEXT.findall(_GUIDE.sub("", held)))


def _relations(parts: dict[str, bytes], part: str) -> dict[str, tuple[str, str]]:
    folder, name = posixpath.split(part)
    text = parts.get(f"{folder}/_rels/{name}.rels".lstrip("/"), b"").decode("utf-8")
    return {_given(link, "Id"): (_given(link, "Type").rpartition("/")[2], posixpath.normpath(posixpath.join("/", folder, _given(link, "Target"))).lstrip("/"))
            for link in re.findall(r"<(?:\w+:)?Relationship\b([^<>]*?)/?>", text)}


class _Table:
    """A table of a worksheet: its columns and the rows of its data."""

    def __init__(self, xml: str, sheet: str):
        given = re.search(r"<(?:\w+:)?table\b([^<>]*)>", xml)[1]
        ref = re.fullmatch(r"([A-Z]+)(\d+):([A-Z]+)(\d+)", _given(given, "ref"))
        self.name, self.sheet, self.left = _given(given, "displayName") or _given(given, "name"), sheet, formulas.column_number(ref[1])
        self.head, self.total = int(ref[2]), int(ref[4])
        self.top = self.head + int(_given(given, "headerRowCount") or 1)
        self.bottom = self.total - int(_given(given, "totalsRowCount") or 0)
        self.columns = [_given(match, "name").replace("_x000a_", "\n").casefold()
                        for match in re.findall(r"<(?:\w+:)?tableColumn\b([^<>]*?)/?>", xml)]
        self.right = self.left + len(self.columns) - 1

    def cells(self, held: str, row: int) -> str:
        """The range that the text in brackets means for a formula in ``row``."""
        parts = re.findall(r"\[((?:[^\[\]']|'.)*)\]", held[1:-1]) or [held[1:-1]]
        this, areas, columns = held.startswith("[@"), [], []
        for part in [part.lstrip("@") if this else part for part in parts]:
            if part.startswith("#"):
                areas.append(part.casefold())
            elif part:
                columns.append(self.columns.index(re.sub(r"'(.)", r"\1", part).casefold()))
        first, last = (columns[0], columns[-1]) if columns else (0, len(self.columns) - 1)
        if this or "#this row" in areas:
            if not self.top <= row <= self.bottom:
                raise ValueError("this row is not in the table")
            top, bottom = row, row
        elif not areas:
            top, bottom = self.top, self.bottom
        else:
            rows = {"#headers": (self.head, self.top - 1), "#data": (self.top, self.bottom), "#all": (self.head, self.total),
                    "#totals": (self.bottom + 1, self.total)}
            top, bottom = min(rows[area][0] for area in areas), max(rows[area][1] for area in areas)
            if top > bottom:
                raise ValueError("the table has no such row")
        sheet = "'" + self.sheet.replace("'", "''") + "'!"
        return f"{sheet}${formulas.letters(self.left + first)}${top}:${formulas.letters(self.left + last)}${bottom}"


def _without_columns(formula: str, tables: list[_Table], sheet: str, row: int, column: int) -> str:
    """The formula with ranges in place of the columns of tables."""
    if "[" not in formula:
        return formula

    def cells(match: re.Match) -> str:
        if match["text"]:
            return match[0]
        name = (match["name"] or "").casefold()
        table = next(table for table in tables if (table.name.casefold() == name if name else table.sheet == sheet
                                                   and table.left <= column <= table.right and table.head <= row <= table.total))
        return table.cells(match["held"], row)

    try:
        return _COLUMN.sub(cells, formula)
    except (StopIteration, ValueError, KeyError):
        return _NOT_CALCULATED[1:]


class _Sheet:
    """The cells of a worksheet part as rows of values; a formula begins with ``=``."""

    def __init__(self, xml: str, name: str, texts: list[str], tables: list[_Table]):
        self.xml, self.name, self.tables = xml, name, tables
        start = re.search(r"<(?:\w+:)?sheetData\b[^<>]*>", xml)
        end = re.search(r"</(?:\w+:)?sheetData>", xml)
        self.start, self.end = (start.end(), end.start()) if start and end else (0, 0)
        cells: dict[int, dict[int, object]] = {}
        shared: dict[str, tuple[str, int, int]] = {}
        #: The place of every formula, in the order of the file.
        self.formulas: list[tuple[int, int]] = []
        for match in _CELL.finditer(xml, self.start, self.end):
            ref = re.fullmatch(r"([A-Z]+)(\d+)", _given(match["given"], "r"))
            if ref is None:
                raise ValueError("a cell does not say where it is")
            row, column = int(ref[2]), formulas.column_number(ref[1])
            cells.setdefault(row, {})[column] = self._value(match, row, column, texts, shared)
        self.rows: list[list] = [_NO_CELLS] * max(cells, default=0)
        for row, held in cells.items():
            line: list = [None] * max(held)
            for column, value in held.items():
                line[column - 1] = value
            self.rows[row - 1] = line

    def _value(self, match: re.Match, row: int, column: int, texts: list[str], shared: dict) -> object:
        held, kind = match["held"] or "", _given(match["given"], "t")
        if formula := _FORMULA.search(held):
            self.formulas.append((row, column))
            how, number = _given(formula["given"], "t"), _given(formula["given"], "si")
            text = re.sub(r"_xl(?:fn|ws|udf)\.", "", unescape(formula["text"] or ""))
            if how == "shared" and text:
                shared[number] = text, row, column
            elif how == "shared" and number in shared:
                text, first, left = shared[number]
                text = formulas.moved(text, row - first, column - left)
            text = _without_columns(text, self.tables, self.name, row, column)
            return "=" + text if text and how in ("", "normal", "shared") else _NOT_CALCULATED
        if kind == "inlineStr":
            return formulas.Said(_said(held))
        value = _VALUE.search(held)
        if value is None:
            return None
        text = unescape(value[1])
        if kind == "s":
            return formulas.Said(texts[int(text)])
        if kind in ("", "n"):
            number = float(text)
            return int(number) if number == int(number) and abs(number) < 1e15 else number
        return text == "1" if kind == "b" else formulas.Error(text) if kind == "e" else formulas.Said(text)

    def filled(self, results: dict[tuple[int, int], object]) -> str:
        """The part with the results in place of those it had."""
        place = iter(self.formulas)

        def cell(match: re.Match) -> str:
            if not _FORMULA.search(match["held"] or ""):
                return match[0]
            result = results.get(next(place))
            kind = {bool: "b", formulas.Error: "e", str: "str", formulas.Said: "str"}.get(type(result), "")
            given = re.sub(r"""\st\s*=\s*(?:"[^"]*"|'[^']*')""", "", match["given"]).rstrip()
            value = "" if result is None else f"<{match['p']}v>{esc(int(result) if kind == 'b' else result)}</{match['p']}v>"
            held = _FORMULA.sub(lambda found: found[0] + value, _VALUE.sub("", match["held"]), count=1)
            return f"<{match['p']}c{given}{f' t={chr(34)}{kind}{chr(34)}' if kind else ''}>{held}</{match['p']}c>"

        return self.xml[:self.start] + _CELL.sub(cell, self.xml[self.start:self.end]) + self.xml[self.end:]


def filled(parts: dict[str, bytes]) -> tuple[dict[str, bytes], int, int]:
    """``(changed parts, formulas with a result, all formulas)`` of a workbook's parts."""
    main = next((target for kind, target in _relations(parts, "").values() if kind == "officeDocument"), "xl/workbook.xml")
    book = parts[main].decode("utf-8")
    links = _relations(parts, main)
    changed = {main: calculated_on_opening(book).encode("utf-8")}
    names: list[str] = []
    places: dict[str, str] = {}
    for match in re.finditer(r"<(?:\w+:)?sheet\b([^<>]*?)/?>", book):
        name = _given(match[1], "name")
        names.append(name)
        kind, part = links.get(_given(match[1], r"\w+:id"), ("", ""))
        if kind == "worksheet" and part in parts:
            places[name] = part
    plain = {part: without_results(parts[part].decode("utf-8")) for part in places.values()}
    texts = [_said(item[1]) for part in (target for kind, target in links.values() if kind == "sharedStrings")
             for item in re.findall(r"<((?:\w+:)?)si>(.*?)</\1si>", parts[part].decode("utf-8"), re.DOTALL)]
    try:
        # Dates that count from 1904 have other numbers than the functions here give.
        if re.search(r"""\bdate1904\s*=\s*["'](?:1|true)["']""", book):
            raise ValueError("dates from 1904")
        tables = [_Table(parts[held].decode("utf-8"), name) for name, part in places.items()
                  for kind, held in _relations(parts, part).values() if kind == "table"]
        sheets = {name: _Sheet(plain[part], name, texts, tables) for name, part in places.items()}
    except (ValueError, IndexError, KeyError, TypeError):
        count = sum(len(_FORMULA.findall(xml)) for xml in plain.values())
        return {**changed, **{part: xml.encode("utf-8") for part, xml in plain.items()}}, 0, count
    defined = {}
    for match in re.finditer(r"<(?:\w+:)?definedName\b([^<>]*?)>([^<]*)</(?:\w+:)?definedName>", book):
        own = _given(match[1], "localSheetId")
        if not own or int(own) < len(names):
            defined[names[int(own)].casefold() if own else "", _given(match[1], "name").casefold()] = unescape(match[2])
    grid = {name: sheet.rows for name, sheet in sheets.items()}
    results = formulas.calculate(grid, defined)
    for name, sheet in sheets.items():
        own = {(row, column): value for (held, row, column), value in results.items() if held == name}
        changed[places[name]] = sheet.filled(own).encode("utf-8")
    for part, data in parts.items():
        if re.fullmatch(r"xl/charts/chart[^/]*\.xml", part):
            changed[part] = _CACHE.sub(lambda match: _cached(match, grid, results), data.decode("utf-8")).encode("utf-8")
    return changed, len(results), sum(len(sheet.formulas) for sheet in sheets.values())


def _cached(match: re.Match, grid: dict[str, list[list]], results: dict) -> str:
    """A chart's reference with the values its cells have now, or without any when one was not calculated."""
    values = formulas.shown(unescape(match["ref"]), grid, results)
    if values is None:
        return match[1]
    p = match["p"]
    form = re.match(r"\s*<(?:\w+:)?formatCode>[^<]*</(?:\w+:)?formatCode>", match["held"])
    points = "".join(f'<{p}pt idx="{index}"><{p}v>{esc(value)}</{p}v></{p}pt>' for index, value in enumerate(values)
                     if value is not None and (match["kind"] == "str" or isinstance(value, (int, float))))
    return (f'{match[1]}<{p}{match["kind"]}Cache>{form[0].strip() if form else ""}<{p}ptCount val="{len(values)}"/>{points}'
            f'</{p}{match["kind"]}Cache>')


def workbook(source, target) -> tuple[int, int]:
    """Copies ``source`` to ``target`` with calculated results; ``(formulas with a result, all formulas)``."""
    with zipfile.ZipFile(source) as old:
        held = {info.filename: old.read(info) for info in old.infolist()}
        changed, done, count = filled(held)
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as new:
            for info in old.infolist():
                new.writestr(info, changed.get(info.filename, held[info.filename]), zipfile.ZIP_DEFLATED)
    return done, count


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] == sys.argv[2]:
        print(__doc__)
        sys.exit(2)
    print("%d of %d formulas have a result" % workbook(*sys.argv[1:]))
