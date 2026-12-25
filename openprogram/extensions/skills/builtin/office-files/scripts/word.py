"""Writes Word documents with real styles, lists, tables, a table of contents and page numbers."""
from __future__ import annotations

from pathlib import Path
import re

from ooxml import DRAWING, EMU_PER_CM, OFFICE, Package, esc

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml"
_NAMES = (f'xmlns:w="{_W}" xmlns:r="{OFFICE}" xmlns:a="{DRAWING}" '
          'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
          'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"')
_TWIPS_PER_CM = 567
#: Width and height in twips.
_PAGES = {"A4": (11906, 16838), "Letter": (12240, 15840)}
_INLINE = re.compile(r"\*\*(?P<bold>.+?)\*\*|\*(?P<italic>[^\s*][^*]*)\*|`(?P<code>[^`]+)`"
                     r"|\[(?P<text>[^\]]+)\]\((?P<link>[^)\s]+)\)")


class Document:
    """Add content from top to bottom, then ``save``.

    Text takes ``**bold**``, ``*italic*``, `` `code` `` and ``[text](https://address)``;
    ``plain=True`` in :meth:`text` writes it as it is.
    """

    def __init__(self, title: str = "", author: str = "", *, font: str = "Calibri",
                 east_asian_font: str = "Microsoft YaHei", color: str = "1F4E79", size: float = 11,
                 page: str = "A4", landscape: bool = False, margin_cm: float = 2.5, language: str = "en-US"):
        self.title_text, self.font, self.asian, self.color = title, font, east_asian_font, color
        self.size, self.language = size, language
        width, height = _PAGES[page]
        self.page = (height, width) if landscape else (width, height)
        self.margin = round(margin_cm * _TWIPS_PER_CM)
        self.width = self.page[0] - 2 * self.margin
        self.part = "word/document.xml"
        self.package = Package(self.part, f"{_TYPE}.document.main+xml", title, author)
        self.body: list[str] = []
        self.headings: list[tuple[int, str, str]] = []
        self.lists = 0
        self.drawings = 0
        self._header = ("", "")
        self._numbers = True

    # ---- text

    def _run(self, text: str, look: str = "") -> str:
        look = f"<w:rPr>{look}</w:rPr>" if look else ""
        pieces = []
        for number, line in enumerate(str(text).split("\n")):
            pieces.append("<w:br/>" if number else "")
            pieces.append("<w:tab/>".join(f'<w:t xml:space="preserve">{esc(piece)}</w:t>' for piece in line.split("\t")))
        return f'<w:r>{look}{"".join(pieces)}</w:r>'

    def _inline(self, text: str, look: str = "") -> str:
        out, at = "", 0
        for match in _INLINE.finditer(str(text)):
            if match.start() > at:
                out += self._run(text[at:match.start()], look)
            if match["bold"]:
                out += self._inline(match["bold"], look + "<w:b/>")
            elif match["italic"]:
                out += self._run(match["italic"], look + "<w:i/>")
            elif match["code"]:
                out += self._run(match["code"], '<w:rStyle w:val="Code"/>' + look)
            else:
                link = self.package.link(self.part, "hyperlink", match["link"], external=True)
                shown = self._run(match["text"], '<w:rStyle w:val="Hyperlink"/>' + look)
                out += f'<w:hyperlink r:id="{link}">{shown}</w:hyperlink>'
            at = match.end()
        return out + (self._run(text[at:], look) if at < len(text) or not text else "")

    def _paragraph(self, content: str, style: str = "", more: str = "") -> str:
        style = f'<w:pStyle w:val="{style}"/>' if style else ""
        return f"<w:p><w:pPr>{style}{more}</w:pPr>{content}</w:p>" if style or more else f"<w:p>{content}</w:p>"

    def title(self, text: str, subtitle: str = "") -> None:
        self.body.append(self._paragraph(self._inline(text), "Title"))
        if subtitle:
            self.body.append(self._paragraph(self._inline(subtitle), "Subtitle"))

    def heading(self, text: str, level: int = 1) -> None:
        if not 1 <= level <= 4:
            raise ValueError("headings have the levels 1 to 4")
        mark = f"_Toc{len(self.headings) + 1:06d}"
        self.headings.append((level, re.sub(r"[*`]", "", text), mark))
        number = len(self.headings)
        self.body.append(self._paragraph(f'<w:bookmarkStart w:id="{number}" w:name="{mark}"/>{self._inline(text)}'
                                         f'<w:bookmarkEnd w:id="{number}"/>', f"Heading{level}"))

    def text(self, text: str, *, align: str = "left", plain: bool = False) -> None:
        """One paragraph; ``align`` is left, center, right or both (justified)."""
        more = f'<w:jc w:val="{align}"/>' if align != "left" else ""
        self.body.append(self._paragraph(self._run(text) if plain else self._inline(text), more=more))

    def quote(self, text: str) -> None:
        self.body.append(self._paragraph(self._inline(text), "Quote"))

    def code(self, text: str) -> None:
        self.body.append(self._paragraph(self._run(text), "CodeBlock"))

    def _list(self, items: list, kind: int) -> None:
        self.lists += 1
        for item in items:
            text, level = item if isinstance(item, tuple) else (item, 0)
            number = self.lists * 2 + kind
            self.body.append(self._paragraph(self._inline(text), "ListParagraph",
                                             f'<w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="{number}"/></w:numPr>'))

    def bullets(self, items: list) -> None:
        """Texts, or ``(text, level)`` with level 0 to 2."""
        self._list(items, 0)

    def numbers(self, items: list) -> None:
        """A numbered list that starts at 1; the items are as in :meth:`bullets`."""
        self._list(items, 1)

    # ---- tables, images, structure

    def table(self, rows: list[list], *, caption: str = "", widths: list[float] | None = None,
              align: str = "", header: bool = True) -> None:
        """``widths`` are relative; ``align`` is one letter per column: l, c or r. Numbers go right by themselves."""
        count = max(len(row) for row in rows)
        rows = [list(row) + [""] * (count - len(row)) for row in rows]
        if widths is None:
            widths = [min(40, max(6, *(len(str(row[column])) for row in rows))) for column in range(count)]
        wide = [round(self.width * width / sum(widths)) for width in widths]
        body = rows[1:] if header else rows

        def side(column: int) -> str:
            if align:
                return {"l": "left", "c": "center", "r": "right"}[align[column]]
            values = [str(row[column]).strip() for row in body if str(row[column]).strip()]
            number = r"[-+−(]?[$€£¥]?\s?\d[\d,. ]*\s?[%)]?"
            return "right" if values and all(re.fullmatch(number, value) for value in values) else "left"

        sides = [side(column) for column in range(count)]
        out = ('<w:tbl><w:tblPr><w:tblStyle w:val="Report"/><w:tblW w:w="5000" w:type="pct"/><w:tblLayout w:type="fixed"/>'
               f'<w:tblLook w:val="04{"20" if header else "00"}" w:firstRow="{int(header)}" w:noVBand="1"/></w:tblPr><w:tblGrid>'
               + "".join(f'<w:gridCol w:w="{width}"/>' for width in wide) + "</w:tblGrid>")
        for number, row in enumerate(rows):
            head = header and number == 0
            out += f'<w:tr><w:trPr><w:cantSplit/>{"<w:tblHeader/>" if head else ""}</w:trPr>'
            for column, value in enumerate(row):
                text = self._paragraph(self._inline("" if value is None else str(value)), "TableText",
                                       f'<w:jc w:val="{sides[column]}"/>')
                out += f'<w:tc><w:tcPr><w:tcW w:w="{wide[column]}" w:type="dxa"/></w:tcPr>{text}</w:tc>'
            out += "</w:tr>"
        if caption:
            self.body.append(self._paragraph(self._inline(caption), "Caption", "<w:keepNext/>"))
        self.body.append(out + "</w:tbl>")
        self.body.append(self._paragraph("", "TableText"))

    def image(self, path: str | Path, *, width_cm: float | None = None, caption: str = "", alt: str = "") -> None:
        """A PNG, JPEG or GIF, as wide as the text unless ``width_cm`` says less."""
        part, ratio = self.package.image(path, "word")
        most = self.width / _TWIPS_PER_CM
        wide = round(min(width_cm or most, most) * EMU_PER_CM)
        high = round(wide * ratio)
        room = round((self.page[1] - 2 * self.margin) / _TWIPS_PER_CM * EMU_PER_CM * 0.85)
        if high > room:  # a tall image fits on one page with its caption
            wide, high = round(wide * room / high), room
        self.drawings += 1
        number, link = self.drawings, self.package.link(self.part, "image", part)
        label = f'id="{number}" name="Image {number}" descr="{esc(alt or caption)}"'
        self.body.append(self._paragraph(
            f'<w:r><w:drawing><wp:inline distT="0" distB="0" distL="0" distR="0"><wp:extent cx="{wide}" cy="{high}"/>'
            f'<wp:docPr {label}/><a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            f'<pic:pic><pic:nvPicPr><pic:cNvPr {label}/><pic:cNvPicPr/></pic:nvPicPr><pic:blipFill>'
            f'<a:blip r:embed="{link}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill><pic:spPr><a:xfrm>'
            f'<a:off x="0" y="0"/><a:ext cx="{wide}" cy="{high}"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
            '</pic:spPr></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r>',
            more=f'{"<w:keepNext/>" if caption else ""}<w:jc w:val="center"/>'))
        if caption:
            self.body.append(self._paragraph(self._inline(caption), "Caption", '<w:jc w:val="center"/>'))

    def contents(self, title: str = "Contents") -> None:
        """A table of contents of the headings of levels 1 to 3, also those added later.

        Word fills in the page numbers when it updates the field (F9), and so does ``convert.to_pdf`` with Word.
        """
        self.body.append(f"\0contents {title}")

    def _contents(self, title: str) -> str:
        entries = [entry for entry in self.headings if entry[0] <= 3] or [(1, "", "")]
        out = self._paragraph(self._run(title), "ContentsTitle")
        for number, (level, text, mark) in enumerate(entries):
            begin = ('<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText xml:space="preserve"> TOC \\o "1-3" \\h \\z \\u '
                     '</w:instrText></w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r>') if number == 0 else ""
            end = '<w:r><w:fldChar w:fldCharType="end"/></w:r>' if number == len(entries) - 1 else ""
            out += self._paragraph(f'{begin}<w:hyperlink w:anchor="{mark}">{self._run(text)}</w:hyperlink>{end}', f"TOC{level}")
        return out

    def page_break(self) -> None:
        self.body.append('<w:p><w:r><w:br w:type="page"/></w:r></w:p>')

    def running(self, header: str = "", footer: str = "", page_numbers: bool = True) -> None:
        """The text at the top and bottom of every page."""
        self._header, self._numbers = (header, footer), page_numbers

    # ---- the file

    def save(self, path: str | Path) -> str:
        package, main = self.package, self.part
        content = "".join(self._contents(block[10:]) if block.startswith("\0contents ") else block for block in self.body)
        edges = ""
        header, footer = self._header
        page = ('<w:r><w:tab/></w:r><w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText xml:space="preserve"> PAGE '
                '</w:instrText></w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>1</w:t></w:r>'
                '<w:r><w:fldChar w:fldCharType="end"/></w:r>') if self._numbers else ""
        for kind, tag, text, extra in (("header", "hdr", header, ""), ("footer", "ftr", footer, page)):
            if text or extra:
                tabs = f'<w:tabs><w:tab w:val="right" w:pos="{self.width}"/></w:tabs>'
                part = package.add(f"word/{kind}1.xml", f'<w:{tag} {_NAMES}>{self._paragraph((self._run(text) if text else "") + extra, "Running", tabs)}</w:{tag}>',
                                   f"{_TYPE}.{kind}+xml")
                edges += f'<w:{kind}Reference w:type="default" r:id="{package.link(main, kind, part)}"/>'
        wide, high = self.page
        turned = ' w:orient="landscape"' if wide > high else ""
        section = (f'<w:sectPr>{edges}<w:pgSz w:w="{wide}" w:h="{high}"{turned}/><w:pgMar w:top="{self.margin}" '
                   f'w:right="{self.margin}" w:bottom="{self.margin}" w:left="{self.margin}" w:header="708" w:footer="708" '
                   'w:gutter="0"/></w:sectPr>')
        package.add("word/styles.xml", self._styles(), f"{_TYPE}.styles+xml")
        package.link(main, "styles", "word/styles.xml")
        package.add("word/numbering.xml", self._numbering(), f"{_TYPE}.numbering+xml")
        package.link(main, "numbering", "word/numbering.xml")
        # Without this Word opens the file in the compatibility mode of Word 2007.
        package.add("word/settings.xml", f'<w:settings xmlns:w="{_W}"><w:compat><w:compatSetting w:name="compatibilityMode" '
                    'w:uri="http://schemas.microsoft.com/office/word" w:val="15"/></w:compat></w:settings>', f"{_TYPE}.settings+xml")
        package.link(main, "settings", "word/settings.xml")
        package.add(main, f"<w:document {_NAMES}><w:body>{content}{section}</w:body></w:document>", f"{_TYPE}.document.main+xml")
        return package.save(path)

    def _numbering(self) -> str:
        def level(number: int, form: str, text: str) -> str:
            left = 425 * (number + 1)
            return (f'<w:lvl w:ilvl="{number}"><w:start w:val="1"/><w:numFmt w:val="{form}"/><w:lvlText w:val="{text}"/>'
                    f'<w:lvlJc w:val="left"/><w:pPr><w:ind w:left="{left}" w:hanging="425"/></w:pPr></w:lvl>')

        bullets = "".join(level(n, "bullet", mark) for n, mark in enumerate("•–▪"))
        numbers = level(0, "decimal", "%1.") + level(1, "lowerLetter", "%2)") + level(2, "lowerRoman", "%3.")
        out = (f'<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="hybridMultilevel"/>{bullets}</w:abstractNum>'
               f'<w:abstractNum w:abstractNumId="1"><w:multiLevelType w:val="hybridMultilevel"/>{numbers}</w:abstractNum>')
        for used in range(1, self.lists + 1):
            out += f'<w:num w:numId="{used * 2}"><w:abstractNumId w:val="0"/></w:num>'
            restart = "".join(f'<w:lvlOverride w:ilvl="{n}"><w:startOverride w:val="1"/></w:lvlOverride>' for n in range(3))
            out += f'<w:num w:numId="{used * 2 + 1}"><w:abstractNumId w:val="1"/>{restart}</w:num>'
        return f'<w:numbering xmlns:w="{_W}">{out}</w:numbering>'

    def _styles(self) -> str:
        size, color = round(self.size * 2), self.color
        fonts = (f'<w:rFonts w:ascii="{esc(self.font)}" w:hAnsi="{esc(self.font)}" w:cs="{esc(self.font)}" '
                 f'w:eastAsia="{esc(self.asian)}"/>')

        def style(name: str, shown: str, paragraph: str = "", run: str = "", based: str = "Normal", kind: str = "paragraph") -> str:
            return (f'<w:style w:type="{kind}" w:styleId="{name}"><w:name w:val="{shown}"/>'
                    + (f'<w:basedOn w:val="{based}"/>' if based else "") + '<w:uiPriority w:val="1"/><w:qFormat/>'
                    + (f"<w:pPr>{paragraph}</w:pPr>" if paragraph else "") + (f"<w:rPr>{run}</w:rPr>" if run else "") + "</w:style>")

        def gap(before: int, after: int, line: int = 0) -> str:
            return f'<w:spacing w:before="{before}" w:after="{after}"' + (f' w:line="{line}" w:lineRule="auto"/>' if line else "/>")

        def look(points: float, tint: str = "", bold: bool = False) -> str:
            tint = f'<w:color w:val="{tint}"/>' if tint else ""
            return f'{"<w:b/>" if bold else ""}{tint}<w:sz w:val="{round(points * 2)}"/>'

        base = self.size
        out = ('<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>'
               '<w:style w:type="table" w:default="1" w:styleId="TableNormal"><w:name w:val="Normal Table"/><w:tblPr>'
               '<w:tblInd w:w="0" w:type="dxa"/><w:tblCellMar><w:top w:w="0" w:type="dxa"/><w:left w:w="108" w:type="dxa"/>'
               '<w:bottom w:w="0" w:type="dxa"/><w:right w:w="108" w:type="dxa"/></w:tblCellMar></w:tblPr></w:style>')
        out += style("Title", "Title", "<w:keepNext/>" + gap(0, 60), look(base + 15, color, True))
        out += style("Subtitle", "Subtitle", gap(0, 360), look(base + 3, "595959"))
        for level, (points, before) in enumerate(((base + 6, 360), (base + 3, 280), (base + 1, 220), (base, 180)), 1):
            out += style(f"Heading{level}", f"heading {level}", f'<w:keepNext/><w:keepLines/>{gap(before, 100)}<w:outlineLvl w:val="{level - 1}"/>',
                         look(points, color, True))
            if level < 4:
                out += style(f"TOC{level}", f"toc {level}", f'<w:tabs><w:tab w:val="right" w:leader="dot" w:pos="{self.width}"/></w:tabs>'
                             f'{gap(0, 60)}<w:ind w:left="{(level - 1) * 280}"/>')
        out += style("ContentsTitle", "Contents Title", "<w:keepNext/>" + gap(240, 120), look(base + 6, color, True))
        out += style("ListParagraph", "List Paragraph", gap(0, 60, 276))
        out += style("Quote", "Quote", f'<w:pBdr><w:left w:val="single" w:sz="18" w:space="10" w:color="{color}"/></w:pBdr>'
                     f'{gap(120, 200)}<w:ind w:left="340" w:right="340"/>', '<w:color w:val="404040"/>')
        mono = '<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas" w:cs="Consolas"/>'
        out += style("CodeBlock", "Code Block", f'<w:shd w:val="clear" w:color="auto" w:fill="F3F3F3"/>{gap(60, 160, 240)}',
                     f'{mono}<w:sz w:val="{size - 3}"/>')
        out += style("Caption", "caption", gap(120, 120), look(base - 1.5, "404040", True))
        out += style("TableText", "Table Text", gap(40, 40, 240), look(base - 1))
        out += style("Running", "Running Text", gap(0, 0, 240), look(base - 2, "7F7F7F"))
        out += style("Code", "Code", run=f'{mono}<w:shd w:val="clear" w:color="auto" w:fill="F3F3F3"/>', based="", kind="character")
        out += style("Hyperlink", "Hyperlink", run='<w:color w:val="0563C1"/><w:u w:val="single"/>', based="", kind="character")
        line = 'w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"'
        out += ('<w:style w:type="table" w:styleId="Report"><w:name w:val="Report Table"/><w:basedOn w:val="TableNormal"/><w:tblPr>'
                f'<w:tblBorders><w:top {line}/><w:bottom {line}/><w:insideH {line}/></w:tblBorders></w:tblPr>'
                f'<w:tblStylePr w:type="firstRow"><w:rPr><w:b/><w:color w:val="FFFFFF"/></w:rPr><w:tcPr>'
                f'<w:shd w:val="clear" w:color="auto" w:fill="{color}"/></w:tcPr></w:tblStylePr></w:style>')
        return (f'<w:styles xmlns:w="{_W}"><w:docDefaults><w:rPrDefault><w:rPr>{fonts}<w:sz w:val="{size}"/>'
                f'<w:lang w:val="{esc(self.language)}" w:eastAsia="zh-CN"/></w:rPr></w:rPrDefault><w:pPrDefault><w:pPr>'
                f'{gap(0, 140, 276)}</w:pPr></w:pPrDefault></w:docDefaults>{out}</w:styles>')
