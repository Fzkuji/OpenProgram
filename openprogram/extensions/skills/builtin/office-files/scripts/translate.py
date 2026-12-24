"""Takes the texts out of a Word, PowerPoint or Excel file for a translation, and puts the translated texts in their places.

    python translate.py take in.docx texts.json
    python translate.py put in.docx translated.json out.docx de

``texts.json`` lists the texts, each once. A part with another format is
marked ``<1>...</1>``, and a picture, a field or a note ``<2/>``; a
translation has the same marks where they belong in its own order.
``translated.json`` maps each text to its translation. Styles, layout,
pictures, formulas and numbers stay as they are. The names of sheets are
translated with every reference to them, or stay when that is not safe.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from html import unescape
import io
import json
from pathlib import Path
import re
import sys
import zipfile

import cells
from markup import Element, Part, decoded
from ooxml import esc, signed, unpacked
import paragraphs
import places
import recalculate
from recalculate import _relations
import sheet_names

_LETTER = re.compile(r"[^\W\d_]")
#: What is the same in every language: an address, a file's name, a code without small letters such as ``SKU-123``.
_SAME = re.compile(r"(?:https?://|www\.)\S+|[\w.+-]+@[\w-]+\.[\w.-]+|(?=\S*\d)[A-Z0-9][A-Z0-9._/#-]*")
_RIGHT_TO_LEFT = frozenset({"ar", "fa", "he", "iw", "ur", "yi", "ps", "ug", "dv", "ckb"})
_CJK = re.compile("[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")
_LITERAL = re.compile(r'"((?:[^"]|"")*)"')
_FORMULAS = re.compile(r"(<(?:\w+:)?(?:f|formula|formula1|formula2|definedName|calculatedColumnFormula|totalsRowFormula)\b[^<>]*>)([^<]*)(</)")
_WORKBOOK = (".xlsx", ".xlsm")
#: A code in the header of a printed page: a font, a size, a colour, a side or a field.
_PAGE_CODE = re.compile(r"""(&(?:"[^"]*"|\d+|K(?:[0-9A-Fa-f]{6}|\d\d[+-]\d{3})|[A-Za-z]))""")


def wanted(text: str) -> bool:
    """Whether a text has something to translate."""
    plain = paragraphs.unmarked(text).strip()
    return bool(_LETTER.search(plain)) and not _SAME.fullmatch(plain)


def room(text: str) -> float:
    """How much room a text takes: a Chinese character is as wide as two letters."""
    plain = paragraphs.unmarked(text)
    return len(plain) + len(_CJK.findall(plain))


# ---- the places of texts -----------------------------------------------------------------------


