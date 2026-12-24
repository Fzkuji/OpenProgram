"""Writes Excel workbooks: typed cells, formulas, number formats, filters and charts."""
from __future__ import annotations

import datetime
from pathlib import Path
import re
import unicodedata

import formulas
from ooxml import CHART, CHART_TYPE, DRAWING, OFFICE, Package, chart_xml, esc

_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml"


def letters(column: int) -> str:
    out = ""
    while column:
        column, rest = divmod(column - 1, 26)
        out = chr(65 + rest) + out
    return out


def _index(name: str) -> int:
    number = 0
    for letter in name.upper():
        number = number * 26 + ord(letter) - 64
    return number


def _box(area: str) -> tuple[int, int, int, int]:
    """``(first row, first column, last row, last column)`` of ``B2:B9``."""
    match = re.fullmatch(r"\$?([A-Za-z]+)\$?(\d+)(?::\$?([A-Za-z]+)\$?(\d+))?", area)
    if not match:
        raise ValueError(f"not a range such as B2:B9: {area!r}")
    left, top, right, bottom = match.groups()
    return int(top), _index(left), int(bottom or top), _index(right or left)


def _serial(value: datetime.date) -> float:
    moment = value if isinstance(value, datetime.datetime) else datetime.datetime(value.year, value.month, value.day)
    gap = moment.replace(tzinfo=None) - datetime.datetime(1899, 12, 30)
    return gap.days + gap.seconds / 86400


class Sheet:
    def __init__(self, name: str, rows: list[list], header: bool, total: bool, formats: dict[str, str],
                 widths: dict[str, float]):
        if len(name) > 31 or not name or re.search(r"[\[\]:*?/\\]", name):
            raise ValueError(f"a sheet's name has 1 to 31 characters and none of []:*?/\\ : {name!r}")
        self.name, self.rows, self.header, self.total = name, rows, header, total
        self.formats, self.widths = formats, widths
        self.charts: list[tuple[str, str, str, dict[str, str], str, tuple[float, float], str]] = []

    def _values(self, area: str) -> list:
        top, left, bottom, right = _box(area)
        cells = [(row, column) for row in range(top, bottom + 1) for column in range(left, right + 1)]
        return [self.rows[row - 1][column - 1] if row <= len(self.rows) and column <= len(self.rows[row - 1]) else None
                for row, column in cells]

    def chart(self, kind: str, title: str, categories: str, values: dict[str, str], at: str = "H2",
              size: tuple[float, float] = (16, 9), number_format: str = "General") -> None:
        """A chart of cells of this sheet: ``chart("column", "Sales", "A2:A5", {"2026": "B2:B5"})``.

        ``at`` is its top left cell and ``size`` its width and height in centimetres.
        """
        self.charts.append((kind, title, categories, values, at, size, number_format))


