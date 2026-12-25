"""Finds what would make Word, Excel or PowerPoint repair or refuse a .docx, .xlsx or .pptx file.

    python check.py report.docx        (prints "no problem found", or one problem a line)

Checked are the package (content types, relationships), the order of elements
that ECMA-376 lays down, and what one part names in another: styles, lists,
shared texts, sheets, slides, layouts. A file without a problem here can still
hold a value a program does not take.
"""
from __future__ import annotations

from collections import Counter
import posixpath
import re
import sys
import xml.etree.ElementTree as ET
import zipfile

_ORDER_TEXT = """
w:pPr pStyle keepNext keepLines pageBreakBefore framePr widowControl numPr suppressLineNumbers pBdr shd tabs suppressAutoHyphens kinsoku wordWrap overflowPunct topLinePunct autoSpaceDE autoSpaceDN bidi adjustRightInd snapToGrid spacing ind contextualSpacing mirrorIndents suppressOverlap jc textDirection textAlignment textboxTightWrap outlineLvl divId cnfStyle rPr sectPr pPrChange
w:rPr ins del moveFrom moveTo rStyle rFonts b bCs i iCs caps smallCaps strike dstrike outline shadow emboss imprint noProof snapToGrid vanish webHidden color spacing w kern position sz szCs highlight u effect bdr shd fitText vertAlign rtl cs em lang eastAsianLayout specVanish oMath rPrChange
w:style name aliases basedOn next link autoRedefine hidden uiPriority semiHidden unhideWhenUsed qFormat locked personal personalCompose personalReply rsid pPr rPr tblPr trPr tcPr tblStylePr
w:tblPr tblStyle tblpPr tblOverlap bidiVisual tblStyleRowBandSize tblStyleColBandSize tblW jc tblCellSpacing tblInd tblBorders shd tblLayout tblCellMar tblLook tblCaption tblDescription tblPrChange
w:tcPr cnfStyle tcW gridSpan hMerge vMerge tcBorders shd noWrap tcMar textDirection tcFitText vAlign hideMark headers cellIns cellDel cellMerge tcPrChange
w:sectPr headerReference|footerReference footnotePr endnotePr type pgSz pgMar paperSrc pgBorders lnNumType pgNumType cols formProt vAlign noEndnote titlePg textDirection bidi rtlGutter docGrid printerSettings sectPrChange
w:lvl start numFmt lvlRestart pStyle isLgl suff lvlText lvlPicBulletId legacy lvlJc pPr rPr
w:abstractNum nsid multiLevelType tmpl name styleLink numStyleLink lvl
w:numbering numPicBullet abstractNum num numIdMacAtCleanup
w:num abstractNumId lvlOverride
w:styles docDefaults latentStyles style
w:tblBorders top left start bottom right end insideH insideV
w:tblCellMar top left start bottom right end
x:worksheet sheetPr dimension sheetViews sheetFormatPr cols sheetData sheetCalcPr sheetProtection protectedRanges scenarios autoFilter sortState dataConsolidate customSheetViews mergeCells phoneticPr conditionalFormatting dataValidations hyperlinks printOptions pageMargins pageSetup headerFooter rowBreaks colBreaks customProperties cellWatches ignoredErrors smartTags drawing legacyDrawing legacyDrawingHF drawingHF picture oleObjects controls webPublishItems tableParts extLst
x:workbook fileVersion fileSharing workbookPr workbookProtection bookViews sheets functionGroups externalReferences definedNames calcPr oleSize customWorkbookViews pivotCaches smartTagPr smartTagTypes webPublishing fileRecoveryPr webPublishObjects extLst
x:styleSheet numFmts fonts fills borders cellStyleXfs cellXfs cellStyles dxfs tableStyles colors extLst
x:c f v is extLst
x:border left|start right|end top bottom diagonal vertical horizontal
x:xf alignment protection extLst
x:sheetView pane selection pivotSelection extLst
p:presentation sldMasterIdLst notesMasterIdLst handoutMasterIdLst sldIdLst sldSz notesSz smartTags embeddedFontLst custShowLst photoAlbum custDataLst kinsoku defaultTextStyle modifyVerifier extLst
p:sldMaster cSld clrMap sldLayoutIdLst transition timing hf txStyles extLst
p:sldLayout cSld clrMapOvr transition timing hf extLst
p:sld cSld clrMapOvr transition timing extLst
p:notes cSld clrMapOvr extLst
p:notesMaster cSld clrMap hf notesStyle extLst
p:cSld bg spTree custDataLst controls extLst
p:sp nvSpPr spPr style txBody extLst
p:pic nvPicPr blipFill spPr style extLst
p:graphicFrame nvGraphicFramePr xfrm graphic extLst
p:txBody bodyPr lstStyle p
p:spPr xfrm custGeom|prstGeom noFill|solidFill|gradFill|blipFill|pattFill|grpFill ln effectLst|effectDag scene3d sp3d extLst
p:txStyles titleStyle bodyStyle otherStyle extLst
a:txBody bodyPr lstStyle p
a:p pPr r|br|fld endParaRPr
a:fld rPr pPr t
a:tbl tblPr tblGrid tr
a:tc txBody tcPr extLst
a:tcPr lnL lnR lnT lnB lnTlToBr lnBlToTr cell3D noFill|solidFill|gradFill|blipFill|pattFill|grpFill headers extLst
a:ln noFill|solidFill|gradFill|pattFill prstDash|custDash round|bevel|miter headEnd tailEnd extLst
a:themeElements clrScheme fontScheme fmtScheme extLst
a:clrScheme dk1 lt1 dk2 lt2 accent1 accent2 accent3 accent4 accent5 accent6 hlink folHlink extLst
a:fmtScheme fillStyleLst lnStyleLst effectStyleLst bgFillStyleLst
c:chartSpace date1904 lang roundedCorners AlternateContent style clrMapOvr pivotSource protection chart spPr txPr externalData printSettings userShapes extLst
c:chart title autoTitleDeleted pivotFmts view3D floor sideWall backWall plotArea legend plotVisOnly dispBlanksAs showDLblsOverMax extLst
c:title tx layout overlay spPr txPr extLst
c:barChart barDir grouping varyColors ser dLbls gapWidth overlap serLines axId extLst
c:lineChart grouping varyColors ser dLbls dropLines hiLowLines upDownBars marker smooth axId extLst
c:pieChart varyColors ser dLbls firstSliceAng extLst
c:areaChart grouping varyColors ser dLbls dropLines axId extLst
c:ser idx order tx spPr invertIfNegative pictureOptions marker explosion dPt dLbls trendline errBars cat|xVal val|yVal smooth shape extLst
c:dPt idx invertIfNegative marker bubble3D explosion spPr pictureOptions extLst
c:dLbls dLbl delete numFmt spPr txPr dLblPos showLegendKey showVal showCatName showSerName showPercent showBubbleSize separator showLeaderLines leaderLines extLst
c:catAx axId scaling delete axPos majorGridlines minorGridlines title numFmt majorTickMark minorTickMark tickLblPos spPr txPr crossAx crosses|crossesAt auto lblAlgn lblOffset tickLblSkip tickMarkSkip noMultiLvlLbl extLst
c:valAx axId scaling delete axPos majorGridlines minorGridlines title numFmt majorTickMark minorTickMark tickLblPos spPr txPr crossAx crosses|crossesAt crossBetween majorUnit minorUnit dispUnits extLst
c:legend legendPos legendEntry layout overlay spPr txPr extLst
c:strRef|numRef f strCache|numCache extLst
c:numCache formatCode ptCount pt extLst
c:strCache ptCount pt extLst
"""
_LIST_LEVEL = ("lnSpc spcBef spcAft buClrTx|buClr buSzTx|buSzPct|buSzPts buFontTx|buFont buNone|buAutoNum|buChar|buBlip tabLst defRPr extLst")
_CHARACTERS = ("ln noFill|solidFill|gradFill|blipFill|pattFill|grpFill effectLst|effectDag highlight uLnTx|uLn uFillTx|uFill latin ea cs sym "
               "hlinkClick hlinkMouseOver rtl extLst")