class _File:
    """Goes through every text of a file once. ``say(text)`` returns what takes its place, or None to leave it."""

    def __init__(self, parts: dict[str, bytes]):
        self.parts = dict(parts)
        self.remarks: list[str] = []

    def paragraphs(self, part: str, rows: list[Element], say: Callable[[str], str | None], after: Callable[[Element, str, str], None] | None = None) -> bool:
        changed = False
        for row in rows:
            held = paragraphs.marked(row)
            if held is None or not wanted(held.text) or (new := say(held.text)) is None:
                continue
            paragraphs.write_marked(row, held, new)
            changed = True
            if after is not None:
                after(row, held.text, new)
        return changed

    def drawn(self, part: str, say: Callable[[str], str | None], after=None, keep: Callable[[Element], bool] | None = None) -> None:
        """The paragraphs of drawings, charts, diagrams and slides in a part, and what its pictures are said to show."""
        tree = Part(self.parts[part])
        rows = [node for node in _shown(tree.root, keep) if node.local == "p" and node.prefix != "w:"]
        changed = self.paragraphs(part, rows, say, after)
        if self.descriptions(tree, say) or changed:
            self.parts[part] = tree.data()

    def descriptions(self, tree: Part, say: Callable[[str], str | None]) -> bool:
        changed = False
        for node in tree.root.walk():
            if node.local in ("docPr", "cNvPr") and wanted(text := node.get("descr")) and "\n" not in text and (new := say(_plain(text))) is not None:
                node.set("descr", paragraphs.unmarked(new))
                changed = True
        return changed

    def title(self, say: Callable[[str], str | None]) -> None:
        """The title in the file's properties; Word shows it in the fields that name it."""
        part = "docProps/core.xml"
        if part in self.parts:
            def other(match: re.Match) -> str:
                text = unescape(match[2]).strip()
                new = say(_plain(text)) if wanted(text) else None
                return match[0] if new is None else match[1] + esc(paragraphs.unmarked(new)) + match[3]

            self.parts[part] = re.sub(r"(<dc:title\b[^<>]*>)([^<]+)(</dc:title>)", other, decoded(self.parts[part])).encode("utf-8")

    def charts(self, folder: str, say: Callable[[str], str | None]) -> None:
        """Titles and labels of charts. The labels come from a workbook in the file, which gets the same words."""
        for part in [name for name in self.parts if re.fullmatch(rf"{folder}/charts/chart[^/]*\.xml", name)]:
            self.drawn(part, say)
            books = [target for kind, target in _relations(self.parts, part).values() if kind == "package" and target in self.parts and target.endswith(_WORKBOOK)]
            words: dict[str, str] = {}

            def label(match: re.Match, words: dict[str, str] = words) -> str:
                text = unescape(match[2])
                new = say(_plain(text)) if wanted(text) else None
                if new is None:
                    return match[0]
                words[text] = paragraphs.unmarked(new)
                return match[1] + esc(words[text]) + match[3]

            xml = decoded(self.parts[part])
            xml = re.sub(r"(?s)(<(?:\w+:)?strCache>.*?</(?:\w+:)?strCache>)", lambda match: re.sub(r"(<(?:\w+:)?v>)([^<]*)(</)", label, match[0]), xml)
            if not words:
                continue
            self.parts[part] = xml.encode("utf-8")
            for book in books:
                with zipfile.ZipFile(io.BytesIO(self.parts[book])) as archive:
                    held = unpacked(archive)
                inner = _Workbook(held)
                inner.words(lambda text, known=words: known.get(paragraphs.unmarked(text)))
                stream = io.BytesIO()
                with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
                    for name, data in inner.parts.items():
                        archive.writestr(name, data)
                self.parts[book] = stream.getvalue()

    def diagrams(self, folder: str, say: Callable[[str], str | None]) -> None:
        for part in [name for name in self.parts if re.fullmatch(rf"{folder}/diagrams/(?:data|drawing)\d*\.xml", name)]:
            self.drawn(part, say)


def _plain(text: str) -> str:
    """A text without formats, written as one with marks: what looks like a mark is none."""
    return paragraphs._escaped(text)


def _shown(root: Element, keep: Callable[[Element], bool] | None) -> Iterator[Element]:
    waiting = [root]
    while waiting:
        node = waiting.pop()
        if keep is not None and not keep(node):
            continue
        yield node
        waiting.extend(reversed(node.children()))


class _Word(_File):
    def go(self, say: Callable[[str], str | None], language: str) -> None:
        file = places.File(parts=self.parts)
        turned = language.split("-")[0] in _RIGHT_TO_LEFT

        def after(row: Element, _old: str, _new: str) -> None:
            if turned:
                places._set(places._frame(row), "bidi", "", places._FRAME_ORDER)
                for run in row.walk():
                    if run.local == "r" and run.prefix == row.prefix:
                        look = run.child("rPr")
                        if look is None:
                            look = Element(run.prefix + "rPr")
                            run.held.insert(0, look)
                        places._set(look, "rtl", "", places._WORD_ORDER)

        for part in dict.fromkeys(file.names().values()):
            tree = file.tree(part)
            changed = self.paragraphs(part, file.paragraphs(part), say, after)
            if self.descriptions(tree, say) or changed:
                for node in list(tree.root.walk()):
                    if node.local == "sdtPr":  # a control tied to other data shows that data again
                        node.held = [held for held in node.held if not (isinstance(held, Element) and held.local == "dataBinding")]
                self.parts[part] = tree.data()
        folder = file.main.rpartition("/")[0]
        self.charts(folder, say)
        self.diagrams(folder, say)
        self.title(say)
        if language:
            self._language(file, folder, language)

    def _language(self, file: places.File, folder: str, language: str) -> None:
        """The language Word checks the spelling in."""
        asian = language.split("-")[0] in ("zh", "ja", "ko")
        key = "eastAsia" if asian else "bidi" if language.split("-")[0] in _RIGHT_TO_LEFT else "val"
        for part in {*file.names().values(), f"{folder}/styles.xml"} & set(self.parts):
            self.parts[part] = re.sub(rf"""(<w:lang\b[^<>]*?\bw:{key}=")[^"]*(")""", rf"\g<1>{language}\g<2>", decoded(self.parts[part])).encode("utf-8")


