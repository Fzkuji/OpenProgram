"""Gives the sheets of a workbook other names, with everything in the file that refers to them.

A reference such as ``'Sales 2026'!B2`` stands in the formulas of cells, tables,
rules and lists, in defined names, charts, small charts in cells, links, form
controls, pivot tables and the file's properties. A text that becomes a
reference only when the workbook is calculated, or is read by a macro, cannot
be found with certainty: :func:`kept_because` says so, and the names stay.
"""
from __future__ import annotations

from collections.abc import Callable
from html import unescape
import re
from urllib.parse import quote, unquote

from markup import decoded
from ooxml import esc
from recalculate import _CELL, _FORMULA, _given, _relations

MOST_LETTERS = 31
_SHEET = re.compile(r"<(?:\w+:)?sheet\b[^<>]*>")
_NAME = re.compile(r"""(\sname\s*=\s*)("[^"]*"|'[^']*')""")
#: What a formula is written in, in every part of a workbook.
_FORMULAS = re.compile(r"(<(?:\w+:)?(?:f|formula|formula1|formula2|definedName|calculatedColumnFormula|totalsRowFormula|Fmla\w+)\b[^<>]*>)([^<]*)(</)")
_BOUND = r"\s(?:textlink|cellRange|linkedCell|listFillRange|fmlaLink|fmlaRange|fmlaTxbx|fmlaGroup)\s*=\s*"
#: Attributes that hold a reference: of shapes, pictures of cells, form controls, and links inside the file.
_REFERENCES = re.compile(rf"""({_BOUND})("[^"]*"|'[^']*')""")
_LOCATION = re.compile(r"""(\slocation\s*=\s*)("[^"]*"|'[^']*')""")
_TARGET = re.compile(r"""(\sTarget\s*=\s*)("#[^"]*"|'#[^']*')""")
_SHEET_OF = re.compile(r"""(\ssheet\s*=\s*)("[^"]*"|'[^']*')""")
_WORD = r"[^\W\d][\w.\\?]*"
#: The elements that have them.
_TAG = re.compile(rf"<(?:\w+:)?(?:hyperlink|worksheetSource|rangeSet|dataRef)\b[^<>]*>|<[^<>]*?{_BOUND}[^<>]*>")
#: The parts that hold none of it: what the cells say and look like, other files, and what is no XML of a workbook.
_NONE = re.compile(r"xl/(?:sharedStrings|styles)\.xml|xl/(?:externalLinks|theme|media|embeddings|comments|threadedComments|persons|activeX)\b.*|.*/_rels/.*|(?!xl/).*|.*(?<!\.xml)(?<!\.vml)")
#: A sheet in a formula. A text, an error, the column of a table and the sheet of another file come before it.
_PLACE = re.compile(rf"""(?P<text>"(?:[^"]|"")*")
    |\#(?:NULL|DIV/0|VALUE|REF|NUM|SPILL|CALC|FIELD|BLOCKED|CONNECT|BUSY|UNKNOWN)!
    |\[(?!0\])(?:[^\[\]']|'.|\[(?:[^\[\]']|'.)*\])*\](?:[\w.]+(?::[\w.]+)?!)?
    |'(?P<quoted>(?:[^']|'')+)'!
    |(?<![\w.|\\$])(?:(?P<first>{_WORD}):)?(?P<bare>{_WORD})!""", re.VERBOSE)
#: A name that needs no quotes, and cannot be taken for a cell, a column or a value.
_PLAIN = re.compile(r"(?!(?:TRUE|FALSE)$)[^\W\d_]{4,}", re.IGNORECASE)
#: Functions of old macros, which take a sheet by a text.
_BY_TEXT = re.compile(r"(?<![\w.])(?:EVALUATE|GET\.\w+|CALL|REGISTER|EXEC)\s*\(", re.IGNORECASE)
_ANY_BY_TEXT = re.compile(r"(?:INDIRECT|SHEET|CELL|HYPERLINK|EVALUATE|GET\.\w+|CALL|REGISTER|EXEC)\s*\(", re.IGNORECASE)
#: What ``CELL`` tells of a cell without its sheet's name.
_OF_CELL = frozenset({"address", "col", "color", "contents", "format", "parentheses", "prefix", "protect", "row", "type", "width"})
_IN_FILE = re.compile(r"\.xl\w+\]", re.IGNORECASE)
_LITERAL = re.compile(r'"((?:[^"]|"")*)"')
#: What gives a number whatever it is given: the row or the column of a cell, and counts of them.
_COUNTED = re.compile(r"\b(?:ROWS?|COLUMNS?)\s*\([^()]*\)", re.IGNORECASE)