class Workbook:
    """``book.sheet(name, rows)`` for each sheet, then ``book.save(path)``."""

    def __init__(self, title: str = "", author: str = "", font: str = "Calibri", color: str = "1F4E79"):
        self.title, self.author, self.font, self.color = title, author, font, color
        self.sheets: list[Sheet] = []

    def sheet(self, name: str, rows: list[list], *, header: bool = True, total: bool = False,
              formats: dict[str, str] | None = None, widths: dict[str, float] | None = None) -> Sheet:
        """``rows`` holds str, int, float, bool, date, datetime or None; a str that starts with ``=`` is a formula.

        ``header`` styles the first row, keeps it in view and adds a filter;
        ``total`` styles the last row. ``formats`` and ``widths`` go by column
        letter: ``{"B": "#,##0.00", "C": "0.0%"}``.
        """
        sheet = Sheet(name, [list(row) for row in rows], header, total, formats or {}, widths or {})
        if any(held.name.casefold() == name.casefold() for held in self.sheets):
            raise ValueError(f"two sheets are named {name!r}")
        self.sheets.append(sheet)
        return sheet

    def save(self, path: str | Path) -> str:
        if not self.sheets:
            raise ValueError("a workbook needs a sheet")
        names_of = [sheet.name for sheet in self.sheets]
        # The formulas as the file holds them; a mistake in one is named here, before a program meets it.
        self._formulas = {value: formulas.written(value[1:], names_of) for sheet in self.sheets for row in sheet.rows
                          for value in row if formulas.is_formula(value)}
        self._results = formulas.calculate({sheet.name: sheet.rows for sheet in self.sheets})
        main = "xl/workbook.xml"
        package = Package(main, f"{_TYPE}.sheet.main+xml", self.title, self.author)
        self._styles: list[tuple[str, str]] = [("", "")]
        listed = names = ""
        for number, sheet in enumerate(self.sheets, 1):
            part = f"xl/worksheets/sheet{number}.xml"
            package.add(part, self._sheet_xml(package, part, sheet, number), f"{_TYPE}.worksheet+xml")
            listed += f'<sheet name="{esc(sheet.name)}" sheetId="{number}" r:id="{package.link(main, "worksheet", part)}"/>'
            if sheet.header:
                quoted = esc("'" + sheet.name.replace("'", "''") + "'")
                names += f'<definedName name="_xlnm.Print_Titles" localSheetId="{number - 1}">{quoted}!$1:$1</definedName>'
        package.add("xl/styles.xml", self._styles_xml(), f"{_TYPE}.styles+xml")
        package.link(main, "styles", "xl/styles.xml")
        names = f"<definedNames>{names}</definedNames>" if names else ""
        # The program that opens the file calculates every formula again, also those that have no result here.
        package.add(main, f'<workbook xmlns="{_MAIN}" xmlns:r="{OFFICE}"><sheets>{listed}</sheets>{names}'
                          '<calcPr calcId="191029" fullCalcOnLoad="1"/></workbook>', f"{_TYPE}.sheet.main+xml")
        return package.save(path)

    def _style(self, look: str, form: str) -> int:
        key = (look, form)
        if key not in self._styles:
            self._styles.append(key)
        return self._styles.index(key)

    def _styles_xml(self) -> str:
        forms = list(dict.fromkeys(form for _look, form in self._styles if form))
        numbers = "".join(f'<numFmt numFmtId="{164 + n}" formatCode="{esc(form)}"/>' for n, form in enumerate(forms))
        fonts = "".join(f'<font>{bold}<sz val="11"/><color rgb="FF{color}"/><name val="{esc(self.font)}"/></font>'
                        for bold, color in (("", "000000"), ("<b/>", "FFFFFF"), ("<b/>", "000000")))
        looks = {"": (0, 0, 0, ""), "head": (1, 2, 0, '<alignment vertical="center" wrapText="1"/>'),
                 "total": (2, 0, 1, ""), "wrap": (0, 0, 0, '<alignment vertical="top" wrapText="1"/>')}
        cells = ""
        for look, form in self._styles:
            font, fill, border, align = looks[look]
            number = 164 + forms.index(form) if form else 0
            cells += (f'<xf numFmtId="{number}" fontId="{font}" fillId="{fill}" borderId="{border}" xfId="0" '
                      f'applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">{align}</xf>')
        return (f'<styleSheet xmlns="{_MAIN}">'
                + (f'<numFmts count="{len(forms)}">{numbers}</numFmts>' if forms else "")
                + f'<fonts count="3">{fonts}</fonts><fills count="3"><fill><patternFill patternType="none"/></fill>'
                '<fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid">'
                f'<fgColor rgb="FF{self.color}"/><bgColor indexed="64"/></patternFill></fill></fills>'
                '<borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border><border><left/><right/>'
                '<top style="thin"><color auto="1"/></top><bottom/><diagonal/></border></borders>'
                '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
                f'<cellXfs count="{len(self._styles)}">{cells}</cellXfs>'
                '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')

    def _cell(self, sheet: Sheet, row: int, column: int, value: object) -> str:
        look = "head" if sheet.header and row == 1 else "total" if sheet.total and row == len(sheet.rows) else ""
        form = "" if look == "head" else sheet.formats.get(letters(column), "")
        if isinstance(value, datetime.datetime):
            form = form or "yyyy-mm-dd hh:mm"
        elif isinstance(value, datetime.date):
            form = form or "yyyy-mm-dd"
        elif isinstance(value, str) and not look and not value.startswith("=") and (len(value) > 60 or "\n" in value):
            look = "wrap"
        style = self._style(look, form)
        at = f'r="{letters(column)}{row}" s="{style}"'
        if value is None or value == "":
            return f"<c {at}/>" if style else ""
        if isinstance(value, bool):
            return f'<c {at} t="b"><v>{int(value)}</v></c>'
        if isinstance(value, datetime.date):
            return f"<c {at}><v>{_serial(value)!r}</v></c>"
        if isinstance(value, (int, float)):
            if value != value or value in (float("inf"), float("-inf")):
                raise ValueError(f"{sheet.name}!{letters(column)}{row}: a cell cannot hold {value}")
            return f"<c {at}><v>{value!r}</v></c>"
        if formulas.is_formula(value):
            return self._formula(at, value, self._results.get((sheet.name, row, column)))
        text = str(value)
        if len(text) > 32767:
            raise ValueError(f"{sheet.name}!{letters(column)}{row}: a cell holds at most 32,767 characters")
        return f'<c {at} t="inlineStr"><is><t xml:space="preserve">{esc(text)}</t></is></c>'

    def _formula(self, at: str, value: str, result: object) -> str:
        kind = {bool: "b", formulas.Error: "e", str: "str"}.get(type(result), "")
        held = "" if result is None else f"<v>{esc(int(result) if kind == 'b' else result)}</v>"
        return f"<c {at}{f' t={chr(34)}{kind}{chr(34)}' if kind else ''}><f>{esc(self._formulas[value])}</f>{held}</c>"

    def _shown(self, sheet: Sheet, area: str) -> list:
        """The values of a range, with the results of its formulas; None for one that was not calculated."""
        top, left, bottom, right = _box(area)
        cells = [(row, column) for row in range(top, bottom + 1) for column in range(left, right + 1)]
        return [self._results.get((sheet.name, row, column)) if formulas.is_formula(value) else value
                for (row, column), value in zip(cells, sheet._values(area))]

    def _sheet_xml(self, package: Package, part: str, sheet: Sheet, number: int) -> str:
        wide = max((len(row) for row in sheet.rows), default=0)
        rows = "".join(f'<row r="{n}">{"".join(self._cell(sheet, n, c, value) for c, value in enumerate(row, 1))}</row>'
                       for n, row in enumerate(sheet.rows, 1))
        columns = ""
        for column in range(1, wide + 1):
            shown = [self._results.get((sheet.name, n, column), row[column - 1])
                     for n, row in enumerate(sheet.rows[:500], 1) if len(row) >= column]
            width = sheet.widths.get(letters(column)) or min(60, max([8, *(self._width(v) + 3 for v in shown)]))
            columns += f'<col min="{column}" max="{column}" width="{width}" customWidth="1"/>'
        frozen = ('<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
                  '<selection pane="bottomLeft"/>') if sheet.header and len(sheet.rows) > 1 else ""
        drawing = ""
        if sheet.charts:
            drawn = self._drawing(package, sheet, number)
            drawing = f'<drawing r:id="{package.link(part, "drawing", drawn)}"/>'
        last = len(sheet.rows) - (1 if sheet.total else 0)
        shaded = f'<autoFilter ref="A1:{letters(wide)}{last}"/>' if sheet.header and wide and last > 1 else ""
        return (f'<worksheet xmlns="{_MAIN}" xmlns:r="{OFFICE}"><sheetPr><pageSetUpPr fitToPage="1"/></sheetPr>'
                f'<dimension ref="A1:{letters(max(wide, 1))}{max(len(sheet.rows), 1)}"/>'
                f'<sheetViews><sheetView {"tabSelected=" + chr(34) + "1" + chr(34) + " " if number == 1 else ""}'
                f'workbookViewId="0">{frozen}</sheetView></sheetViews>'
                f'{f"<cols>{columns}</cols>" if columns else ""}<sheetData>{rows}</sheetData>{shaded}'
                '<pageMargins left="0.5" right="0.5" top="0.6" bottom="0.6" header="0.3" footer="0.3"/>'
                f'<pageSetup orientation="{"landscape" if wide > 6 else "portrait"}" fitToHeight="0"/>{drawing}</worksheet>')

    @staticmethod
    def _width(value: object) -> int:
        if isinstance(value, datetime.datetime):
            return 16
        if isinstance(value, float):
            return min(len(f"{value:,.2f}"), 16)
        if isinstance(value, str) and value.startswith("="):
            return 10
        lines = str("" if value is None else value).split("\n")
        return max(sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in line) for line in lines)

    def _drawing(self, package: Package, sheet: Sheet, number: int) -> str:
        part, anchors = f"xl/drawings/drawing{number}.xml", ""
        quoted = "'" + sheet.name.replace("'", "''") + "'!"
        for index, (kind, title, categories, values, at, size, form) in enumerate(sheet.charts, 1):
            def absolute(area: str) -> str:
                top, left, bottom, right = _box(area)
                return f"{quoted}${letters(left)}${top}:${letters(right)}${bottom}"

            data, refs = [], []
            for name, area in values.items():
                cells = [v if isinstance(v, (int, float)) and not isinstance(v, bool) else None for v in self._shown(sheet, area)]
                top, left, _bottom, _right = _box(area)
                data.append((name, cells))
                refs.append((f"{quoted}${letters(left)}${max(1, top - 1)}", absolute(categories), absolute(area)))
            labels = ["" if value is None else value for value in self._shown(sheet, categories)]
            chart = package.add(f"xl/charts/chart{number}_{index}.xml",
                                chart_xml(kind, title, labels, data, refs, size=1000, number_format=form), CHART_TYPE)
            row, column, _r, _c = _box(at)
            wide, high = (round(side * 360_000) for side in size)
            anchors += (f"<xdr:oneCellAnchor><xdr:from><xdr:col>{column - 1}</xdr:col><xdr:colOff>0</xdr:colOff>"
                        f"<xdr:row>{row - 1}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>"
                        f'<xdr:ext cx="{wide}" cy="{high}"/><xdr:graphicFrame macro=""><xdr:nvGraphicFramePr>'
                        f'<xdr:cNvPr id="{index + 1}" name="Chart {index}" descr="{esc(title)}"/><xdr:cNvGraphicFramePr/>'
                        '</xdr:nvGraphicFramePr><xdr:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/></xdr:xfrm><a:graphic>'
                        f'<a:graphicData uri="{CHART}"><c:chart xmlns:c="{CHART}" r:id="{package.link(part, "chart", chart)}"/>'
                        "</a:graphicData></a:graphic></xdr:graphicFrame><xdr:clientData/></xdr:oneCellAnchor>")
        space = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
        return package.add(part, f'<xdr:wsDr xmlns:xdr="{space}" xmlns:a="{DRAWING}" xmlns:r="{OFFICE}">{anchors}</xdr:wsDr>',
                           "application/vnd.openxmlformats-officedocument.drawing+xml")
