"""Writes 16:9 PowerPoint decks with real layouts, placeholders, tables, editable charts and speaker notes."""
from __future__ import annotations

from io import BytesIO
from pathlib import Path
import re
import unicodedata

from excel import Workbook, letters
from ooxml import CHART, CHART_TYPE, DRAWING, EMU_PER_CM, OFFICE, Package, chart_xml, esc

_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_TYPE = "application/vnd.openxmlformats-officedocument.presentationml"
_NAMES = f'xmlns:p="{_P}" xmlns:a="{DRAWING}" xmlns:r="{OFFICE}"'
_CM = EMU_PER_CM
WIDE, HIGH = 12_192_000, 6_858_000
_LEFT, _WIDTH = round(1.6 * _CM), WIDE - round(3.2 * _CM)
_TOP, _HEIGHT = round(3.7 * _CM), round(13.4 * _CM)
#: The heading above a column.
_HEAD = round(1.3 * _CM)
_BLANK = ('<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/>'
          '<a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>')
_COLORS = ('<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" '
           'accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>')
_LAYOUTS = {"cover": "Title Slide", "section": "Section Header", "content": "Title and Content", "title": "Title Only",
            "columns2": "Two Columns", "columns3": "Three Columns", "columns4": "Four Columns"}


def _box(x: int, y: int, wide: int, high: int, tag: str = "a") -> str:
    return f'<{tag}:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{wide}" cy="{high}"/></{tag}:xfrm>'


def _columns(count: int) -> list[tuple[int, int]]:
    """``(left edge, width)`` of each column."""
    gap = round(0.9 * _CM)
    wide = (_WIDTH - gap * (count - 1)) // count
    return [(_LEFT + index * (wide + gap), wide) for index in range(count)]