class _Slides(_File):
    def go(self, say: Callable[[str], str | None], language: str) -> None:
        file = places.File(parts=self.parts)
        turned = language.split("-")[0] in _RIGHT_TO_LEFT
        folder = file.main.rpartition("/")[0]
        names = file.names()
        self.grown: list[str] = []
        for name, part in names.items():
            before, now = 0.0, 0.0

            def after(row: Element, old: str, new: str) -> None:
                nonlocal before, now
                before, now = before + room(old), now + room(new)
                if turned:
                    frame = places._frame(row)
                    frame.set("rtl", "1")
                    if not frame.get("algn"):
                        frame.set("algn", "r")

            self._boxes(part, say, after)
            if name.startswith("slide") and before > 60 and now > 1.25 * before:
                self.grown.append(name.removeprefix("slide"))
        # The fixed words of a layout; those in its placeholders are shown to nobody.
        for part in [name for name in self.parts if re.fullmatch(rf"{folder}/slide(?:Layouts|Masters)/[^/]+\.xml", name)]:
            self.drawn(part, say, keep=lambda node: not (node.local == "sp" and node.child("nvSpPr", "nvPr", "ph") is not None))
        for part in [name for name in self.parts if re.fullmatch(rf"{folder}/comments/[^/]+\.xml", name)]:
            self.drawn(part, say)
        self.charts(folder, say)
        self.diagrams(folder, say)
        self.title(say)
        if self.grown:
            self.remarks.append(f"The text of slide{'s' if len(self.grown) > 1 else ''} {', '.join(self.grown)} is more than a quarter longer than before; look whether it still fits.")

    def _boxes(self, part: str, say: Callable[[str], str | None], after) -> None:
        tree = Part(self.parts[part])
        changed = self.descriptions(tree, say)
        for box in [node for node in tree.root.walk() if node.local == "txBody"]:
            rows = [node for node in box.children() if node.local == "p"]
            sizes = [0.0, 0.0]

            def own(row: Element, old: str, new: str, held: list[float] = sizes) -> None:
                held[0], held[1] = held[0] + room(old), held[1] + room(new)
                after(row, old, new)

            if self.paragraphs(part, rows, say, own):
                changed = True
                frame = box.child("bodyPr")
                # A program that lays out the text makes it smaller until it fits.
                if sizes[1] > 1.1 * sizes[0] and frame is not None and not any(node.local in ("normAutofit", "spAutoFit", "noAutofit") for node in frame.children()):
                    at = next((index for index, node in enumerate(frame.held) if isinstance(node, Element) and node.local in ("scene3d", "sp3d", "flatTx", "extLst")), len(frame.held))
                    frame.held.insert(at, Element((rows[0].prefix if rows else "a:") + "normAutofit"))
        if changed:
            self.parts[part] = tree.data()