def names(parts: dict[str, bytes], main: str) -> list[str]:
    """The names of all sheets, also of those that hold a chart only."""
    return [_given(tag, "name") for tag in _SHEET.findall(decoded(parts[main]))]


def name_from(said: str, old: str, taken: set[str]) -> str:
    """``said`` as the name of a sheet: without the characters Excel forbids, at most 31 long and not in ``taken``, which
    holds names in lower case. Made of ``old`` when nothing of it can be a name."""
    text = re.sub(r"[\x00-\x1f]+", " ", said)
    for wrong, right in (("/", "-"), ("\\", "-"), ("[", "("), ("]", ")"), (":", " "), ("?", ""), ("*", "")):
        text = text.replace(wrong, right)
    text = _short(" ".join(text.split()).strip(" '"), MOST_LETTERS)
    if not text or text.casefold() == "history":  # Excel keeps this name for itself
        text = old
    made, number = text, 1
    while made.casefold() in taken:
        number += 1
        made = f"{_short(text, MOST_LETTERS - len(str(number)) - 1)} {number}"
    return made


def _size(text: str) -> int:
    """How long Excel counts it: characters beyond the first 65,536 are two."""
    return len(text.encode("utf-16-le")) // 2


def _short(text: str, most: int) -> str:
    if _size(text) <= most:
        return text
    cut = text
    while _size(cut) > most:
        cut = cut[:-1]
    whole = cut.rpartition(" ")[0] if not text[len(cut)].isspace() else cut
    # A cut in a word is better than less than two thirds of the name.
    return (whole if _size(whole) * 3 >= most * 2 else cut).rstrip(" ',;.-–(&")


def referring(formula: str, renamed: dict[str, str]) -> str:
    """The formula with the new names; ``renamed`` has the name of every sheet by its old one in lower case."""
    linked = "HYPERLINK" in formula.upper()

    def other(match: re.Match) -> str:
        if match["text"]:
            said = match["text"][1:-1].replace('""', '"')
            if linked and said.startswith("#") and (new := place(said, renamed)) != said:
                return '"' + new.replace('"', '""') + '"'
            return match[0]
        if match["quoted"]:
            held = match["quoted"].replace("''", "'")
            return instead([held] if held.casefold() in renamed else held.split(":")) or match[0]
        if not match["bare"]:
            return match[0]
        first, last = match["first"], match["bare"]
        if first and first.casefold() in renamed:  # the sheets from one to another
            return instead([first, last]) or match[0]
        return (first + ":" if first else "") + (instead([last]) or last + "!")

    def instead(sheets: list[str]) -> str:
        """The new way to write them; "" when they stay or are not all sheets of this file."""
        new = [renamed.get(sheet.casefold()) for sheet in sheets]
        return "" if None in new or new == sheets else _written(*new)

    return _PLACE.sub(other, formula)


def _written(*sheets: str) -> str:
    whole = ":".join(sheets)
    return whole + "!" if all(_PLAIN.fullmatch(sheet) for sheet in sheets) else "'" + whole.replace("'", "''") + "'!"


def place(said: str, renamed: dict[str, str]) -> str:
    """The place a link goes to, ``Sheet 1!A1`` or ``#'Sheet 1'!A1``, with the new name."""
    sheet, mark, rest = said.removeprefix("#").rpartition("!")
    bare = sheet[1:-1].replace("''", "'") if sheet[:1] == "'" == sheet[-1:] else sheet
    new = renamed.get(bare.casefold())
    return said if not mark or new in (None, bare) else ("#" if said.startswith("#") else "") + _written(new) + rest


