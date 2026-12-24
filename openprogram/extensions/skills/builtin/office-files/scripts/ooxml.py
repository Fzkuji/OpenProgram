"""What the Word, Excel and PowerPoint writers share: the ZIP package, charts, and a change in place.

Standard library only, and no import of ``openprogram``: any Python 3.9 or later runs these scripts.
"""
from __future__ import annotations

import datetime
from pathlib import Path
import re
import struct
from typing import BinaryIO
from xml.sax.saxutils import escape
import zipfile

HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE = "http://schemas.openxmlformats.org/package/2006"
DRAWING = "http://schemas.openxmlformats.org/drawingml/2006/main"
CHART = "http://schemas.openxmlformats.org/drawingml/2006/chart"
EMU_PER_CM = 360_000

#: Six colours that stay apart in print and for people with a colour vision deficiency.
PALETTE = ("0072B2", "E69F00", "009E73", "D55E00", "56B4E9", "CC79A7")

_MEDIA = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif"}


def esc(text: object) -> str:
    """Text for an element or a quoted attribute; characters XML 1.0 cannot hold are left out."""
    clean = re.sub("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "", str(text))
    return escape(clean, {'"': "&quot;"})


#: What a file may take unpacked, and one part whose XML is read whole. A small archive can hold gigabytes of zeros.
MAX_UNPACKED, MAX_XML = 512 * 1024 * 1024, 96 * 1024 * 1024


def unpacked(archive: zipfile.ZipFile) -> dict[str, bytes]:
    """The parts of an archive. Raises ValueError when they are too large to be worked on."""
    held = [info for info in archive.infolist() if not info.is_dir()]
    if sum(info.file_size for info in held) > MAX_UNPACKED or any(info.file_size > MAX_XML for info in held if info.filename.endswith((".xml", ".rels"))):
        raise ValueError("the file is too large when it is unpacked")
    return {info.filename: archive.read(info) for info in held}


#: Said of a changed file whose original was signed.
SIGNED = "the original is digitally signed, and its signature does not hold for the changed file: tell the user"


def signed(parts: dict[str, bytes]) -> bool:
    """Whether a Word, Excel or PowerPoint file has a digital signature."""
    return any(re.fullmatch(r"_xmlsignatures/[^/]+\.xml", part) for part in parts)


class Package:
    """The parts of an Office file with their content types and relationships."""

    def __init__(self, main: str, content_type: str, title: str = "", author: str = ""):
        self.parts: dict[str, bytes] = {}
        self.types: dict[str, str] = {}
        self.links: dict[str, list[tuple[str, str, bool]]] = {}
        self.link("", "officeDocument", main)
        self.types[main] = content_type
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.add("docProps/core.xml", (
            f'<cp:coreProperties xmlns:cp="{PACKAGE}/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:dcterms="http://purl.org/dc/terms/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
            f"<dc:title>{esc(title)}</dc:title><dc:creator>{esc(author)}</dc:creator>"
            f'<dcterms:created xsi:type="dcterms:W3CDTF">{now}</dcterms:created>'
            f'<dcterms:modified xsi:type="dcterms:W3CDTF">{now}</dcterms:modified></cp:coreProperties>'),
            "application/vnd.openxmlformats-package.core-properties+xml")
        self.links[""].append((f"{PACKAGE}/relationships/metadata/core-properties", "docProps/core.xml", False))

    def add(self, part: str, xml: str, content_type: str) -> str:
        self.parts[part] = (HEAD + xml).encode("utf-8")
        self.types[part] = content_type
        return part

    def link(self, source: str, kind: str, target: str, external: bool = False) -> str:
        """The relationship id of ``target`` in the part ``source``; the same target keeps its id."""
        links = self.links.setdefault(source, [])
        link = (f"{OFFICE}/{kind}", target, external)
        if link not in links:
            links.append(link)
        return f"rId{links.index(link) + 1}"

    def image(self, path: str | Path, folder: str) -> tuple[str, float]:
        """Adds a PNG, JPEG or GIF; its part and its height divided by its width."""
        data = Path(path).read_bytes()
        width, height, kind = image_size(data)
        part = next((name for name, held in self.parts.items() if held == data), "")
        if not part:
            number = sum(name.startswith(f"{folder}/media/") for name in self.parts) + 1
            part = f"{folder}/media/image{number}.{kind}"
            self.parts[part] = data
        return part, height / width

    def save(self, path: str | Path | BinaryIO) -> str:
        defaults = {"rels": "application/vnd.openxmlformats-package.relationships+xml", "xml": "application/xml",
                    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", **_MEDIA}
        types = "".join(f'<Default Extension="{ext}" ContentType="{kind}"/>' for ext, kind in defaults.items())
        types += "".join(f'<Override PartName="/{esc(part)}" ContentType="{kind}"/>' for part, kind in self.types.items())
        target = path
        if isinstance(path, (str, Path)):
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("[Content_Types].xml", f'{HEAD}<Types xmlns="{PACKAGE}/content-types">{types}</Types>')
            for source, links in self.links.items():
                folder, _, name = source.rpartition("/")
                rows = "".join(
                    f'<Relationship Id="rId{number}" Type="{kind}" Target="{esc(to if external else "/" + to)}"'
                    f'{" TargetMode=" + chr(34) + "External" + chr(34) if external else ""}/>'
                    for number, (kind, to, external) in enumerate(links, 1))
                archive.writestr(f"{folder}/_rels/{name}.rels".lstrip("/"),
                                 f'{HEAD}<Relationships xmlns="{PACKAGE}/relationships">{rows}</Relationships>')
            for part, data in self.parts.items():
                archive.writestr(part, data)
        return str(target)


def image_size(data: bytes) -> tuple[int, int, str]:
    """``(width, height, extension)`` of a PNG, JPEG or GIF, from its header."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        width, height = struct.unpack(">II", data[16:24])
        return width, height, "png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        width, height = struct.unpack("<HH", data[6:10])
        return width, height, "gif"
    if data.startswith(b"\xff\xd8"):
        at = 2
        while at + 9 < len(data):
            if data[at] != 0xFF:
                at += 1
                continue
            marker = data[at + 1]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                height, width = struct.unpack(">HH", data[at + 5:at + 9])
                return width, height, "jpg"
            if marker == 0xFF or marker == 0x01 or 0xD0 <= marker <= 0xD9:
                at += 1 if marker == 0xFF else 2
                continue
            at += 2 + struct.unpack(">H", data[at + 2:at + 4])[0]
    raise ValueError("the image is not a PNG, JPEG or GIF; save it as PNG first (Pillow can)")


def chart_xml(kind: str, title: str, categories: list, series: list[tuple[str, list]],
              refs: list[tuple[str, str, str]], *, workbook: str = "", size: int = 1200,
              number_format: str = "General", font: str = "") -> str:
    """A chart part. ``kind`` is column, bar, line, area or pie.

    ``refs`` holds per series the sheet ranges of its name, categories and
    values; ``workbook`` is the relationship id of a workbook embedded with it.
    """
    if kind not in ("column", "bar", "line", "area", "pie"):
        raise ValueError(f"no chart kind {kind!r}: column, bar, line, area or pie")

    def cache(values: list, tag: str) -> str:
        points = "".join(f'<c:pt idx="{index}"><c:v>{esc(value)}</c:v></c:pt>'
                         for index, value in enumerate(values) if value is not None)
        form = f"<c:formatCode>{esc(number_format)}</c:formatCode>" if tag == "num" else ""
        return f'<c:{tag}Cache>{form}<c:ptCount val="{len(values)}"/>{points}</c:{tag}Cache>'

    def fill(color: str) -> str:
        return f'<a:solidFill><a:srgbClr val="{color}"/></a:solidFill>'

    body = ""
    for index, ((name, values), (name_ref, cat_ref, value_ref)) in enumerate(zip(series, refs)):
        color = PALETTE[index % len(PALETTE)]
        if kind == "line":
            look = (f'<c:spPr><a:ln w="28575" cap="rnd">{fill(color)}<a:round/></a:ln></c:spPr>'
                    '<c:marker><c:symbol val="none"/></c:marker>')
        elif kind == "pie":
            look = "".join(f'<c:dPt><c:idx val="{n}"/><c:bubble3D val="0"/><c:spPr>{fill(PALETTE[n % len(PALETTE)])}'
                           '<a:ln w="19050"><a:solidFill><a:srgbClr val="FFFFFF"/></a:solidFill></a:ln></c:spPr></c:dPt>'
                           for n in range(len(values)))
            look += ('<c:dLbls><c:showLegendKey val="0"/><c:showVal val="0"/><c:showCatName val="0"/>'
                     '<c:showSerName val="0"/><c:showPercent val="1"/><c:showBubbleSize val="0"/></c:dLbls>')
        else:
            look = f"<c:spPr>{fill(color)}</c:spPr>"
            look += '<c:invertIfNegative val="0"/>' if kind in ("column", "bar") else ""
        body += (f'<c:ser><c:idx val="{index}"/><c:order val="{index}"/><c:tx><c:strRef><c:f>{esc(name_ref)}</c:f>'
                 f'{cache([name], "str")}</c:strRef></c:tx>{look}<c:cat><c:strRef><c:f>{esc(cat_ref)}</c:f>'
                 f'{cache(categories, "str")}</c:strRef></c:cat><c:val><c:numRef><c:f>{esc(value_ref)}</c:f>'
                 f'{cache(values, "num")}</c:numRef></c:val>{"<c:smooth val=" + chr(34) + "0" + chr(34) + "/>" if kind == "line" else ""}</c:ser>')
    ids = '<c:axId val="111111"/><c:axId val="222222"/>'
    if kind == "pie":
        plot = f'<c:pieChart><c:varyColors val="1"/>{body}<c:firstSliceAng val="0"/></c:pieChart>'
    elif kind in ("column", "bar"):
        plot = (f'<c:barChart><c:barDir val="{"col" if kind == "column" else "bar"}"/><c:grouping val="clustered"/>'
                f'<c:varyColors val="0"/>{body}<c:gapWidth val="60"/>{ids}</c:barChart>')
    elif kind == "line":
        plot = (f'<c:lineChart><c:grouping val="standard"/><c:varyColors val="0"/>{body}<c:marker val="1"/>{ids}</c:lineChart>')
    else:
        plot = f'<c:areaChart><c:grouping val="standard"/><c:varyColors val="0"/>{body}{ids}</c:areaChart>'
    if kind != "pie":
        grey = '<a:ln w="9525"><a:solidFill><a:srgbClr val="D0D0D0"/></a:solidFill></a:ln>'
        # A bar chart draws its first category at the bottom unless its axis runs the other way.
        order = "maxMin" if kind == "bar" else "minMax"
        sides = ("l", "b") if kind == "bar" else ("b", "l")
        plot += (f'<c:catAx><c:axId val="111111"/><c:scaling><c:orientation val="{order}"/></c:scaling><c:delete val="0"/>'
                 f'<c:axPos val="{sides[0]}"/><c:numFmt formatCode="General" sourceLinked="0"/><c:majorTickMark val="none"/>'
                 f'<c:minorTickMark val="none"/><c:tickLblPos val="low"/><c:spPr>{grey}</c:spPr><c:crossAx val="222222"/>'
                 '<c:crosses val="autoZero"/></c:catAx>'
                 '<c:valAx><c:axId val="222222"/><c:scaling><c:orientation val="minMax"/></c:scaling><c:delete val="0"/>'
                 f'<c:axPos val="{sides[1]}"/><c:majorGridlines><c:spPr>{grey}</c:spPr></c:majorGridlines>'
                 f'<c:numFmt formatCode="{esc(number_format)}" sourceLinked="0"/><c:majorTickMark val="none"/>'
                 '<c:minorTickMark val="none"/><c:tickLblPos val="nextTo"/><c:spPr><a:ln><a:noFill/></a:ln></c:spPr>'
                 f'<c:crossAx val="111111"/><c:crosses val="{"max" if kind == "bar" else "autoZero"}"/>'
                 '<c:crossBetween val="between"/></c:valAx>')
    heading = '<c:autoTitleDeleted val="1"/>'
    if title:
        heading = ('<c:title><c:tx><c:rich><a:bodyPr/><a:p><a:pPr><a:defRPr b="1"/></a:pPr>'
                   f'<a:r><a:rPr lang="en-US" sz="{size + 200}" b="1"/><a:t>{esc(title)}</a:t></a:r></a:p></c:rich></c:tx>'
                   '<c:overlay val="0"/></c:title><c:autoTitleDeleted val="0"/>')
    legend = ""
    if len(series) > 1 or kind == "pie":
        legend = f'<c:legend><c:legendPos val="{"r" if kind == "pie" else "b"}"/><c:overlay val="0"/></c:legend>'
    face = f'<a:latin typeface="{esc(font)}"/>' if font else ""
    data = f'<c:externalData r:id="{workbook}"><c:autoUpdate val="0"/></c:externalData>' if workbook else ""
    return (f'<c:chartSpace xmlns:c="{CHART}" xmlns:a="{DRAWING}" xmlns:r="{OFFICE}"><c:roundedCorners val="0"/>'
            f'<c:chart>{heading}<c:plotArea><c:layout/>{plot}</c:plotArea>{legend}<c:plotVisOnly val="1"/>'
            '<c:dispBlanksAs val="gap"/></c:chart><c:spPr><a:noFill/><a:ln><a:noFill/></a:ln></c:spPr>'
            f'<c:txPr><a:bodyPr/><a:p><a:pPr><a:defRPr sz="{size}">{face}</a:defRPr></a:pPr>'
            f'<a:endParaRPr lang="en-US"/></a:p></c:txPr>{data}</c:chartSpace>')


CHART_TYPE = "application/vnd.openxmlformats-officedocument.drawingml.chart+xml"


def parts(path: str | Path) -> list[str]:
    """The names of a file's parts, such as ``word/document.xml``."""
    with zipfile.ZipFile(path) as archive:
        return archive.namelist()


def part(path: str | Path, name: str) -> str:
    """One XML part as text."""
    with zipfile.ZipFile(path) as archive:
        return archive.read(name).decode("utf-8")


#: A cell's formula, followed by its saved result.
_SAVED_RESULT = re.compile(r"(<(?:\w+:)?f\b(?:[^<>]*/>|[^<>]*>[^<]*</(?:\w+:)?f>))\s*<(?:\w+:)?v>[^<]*</(?:\w+:)?v>")


def without_results(sheet: str) -> str:
    """A worksheet part whose formulas have no saved results."""
    return _SAVED_RESULT.sub(r"\1", sheet)


def calculated_on_opening(workbook: str) -> str:
    """The workbook part with the mark that makes a program calculate every formula when it opens the file."""
    if match := re.search(r"<((?:\w+:)?)calcPr\b([^<>]*?)/?>", workbook):
        held = re.sub(r'\sfullCalcOnLoad="[^"]*"', "", match[2]).rstrip()
        return workbook[:match.start()] + f'<{match[1]}calcPr{held} fullCalcOnLoad="1"{"/" if match[0].endswith("/>") else ""}>' + workbook[match.end():]
    # The element has its place behind these.
    after = max((match.end() for match in re.finditer(r"</(?:\w+:)?(?:sheets|functionGroups|externalReferences|definedNames)>", workbook)), default=0)
    prefix = match[1] or "" if (match := re.search(r"<((?:\w+:)?)sheets\b", workbook)) else ""
    return workbook[:after] + f'<{prefix}calcPr fullCalcOnLoad="1"/>' + workbook[after:] if after else workbook


def replace(source: str | Path, target: str | Path, changes: dict[str, list[tuple[str, str]]]) -> str:
    """Copies ``source`` to ``target`` with exact replacements in the XML of some parts.

    ``changes`` maps a part's name to ``(old, new)`` pairs of XML text. Each
    old text must occur exactly once, so that a change cannot land in another
    place; every other part is copied unchanged. The two paths must differ.

    A change in a workbook's cells makes the saved results of its formulas
    out of date: they are calculated again (``recalculate``), and a formula
    that is not calculated here has no result until a program opens the file.
    """
    if Path(source).resolve() == Path(target).resolve():
        raise ValueError("write to a new file; the original is still being read")
    with zipfile.ZipFile(source) as old:
        new_parts: dict[str, bytes] = {}
        for name, pairs in changes.items():
            text = old.read(name).decode("utf-8")
            for before, after in pairs:
                if (count := text.count(before)) != 1:
                    raise ValueError(f"{name}: the text to replace occurs {count} times: {before[:120]!r}")
                text = text.replace(before, after)
            new_parts[name] = text.encode("utf-8")
        if any(name.startswith(("xl/worksheets/", "xl/sharedStrings")) for name in changes):
            import recalculate

            changed, _done, _count = recalculate.filled({name: new_parts.get(name) or old.read(name) for name in old.namelist()})
            new_parts.update(changed)
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as new:
            for info in old.infolist():
                new.writestr(info, new_parts.get(info.filename, None) or old.read(info), zipfile.ZIP_DEFLATED)
    return str(target)