class _Workbook(_File):
    def __init__(self, parts: dict[str, bytes]):
        super().__init__(parts)
        self.book = cells.Book(self.parts)

    def go(self, say: Callable[[str], str | None], language: str) -> None:
        titles = self.titles(say)
        self.words(say)
        for part in [name for name in self.parts if re.fullmatch(r"xl/(?:drawings/drawing|charts/chart)[^/]*\.xml", name)]:
            self.drawn(part, say)
        self.diagrams("xl", say)
        for part in [name for name in self.parts if re.fullmatch(r"xl/comments[^/]*\.xml", name)]:
            tree = Part(self.parts[part])
            if self.paragraphs(part, [node for node in tree.root.walk() if node.local == "text"], say):
                self.parts[part] = tree.data()
        for part in [name for name in self.parts if re.fullmatch(r"xl/threadedComments/[^/]+\.xml", name)]:
            self.threads(part, say)
        for part in self.book.sheets.values():
            self.pages(part, say)
        self.title(say)
        if language.split("-")[0] in _RIGHT_TO_LEFT:
            for part in self.book.sheets.values():
                self.parts[part] = re.sub(r"<((?:\w+:)?)sheetView\b(?![^<>]*rightToLeft)", r'<\1sheetView rightToLeft="1"', decoded(self.parts[part])).encode("utf-8")
        self.parts = sheet_names.rename(self.parts, self.book.main, titles)

    def titles(self, say: Callable[[str], str | None]) -> dict[str, str]:
        """The names of the sheets with their new ones; empty when they must stay."""
        old = [name for name in sheet_names.names(self.parts, self.book.main) if wanted(name)]
        why = sheet_names.kept_because(self.parts, self.book.main) if old else ""
        if why:
            self.remarks.append(f"The names of the sheets stay as they are: {why}.")
            return {}
        said = {name: new for name in old if (new := say(_plain(name))) is not None}
        # A name that stays is not free for another sheet.
        taken = {name.casefold() for name in sheet_names.names(self.parts, self.book.main) if name not in said}
        found: dict[str, str] = {}
        for name, new in said.items():
            text = " ".join(paragraphs.unmarked(new).split())
            found[name] = sheet_names.name_from(text, name, taken)
            taken.add(found[name].casefold())
        changed = {name: new for name, new in found.items() if name != new}
        if changed:
            shown = [f"{name} = {new}" for name, new in list(changed.items())[:20]]
            more = f"; and {len(changed) - 20} more" if len(changed) > 20 else ""
            self.remarks.append(f"New names of sheets, also in the formulas, charts and links of the file: {'; '.join(shown)}{more}.")
        return changed

    def threads(self, part: str, say: Callable[[str], str | None]) -> None:
        """The comments of Excel 365. One that names a person keeps its language: the name is found by its position."""
        def other(match: re.Match) -> str:
            text = unescape(match[2])
            new = say(_plain(text)) if wanted(text) else None
            return match[0] if new is None else match[1] + esc(paragraphs.unmarked(new)) + match[3]

        xml = decoded(self.parts[part])
        rows = re.split(r"(?s)(<threadedComment\b.*?</threadedComment>)", xml)
        self.parts[part] = "".join(row if "<mention" in row else re.sub(r"(<text\b[^<>]*>)([^<]+)(</text>)", other, row) for row in rows).encode("utf-8")

    def pages(self, part: str, say: Callable[[str], str | None]) -> None:
        """The header and footer of a sheet's printed pages: words between codes such as ``&L`` and ``&P``."""
        def other(match: re.Match) -> str:
            pieces = _PAGE_CODE.split(unescape(match[2]).replace("&&", "\ue000"))  # && is the character itself
            for at in range(0, len(pieces), 2):  # the odd ones are the codes
                text = pieces[at].replace("\ue000", "&")
                if wanted(text) and (new := say(_plain(text.strip()))) is not None:
                    said = paragraphs.unmarked(new).replace("&", "&&")
                    # A digit after a size, or after a colour, would become a part of it.
                    space = " " if at and pieces[at - 1][-1:].isalnum() and said[:1].isalnum() and re.search(r"\d$|^&K", pieces[at - 1]) else ""
                    pieces[at] = text[:len(text) - len(text.lstrip())] + space + said + text[len(text.rstrip()):]
            whole = "".join(pieces).replace("\ue000", "&&")
            if len(whole) > 255:
                self.remarks.append("A page header or footer stays in its language: it is longer than Excel allows when translated.")
                return match[0]
            return match[1] + esc(whole) + match[3]

        self.parts[part] = re.sub(r"(<(?:\w+:)?(?:odd|even|first)(?:Header|Footer)\b[^<>]*>)([^<]+)(</)", other, decoded(self.parts[part])).encode("utf-8")

    def words(self, say: Callable[[str], str | None]) -> None:
        """The texts of the cells, and the same words wherever formulas, filters, lists and pivot tables compare with them."""
        known: dict[str, str] = {}

        def of_cell(text: str) -> str | None:
            new = say(text)
            if new is not None:
                known[paragraphs.unmarked(text).strip()] = paragraphs.unmarked(new).strip()
            return new

        strings = next((target for kind, target in self.book.links.values() if kind == "sharedStrings"), "")
        if strings in self.parts:
            tree = Part(self.parts[strings])
            if self.paragraphs(strings, tree.root.children(), of_cell):
                self.parts[strings] = tree.data()
        for part in self.book.sheets.values():
            xml = decoded(self.parts[part])

            def inline(match: re.Match, part: str = part) -> str:
                tree = Part(match[0])
                return tree.root.xml() if self.paragraphs(part, [tree.root], of_cell) else match[0]

            xml = re.sub(r"(?s)<((?:\w+:)?)is\b[^<>]*>.*?</\1is>", inline, xml)

            def listed(match: re.Match) -> str:
                """The choices of a cell, written as one text with commas."""
                items = unescape(match[2])[1:-1].split(",")
                new = [say(_plain(item.strip())) if wanted(item) else None for item in items]
                texts = [item if said is None else paragraphs.unmarked(said).replace(",", " ").replace('"', '""') for item, said in zip(items, new)]
                whole = ",".join(texts)
                if whole == ",".join(items):
                    return match[0]
                if len(whole) > 255:
                    self.remarks.append("A list of choices in a cell stays in its language: it is longer than Excel allows when translated.")
                    return match[0]
                known.update({item.strip(): text for item, text in zip(items, texts)})
                return match[1] + esc(f'"{whole}"') + match[3]

            xml = re.sub(r'''(?s)(<(?:\w+:)?dataValidation\b(?=[^<>]*\btype="list")[^<>]*>\s*<(?:\w+:)?formula1>)((?:"|&quot;)[^<]*(?:"|&quot;))(</)''', listed, xml)
            self.parts[part] = xml.encode("utf-8")
        if not known:
            return
        low = {text.casefold(): new for text, new in known.items()}
        self._headers(low)

        def literal(match: re.Match) -> str:
            new = low.get(match[1].replace('""', '"').strip().casefold())
            return match[0] if new is None else '"' + new.replace('"', '""') + '"'

        def formula(match: re.Match) -> str:
            text = unescape(match[2])
            new = _LITERAL.sub(literal, text)
            return match[0] if new == text else match[1] + esc(new) + match[3]

        def value(match: re.Match) -> str:
            new = low.get(unescape(match[2]).strip().casefold())
            return match[0] if new is None else match[1] + esc(new) + match[3]

        for part in list(self.parts):
            if part == self.book.main or re.fullmatch(r"xl/(?:worksheets|tables|charts)/[^/]+\.xml", part):
                xml = decoded(self.parts[part])
                xml = _FORMULAS.sub(formula, xml)
                xml = re.sub(r'''(<(?:\w+:)?filter\b[^<>]*?\bval=")([^"]*)(")''', value, xml)
                xml = re.sub(r'''(<(?:\w+:)?cfRule\b[^<>]*?\btext=")([^"]*)(")''', value, xml)
                self.parts[part] = xml.encode("utf-8")
            elif re.fullmatch(r"xl/pivotCache/pivotCacheDefinition[^/]*\.xml", part):
                xml = decoded(self.parts[part])
                xml = re.sub(r'''(<(?:\w+:)?cacheField\b[^<>]*?\bname=")([^"]*)(")''', value, xml)
                xml = re.sub(r'''(<(?:\w+:)?s\b[^<>]*?\bv=")([^"]*)(")''', value, xml)
                if "refreshOnLoad=" not in xml:
                    xml = re.sub(r"<((?:\w+:)?)pivotCacheDefinition\b", r'<\1pivotCacheDefinition refreshOnLoad="1"', xml, count=1)
                self.parts[part] = xml.encode("utf-8")
            elif re.fullmatch(r"xl/pivotTables/[^/]+\.xml", part):
                self.parts[part] = re.sub(r'''(<(?:\w+:)?(?:dataField|pivotField)\b[^<>]*?\bname=")([^"]*)(")''', value, decoded(self.parts[part])).encode("utf-8")
        self.book.parts = self.parts

    def _headers(self, low: dict[str, str]) -> None:
        """The names of a table's columns are those of its first row, each once."""
        self.book.parts, self.book._strings = self.parts, None
        for title, part in self.book.sheets.items():
            for kind, held in _relations(self.parts, part).values():
                if kind != "table" or held not in self.parts:
                    continue
                table = Part(self.parts[held])
                if table.root.get("headerRowCount", "1") == "0":
                    continue
                top, left, _bottom, right = cells.area(table.root.get("ref"))
                taken: set[str] = set()
                for column in range(left, right + 1):
                    said = self.book.cell(title, top, column)
                    if said.casefold() in taken:
                        number = next(number for number in range(2, 1000) if f"{said} {number}".casefold() not in taken)
                        said = f"{said} {number}"
                        self.book.parts = self.parts
                        self._set(title, top, column, said)
                    taken.add(said.casefold())
                self.book.parts = self.parts
                self.book._headers(title, {(top, column): None for column in range(left, right + 1)})
                self.parts = self.book.parts

    def _set(self, title: str, row: int, column: int, text: str) -> None:
        """Another text in one cell, without a look at its table, whose names are not put in order yet."""
        part = self.book.sheets[title]
        ref = cells.name(row, column)

        def other(match: re.Match) -> str:
            p, given = match[1], re.sub(r'\st="[^"]*"', "", match[2])
            return f'<{p}c{given} t="inlineStr"><{p}is><{p}t>{esc(text)}</{p}t></{p}is></{p}c>'

        cell = rf'<((?:\w+:)?)c\b((?=[^<>]*\sr="{ref}")[^<>]*?)(?:/>|>.*?</\1c>)'
        self.parts[part] = re.sub(cell, other, decoded(self.parts[part]), count=1, flags=re.DOTALL).encode("utf-8")


