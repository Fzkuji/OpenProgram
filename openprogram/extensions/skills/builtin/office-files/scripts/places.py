"""Reads and changes one place of a Word, PowerPoint or Excel file; everything else stays as it is.

    p12, p12-p14          paragraphs of a Word document, counted from 1 through its tables and text boxes
    header1:p2            a paragraph of another part: header1, footer1, footnotes, endnotes, comments
    slide3:p4, slide3     a paragraph of the third slide, or all of them; notes3:p1 is in its speaker notes
    'Sheet 1'!B2:D5       cells of a workbook

The file viewer and the ``read`` tool name the places the same way.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sys
import zipfile

import check
from markup import Element, Part, decoded, fragment
from ooxml import SIGNED, signed, unpacked
import paragraphs
from recalculate import _relations

_PLACE = re.compile(r"(?:(?P<part>[\w.-]+):)?p(?P<first>\d+)(?:\s*[-–]\s*p?(?P<last>\d+))?")
_OTHER = frozenset({"header", "footer", "footnotes", "endnotes", "comments"})


class Xml(str):
    """The XML that takes the place of a paragraph, for a change that is more than another text."""


class File:
    """The parts of a file while some of its places are read or changed."""

    def __init__(self, path: str | Path | None = None, parts: dict[str, bytes] | None = None):
        if parts is None:
            with zipfile.ZipFile(path) as archive:
                parts = unpacked(archive)
        self.parts = parts
        self.main = next((target for kind, target in _relations(self.parts, "").values() if kind == "officeDocument"), "")
        self.links = _relations(self.parts, self.main)
        self.kind = next((kind for folder, kind in (("word/", "word"), ("ppt/", "powerpoint"), ("xl/", "excel")) if self.main.startswith(folder)), "")
        if not self.kind:
            # The folder's name is a habit; the root of the main part says what the file is.
            names = {"document": "word", "presentation": "powerpoint", "workbook": "excel"}
            self.kind = names.get(Part(self.parts[self.main]).root.local if self.main in self.parts else "", "")
        if not self.kind:
            raise ValueError("the file is no .docx, .pptx or .xlsx")
        self.trees: dict[str, Part] = {}
        #: What each paragraph of a part is held by.
        self._above: dict[str, dict[int, Element]] = {}
        self._rows: dict[str, list[Element]] = {}
        self.changed: set[str] = set()

    # ---- parts

    def names(self) -> dict[str, str]:
        """The parts that hold paragraphs, by the name a place gives them; the text of a Word document has the name ""."""
        if self.kind == "word":
            return {"": self.main, **{part.rpartition("/")[2].removesuffix(".xml"): part for kind, part in self.links.values() if kind in _OTHER and part in self.parts}}
        if self.kind == "excel":
            return {}
        found = {}
        root = self.tree(self.main).root
        slides = [node for held in root.children() if held.local == "sldIdLst" for node in held.children() if node.local == "sldId"]
        for number, node in enumerate(slides, 1):
            relation = re.search(r"""\s\w+:id\s*=\s*["']([^"']+)["']""", node.given)
            part = self.links.get(relation[1] if relation else "", ("", ""))[1]
            if part not in self.parts:
                continue
            found[f"slide{number}"] = part
            for kind, notes in _relations(self.parts, part).values():
                if kind == "notesSlide" and notes in self.parts:
                    found[f"notes{number}"] = notes
        return found

    def part(self, name: str) -> str:
        found = self.names()
        wanted = name.removesuffix(".xml")
        if wanted not in found:
            listed = ", ".join(key or "the document itself" for key in found)
            raise ValueError(f"there is no part {name!r}; the parts are {listed}")
        return found[wanted]

    def tree(self, part: str) -> Part:
        if part not in self.trees:
            self.trees[part] = Part(self.parts[part])
        return self.trees[part]

    def paragraphs(self, part: str) -> list[Element]:
        """Every paragraph of the part, in the order of the file."""
        if part not in self._rows:
            rows, above = [], {}
            root = self.tree(part).root
            # A Word paragraph has the prefix of the part's root; the text of a drawing has another.
            prefix = root.prefix if self.kind == "word" else None
            for node in root.walk():
                for child in node.children():
                    above[id(child)] = node
                if node.local == "p" and (node.prefix == prefix if prefix is not None else node.prefix != root.prefix or not root.prefix):
                    rows.append(node)
            self._rows[part], self._above[part] = rows, above
        return self._rows[part]

    # ---- places

    def found(self, place: str) -> tuple[str, str, int, int]:
        """``(name of the part, part, first paragraph, last paragraph)``."""
        text = place.strip()
        if self.kind == "powerpoint" and re.fullmatch(r"(?:slide|notes)\d+", text):
            part = self.part(text)
            return text, part, 1, len(self.paragraphs(part))
        match = _PLACE.fullmatch(text)
        if match is None:
            shape = "slide3:p4" if self.kind == "powerpoint" else "p12 or header1:p2"
            raise ValueError(f"not a place of this file: {place!r}; write it like {shape}")
        name = (match["part"] or "").removesuffix(".xml")
        part = self.part(name)
        first, last = int(match["first"]), int(match["last"] or match["first"])
        count = len(self.paragraphs(part))
        if not 1 <= first <= last <= count:
            raise ValueError(f"{place}: {name or 'the document'} has the paragraphs p1 to p{count}")
        return name, part, first, last

    def twins(self, part: str, paragraph: Element) -> list[Element]:
        """The same paragraph in the copy a text box keeps for older versions of Word."""
        above = self._above[part]
        node, choice = paragraph, None
        while (node := above.get(id(node))) is not None:
            if node.local in ("Choice", "Fallback"):
                choice = node
            elif node.local == "AlternateContent" and choice is not None:
                break
        if node is None or choice is None:
            return []
        rows = self.paragraphs(part)
        known = {id(row) for row in rows}
        inside = [row for row in choice.walk() if id(row) in known]
        at = next(index for index, row in enumerate(inside) if row is paragraph)
        others = [[row for row in held.walk() if id(row) in known] for held in node.children() if held is not choice]
        return [rows_[at] for rows_ in others if len(rows_) == len(inside)
                and paragraphs.text(rows_[at]) == paragraphs.text(paragraph)]

    # ---- changes

    def put(self, part: str, paragraph: Element, value: str | list[str] | None) -> None:
        for target in [paragraph, *self.twins(part, paragraph)]:
            self._put(part, target, value)
        self.changed.add(part)

    def _put(self, part: str, paragraph: Element, value: str | list[str] | None) -> None:
        holder = self._above[part][id(paragraph)]
        if isinstance(value, Xml):
            made = fragment(value)
            if not made or any(node.local != paragraph.local and node.local not in ("tbl", "sdt") for node in made):
                raise ValueError("the XML must be one or more paragraphs or tables of this file's own kind")
            self._instead(holder, paragraph, made)
        elif value is None:
            self._remove(holder, paragraph)
        elif isinstance(value, str):
            paragraphs.write(paragraph, value)
        else:
            if not value:
                raise ValueError("an empty list; give None to delete the paragraph")
            rows = [paragraph]
            plain = paragraph.copy()
            for _text in value[1:]:
                rows.append(_like(plain))
            paragraphs.write(paragraph, value[0])
            for row, text in zip(rows[1:], value[1:]):
                paragraphs.write(row, text)
            section = paragraph.child("pPr", "sectPr")
            if section is not None:  # the end of a section belongs to the last paragraph of it
                paragraph.child("pPr").held.remove(section)
                _frame(rows[-1]).held.append(section)
            self._instead(holder, paragraph, rows)

    def _instead(self, holder: Element, paragraph: Element, nodes: list[Element]) -> None:
        at = next(index for index, node in enumerate(holder.held) if node is paragraph)
        holder.held[at:at + 1] = nodes

    def _remove(self, holder: Element, paragraph: Element) -> None:
        open_ = [node for node in paragraph.walk() if node.local == "fldChar"]
        if sum({"begin": 1, "end": -1}.get(node.get("fldCharType"), 0) for node in open_):
            raise ValueError("the paragraph begins or ends a field, such as a table of contents, that goes on in other paragraphs; "
                             "delete all of them with ooxml.replace, or give the paragraph an empty text")
        rows = [node for node in holder.children() if node.local == paragraph.local]
        needed = holder.local in ("tc", "txbxContent", "txBody", "footnote", "endnote", "comment", "hdr", "ftr", "sdtContent") and (
            len(rows) == 1 or holder.local == "tc" and holder.children()[-1] is paragraph and holder.children()[-2].local == "tbl")
        if needed or paragraph.child("pPr", "sectPr") is not None:
            paragraphs.empty(paragraph)
            return
        marks = [node for node in paragraph.walk() if node.local.endswith(("RangeStart", "RangeEnd")) or node.local in ("bookmarkStart", "bookmarkEnd")]
        numbers = [node.get("id") for node in marks]
        self._instead(holder, paragraph, [node for node in marks if numbers.count(node.get("id")) == 1])

    def data(self) -> dict[str, bytes]:
        """The parts with the changes."""
        return {**self.parts, **{part: self.trees[part].data() for part in self.changed}}


def _frame(paragraph: Element) -> Element:
    frame = paragraph.child("pPr")
    if frame is None:
        frame = Element(paragraph.prefix + "pPr")
        paragraph.held.insert(0, frame)
    return frame


def _like(paragraph: Element) -> Element:
    """A paragraph of the same format, without a content of its own."""
    made = paragraph.copy()
    made.drop(r"\w+:(?:paraId|textId)")
    section = made.child("pPr", "sectPr")
    if section is not None:
        made.child("pPr").held.remove(section)
    run = next((node for node in made.walk() if node.local == "r" and node.child("rPr") is not None), None)
    made.held = [node for node in made.children() if node.local in ("pPr", "endParaRPr")]
    if run is not None:
        # A run without a text gives the format of the text that is written next.
        at = next((index for index, node in enumerate(made.held) if node.local == "endParaRPr"), len(made.held))
        made.held.insert(at, Element(run.name, run.given, [run.child("rPr").copy()]))
    return made


def saved(source: str | Path, target: str | Path, parts: dict[str, bytes]) -> str:
    """Writes a copy of ``source`` with these parts; one that is not among them is left out."""
    if Path(source).resolve() == Path(target).resolve():
        raise ValueError("write to a new file; the original is still being read")
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as new:
        known = set()
        for info in old.infolist():
            known.add(info.filename)
            if info.filename in parts:
                new.writestr(info, parts[info.filename], zipfile.ZIP_DEFLATED)
        for name in parts.keys() - known:
            new.writestr(name, parts[name], zipfile.ZIP_DEFLATED)
    return str(target)


def _cells(place: str) -> tuple[str, str]:
    sheet, separator, ref = place.strip().rpartition("!")
    if not separator:
        raise ValueError(f"not cells of a workbook: {place!r}; write them like 'Sheet 1'!B2:D5")
    return (sheet[1:-1].replace("''", "'") if sheet[:1] == sheet[-1:] == "'" else sheet), ref


def read(path: str | Path, place: str) -> list[tuple[str, str]]:
    """``(place, text)`` of each paragraph or cell. An object in a text, such as a picture, a note or a field, reads ``\\ufffc``."""
    file = File(path)
    if file.kind == "excel":
        import cells

        book = cells.Book(file.parts)
        sheet, ref = _cells(place)
        name = book.sheet(sheet)
        top, left, bottom, right = cells.area(ref)
        if (bottom - top + 1) * (right - left + 1) > 5000:
            raise ValueError(f"{place} has more than 5000 cells; name a smaller range")
        shown = "'" + name.replace("'", "''") + "'" if re.search(r"\W|^\d", name) else name
        held = book.said(name, top, left, bottom, right)
        return [(f"{shown}!{cells.name(row, column)}", held.get((row, column), "")) for row in range(top, bottom + 1) for column in range(left, right + 1)]
    name, part, first, last = file.found(place)
    rows = file.paragraphs(part)
    return [(f"{name}{':' if name else ''}p{number}", paragraphs.text(rows[number - 1])) for number in range(first, last + 1)]


def find(path: str | Path, words: str, limit: int = 50) -> list[tuple[str, str]]:
    """``(place, text)`` of the paragraphs or cells that say these words, whatever their case; "" finds all of them."""
    file, wanted, out = File(path), _plain(words).casefold(), []
    if file.kind == "excel":
        import cells

        book = cells.Book(file.parts)
        for sheet in book.sheets:
            shown = "'" + sheet.replace("'", "''") + "'"
            out += [(f"{shown}!{cells.name(*at)}", text) for at, text in book.said(sheet, 1, 1, 1 << 20, 1 << 14).items() if wanted in _plain(text).casefold()]
            if len(out) >= limit:
                break
        return out[:limit]
    for name, part in file.names().items():
        for number, row in enumerate(file.paragraphs(part), 1):
            if (text := paragraphs.text(row)).strip() and wanted in _plain(text).casefold():
                out.append((f"{name}{':' if name else ''}p{number}", text))
                if len(out) >= limit:
                    return out
    return out


def xml(path: str | Path, place: str) -> str:
    """The XML of the paragraphs of a place, to give back as :class:`Xml` in a change."""
    file = File(path)
    if file.kind == "excel":
        raise ValueError("the format of cells is changed with places.format")
    _name, part, first, last = file.found(place)
    return "".join(row.xml() for row in file.paragraphs(part)[first - 1:last])


def change(source: str | Path, target: str | Path, changes: dict[str, object], *, expected: dict[str, str] | None = None) -> list[str]:
    """Copies ``source`` to ``target`` with other contents at some places; returns ``place: old -> new`` for each.

    A paragraph takes a text, a list of texts (it becomes as many
    paragraphs), None (it is deleted) or :class:`Xml`. Words that stay keep
    their format, and new ones take the format of those they replace. A cell
    takes a number, a text, True or False, a date, a formula with ``=`` or
    None; a range takes rows of these, or one value for every cell.
    ``expected`` names the text that a place must have now, so that a file
    changed in the meantime is not changed in the wrong place. The formulas
    of a workbook are calculated again. The new file is read again and
    checked; a new problem in it raises ValueError and leaves no file.
    """
    for place, text in (expected or {}).items():
        now = "\n".join(said for _place, said in read(source, place))
        if _plain(now) != _plain(text):
            raise ValueError(f"{place} now says {now[:300]!r}, not {text[:300]!r}: the file was changed; read it again")
    file = File(source)
    if file.kind == "excel":
        report = _change_cells(file, changes)
        parts = file.parts
    else:
        report, targets, taken = [], [], set()
        for place, value in changes.items():
            _name, part, first, last = file.found(place)
            rows = file.paragraphs(part)[first - 1:last]
            if any(id(row) in taken for row in rows):
                raise ValueError(f"{place} is changed twice")
            taken |= {id(row) for row in rows}
            before = "\n".join(paragraphs.text(row) for row in rows)
            values: list = [value]
            if len(rows) > 1:
                if isinstance(value, list) and len(value) >= len(rows):
                    values = [*value[:len(rows) - 1], value[len(rows) - 1:] if len(value) > len(rows) else value[-1]]
                elif isinstance(value, list):
                    values = [*value, *[None] * (len(rows) - len(value))]
                else:
                    values = [value, *[None] * (len(rows) - 1)]
            targets += [(part, row, own) for row, own in zip(rows, values)]
            after = "\n".join(value) if isinstance(value, list) else "(deleted)" if value is None else "(other XML)" if isinstance(value, Xml) else str(value)
            report.append(f"{place}: {before!r} -> {after!r}")
        for part, row, value in targets:
            if value is not None and not isinstance(value, (str, list)):
                raise ValueError(f"a paragraph takes a text, a list of texts, Xml or None, not {type(value).__name__}")
            file.put(part, row, value)
        parts = file.data()
    _checked(source, target, parts)
    return [*report, SIGNED] if signed(parts) else report


def _plain(text: str) -> str:
    return re.sub(r"[\s\ufffc]+", " ", text).strip()


def _change_cells(file: File, changes: dict[str, object]) -> list[str]:
    import cells
    import recalculate

    book = cells.Book(file.parts)
    wanted: dict[str, dict[tuple[int, int], object]] = {}
    for place, value in changes.items():
        sheet, ref = _cells(place)
        top, left, bottom, right = cells.area(ref)
        high, wide = bottom - top + 1, right - left + 1
        if isinstance(value, (list, tuple)):
            rows = [list(row) if isinstance(row, (list, tuple)) else [row] for row in value]
            if high == 1 and len(rows) == wide and all(len(row) == 1 for row in rows):
                rows = [[row[0] for row in rows]]
            if len(rows) != high or any(len(row) != wide for row in rows):
                raise ValueError(f"{place} has {high} rows of {wide} cells; give as many values")
        else:
            rows = [[value] * wide for _row in range(high)]
        own = wanted.setdefault(book.sheet(sheet), {})
        for down, row in enumerate(rows):
            for along, item in enumerate(row):
                own[top + down, left + along] = item
    report = []
    for sheet, values in wanted.items():
        rows_, columns = [row for row, _column in values], [column for _row, column in values]
        before = book.said(sheet, min(rows_), min(columns), max(rows_), max(columns))
        book.change(sheet, values)
        report += [f"{sheet}!{cells.name(*at)}: {before.get(at, '')!r} -> {'' if value is None else value!r}" for at, value in sorted(values.items())]
    changed, done, count = recalculate.filled(book.parts)
    file.parts = {**book.parts, **changed}
    if count:
        report.append(f"{done} of {count} formulas calculated again")
    return report


def _checked(source: str | Path, target: str | Path, parts: dict[str, bytes]) -> None:
    saved(source, target, parts)
    found = check.problems(target)
    known = check.problems(source) if found else []
    new = [problem for problem in found if problem not in known]
    if new:
        Path(target).unlink()
        raise ValueError("the change would damage the file: " + "; ".join(new[:5]))


# ---- what a place looks like ------------------------------------------------------------------

#: What a program writes into a paragraph on its own, and what a chart or picture is numbered with.
_NOISE = re.compile(r"""\s(?:\w+:)?(?:rsid\w*|paraId|textId|anchorId|editId|dirty|err)\s*=\s*(?:"[^"]*"|'[^']*')""")
#: More cells than this are not compared.
_MOST_CELLS = 20_000