def rename(parts: dict[str, bytes], main: str, new: dict[str, str]) -> dict[str, bytes]:
    """The parts with the sheets called as ``new`` says, by their old names, and every reference to them."""
    old = names(parts, main)
    renamed = {name.casefold(): new.get(name, name) for name in old}
    if all(new.get(name, name) == name for name in old):
        return parts
    out = dict(parts)

    def formula(match: re.Match) -> str:
        text = unescape(match[2])
        said = referring(text, renamed)
        return match[0] if said == text else match[1] + esc(said) + match[3]

    def attribute(change: Callable[[str], str]) -> Callable[[re.Match], str]:
        def other(match: re.Match) -> str:
            text = unescape(match[2][1:-1])
            said = change(text)
            return match[0] if said == text else f'{match[1]}"{esc(said)}"'
        return other

    refers = attribute(lambda text: referring(text, renamed))
    goes = attribute(lambda text: place(text, renamed))
    is_called = attribute(lambda text: renamed.get(text.casefold(), text))

    def address(text: str) -> str:
        said = place(unquote(text), renamed)
        return text if said == unquote(text) else quote(said, safe=_UNQUOTED)

    linked = attribute(address)

    def tag(match: re.Match) -> str:
        said = match[0]
        if re.match(r"<(?:\w+:)?hyperlink\b", said):
            return _LOCATION.sub(goes, said)
        if re.match(r"<(?:\w+:)?(?:worksheetSource|rangeSet|dataRef)\b", said):
            return said if re.search(r"\s\w+:id\s*=", said) else _SHEET_OF.sub(is_called, said)  # an id names another file
        return _REFERENCES.sub(refers, said)

    for part, data in parts.items():
        if part.startswith("xl/") and part.endswith(".rels"):
            xml = decoded(data)
            changed = _TARGET.sub(linked, xml)
        elif part == main or not _NONE.fullmatch(part):
            if (xml := _text(data)) is None:
                continue
            changed = _TAG.sub(tag, _FORMULAS.sub(formula, xml))
            if part == main:
                changed = _SHEET.sub(lambda match: _NAME.sub(is_called, match[0]), changed)
            elif part.startswith("xl/charts/"):
                changed = re.sub(r"(<(?:\w+:)?pivotSource\b[^<>]*>\s*<(?:\w+:)?name\b[^<>]*>(?:\[[^\[\]]*\])?)([^<]*)(![^<!]*</)", _pivot(renamed), changed)
        elif part == "docProps/app.xml":
            xml = decoded(data)
            changed = re.sub(r"(?s)(<TitlesOfParts\b[^<>]*>)(.*?)(</TitlesOfParts>)", lambda match: match[1] + _titles(match[2], len(old), renamed) + match[3], xml)
        else:
            continue
        if changed != xml:
            out[part] = changed.encode("utf-8")
    return out


def _text(data: bytes) -> str | None:
    """A part as text, or None: an old drawing of another program may be in an encoding of its own, and stays as it is."""
    try:
        return decoded(data)
    except UnicodeDecodeError:
        return None


#: The characters that stay as they are in the address of a link.
_UNQUOTED = "#!'$:%()-_.,~&;=+@"


def _pivot(renamed: dict[str, str]) -> Callable[[re.Match], str]:
    """``[Book.xlsx]Sheet 1!Pivot`` in a chart, where the name stands without quotes."""
    def other(match: re.Match) -> str:
        held = unescape(match[2])
        quoted = held[:1] == "'" == held[-1:] and len(held) > 2
        bare = held[1:-1].replace("''", "'") if quoted else held
        new = renamed.get(bare.casefold())
        if new is None:
            return match[0]
        return match[1] + esc("'" + new.replace("'", "''") + "'" if quoted else new) + match[3]
    return other


def _titles(xml: str, sheets: int, renamed: dict[str, str]) -> str:
    """The list in the file's properties: the sheets first, then the defined names."""
    number = 0

    def other(match: re.Match) -> str:
        nonlocal number
        number += 1
        text = unescape(match[2])
        return match[1] + esc(renamed.get(text.casefold(), text) if number <= sheets else referring(text, renamed)) + match[3]

    return re.sub(r"(<(?:\w+:)?lpstr>)([^<]*)(</)", other, xml)


# ---- when the names stay -------------------------------------------------------------------------