# ---- take and put ----------------------------------------------------------------------------------------


def _opened(path: str | Path) -> _File:
    with zipfile.ZipFile(path) as archive:
        parts = unpacked(archive)
    kind = places.File(parts=parts).kind
    return {"word": _Word, "powerpoint": _Slides, "excel": _Workbook}[kind](parts)


def take(path: str | Path) -> list[str]:
    """The texts of the file in their order, each once."""
    found: dict[str, None] = {}

    def say(text: str) -> None:
        found.setdefault(text)

    _opened(path).go(say, "")
    return list(found)


def put(source: str | Path, target: str | Path, translated: dict[str, str], language: str = "") -> dict:
    """Writes ``target`` with the translations in their places: ``{"put": texts that changed, "left": texts without a translation, "remarks": [...]}``.

    ``language`` is a code such as ``de`` or ``zh-CN``. A translation whose
    marks differ from those of its text is not taken. The new file is checked
    as after any change, and the results of a workbook's formulas are
    compared with those it had.
    """
    done, left = set(), {}
    file = _opened(source)

    def say(text: str) -> str | None:
        new = translated.get(text)
        if new is None or paragraphs.fault(text, new):
            left.setdefault(text, "it has no translation" if new is None else paragraphs.fault(text, new))
            return None
        done.add(text)
        return new

    file.go(say, language)
    parts = file.parts
    if isinstance(file, _Workbook):
        with zipfile.ZipFile(source) as archive:
            before = _numbers(unpacked(archive))
        changed, _done, _count = recalculate.filled(parts)
        parts = {**parts, **changed}
        now = _numbers(parts)
        called = {part: title for title, part in cells.Book(parts).sheets.items()}
        wrong = [f"{called[part]}!{ref}" for (part, ref), value in before.items() if (part, ref) in now and now[part, ref] != value]
        if wrong:
            file.remarks.append(f"{len(wrong)} formula{'s have' if len(wrong) > 1 else ' has'} another result than before ({', '.join(wrong[:8])}): "
                                "they compare with words that are translated now; look at them.")
    places._checked(source, target, parts)
    if signed(parts):
        file.remarks.append("The original is digitally signed. Its signature does not hold for the translation.")
    return {"put": len(done), "left": left, "remarks": list(dict.fromkeys(file.remarks))}