def looks(path: str | Path) -> dict[str, str]:
    """A short code of the look of each paragraph (``p12``) or cell (``Sheet 1!2:3``, row and column).

    Two states of a file that say the same at a place look different there
    when the codes differ. A paragraph's style counts with what it is based on.
    """
    file = File(path)

    def code(text: str) -> str:
        return hashlib.sha256(_NOISE.sub("", text).encode("utf-8", "surrogatepass")).hexdigest()[:8]

    if file.kind == "excel":
        return _cell_looks(file, code)
    styles = _style_looks(file)
    out = {}
    for name, part in file.names().items():
        for number, row in enumerate(file.paragraphs(part), 1):
            frame = row.child("pPr")
            named = [node.get("val") for node in row.walk() if node.local in ("pStyle", "rStyle")] or [""]
            said = [frame.xml() if frame is not None else "", *(text + "\0" + look for text, look in paragraphs.look_of(row)), *(styles.get(style, "") for style in named)]
            out[f"{name}{':' if name else ''}p{number}"] = code("\1".join(said))
    return out


def _style_looks(file: File) -> dict[str, str]:
    """The XML of each style of a Word document with those it is based on; "" is the usual style of a paragraph."""
    part = next((target for kind, target in file.links.values() if kind == "styles"), "")
    if part not in file.parts:
        return {}
    held = {node.get("styleId"): node for node in Part(file.parts[part]).root.children() if node.local == "style"}
    out = {}
    for name, node in held.items():
        chain: dict[str, Element] = {}
        above: Element | None = node
        while above is not None and above.get("styleId") not in chain:
            chain[above.get("styleId")] = above
            based = above.child("basedOn")
            above = held.get(based.get("val")) if based is not None else None
        out[name] = "".join(own.xml() for style in chain.values() for own in style.children() if own.local in ("pPr", "rPr", "tblPr", "tcPr"))
        if node.get("type") == "paragraph" and node.get("default") in ("1", "true"):
            out[""] = out[name]
    return out