def kept_because(parts: dict[str, bytes], main: str) -> str:
    """Why the sheets must keep their names, or ""."""
    book = decoded(parts[main])
    if any(part.endswith("vbaProject.bin") or part.startswith("xl/macrosheets/") for part in parts):
        return "the file has macros, which may call a sheet by its name"
    if "xl/pythonScripts.xml" in parts:
        return "the file has Python code, which may call a sheet by its name"
    if any(part.startswith("xl/revisions/") for part in parts):
        return "the file keeps a list of the changes several people made, which has the names"
    if any(_given(tag, "lockStructure") in ("1", "true") for tag in re.findall(r"<(?:\w+:)?workbookProtection\b[^<>]*>", book)):
        return "the structure of the workbook is protected"
    if "xl/connections.xml" in parts:
        said = unescape(decoded(parts["xl/connections.xml"])).casefold()
        if any(f"{name.casefold()}$" in said for name in names(parts, main)):
            return "a data connection calls a sheet by its name"
    strings = next((target for kind, target in _relations(parts, main).values() if kind == "sharedStrings"), "")
    linked = strings in parts and re.search(r"<(?:\w+:)?t\b[^<>]*>\s*#[^<]*!", decoded(parts[strings])) is not None
    links = _relations(parts, main)
    titles = {links.get(_given(tag, r"\w+:id"), ("", ""))[1]: _given(tag, "name") for tag in _SHEET.findall(book)}
    for part, data in parts.items():
        if part != main and _NONE.fullmatch(part):
            continue
        if (xml := _text(data)) is None or not _ANY_BY_TEXT.search(xml):
            continue
        for match in _FORMULAS.finditer(xml):
            if why := _by_text(unescape(match[2]), linked):
                return f"{_where(part, xml, match, titles)} {why}"
    return ""


def _where(part: str, xml: str, match: re.Match, titles: dict[str, str]) -> str:
    if part in titles:
        start = max(xml.rfind("<c ", 0, match.start()), xml.rfind(":c ", 0, match.start()))
        cell = _CELL.match(xml, xml.rfind("<", 0, start + 1)) if start >= 0 else None
        if cell and cell.end() >= match.end() and _FORMULA.search(cell["held"] or ""):
            return f"the formula in {titles[part]}!{_given(cell['given'], 'r')}"
        return f"a rule or list in {titles[part]}"
    if match[1].partition(":")[2].startswith("definedName") or match[1].startswith("<definedName"):
        return f"the defined name {_given(match[1], 'name')}"
    return "a formula"


def _by_text(formula: str, linked: bool) -> str:
    """How the formula may take a sheet by a text, or ""."""
    bare = _LITERAL.sub('""', formula)
    if _BY_TEXT.search(bare):
        return "calls a function that may take a sheet by its name"
    for name, held in _calls(formula, ("INDIRECT", "SHEET", "CELL", "HYPERLINK")):
        texts = [text.replace('""', '"') for text in _LITERAL.findall(held)]
        rest = _COUNTED.sub("1", _LITERAL.sub("", held))
        if name == "INDIRECT" and (any("!" in text for text in texts) or re.search(r"[^\W\d]", re.sub(r"\b[\w.]+\s*\(|\b(?:TRUE|FALSE)\b", "", rest, flags=re.IGNORECASE))):
            return "puts a reference together as a text (INDIRECT)"
        if name == "SHEET" and texts:
            return "takes a sheet by its name (SHEET)"
        if name == "CELL" and (not texts or texts[0].casefold() not in _OF_CELL):
            return "takes the name of a sheet as a text (CELL)"
        if name == "HYPERLINK":
            # "#Data!A1" is changed with the name; a link that is put together, or stands in a cell, is not.
            literal = re.match(r'\s*"((?:[^"]|"")*)"\s*(?:,|$)', held)
            if literal and not _IN_FILE.search(literal[1]):
                continue
            if any(text.startswith("#") or _IN_FILE.search(text) for text in texts) or linked and re.search(r"[A-Za-z]\$?\d", rest):
                return "puts a link to a sheet together as a text (HYPERLINK)"
    return ""


def _calls(formula: str, wanted: tuple[str, ...]) -> list[tuple[str, str]]:
    """``(function, what stands in its brackets)`` for each call of those functions."""
    found = []
    masked = _LITERAL.sub(lambda match: '"' + "_" * (len(match[0]) - 2) + '"', formula)
    for match in re.finditer(rf"(?<![\w.])(?:_xlfn\.)?({'|'.join(wanted)})\s*\(", masked, re.IGNORECASE):
        depth, at = 1, match.end()
        while at < len(masked) and depth:
            depth += {"(": 1, ")": -1}.get(masked[at], 0)
            at += 1
        found.append((match[1].upper(), formula[match.end():at - 1]))
    return found