def _lines(text: str, points: float, wide: int) -> int:
    """How many lines a text takes in a width, with an average letter of half its size."""
    units = sum(1 if unicodedata.east_asian_width(char) in "WF" else 0.52 for char in text)
    return max(1, -(-int(units * points * 12_700) // max(1, wide - 200_000)))


def _fitting(texts: list[str], wide: int, high: int, most: float, least: float = 12) -> float:
    """The largest size in points at which the texts fit a box."""
    points = most
    while points > least and sum(_lines(text, points, wide) for text in texts) * points * 1.2 * 12_700 \
            + len(texts) * 0.45 * points * 12_700 > high:
        points -= 1
    return points


class Deck:
    """One method per kind of slide; each takes ``notes=`` for the speaker notes. Then ``save``.

    A slide's title states its message in a sentence. Texts take ``**bold**``.
    """

    def __init__(self, title: str = "", author: str = "", *, font: str = "Calibri",
                 east_asian_font: str = "Microsoft YaHei", color: str = "1F4E79", accent: str = "E07A1F", footer: str = ""):
        self.font, self.asian, self.color, self.accent, self.footer = font, east_asian_font, color, accent, footer
        self.main = "ppt/presentation.xml"
        self.package = Package(self.main, f"{_TYPE}.presentation.main+xml", title, author)
        self.slides: list[tuple[str, list[str], str]] = []
        self._shapes: list[str] = []
        self._charts = 0

    # ---- pieces of a slide

    @property
    def _part(self) -> str:
        return f"ppt/slides/slide{len(self.slides) + 1}.xml"

    def _id(self) -> int:
        return len(self._shapes) + 2

    def _runs(self, text: str, look: str = "", inner: str = "") -> str:
        out = ""
        for number, piece in enumerate(re.split(r"\*\*(.+?)\*\*", str(text))):
            if piece:
                bold = ' b="1"' if number % 2 else ""
                out += f'<a:r><a:rPr lang="en-US"{look}{bold}>{inner}</a:rPr><a:t>{esc(piece)}</a:t></a:r>'
        return out

    def _placeholder(self, kind: str, index: int, paragraphs: str, box: str = "") -> None:
        number = self._id()
        place = f'type="{kind}"' if kind else ""
        place += f' idx="{index}"' if index else ""
        name = {"title": "Title", "ctrTitle": "Title", "subTitle": "Subtitle"}.get(kind, "Content")
        self._shapes.append(f'<p:sp><p:nvSpPr><p:cNvPr id="{number}" name="{name} {number}"/><p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr>'
                            f'<p:nvPr><p:ph {place}/></p:nvPr></p:nvSpPr><p:spPr>{box}</p:spPr><p:txBody><a:bodyPr/><a:lstStyle/>'
                            f'{paragraphs}</p:txBody></p:sp>')

    def _title(self, text: str) -> None:
        self._placeholder("title", 0, f"<a:p>{self._runs(text)}</a:p>")

    def _text(self, x: int, y: int, wide: int, high: int, text: str, points: float, *, color: str = "404040",
              align: str = "l", bold: bool = False, anchor: str = "t") -> None:
        number = self._id()
        look = f' sz="{round(points * 100)}"' + (' b="1"' if bold else "")
        paragraphs = "".join(f'<a:p><a:pPr algn="{align}"/>{self._runs(line, look, _fill(color))}</a:p>' for line in text.split("\n"))
        self._shapes.append(f'<p:sp><p:nvSpPr><p:cNvPr id="{number}" name="Text {number}"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
                            f'<p:spPr>{_box(x, y, wide, high)}<a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:noFill/></p:spPr>'
                            f'<p:txBody><a:bodyPr wrap="square" lIns="0" rIns="0" anchor="{anchor}"/><a:lstStyle/>{paragraphs}</p:txBody></p:sp>')

    def _items(self, items: list, wide: int, high: int, most: float = 24) -> str:
        pairs = [item if isinstance(item, tuple) else (item, 0) for item in items]
        points = _fitting([text for text, _level in pairs], wide, high, most)
        return "".join(f'<a:p><a:pPr lvl="{level}"/>{self._runs(text, f" sz={chr(34)}{round((points - 2 * level) * 100)}{chr(34)}")}</a:p>'
                       for text, level in pairs)

    def _picture(self, path: str | Path, x: int, y: int, wide: int, high: int, alt: str) -> None:
        """A picture in the middle of a box, as large as fits."""
        part, ratio = self.package.image(path, "ppt")
        across, down = (wide, round(wide * ratio)) if wide * ratio <= high else (round(high / ratio), high)
        number, link = self._id(), self.package.link(self._part, "image", part)
        self._shapes.append(f'<p:pic><p:nvPicPr><p:cNvPr id="{number}" name="Picture {number}" descr="{esc(alt)}"/><p:cNvPicPr>'
                            f'<a:picLocks noChangeAspect="1"/></p:cNvPicPr><p:nvPr/></p:nvPicPr><p:blipFill><a:blip r:embed="{link}"/>'
                            f'<a:stretch><a:fillRect/></a:stretch></p:blipFill><p:spPr>'
                            f'{_box(x + (wide - across) // 2, y + (high - down) // 2, across, down)}'
                            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic>')

    def _frame(self, x: int, y: int, wide: int, high: int, name: str, content: str) -> None:
        number = self._id()
        self._shapes.append(f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{number}" name="{esc(name)} {number}"/><p:cNvGraphicFramePr/>'
                            f'<p:nvPr/></p:nvGraphicFramePr>{_box(x, y, wide, high, "p")}<a:graphic>{content}</a:graphic></p:graphicFrame>')

    def _finish(self, layout: str, notes: str) -> None:
        self.slides.append((layout, self._shapes, notes))
        self._shapes = []

    # ---- slides

    def cover(self, title: str, subtitle: str = "", *, notes: str = "") -> None:
        self._placeholder("ctrTitle", 0, f"<a:p>{self._runs(title)}</a:p>")
        if subtitle:
            self._placeholder("subTitle", 1, "".join(f"<a:p>{self._runs(line)}</a:p>" for line in subtitle.split("\n")))
        self._finish("cover", notes)

    def section(self, title: str, *, notes: str = "") -> None:
        self._title(title)
        self._finish("section", notes)

    def bullets(self, title: str, items: list, *, image: str | Path | None = None, alt: str = "", notes: str = "") -> None:
        """``items`` holds texts or ``(text, level)`` with level 0 to 2; an image stands to their right."""
        self._title(title)
        wide = _WIDTH if image is None else round(_WIDTH * 0.52)
        self._placeholder("", 1, self._items(items, wide, _HEIGHT), "" if image is None else _box(_LEFT, _TOP, wide, _HEIGHT))
        if image is not None:
            self._picture(image, _LEFT + round(_WIDTH * 0.55), _TOP, round(_WIDTH * 0.45), _HEIGHT, alt)
        self._finish("content", notes)

    def columns(self, title: str, columns: list[tuple[str, list]], *, notes: str = "") -> None:
        """Two to four columns, each a heading and its items."""
        if not 2 <= len(columns) <= 4:
            raise ValueError("a slide has two to four columns")
        self._title(title)
        places = _columns(len(columns))
        points = min(_fitting([str(item[0] if isinstance(item, tuple) else item) for item in items], places[0][1], _HEIGHT - _HEAD, 20)
                     for _heading, items in columns)
        for index, ((heading, items), (x, wide)) in enumerate(zip(columns, places), 1):
            self._text(x, _TOP, wide, _HEAD, heading, 20, color=self.color, bold=True)
            self._placeholder("", index, self._items(items, wide, _HEIGHT, points))
        self._finish(f"columns{len(columns)}", notes)

    def figures(self, title: str, figures: list[tuple[str, str]], *, notes: str = "") -> None:
        """Two to four large numbers, each with a line that says what it is."""
        self._title(title)
        wide = _WIDTH // len(figures)
        for index, (number, label) in enumerate(figures):
            x = _LEFT + index * wide
            points = _fitting([number], wide, round(3 * _CM), 60, 28)
            self._text(x, _TOP + round(2.5 * _CM), wide - 200_000, round(3 * _CM), number, points, color=self.accent, bold=True, anchor="b")
            self._text(x, _TOP + round(5.7 * _CM), wide - 200_000, round(4 * _CM), label, 18)
        self._finish("title", notes)

    def table(self, title: str, rows: list[list], *, widths: list[float] | None = None, notes: str = "") -> None:
        """The first row is the header. More than about 12 rows belong on several slides or in a workbook."""
        self._title(title)
        count = max(len(row) for row in rows)
        texts = [["" if value is None else str(value) for value in row] + [""] * (count - len(row)) for row in rows]
        widths = widths or [min(40, max(5, *(len(row[column]) for row in texts))) for column in range(count)]
        wide = [round(_WIDTH * width / sum(widths)) for width in widths]
        points = 18.0

        def height(size: float) -> list[int]:
            return [round(max(_lines(text, size, wide[n]) for n, text in enumerate(row)) * size * 1.2 * 12_700 + 0.35 * _CM)
                    for row in texts]

        while points > 10 and sum(height(points)) > _HEIGHT:
            points -= 1
        grid = "".join(f'<a:gridCol w="{width}"/>' for width in wide)
        number = re.compile(r"[-+−(]?[$€£¥]?\s?\d[\d,. ]*\s?[%)]?")
        right = [all(number.fullmatch(row[n].strip()) for row in texts[1:] if row[n].strip()) and len(texts) > 1 for n in range(count)]
        body = ""
        for index, (row, high) in enumerate(zip(texts, height(points))):
            head = index == 0
            body += f'<a:tr h="{high}">'
            for column, text in enumerate(row):
                runs = self._runs(text, f' sz="{round(points * 100)}"' + (' b="1"' if head else ""), _fill("FFFFFF" if head else "262626"))
                line = f'<a:lnB w="9525">{_fill("BFBFBF")}</a:lnB>'
                none = "".join(f'<a:{side} w="0"><a:noFill/></a:{side}>' for side in ("lnL", "lnR", "lnT"))
                body += (f'<a:tc><a:txBody><a:bodyPr/><a:lstStyle/><a:p><a:pPr algn="{"r" if right[column] else "l"}"/>{runs}</a:p></a:txBody>'
                         f'<a:tcPr anchor="ctr">{none}{line}{_fill(self.color) if head else "<a:noFill/>"}</a:tcPr></a:tc>')
            body += "</a:tr>"
        self._frame(_LEFT, _TOP, _WIDTH, sum(height(points)), "Table",
                    '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table"><a:tbl><a:tblPr firstRow="1"/>'
                    f"<a:tblGrid>{grid}</a:tblGrid>{body}</a:tbl></a:graphicData>")
        self._finish("title", notes)

    def chart(self, title: str, kind: str, categories: list, series: dict[str, list[float]], *, takeaway: str = "",
              number_format: str = "General", notes: str = "") -> None:
        """A chart with its data in an embedded workbook. ``kind`` is column, bar, line, area or pie."""
        for name, values in series.items():
            if len(values) != len(categories):
                raise ValueError(f"{name}: {len(values)} values for {len(categories)} categories")
        self._title(title)
        self._charts += 1
        labels = [str(category) for category in categories]
        rows = [["", *series], *([label, *(values[n] for values in series.values())] for n, label in enumerate(labels))]
        book, held = Workbook(), BytesIO()
        book.sheet("Data", rows)
        data = f"ppt/embeddings/chart{self._charts}.xlsx"
        book.save(held)
        self.package.parts[data] = held.getvalue()
        part = f"ppt/charts/chart{self._charts}.xml"
        last = len(labels) + 1
        refs = [(f"Data!${letters(n)}$1", f"Data!$A$2:$A${last}", f"Data!${letters(n)}$2:${letters(n)}${last}")
                for n in range(2, len(series) + 2)]
        self.package.add(part, chart_xml(kind, "", labels, list(series.items()), refs, size=1400, number_format=number_format, font=self.font,
                                         workbook=self.package.link(part, "package", data)), CHART_TYPE)
        high = _HEIGHT - (round(1.6 * _CM) if takeaway else 0)
        self._frame(_LEFT, _TOP, _WIDTH, high, "Chart", f'<a:graphicData uri="{CHART}"><c:chart xmlns:c="{CHART}" '
                    f'r:id="{self.package.link(self._part, "chart", part)}"/></a:graphicData>')
        if takeaway:
            self._text(_LEFT, _TOP + high + round(0.2 * _CM), _WIDTH, round(1.4 * _CM), takeaway, 18, color=self.color, bold=True, anchor="ctr")
        self._finish("title", notes)

    def picture(self, title: str, path: str | Path, *, caption: str = "", alt: str = "", notes: str = "") -> None:
        self._title(title)
        high = _HEIGHT - (round(1.2 * _CM) if caption else 0)
        self._picture(path, _LEFT, _TOP, _WIDTH, high, alt or caption)
        if caption:
            self._text(_LEFT, _TOP + high + round(0.2 * _CM), _WIDTH, _CM, caption, 14, color="595959", align="ctr")
        self._finish("title", notes)

    # ---- the file

    def save(self, path: str | Path) -> str:
        if not self.slides:
            raise ValueError("a deck needs a slide")
        package, master = self.package, "ppt/slideMasters/slideMaster1.xml"
        package.links.pop(self.main, None)
        master_id = package.link(self.main, "slideMaster", master)
        for number, kind in enumerate(_LAYOUTS, 1):
            part = package.add(f"ppt/slideLayouts/slideLayout{number}.xml", self._layout(kind), f"{_TYPE}.slideLayout+xml")
            package.link(master, "slideLayout", part)
            package.link(part, "slideMaster", master)
        package.link(master, "theme", package.add("ppt/theme/theme1.xml", self._theme(), "application/vnd.openxmlformats-officedocument.theme+xml"))
        package.add(master, self._master(), f"{_TYPE}.slideMaster+xml")
        listed, noted = "", any(notes for _layout, _shapes, notes in self.slides)
        for number, (layout, shapes, notes) in enumerate(self.slides, 1):
            part = f"ppt/slides/slide{number}.xml"
            package.link(part, "slideLayout", f"ppt/slideLayouts/slideLayout{list(_LAYOUTS).index(layout) + 1}.xml")
            footer = ""
            if layout not in ("cover", "section"):
                last = len(shapes) + 2
                footer = (f'<p:sp><p:nvSpPr><p:cNvPr id="{last}" name="Slide Number"/><p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr><p:nvPr>'
                          '<p:ph type="sldNum" sz="quarter" idx="12"/></p:nvPr></p:nvSpPr><p:spPr/><p:txBody><a:bodyPr/><a:lstStyle/><a:p>'
                          f'<a:fld id="{{B6F15528-21DE-4FAA-801E-634DDDAF4B2B}}" type="slidenum"><a:rPr lang="en-US"/><a:t>{number}</a:t></a:fld>'
                          '</a:p></p:txBody></p:sp>')
                if self.footer:
                    footer += (f'<p:sp><p:nvSpPr><p:cNvPr id="{last + 1}" name="Footer"/><p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr><p:nvPr>'
                               '<p:ph type="ftr" sz="quarter" idx="11"/></p:nvPr></p:nvSpPr><p:spPr/><p:txBody><a:bodyPr/><a:lstStyle/>'
                               f'<a:p>{self._runs(self.footer)}</a:p></p:txBody></p:sp>')
            package.add(part, f'<p:sld {_NAMES}><p:cSld><p:spTree>{_BLANK}{"".join(shapes)}{footer}</p:spTree></p:cSld><p:clrMapOvr>'
                              "<a:masterClrMapping/></p:clrMapOvr></p:sld>", f"{_TYPE}.slide+xml")
            listed += f'<p:sldId id="{255 + number}" r:id="{package.link(self.main, "slide", part)}"/>'
            if notes:
                page = package.add(f"ppt/notesSlides/notesSlide{number}.xml", self._notes(notes), f"{_TYPE}.notesSlide+xml")
                package.link(part, "notesSlide", page)
                package.link(page, "slide", part)
                package.link(page, "notesMaster", "ppt/notesMasters/notesMaster1.xml")
        notes_list = ""
        if noted:
            held = package.add("ppt/notesMasters/notesMaster1.xml", f'<p:notesMaster {_NAMES}><p:cSld><p:bg><p:bgRef idx="1001"><a:schemeClr val="bg1"/>'
                               f'</p:bgRef></p:bg><p:spTree>{_BLANK}{_NOTES_SHAPES}</p:spTree></p:cSld>{_COLORS}</p:notesMaster>', f"{_TYPE}.notesMaster+xml")
            package.link(held, "theme", package.add("ppt/theme/theme2.xml", self._theme(), "application/vnd.openxmlformats-officedocument.theme+xml"))
            notes_list = f'<p:notesMasterIdLst><p:notesMasterId r:id="{package.link(self.main, "notesMaster", held)}"/></p:notesMasterIdLst>'
        package.add(self.main, f'<p:presentation {_NAMES} saveSubsetFonts="1"><p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="{master_id}"/>'
                               f'</p:sldMasterIdLst>{notes_list}<p:sldIdLst>{listed}</p:sldIdLst><p:sldSz cx="{WIDE}" cy="{HIGH}"/>'
                               '<p:notesSz cx="6858000" cy="9144000"/></p:presentation>', f"{_TYPE}.presentation.main+xml")
        return package.save(path)

    def _notes(self, text: str) -> str:
        paragraphs = "".join(f"<a:p>{self._runs(line)}</a:p>" for line in text.split("\n"))
        return (f'<p:notes {_NAMES}><p:cSld><p:spTree>{_BLANK}{_NOTES_IMAGE}<p:sp><p:nvSpPr><p:cNvPr id="3" name="Notes"/><p:cNvSpPr>'
                '<a:spLocks noGrp="1"/></p:cNvSpPr><p:nvPr><p:ph type="body" idx="1"/></p:nvPr></p:nvSpPr><p:spPr/><p:txBody><a:bodyPr/>'
                f'<a:lstStyle/>{paragraphs}</p:txBody></p:sp></p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:notes>')

    def _holder(self, number: int, name: str, place: str, box: str, look: str = "", anchor: str = "t") -> str:
        """A placeholder of the master or a layout."""
        return (f'<p:sp><p:nvSpPr><p:cNvPr id="{number}" name="{name}"/><p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr><p:nvPr><p:ph {place}/>'
                f'</p:nvPr></p:nvSpPr><p:spPr>{box}<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr><p:txBody>'
                f'<a:bodyPr lIns="0" rIns="0" anchor="{anchor}"><a:normAutofit/></a:bodyPr><a:lstStyle>{look}</a:lstStyle><a:p><a:r>'
                f'<a:rPr lang="en-US"/><a:t>{name}</a:t></a:r></a:p></p:txBody></p:sp>')

    def _footers(self) -> str:
        y, high = HIGH - round(1.3 * _CM), round(0.8 * _CM)

        def look(side: str) -> str:
            return f'<a:lvl1pPr algn="{side}"><a:defRPr sz="1100">{_fill("7F7F7F")}</a:defRPr></a:lvl1pPr>'

        return (self._holder(20, "Footer", 'type="ftr" sz="quarter" idx="11"', _box(_LEFT, y, _WIDTH - 2 * _CM, high), look("l"), "ctr")
                + self._holder(21, "Slide Number", 'type="sldNum" sz="quarter" idx="12"', _box(_LEFT + _WIDTH - 2 * _CM, y, 2 * _CM, high), look("r"), "ctr"))

    def _master(self) -> str:
        title = self._holder(2, "Title", 'type="title"', _box(_LEFT, round(0.9 * _CM), _WIDTH, round(2.4 * _CM)), anchor="ctr")
        body = self._holder(3, "Content", 'type="body" idx="1"', _box(_LEFT, _TOP, _WIDTH, _HEIGHT))
        levels = ""
        for number, (mark, size, space) in enumerate((("•", 2400, 900), ("–", 2000, 500), ("•", 1800, 300)), 1):
            levels += (f'<a:lvl{number}pPr marL="{number * 285_750}" indent="-285750" algn="l"><a:lnSpc><a:spcPct val="100000"/></a:lnSpc>'
                       f'<a:spcBef><a:spcPts val="{space}"/></a:spcBef><a:buClr><a:schemeClr val="accent1"/></a:buClr><a:buFont typeface="Arial"/>'
                       f'<a:buChar char="{mark}"/><a:defRPr sz="{size}"><a:solidFill><a:schemeClr val="tx1"/></a:solidFill>{_THEME_FONTS}</a:defRPr></a:lvl{number}pPr>')
        layouts = "".join(f'<p:sldLayoutId id="{2147483649 + n}" r:id="rId{n + 1}"/>' for n in range(len(_LAYOUTS)))
        heading = _THEME_FONTS.replace("+mn", "+mj")
        return (f'<p:sldMaster {_NAMES}><p:cSld><p:bg><p:bgPr><a:solidFill><a:schemeClr val="bg1"/></a:solidFill><a:effectLst/></p:bgPr></p:bg>'
                f'<p:spTree>{_BLANK}{title}{body}{self._footers()}</p:spTree></p:cSld>{_COLORS}<p:sldLayoutIdLst>{layouts}</p:sldLayoutIdLst>'
                '<p:txStyles><p:titleStyle><a:lvl1pPr algn="l"><a:lnSpc><a:spcPct val="95000"/></a:lnSpc><a:defRPr sz="3000" b="1">'
                f'<a:solidFill><a:schemeClr val="tx2"/></a:solidFill>{heading}</a:defRPr></a:lvl1pPr></p:titleStyle><p:bodyStyle>{levels}</p:bodyStyle>'
                f'<p:otherStyle><a:lvl1pPr><a:defRPr sz="1800">{_THEME_FONTS}</a:defRPr></a:lvl1pPr></p:otherStyle></p:txStyles></p:sldMaster>')

    def _layout(self, kind: str) -> str:
        back, shapes = "", ""
        wide = _WIDTH - round(2 * _CM)
        white = _fill("FFFFFF")
        if kind in ("cover", "section"):
            back = '<p:bg><p:bgPr><a:solidFill><a:schemeClr val="tx2"/></a:solidFill><a:effectLst/></p:bgPr></p:bg>'
        if kind == "cover":
            shapes = self._holder(2, "Title", 'type="ctrTitle"', _box(_LEFT, round(4.2 * _CM), wide, round(5.2 * _CM)),
                                  f'<a:lvl1pPr algn="l"><a:defRPr sz="4800" b="1">{white}</a:defRPr></a:lvl1pPr>', "b")
            shapes += self._holder(3, "Subtitle", 'type="subTitle" idx="1"', _box(_LEFT, round(9.9 * _CM), wide, round(3.5 * _CM)),
                                   f'<a:lvl1pPr marL="0" indent="0" algn="l"><a:buNone/><a:defRPr sz="2200">{white}</a:defRPr></a:lvl1pPr>')
        elif kind == "section":
            shapes = self._holder(2, "Title", 'type="title"', _box(_LEFT, round(5 * _CM), wide, round(8 * _CM)),
                                  f'<a:lvl1pPr algn="l"><a:defRPr sz="4000" b="1">{white}</a:defRPr></a:lvl1pPr>', "ctr")
        else:
            shapes = self._holder(2, "Title", 'type="title"', _box(_LEFT, round(0.9 * _CM), _WIDTH, round(2.4 * _CM)), anchor="ctr")
            if kind == "content":
                shapes += self._holder(3, "Content", 'idx="1"', _box(_LEFT, _TOP, _WIDTH, _HEIGHT))
            if kind.startswith("columns"):
                for index, (x, across) in enumerate(_columns(int(kind[-1])), 1):
                    shapes += self._holder(2 + index, "Content", f'idx="{index}"', _box(x, _TOP + _HEAD, across, _HEIGHT - _HEAD))
            shapes += self._footers()
        named = {"cover": ' type="title"', "section": ' type="secHead"', "content": ' type="obj"', "title": ' type="titleOnly"'}.get(kind, "")
        return (f'<p:sldLayout {_NAMES}{named} preserve="1"><p:cSld name="{_LAYOUTS[kind]}">{back}<p:spTree>{_BLANK}{shapes}</p:spTree></p:cSld>'
                "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sldLayout>")

    def _theme(self) -> str:
        colors = {"dk1": "262626", "lt1": "FFFFFF", "dk2": self.color, "lt2": "F2F2F2", "accent1": self.accent, "accent2": "0072B2",
                  "accent3": "009E73", "accent4": "E69F00", "accent5": "56B4E9", "accent6": "CC79A7", "hlink": "0563C1", "folHlink": "954F72"}
        scheme = "".join(f'<a:{name}><a:srgbClr val="{value}"/></a:{name}>' for name, value in colors.items())
        faces = f'<a:latin typeface="{esc(self.font)}"/><a:ea typeface="{esc(self.asian)}"/><a:cs typeface=""/>'
        flat = '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        lines = "".join(f'<a:ln w="{width}">{flat}</a:ln>' for width in (6350, 12700, 19050))
        effects = "<a:effectStyle><a:effectLst/></a:effectStyle>" * 3
        return (f'<a:theme xmlns:a="{DRAWING}" name="Report"><a:themeElements><a:clrScheme name="Report">{scheme}</a:clrScheme><a:fontScheme name="Report">'
                f'<a:majorFont>{faces}</a:majorFont><a:minorFont>{faces}</a:minorFont></a:fontScheme><a:fmtScheme name="Report"><a:fillStyleLst>{flat * 3}'
                f'</a:fillStyleLst><a:lnStyleLst>{lines}</a:lnStyleLst><a:effectStyleLst>{effects}</a:effectStyleLst><a:bgFillStyleLst>{flat * 3}'
                "</a:bgFillStyleLst></a:fmtScheme></a:themeElements></a:theme>")


def _fill(color: str) -> str:
    return f'<a:solidFill><a:srgbClr val="{color}"/></a:solidFill>'


_THEME_FONTS = '<a:latin typeface="+mn-lt"/><a:ea typeface="+mn-ea"/><a:cs typeface="+mn-cs"/>'
_NOTES_IMAGE = ('<p:sp><p:nvSpPr><p:cNvPr id="2" name="Slide Image"/><p:cNvSpPr><a:spLocks noGrp="1" noRot="1" noChangeAspect="1"/></p:cNvSpPr>'
                '<p:nvPr><p:ph type="sldImg"/></p:nvPr></p:nvSpPr><p:spPr/></p:sp>')
_NOTES_SHAPES = ('<p:sp><p:nvSpPr><p:cNvPr id="2" name="Slide Image"/><p:cNvSpPr><a:spLocks noGrp="1" noRot="1" noChangeAspect="1"/></p:cNvSpPr>'
                 f'<p:nvPr><p:ph type="sldImg" idx="2"/></p:nvPr></p:nvSpPr><p:spPr>{_box(685800, 1143000, 5486400, 3086100)}<a:prstGeom prst="rect">'
                 '<a:avLst/></a:prstGeom></p:spPr></p:sp><p:sp><p:nvSpPr><p:cNvPr id="3" name="Notes"/><p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr>'
                 f'<p:nvPr><p:ph type="body" sz="quarter" idx="3"/></p:nvPr></p:nvSpPr><p:spPr>{_box(685800, 4400550, 5486400, 3600450)}'
                 '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr><p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:rPr lang="en-US"/>'
                 "<a:t>Notes</a:t></a:r></a:p></p:txBody></p:sp>")