def _cell_looks(file: File, code) -> dict[str, str]:
    import cells

    book = cells.Book(file.parts)
    part = next((target for kind, target in file.links.values() if kind == "styles"), "")
    if part not in file.parts:
        return {}
    root = Part(file.parts[part]).root
    lists = {held.local: held.children() for held in root.children()}
    lists = {name: lists.get(name, []) for name in ("fonts", "fills", "borders", "cellXfs", "numFmts")}
    formats = {node.get("numFmtId"): node.get("formatCode") for node in lists["numFmts"]}
    codes = {}
    for number, own in enumerate(lists["cellXfs"]):
        said = [own.child(name).xml() if own.child(name) is not None else "" for name in ("alignment", "protection")]
        for name, key in (("fonts", "fontId"), ("fills", "fillId"), ("borders", "borderId")):
            at = own.get(key, "0")
            said.append(lists[name][int(at)].xml() if at.isdigit() and int(at) < len(lists[name]) else "")
        codes[str(number)] = code("\1".join([*said, formats.get(own.get("numFmtId"), own.get("numFmtId", "0"))]))
    out: dict[str, str] = {}
    for title, sheet in book.sheets.items():
        for match in cells._CELL.finditer(decoded(file.parts[sheet])):
            ref = cells._given(match["given"], "r")
            if not ref:
                return {}
            row, column = cells.corner(ref)
            out[f"{title}!{row}:{column}"] = codes.get(cells._given(match["given"], "s") or "0", "")
            if len(out) > _MOST_CELLS:
                return {}
    return out


