"""Rich Text Format files (.rtf), and those a program saved as .doc in this format."""
from __future__ import annotations

import re

from ._office import Block, Document, flat

_TOKEN = re.compile(rb"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z])|([{}])|[\r\n]+|([^\\{}\r\n]+)")
#: Groups whose text is not the document's.
_LEFT_OUT = frozenset({"fonttbl", "colortbl", "stylesheet", "info", "pict", "object", "themedata", "colorschememapping",
                       "latentstyles", "datastore", "listtable", "listoverridetable", "rsidtbl", "generator", "xmlnstbl",
                       "filetbl", "revtbl", "fldinst", "pntxtb", "pntxta", "pnseclvl", "nonshppict", "bkmkstart", "bkmkend",
                       "ftnsep", "ftnsepc", "aftnsep", "aftnsepc", "atnid", "atrfstart", "atrfend", "shpinst", "template"})
_CHARACTERS = {"tab": "\t", "line": "\n", "emdash": "—", "endash": "–", "bullet": "•", "lquote": "‘", "rquote": "’",
               "ldblquote": "“", "rdblquote": "”", "emspace": " ", "enspace": " ", "qmspace": " "}
_CHARSETS = {0: 1252, 77: 10000, 128: 932, 129: 949, 134: 936, 136: 950, 161: 1253, 162: 1254, 163: 1258, 177: 1255,
             178: 1256, 186: 1257, 204: 1251, 222: 874, 238: 1250}


class _Target:
    """What a group's text goes into: the document, a note, a header."""

    def __init__(self, kind: str = ""):
        self.kind = kind
        self.by = ""
        self.blocks: list[Block] = []
        self.rows: list[list[str]] = []
        self.row: list[str] = []
        self.cell: list[Block] = []
        self.text: list[str] = []
        self.label = ""

    def paragraph(self, state: _State, styles: dict[int, int]) -> None:
        text, label = "".join(self.text).strip(" ").rstrip(), self.label
        self.text, self.label = [], ""
        if not state.table:
            self.close()
        if not text:
            return
        heading = state.outline + 1 if state.outline is not None and state.outline < 9 else styles.get(state.style, 0)
        block = Block(text, heading, state.level if label else 0, label)
        (self.cell if state.table else self.blocks).append(block)

    def end_cell(self, state: _State, styles: dict[int, int]) -> None:
        table, state.table = state.table, True
        self.paragraph(state, styles)
        state.table = table
        self.row.append(flat(self.cell))
        self.cell = []

    def end_row(self) -> None:
        if self.row:
            self.rows.append(self.row)
        self.row, self.cell = [], []

    def close(self) -> None:
        self.end_row()
        if self.rows:
            self.blocks.append(Block(rows=self.rows))
        self.rows = []


class _State:
    """The formatting a group inherits and gives up at its end."""

    __slots__ = ("target", "skip", "hidden", "font", "table", "style", "outline", "level", "replaced", "sink", "label")

    def __init__(self, target: _Target):
        self.target = target
        self.skip = self.hidden = self.table = self.label = False
        self.font = self.style = self.level = 0
        self.outline: int | None = None
        self.replaced = 1
        #: Where text goes that is not shown: a field's instruction, a comment's author.
        self.sink: list[str] | None = None

    def copy(self) -> _State:
        new = _State(self.target)
        for name in self.__slots__:
            setattr(new, name, getattr(self, name))
        return new


def _decoded(raw: bytes, page: int) -> str:
    try:
        return raw.decode("mac_roman" if page == 10000 else f"cp{page}", "replace")
    except LookupError:
        return raw.decode("cp1252", "replace")


def _fonts(data: bytes) -> dict[int, int]:
    """The code page of each font."""
    at = data.find(b"{\\fonttbl")
    if at < 0:
        return {}
    pages = {}
    for match in re.finditer(rb"\\f(\d+)(?=[\\ ;{}])((?:(?!\\f\d).)*?)\\fcharset(\d+)", data[at:at + 200_000], re.DOTALL):
        pages[int(match[1])] = _CHARSETS.get(int(match[3]), 0)
    return pages


def _headings(data: bytes) -> dict[int, int]:
    """The heading level of each paragraph style that has one, by the style's name or its outline level."""
    at = data.find(b"{\\stylesheet")
    if at < 0:
        return {}
    found = {}
    for match in re.finditer(rb"\{\\s(\d+)((?:\\[a-z]+-?\d* ?|[\r\n])*)([^{};\\]*);\}", data[at:at + 1_000_000]):
        name = match[3].decode("latin-1").strip().lower()
        outline = re.search(rb"\\outlinelevel([0-8])", match[2])
        if level := re.fullmatch(r"heading ([1-9])", name):
            found[int(match[1])] = int(level[1])
        elif name == "title":
            found[int(match[1])] = 1
        elif outline:
            found[int(match[1])] = int(outline[1]) + 1
    return found


class _Field:
    """A field: its instruction, and where its result begins in the text."""

    def __init__(self, depth: int, target: _Target):
        self.depth, self.target, self.begin = depth, target, len(target.text)
        self.code: list[str] = []

    def close(self) -> None:
        """A link shows its address behind its text."""
        address = re.search(r'HYPERLINK\s+"([^"]+)"', "".join(self.code))
        shown = "".join(self.target.text[self.begin:])
        if address and shown.strip() and address[1] != shown:
            self.target.text[self.begin:] = [f"[{shown}]({address[1]})"]