def _numbers(parts: dict[str, bytes]) -> dict[tuple[str, str], float | str]:
    """The results of the formulas that are numbers, by the part of their sheet and their cell."""
    changed, _done, _count = recalculate.filled(parts)
    parts = {**parts, **changed}
    book = cells.Book(parts)
    out = {}
    for part in book.sheets.values():
        for match in recalculate._CELL.finditer(decoded(parts[part])):
            if recalculate._FORMULA.search(match["held"] or "") and recalculate._given(match["given"], "t") in ("", "n", "e") \
                    and (value := recalculate._VALUE.search(match["held"])):
                try:
                    out[part, recalculate._given(match["given"], "r")] = round(float(value[1]), 9)
                except ValueError:
                    out[part, recalculate._given(match["given"], "r")] = value[1]
    return out


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "take":
        Path(sys.argv[3]).write_text(json.dumps(take(sys.argv[2]), ensure_ascii=False, indent=0), encoding="utf-8")
    elif len(sys.argv) in (5, 6) and sys.argv[1] == "put":
        answer = put(sys.argv[2], sys.argv[4], json.loads(Path(sys.argv[3]).read_text(encoding="utf-8")), *sys.argv[5:])
        print(json.dumps(answer, ensure_ascii=True))
    else:
        print(__doc__)
        sys.exit(2)