# ---- formats ------------------------------------------------------------------

_WORD_ORDER = ("rStyle rFonts b bCs i iCs caps smallCaps strike dstrike outline shadow emboss imprint noProof snapToGrid vanish webHidden "
               "color spacing w kern position sz szCs highlight u effect bdr shd fitText vertAlign rtl cs em lang eastAsianLayout specVanish oMath "
               "rPrChange").split()
_FRAME_ORDER = ("pStyle keepNext keepLines pageBreakBefore framePr widowControl numPr suppressLineNumbers pBdr shd tabs suppressAutoHyphens kinsoku "
                "wordWrap overflowPunct topLinePunct autoSpaceDE autoSpaceDN bidi adjustRightInd snapToGrid spacing ind contextualSpacing "
                "mirrorIndents suppressOverlap jc textDirection textAlignment textboxTightWrap outlineLvl divId cnfStyle rPr sectPr pPrChange").split()
_DRAWN_FILLS = frozenset({"noFill", "solidFill", "gradFill", "blipFill", "pattFill", "grpFill"})


def format(source: str | Path, target: str | Path, looks: dict[str, dict]) -> list[str]:
    """Copies ``source`` to ``target`` with another look at some places, without a change of their contents.

    A look has any of ``bold``, ``italic``, ``underline`` (True or False),
    ``color`` (RRGGBB), ``size`` (points), ``font``, ``align`` (left, center,
    right) and ``only``: a part of the paragraph's text that is meant; cells
    also take ``fill`` (RRGGBB) and ``number`` (a number format such as ``0.0%``).
    """
    known = {"bold", "italic", "underline", "color", "size", "font", "align", "fill", "number", "only"}
    for place, look in looks.items():
        if unknown := set(look) - known:
            raise ValueError(f"{place}: not a part of a look: {', '.join(sorted(unknown))}; there are {', '.join(sorted(known))}")
        for key in ("color", "fill"):
            if key in look and not re.fullmatch(r"[0-9A-Fa-f]{6}", look[key]):
                raise ValueError(f"{key} is written as RRGGBB, such as C00000, not {look[key]!r}")
        if look.get("align", "left") not in ("left", "center", "right"):
            raise ValueError("align is left, center or right")
    file = File(source)
    if file.kind == "excel":
        import cells

        book = cells.Book(file.parts)
        for place, look in looks.items():
            sheet, ref = _cells(place)
            if "only" in look:
                raise ValueError("a cell takes a look as a whole")
            book.format(sheet, cells.area(ref), look)
        parts = book.parts
    else:
        for place, look in looks.items():
            if {"fill", "number"} & set(look):
                raise ValueError("fill and number are for cells")
            _name, part, first, last = file.found(place)
            for row in file.paragraphs(part)[first - 1:last]:
                for own in [row, *file.twins(part, row)]:
                    _look(own, look, file.kind)
            file.changed.add(part)
        parts = file.data()
    _checked(source, target, parts)
    return [*(f"{place}: {', '.join(f'{key}={value}' for key, value in look.items())}" for place, look in looks.items()), *([SIGNED] if signed(parts) else [])]