_SPACES = {"w": "wordprocessingml/2006/main", "x": "spreadsheetml/2006/main", "p": "presentationml/2006/main",
           "a": "drawingml/2006/main", "c": "drawingml/2006/chart"}


def _ranks(text: str) -> dict[str, int]:
    return {name: number for number, names in enumerate(text.split()) for name in names.split("|")}


def _orders() -> dict[tuple[str, str], dict[str, int]]:
    out = {}
    for line in _ORDER_TEXT.strip().splitlines():
        head, _, rest = line.partition(" ")
        space, _, names = head.partition(":")
        for name in names.split("|"):
            out[space, name] = _ranks(rest)
    for name in ("pPr", "defPPr", *(f"lvl{number}pPr" for number in range(1, 10))):
        out["a", name] = _ranks(_LIST_LEVEL)
    for name in ("rPr", "defRPr", "endParaRPr"):
        out["a", name] = _ranks(_CHARACTERS)
    return out


_ORDERS = _orders()


def _split(tag: object) -> tuple[str, str]:
    """``(short name of the namespace, local name)``; "" for a namespace not checked here."""
    if not isinstance(tag, str):
        return "", ""
    space, _, name = tag.rpartition("}")
    return next((short for short, end in _SPACES.items() if space.endswith(end) or space.endswith("/" + end.replace("2006/", ""))), ""), name