def rtf_document(data: bytes) -> Document:
    pages, styles = _fonts(data), _headings(data)
    page = int(match[1]) if (match := re.search(rb"\\ansicpg(\d+)", data[:4000])) else 1252
    body = _Target()
    state = _State(body)
    stack: list[_State] = []
    notes: list[_Target] = []
    fields: list[_Field] = []
    author: list[str] = []
    raw = bytearray()  # characters of a code page, whose bytes may stand in several tokens
    high = ""
    skipped = 0        # characters that stand in for a \\u before them, still to pass over
    fresh = False      # the group has just begun

    def write(text: str) -> None:
        if state.sink is not None:
            state.sink.append(text)
        elif state.skip or state.hidden:
            return
        elif state.label:
            state.target.label += text.strip()
        else:
            state.target.text.append(text)

    def flush() -> None:
        if raw:
            write(_decoded(bytes(raw), pages.get(state.font) or page))
            raw.clear()

    def begin(kind: str) -> None:
        """The group's text is a note, a comment, a text box, a header or a footer."""
        target = _Target(kind)
        notes.append(target)
        number = sum(held.kind == kind for held in notes)
        if kind == "note":
            write(f"[^{number}]")
        elif kind == "comment":
            write(f"[comment {number}]")
            target.by = "".join(author).strip()
            author.clear()
        state.target, state.table, state.skip = target, False, False

    at = 0
    while match := _TOKEN.search(data, at):
        at = match.end()
        word, value, byte, sign, brace, plain = match.groups()
        if plain is not None or byte is not None:
            held = bytes([int(byte, 16)]) if byte is not None else plain
            held, skipped = held[skipped:], max(0, skipped - len(held))
            raw += held
            fresh = False
            continue
        if word is None and sign is None and brace is None:
            continue
        flush()
        skipped = 0
        if brace == b"{":
            stack.append(state.copy())
            fresh = True
            continue
        if brace == b"}":
            if not stack:
                break
            ended, state, fresh = state, stack.pop(), False
            if ended.target is not state.target:
                ended.target.paragraph(ended, styles)
                ended.target.close()
            if fields and len(stack) == fields[-1].depth:
                fields.pop().close()
            continue
        if sign is not None:
            if sign == b"*":
                # A group a reader may pass over; the word that follows names it.
                known = re.match(rb"\s*\\([a-z]+)", data[at:at + 40])
                if known and known[1] not in _STARRED:
                    state.skip = True
                continue
            if sign in (b"\n", b"\r"):
                state.target.paragraph(state, styles)
            else:
                write({b"~": " ", b"_": "-", b"-": ""}.get(sign, sign.decode("latin-1")))
            fresh = False
            continue
        name = word.decode("ascii")
        number = int(value) if value else None
        first, fresh = fresh, False
        if first and name in _LEFT_OUT:
            if name == "pict":
                write("[image]")
            state.skip = True
            if name == "fldinst" and fields:
                state.sink = fields[-1].code
        elif name == "atnauthor":
            author.clear()
            state.sink = author
        elif name == "shptxt":
            begin("text box")
        elif name == "bin" and number:
            at += number
        elif name == "u" and number is not None:
            code = number & 0xFFFF
            if 0xD800 <= code < 0xDC00:
                high = chr(code)
            else:
                write((high + chr(code)).encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace"))
                high = ""
            skipped = state.replaced
        elif name == "uc" and number is not None:
            state.replaced = number
        elif name == "f" and number is not None:
            state.font = number
        elif state.skip:
            continue
        elif name == "field":
            fields.append(_Field(len(stack) - 1, state.target))
        elif name == "v":
            state.hidden = number != 0
        elif name == "plain":
            state.hidden = False
        elif name in _CHARACTERS:
            write(_CHARACTERS[name])
        elif name in ("listtext", "pntext"):
            state.label, state.target.label = True, ""
        elif name in ("par", "sect"):
            state.target.paragraph(state, styles)
        elif name in ("cell", "nestcell"):
            state.target.end_cell(state, styles)
        elif name in ("row", "nestrow"):
            state.target.end_row()
        elif name == "pard":
            state.table, state.style, state.outline, state.level = False, 0, None, 0
        elif name == "intbl":
            state.table = True
        elif name == "s" and number is not None:
            state.style = number
        elif name == "outlinelevel" and number is not None:
            state.outline = number
        elif name == "ilvl" and number is not None:
            state.level = number
        elif name in _NOTES:
            begin(_NOTES[name])
    flush()
    body.paragraph(state, styles)
    body.close()
    return Document("Rich Text document", body.blocks, _note_lines(notes))


#: Groups marked as ones to pass over that are read here.
_STARRED = frozenset({b"fldinst", b"shppict", b"shpinst", b"shptxt", b"annotation", b"atnauthor", b"footnote"})
_NOTES = {"footnote": "note", "annotation": "comment", **dict.fromkeys(("header", "headerl", "headerr", "headerf"), "header"),
          **dict.fromkeys(("footer", "footerl", "footerr", "footerf"), "footer")}


def _note_lines(notes: list[_Target]) -> list[str]:
    lines: dict[str, None] = {}
    counts = {"note": 0, "comment": 0}
    for target in notes:
        said = flat(target.blocks).strip()
        if target.kind in counts:
            counts[target.kind] += 1
        if not said:
            continue
        if target.kind == "note":
            lines[f"[^{counts['note']}]: {said}"] = None
        elif target.kind == "comment":
            lines[f"[comment {counts['comment']}] {target.by + ': ' if target.by else ''}{said}"] = None
        else:
            lines[f"[{target.kind}] {said}" if target.kind == "text box" else f"[page {target.kind}] {said}"] = None
    return sorted(lines, key=lambda line: line.startswith("[page"))


__all__ = ["rtf_document"]