def _look(paragraph: Element, look: dict, kind: str) -> None:
    align = look.get("align")
    if align:
        if kind == "word":
            _set(_frame(paragraph), "jc", f'w:val="{align}"', _FRAME_ORDER)
        else:
            _frame(paragraph).set("algn", {"left": "l", "center": "ctr", "right": "r"}[align])
    if not set(look) - {"align", "only"}:
        return
    paint = _word_look if kind == "word" else _drawn_look
    if not paragraphs.look(paragraph, lambda own: paint(own, look), look.get("only")):
        raise ValueError(f"the paragraph does not say {look.get('only')!r}")


def _set(holder: Element, name: str, given: str | None, order: list[str]) -> None:
    """Gives the holder a child of that name in its place of the order, or takes it away for None."""
    holder.held = [node for node in holder.held if not (isinstance(node, Element) and node.local == name)]
    if given is None:
        return
    prefix = holder.prefix
    node = Element(prefix + name, " " + given.replace("w:", prefix) if given else "")
    rank = {known: number for number, known in enumerate(order)}
    at = next((index for index, held in enumerate(holder.held) if isinstance(held, Element) and rank.get(held.local, -1) > rank[name]), len(holder.held))
    holder.held.insert(at, node)


def _word_look(own: Element, look: dict) -> None:
    for key, names in (("bold", ("b", "bCs")), ("italic", ("i", "iCs"))):
        if key in look:
            for name in names:
                _set(own, name, "" if look[key] else 'w:val="0"', _WORD_ORDER)
    if "underline" in look:
        _set(own, "u", f'w:val="{"single" if look["underline"] else "none"}"', _WORD_ORDER)
    if "color" in look:
        _set(own, "color", f'w:val="{look["color"].upper()}"', _WORD_ORDER)
    if "size" in look:
        for name in ("sz", "szCs"):
            _set(own, name, f'w:val="{round(float(look["size"]) * 2)}"', _WORD_ORDER)
    if "font" in look:
        face = paragraphs.esc(look["font"])
        _set(own, "rFonts", f'w:ascii="{face}" w:eastAsia="{face}" w:hAnsi="{face}" w:cs="{face}"', _WORD_ORDER)