def _value(element: ET.Element | None, name: str) -> str:
    if element is None:
        return ""
    return next((value for key, value in element.attrib.items() if key == name or key.endswith("}" + name)), "")


def _relation(element: ET.Element) -> str:
    """The relationship an element names; ``id`` alone is a number of its own beside it."""
    return next((value for key, value in element.attrib.items() if key.endswith("relationships}id")), "")


def _named(root: ET.Element | None, name: str) -> list[ET.Element]:
    return [node for node in root.iter() if _split(node.tag)[1] == name] if root is not None else []


class _File:
    def __init__(self, archive: zipfile.ZipFile):
        self.found: list[str] = []
        self.names = archive.namelist()
        self.trees: dict[str, ET.Element] = {}
        self.links: dict[str, dict[str, tuple[str, str]]] = {}
        for name in self.names:
            if name.endswith((".xml", ".rels")):
                try:
                    self.trees[name] = ET.fromstring(archive.read(name))
                except ET.ParseError as exc:
                    self.say(f"{name} is not well-formed XML: {exc}")

    def say(self, problem: str) -> None:
        self.found.append(problem)

    def package(self) -> None:
        for name, count in Counter(name.lower() for name in self.names).items():
            if count > 1:
                self.say(f"{name} is in the archive {count} times")
        types = self.trees.get("[Content_Types].xml")
        if types is None:
            self.say("[Content_Types].xml is missing")
            return
        endings = {_value(node, "Extension").lower() for node in _named(types, "Default")}
        parts = [_value(node, "PartName").lstrip("/") for node in _named(types, "Override")]
        for part in parts:
            if part not in self.names:
                self.say(f"[Content_Types].xml names {part}, which is missing")
        for name in self.names:
            if name != "[Content_Types].xml" and not name.endswith("/") and name not in parts \
                    and name.rpartition(".")[2].lower() not in endings:
                self.say(f"{name} has no content type")
        for name, tree in self.trees.items():
            if not name.endswith(".rels"):
                continue
            folder, _, file = name.rpartition("_rels/")
            source = folder + file[:-5]
            held = self.links.setdefault(source, {})
            for link in tree:
                identifier, target = _value(link, "Id"), _value(link, "Target")
                if identifier in held:
                    self.say(f"{name} has {identifier} twice")
                if _value(link, "TargetMode") != "External":
                    target = posixpath.normpath(posixpath.join("/", folder, target.partition("#")[0])).lstrip("/")
                    if target not in self.names:
                        self.say(f"{name}: {identifier} leads to {target}, which is missing")
                held[identifier] = (_value(link, "Type").rpartition("/")[2], target)
        if not any(kind == "officeDocument" for kind, _target in self.links.get("", {}).values()):
            self.say("_rels/.rels names no document")

    def of(self, source: str, kind: str) -> list[str]:
        return [target for held, target in self.links.get(source, {}).values() if held == kind]

    def tree(self, source: str, kind: str) -> ET.Element | None:
        return next((self.trees[part] for part in self.of(source, kind) if part in self.trees), None)

    def elements(self) -> None:
        """The order of the children, and the relationships that attributes name."""
        for part, root in self.trees.items():
            if part.endswith(".rels") or part == "[Content_Types].xml":
                continue
            for node in root.iter():
                for key, value in node.attrib.items():
                    if "/relationships}" in key and value and value not in self.links.get(part, {}):
                        self.say(f"{part}: {_split(node.tag)[1]} names {value}, which {part} has no relationship for")
                order = _ORDERS.get(_split(node.tag))
                if order is None:
                    continue
                last, before = -1, ""
                for child in node:
                    space, name = _split(child.tag)
                    if space != _split(node.tag)[0]:
                        continue
                    if name not in order:
                        self.say(f"{part}: {name} cannot be in {_split(node.tag)[1]}")
                    elif order[name] < last:
                        self.say(f"{part}: in {_split(node.tag)[1]}, {name} belongs before {before}")
                    else:
                        last, before = order[name], name

    def same(self, part: str, what: str, values: list[str]) -> None:
        for value, count in Counter(values).items():
            if value and count > 1:
                self.say(f"{part}: {what} {value} is used {count} times")

    def word(self, part: str) -> None:
        root = self.trees.get(part)
        styles = {_value(style, "styleId") for style in _named(self.tree(part, "styles"), "style")}
        numbering = self.tree(part, "numbering")
        abstract = {_value(item, "abstractNumId") for item in _named(numbering, "abstractNum")}
        lists = {_value(item, "numId"): _value(next(iter(_named(item, "abstractNumId")), None), "val") for item in _named(numbering, "num")}
        for number, held in lists.items():
            if held not in abstract:
                self.say(f"the list {number} has no definition")
        for source in [part, *self.of(part, "header"), *self.of(part, "footer"), *self.of(part, "footnotes")]:
            tree = self.trees.get(source)
            for kind in ("pStyle", "rStyle", "tblStyle"):
                for name in {_value(node, "val") for node in _named(tree, kind)} - styles:
                    self.say(f"{source}: there is no style {name}")
            for number in {_value(node, "val") for node in _named(tree, "numId")} - set(lists) - {"0"}:
                self.say(f"{source}: there is no list {number}")
            for cell in _named(tree, "tc"):
                if len(cell) == 0 or _split(cell[-1].tag)[1] not in ("p", "sdt"):
                    self.say(f"{source}: a table cell does not end with a paragraph")
            for table in _named(tree, "tbl"):
                columns = len(_named(next((node for node in table if _split(node.tag)[1] == "tblGrid"), None), "gridCol"))
                for row in (node for node in table if _split(node.tag)[1] == "tr"):
                    wide = sum(int(_value(next(iter(_named(cell, "gridSpan")), None), "val") or 1)
                               for cell in row if _split(cell.tag)[1] == "tc")
                    if columns and wide > columns:
                        self.say(f"{source}: a table row has {wide} columns, its grid {columns}")
            depth = 0
            for mark in _named(tree, "fldChar"):
                depth += {"begin": 1, "end": -1}.get(_value(mark, "fldCharType"), 0)
            if depth:
                self.say(f"{source}: a field is not closed")
            self.same(source, "the bookmark number", [_value(node, "id") for node in _named(tree, "bookmarkStart")])
            self.same(source, "the drawing number", [_value(node, "id") for node in _named(tree, "docPr")])
        body = next((node for node in root if _split(node.tag)[1] == "body"), None) if root is not None else None
        if body is None:
            self.say(f"{part} has no body")
        elif any(_split(node.tag)[1] == "sectPr" for node in body[:-1]):
            self.say(f"{part}: the page setup (sectPr) is not at the end")

    def workbook(self, part: str) -> None:
        root = self.trees.get(part)
        sheets = _named(root, "sheet")
        if not sheets:
            self.say(f"{part} has no sheet")
        self.same(part, "the sheet name", [_value(sheet, "name").casefold() for sheet in sheets])
        self.same(part, "the sheet number", [_value(sheet, "sheetId") for sheet in sheets])
        for sheet in sheets:
            if not 1 <= len(_value(sheet, "name")) <= 31 or re.search(r"[\[\]:*?/\\]", _value(sheet, "name")):
                self.say(f"{part}: not a sheet name: {_value(sheet, 'name')!r}")
        styles = self.tree(part, "styles")
        held = next((node for node in styles if _split(node.tag)[1] == "cellXfs"), None) if styles is not None else None
        looks = len(held) if held is not None else 1
        for name, inside in (("fonts", "fontId"), ("fills", "fillId"), ("borders", "borderId")):
            count = next((len(node) for node in styles if _split(node.tag)[1] == name), 0) if styles is not None else 0
            for form in held if held is not None else ():
                if int(_value(form, inside) or 0) >= max(1, count):
                    self.say(f"a cell style names {inside} {_value(form, inside)}, and there are {count} {name}")
        texts = len(_named(self.tree(part, "sharedStrings"), "si"))
        for source in self.of(part, "worksheet"):
            row_before = 0
            merged: list[tuple[int, int, int, int]] = []
            for row in _named(self.trees.get(source), "row"):
                number = int(_value(row, "r") or row_before + 1)
                if number <= row_before:
                    self.say(f"{source}: row {number} comes after row {row_before}")
                row_before, before = number, 0
                for cell in (node for node in row if _split(node.tag)[1] == "c"):
                    ref = re.fullmatch(r"([A-Z]{1,3})(\d+)", _value(cell, "r"))
                    if ref and int(ref[2]) != number:
                        self.say(f"{source}: the cell {ref[0]} is in row {number}")
                    column = _column(ref[1]) if ref else before + 1
                    if column <= before:
                        self.say(f"{source}: the cells of row {number} are not in order")
                    before = column
                    if int(_value(cell, "s") or 0) >= looks:
                        self.say(f"{source}: {_value(cell, 'r')} has the style {_value(cell, 's')}, and there are {looks}")
                    value = next((node.text or "" for node in cell if _split(node.tag)[1] == "v"), None)
                    if _value(cell, "t") == "s" and not (value or "").isdigit() or _value(cell, "t") == "s" and int(value or 0) >= texts:
                        self.say(f"{source}: {_value(cell, 'r')} names a shared text that is missing")
                    if _value(cell, "t") in ("", "n") and value and not re.fullmatch(r"\s*[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?\s*", value):
                        self.say(f"{source}: {_value(cell, 'r')} holds {value!r}, which is not a number")
            for item in _named(self.trees.get(source), "mergeCell"):
                match = re.fullmatch(r"([A-Z]+)(\d+):([A-Z]+)(\d+)", _value(item, "ref"))
                if not match:
                    self.say(f"{source}: not a merged range: {_value(item, 'ref')!r}")
                    continue
                box = int(match[2]), _column(match[1]), int(match[4]), _column(match[3])
                if any(box[0] <= other[2] and other[0] <= box[2] and box[1] <= other[3] and other[1] <= box[3] for other in merged):
                    self.say(f"{source}: the merged range {match[0]} overlaps another")
                merged.append(box)

    def presentation(self, part: str) -> None:
        root = self.trees.get(part)
        # The list of sections names the same numbers again, without a relationship.
        slides = [node for node in _named(root, "sldId") if _relation(node)]
        self.same(part, "the slide number", [slide.attrib.get("id", "") for slide in slides])
        for slide in slides:
            own = slide.attrib.get("id", "0")
            if not 256 <= int(own) < 2**31:
                self.say(f"{part}: a slide has the number {own}; it must be at least 256")
        numbers = [node.attrib.get("id", "") for node in _named(root, "sldMasterId")]
        for master in self.of(part, "slideMaster"):
            layouts = _named(self.trees.get(master), "sldLayoutId")
            numbers += [node.attrib.get("id", "") for node in layouts]
            if not layouts:
                self.say(f"{master} has no layout")
            for link in (_relation(node) for node in layouts):
                if self.links.get(master, {}).get(link, ("", ""))[0] != "slideLayout":
                    self.say(f"{master}: {link} is not a layout")
            if not self.of(master, "theme"):
                self.say(f"{master} has no theme")
        self.same(part, "the master or layout number", numbers)
        for number in numbers:
            if not number.isdigit() or not 2**31 <= int(number) < 2**32:
                self.say(f"{part}: a master or layout has the number {number}; it must be at least {2**31}")
        for source in self.of(part, "slide"):
            if len(self.of(source, "slideLayout")) != 1:
                self.say(f"{source} has no layout, or more than one")
            self.same(source, "the shape number", [_value(node, "id") for node in _named(self.trees.get(source), "cNvPr")])
            for table in _named(self.trees.get(source), "tbl"):
                columns = len(_named(table, "gridCol"))
                if any(sum(_split(cell.tag)[1] == "tc" for cell in row) != columns for row in _named(table, "tr")):
                    self.say(f"{source}: a table row has another number of cells than the table has columns")
            for body in _named(self.trees.get(source), "txBody"):
                if not any(_split(node.tag)[1] == "p" for node in body):
                    self.say(f"{source}: a text box has no paragraph")


def _column(letters: str) -> int:
    number = 0
    for letter in letters:
        number = number * 26 + ord(letter) - 64
    return number


def problems(path) -> list[str]:
    """What is wrong with the file, one text each; an empty list when nothing was found."""
    try:
        with zipfile.ZipFile(path) as archive:
            if damaged := archive.testzip():
                return [f"{damaged} is damaged in the archive"]
            file = _File(archive)
    except zipfile.BadZipFile:
        return ["the file is not a ZIP archive, so it is no .docx, .xlsx or .pptx"]
    file.package()
    file.elements()
    for main in file.of("", "officeDocument"):
        root = file.trees.get(main)
        kind = _split(root.tag)[1] if root is not None else ""
        check = {"document": file.word, "workbook": file.workbook, "presentation": file.presentation}.get(kind)
        if check is None:
            file.say(f"{main} is not a document, workbook or presentation")
        else:
            check(main)
    return list(dict.fromkeys(file.found))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    answer = problems(sys.argv[1])
    print("\n".join(answer) or "no problem found")
    sys.exit(1 if answer else 0)