def _drawn_look(own: Element, look: dict) -> None:
    for key, name, on, off in (("bold", "b", "1", "0"), ("italic", "i", "1", "0"), ("underline", "u", "sng", "none")):
        if key in look:
            own.set(name, on if look[key] else off)
    if "size" in look:
        own.set("sz", str(round(float(look["size"]) * 100)))
    rows = own.children()
    if "color" in look:
        rows = [node for node in rows if node.local not in _DRAWN_FILLS]
        color = Element(own.prefix + "solidFill", "", [Element(own.prefix + "srgbClr", f' val="{look["color"].upper()}"')])
        rows.insert(1 if rows and rows[0].local == "ln" else 0, color)
    if "font" in look:
        rows = [node for node in rows if node.local not in ("latin", "ea", "cs")]
        behind = ("sym", "hlinkClick", "hlinkMouseOver", "rtl", "extLst")
        at = next((index for index, node in enumerate(rows) if node.local in behind), len(rows))
        rows[at:at] = [Element(own.prefix + name, f' typeface="{paragraphs.esc(look["font"])}"') for name in ("latin", "ea", "cs")]
    own.held = list(rows)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "looks":
        print(json.dumps(looks(sys.argv[2]), ensure_ascii=True))
        sys.exit(0)
    if len(sys.argv) != 3:
        print(__doc__)
        print("    python places.py report.docx p12-p14      (prints the texts)")
        sys.exit(2)
    for place_, text_ in read(*sys.argv[1:]):
        print(f"{place_}\t{text_}")
