"""Changes the words at one place of a PDF page; the other text, the pictures and the lines stay as they are.

    import pdf_places
    pdf_places.read("in.pdf", 3)                                  # the paragraphs of page 3
    pdf_places.replace("in.pdf", "out.pdf", 3, "12 %", "15 %")    # what the page says now, what it should say

A PDF has letters at fixed places and no paragraphs. The new words are set in
the font of the old ones where that font has their letters, else in the font
of this computer that looks most like it. The rest of the paragraph is set
again when it needs other lines. Text in a picture, such as a scanned page,
cannot be changed. Needs ``pypdf``, which ``execute_code`` has.
"""
from __future__ import annotations

import difflib
import functools
import itertools
import os
from pathlib import Path
import re
import struct
import sys

import pdf_text
from ooxml import SIGNED
from pdf_text import Block, Char, Content, Line, Page, inverse, is_cjk, times

#: A text that needs more room is set smaller, down to this part of its size.
SMALLEST = 0.8
#: What does not stand at the start of a line, and at the end of one.
_NOT_FIRST = "，。、；：？！）》」』】〕…·,.;:?!)]}%”’"
_NOT_LAST = "（《「『【〔([{“‘"


# ---- finding ------------------------------------------------------------------------------


def _open(path: str | Path):
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("the PDF is protected by a password; ask for a copy without one")
    return reader


def _signed(reader) -> bool:
    """Whether the PDF has a digital signature; a field for one that nobody has signed is none."""
    try:
        return any(field.get("/FT") == "/Sig" and field.get("/V") is not None for field in (reader.get_fields() or {}).values())
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _page(reader, number: int):
    if not 1 <= number <= len(reader.pages):
        raise ValueError(f"the PDF has the pages 1 to {len(reader.pages)}")
    return reader.pages[number - 1]


def read(path: str | Path, page: int) -> list[str]:
    """The paragraphs of a page, as the page draws them."""
    reader = _open(path)
    seen = pdf_text.read_page(_page(reader, page), reader)
    return [block.text for block in pdf_text.blocks(pdf_text.lines(seen), seen)]


def _letters(text: str) -> str:
    return re.sub(r"[\s\u00ad]", "", text)


def _find(blocks: list[Block], said: str, near: tuple[float, float] | None) -> tuple[Block, int, int]:
    """The paragraph and the first and last letter in it, spaces and cut words not counted."""
    wanted = _letters(said)
    if not wanted:
        raise ValueError("say which words are meant")
    found = []
    for block in blocks:
        letters, plain = [], ""
        for line in block.lines:
            for char, source in zip(line.text, line.source):
                if not char.isspace():
                    letters.append(source)
                    plain += char
        for candidate in (plain, plain.replace("-", "\0") if "-" not in wanted else ""):
            keep = [index for index, char in enumerate(candidate) if char != "\0"]
            compact = "".join(candidate[index] for index in keep)
            at = compact.find(wanted)
            while at >= 0:
                found.append((block, keep[at], keep[at + len(wanted) - 1], letters[keep[at]]))
                at = compact.find(wanted, at + 1)
            if found and found[-1][0] is block:
                break
    if not found:
        raise ValueError(f"the page does not say {said[:200]!r} in one paragraph; pdf_places.read gives its paragraphs")
    if len(found) > 1:
        if near is None:
            raise ValueError(f"the page says {said[:80]!r} {len(found)} times; take more of the words around it, or give near=(x, y) in points from the lower left corner")
        found.sort(key=lambda item: (item[3].x - near[0]) ** 2 + (item[3].y - near[1]) ** 2)
    return found[0][:3]


# ---- setting --------------------------------------------------------------------------------------


class _Face:
    """A font for the new letters: one of the page, or one that is added to the file."""

    def __init__(self, key: str, code, width):
        self.key, self.code, self.width = key, code, width


class _Letter:
    __slots__ = ("text", "face", "like", "old")

    def __init__(self, text: str, face: _Face, like: Char, old: Char | None):
        self.text, self.face, self.like, self.old = text, face, like, old

    def width(self, scale: float) -> float:
        if self.old is not None:
            return self.old.width * scale
        return self.face.width(self.text) * self.like.size * self.like.stretch * scale


class _Fonts:
    """The fonts of the page and those added for letters it has none for."""

    def __init__(self, writer, page: Page):
        self.writer = writer
        self.used: dict[int, set[str]] = {}
        for char in page.chars:
            self.used.setdefault(id(char.font), set()).add(char.text)
        self.faces: dict[object, _Face] = {}
        self.added: dict[str, object] = {}
        #: The names the page already gives to fonts, those of an earlier change among them.
        self.taken: set[str] = set()
        for content in page.contents:
            held = content.resources.get_object().get("/Font", {}) if content.resources else {}
            self.taken |= {str(key) for key in (held.get_object() if hasattr(held, "get_object") else held)}

    def _add(self, font: object) -> str:
        key = next(name for name in (f"/OP{number}" for number in itertools.count(1)) if name not in self.taken)
        self.taken.add(key)
        self.added[key] = font
        return key

    def own(self, char: Char) -> _Face:
        if id(char.font) not in self.faces:
            used = frozenset(self.used[id(char.font)])
            self.faces[id(char.font)] = _Face(char.key, lambda text: char.font.code(text, used), lambda text: char.font.width(text))
        return self.faces[id(char.font)]

    def for_text(self, text: str, like: Char) -> _Face:
        """A font that has every letter of ``text``."""
        own = self.own(like)
        if all(own.code(letter) is not None for letter in text):
            return own
        if like.font.name in _names() and (same := self._of_computer(text, like, [_names()[like.font.name]])) is not None:
            return same
        name = pdf_text.standard(like.font)
        try:
            text.encode("cp1252")
        except UnicodeEncodeError:
            face = self._of_computer(text, like, _computer_fonts(like.font.serif, like.font.bold))
            if face is None:
                missing = "".join(dict.fromkeys(letter for letter in text if own.code(letter) is None))
                raise ValueError(f"no font of this computer that a PDF can hold has the letters {missing[:40]!r}; make a Word file of the PDF "
                                 "(pdf_to_word), change it there and convert that") from None
            return face
        if name not in self.faces:
            from pypdf.generic import DictionaryObject, NameObject

            widths = pdf_text.standard_widths(name)
            key = self._add(self.writer._add_object(DictionaryObject({
                NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/" + name), NameObject("/Encoding"): NameObject("/WinAnsiEncoding")})))
            self.faces[name] = _Face(key, lambda letter: letter.encode("cp1252"), lambda letter: widths.get(letter, widths["default"]) / 1000)
        return self.faces[name]

    def _of_computer(self, text: str, like: Char, files: list[tuple[str, int]]) -> _Face | None:
        for path, index in files:
            face = self.faces.get((path, index))
            try:
                font = face.font if isinstance(face, _OwnFace) else _TrueType(path, index)
            except (OSError, ValueError, struct.error, KeyError, IndexError):
                continue
            if all(font.glyph(letter) for letter in text):
                if face is None:
                    face = self.faces[path, index] = _OwnFace(self._add(None), font)
                face.letters |= set(text)
                return face
        return None

    def finish(self) -> dict[str, object]:
        for face in self.faces.values():
            if isinstance(face, _OwnFace):
                self.added[face.key] = face.font.embedded(self.writer, face.letters)
        return self.added


class _OwnFace(_Face):
    def __init__(self, key: str, font: _TrueType):
        super().__init__(key, lambda letter: font.glyph(letter).to_bytes(2, "big") if font.glyph(letter) else None, font.width)
        self.font, self.letters = font, set()


def _words(letters: list[_Letter]) -> list[list[_Letter]]:
    """What stays together on a line: a word with the spaces behind it, or one Chinese or Japanese character with its punctuation."""
    out: list[list[_Letter]] = []
    for letter in letters:
        before = out[-1][-1].text if out else ""
        new = not out or before.isspace() and not letter.text.isspace() or (
            not letter.text.isspace() and (is_cjk(letter.text) or is_cjk(before)) and letter.text not in _NOT_FIRST and before not in _NOT_LAST)
        if new:
            out.append([letter])
        else:
            out[-1].append(letter)
    return out


def _trimmed(row: list[_Letter]) -> list[_Letter]:
    end = len(row)
    while end and row[end - 1].text.isspace():
        end -= 1
    return row[:end]


def _wrapped(letters: list[_Letter], widths: list[float], scale: float) -> list[list[_Letter]] | None:
    """The rows of the letters; ``widths`` has that of each row, and the last one holds for all that follow. None when a word is too wide."""
    rows: list[list[_Letter]] = [[]]
    room = widths[0]
    for word in _words(letters):
        wide = sum(letter.width(scale) for letter in _trimmed(word))
        if wide > room + 0.5 and rows[-1]:
            rows.append([])
            room = widths[min(len(rows) - 1, len(widths) - 1)]
        if wide > room + 0.5:
            return None
        rows[-1] += word
        room -= sum(letter.width(scale) for letter in word)
    return rows


def replace(source: str | Path, target: str | Path, page: int, old: str, new: str, *, near: tuple[float, float] | None = None) -> str:
    """Copies ``source`` to ``target`` with ``new`` in the place of the words ``old`` on a page; "" takes them away.

    ``old`` must occur once on the page, or ``near`` says which one is meant.
    Returns what changed. ValueError says why it is not possible, and then no
    file is written. The new file is read again and checked.
    """
    from pypdf import PdfWriter
    from pypdf.constants import UserAccessPermissions

    if Path(source).resolve() == Path(target).resolve():
        raise ValueError("write to a new file; the original is still being read")
    reader = _open(source)  # A PDF with a password is refused here.
    if reader.is_encrypted and (allowed := reader.user_access_permissions) is not None and not allowed & UserAccessPermissions.MODIFY:
        raise ValueError("the author of the PDF does not allow changes to it; ask for a copy without this restriction")
    writer = PdfWriter(clone_from=str(source))
    given = _page(writer, page)
    seen = pdf_text.read_page(given, writer)
    rows = pdf_text.lines(seen)
    if not rows and seen.pictures:
        raise ValueError("the page is a picture, and its text cannot be changed; make a new document from what it says")
    blocks = pdf_text.blocks(rows, seen)
    block, first, last = _find(blocks, old, near)
    before = block.text
    changed = _set(writer, given, seen, blocks, block, first, last, new)
    writer.write(str(target))
    try:
        _check(source, target, page, new)
    except ValueError:
        Path(target).unlink()
        raise
    return f"page {page}: {before!r} -> {changed!r}" + ("; " + SIGNED if _signed(reader) else "")


def _set(writer, given, page: Page, blocks: list[Block], block: Block, first: int, last: int, new: str) -> str:
    # The letters of the paragraph with the line each stands in.
    places = [(row, char, source) for row, line in enumerate(block.lines) for char, source in zip(line.text, line.source)]
    solid = [index for index, (_row, char, _source) in enumerate(places) if not char.isspace()]
    start, end = solid[first], solid[last]
    top = places[start][0]
    fonts = _Fonts(writer, page)
    likes = [source for _row, char, source in places[start:end + 1] if source is not None and not char.isspace()]
    new = re.sub(r"\s+", " ", new)

    def kept(items) -> list[_Letter]:
        out = []
        beside = next(source for _row, _char, source in places if source is not None)
        for _row, char, source in items:
            beside = source or beside
            if source is not None and out and out[-1].old is source:  # two letters that the font joins in one
                out[-1].text += char
                continue
            out.append(_Letter(char, fonts.own(beside), beside, source))
        return out

    def rows_of(items) -> list[_Letter]:
        """The letters of several lines in a row, with a space where a line ends and without the mark of a cut word."""
        out: list[_Letter] = []
        number = None
        for item in items:
            if number is not None and item[0] != number and out:
                last_, next_ = out[-1].text, item[1]
                if last_ == "-" and len(out) > 1 and out[-2].text.isalpha() and next_.islower():
                    out.pop()
                elif not (is_cjk(last_) and is_cjk(next_)) and not last_.isspace():
                    out.append(_Letter(" ", fonts.own(out[-1].like), out[-1].like, None))
            number = item[0]
            out += kept([item])
        return out

    lead = [item for item in places[:start] if item[0] == top]
    head, tail = rows_of(lead), rows_of(places[end + 1:])
    if tail and places[end + 1][0] != places[end][0] and not is_cjk(tail[0].text) and new:
        tail.insert(0, _Letter(" ", fonts.own(tail[0].like), tail[0].like, None))
    middle = _middle(fonts, "".join(char for _row, char, _source in places[start:end + 1]), likes, new)
    if not new.strip():  # what is taken away leaves one space
        if head and head[-1].text.isspace() and (not tail or tail[0].text.isspace() or tail[0].text in _NOT_FIRST):
            head = head[:-1]
    letters = head + middle + tail
    line = block.lines[top]
    left = block.lines[1].left if len(block.lines) > 1 else block.left
    if top:
        left = min(left, line.left)
    limit = _limit(page, blocks, block, top)
    # Where the line has room for the change, the lines below stay.
    alone = head + middle + rows_of([item for item in places[end + 1:] if item[0] == top]) if places[end][0] == top else []
    wide = sum(letter.width(1) for letter in _trimmed(alone))
    replaced_rows = top
    if alone and wide <= limit - line.left + 0.5 and (top == len(block.lines) - 1 or wide >= 0.75 * (line.right - line.left)):
        rows, scale = [alone], 1.0
    else:
        replaced_rows = len(block.lines) - 1
        below = _room(page, blocks, block)
        most = len(block.lines) - top + below
        rows, scale = None, 1.0
        while scale >= SMALLEST - 1e-6:
            rows = _wrapped(letters, [limit - line.left, limit - left], scale)
            if rows is not None and len(rows) <= most:
                break
            rows, scale = None, scale - 0.04
        if rows is None:
            fits = round(sum(_count(block.lines[index].text) for index in range(top, len(block.lines))) * (most / (len(block.lines) - top)) / SMALLEST)
            raise ValueError(f"the new text does not fit in its place on the page, which has room for about {fits} characters; make it shorter, "
                             "or make a Word file of the PDF (pdf_to_word) and change that")
    gone = {id(source) for row, _char, source in places if top <= row <= replaced_rows and source is not None}
    edges = [row.right for row in block.lines[:-1]]
    justified = len(edges) > 1 and max(edges) - min(edges) < 1.5
    centered = _centered(blocks, block)
    drawn: list[tuple[Content, list, int]] = []
    _erase(page, gone)
    base, leading = block.lines[top].y, block.leading
    for number, row in enumerate(rows):
        row = _trimmed(row)
        if not row:
            continue
        x = line.left if number == 0 else left
        size = sum(letter.width(scale) for letter in row)
        gaps = sum(letter.text == " " for letter in row)
        extra = 0.0
        last_row = number == len(rows) - 1 and replaced_rows == len(block.lines) - 1
        if centered:
            x = (block.left + block.right - size) / 2
        elif justified and not last_row and gaps and 0 <= limit - x - size < 0.25 * (limit - x):
            extra = (max(edges) - x - size) / gaps
        y = block.lines[top + number].y if top + number < len(block.lines) else base - number * leading
        drawn += _drawn(row, x, y, scale, extra)
    anchor = next(source for _row, _char, source in places[start:end + 1] if source is not None)
    _insert(anchor, drawn)
    _store(writer, given, page, fonts.finish())
    return pdf_text.joined([row.text for row in block.lines[:top]] + ["".join(letter.text for letter in row) for row in rows]
                           + [row.text for row in block.lines[replaced_rows + 1:]])


def _count(text: str) -> int:
    return len(text.strip())


def _middle(fonts: _Fonts, old: str, likes: list[Char], new: str) -> list[_Letter]:
    """The new letters. A letter that stays keeps its font; a new one takes that of the letters it replaces."""
    if not new:
        return []
    like: list[Char] = []
    pieces = re.findall(r"\s+|[^\W_]+|.", new)
    words = re.findall(r"[^\W_]+|\S", old)
    starts, at = [], 0
    for word in words:
        starts.append(at)
        at += len(word)
    starts.append(at)
    solid = [piece for piece in pieces if not piece.isspace()]
    source: list[Char] = []
    for how, i1, i2, j1, j2 in difflib.SequenceMatcher(None, words, solid, autojunk=False).get_opcodes():
        for number in range(j1, j2):
            for offset in range(len(solid[number])):
                if how == "equal":
                    source.append(likes[min(starts[i1 + number - j1] + offset, len(likes) - 1)])
                else:
                    source.append(likes[min(starts[i1 if i2 > i1 else max(0, i1 - 1)], len(likes) - 1)])
    out: list[_Letter] = []
    count = 0
    for piece in pieces:
        for index, letter in enumerate(piece):
            if piece.isspace():
                like.append(source[min(count, len(source) - 1)] if source else likes[0])
            else:
                like.append(source[count + index])
        count += 0 if piece.isspace() else len(piece)
        for look in dict.fromkeys(id(char.font) for char in like):
            part = "".join(letter for letter, char in zip(piece, like) if id(char.font) == look)
            owner = next(char for char in like if id(char.font) == look)
            face = None if piece.isspace() else fonts.for_text(part, owner)
            for letter, char in zip(piece, like):
                if id(char.font) == look:
                    out.append(_Letter(letter, face or fonts.own(char), char, None))
        like = []
    return out


def _limit(page: Page, blocks: list[Block], block: Block, top: int) -> float:
    """How far to the right a line of the paragraph may go."""
    if len(block.lines) > 2 or len(block.lines) == 2 and block.lines[0].right - block.left > 0.45 * page.width:
        return block.right
    line = block.lines[top]
    others = [other.left for held in blocks for other in held.lines if held is not block and other.left > line.right
              and any(abs(other.y - own.y) < 0.8 * line.size for own in block.lines)]
    edge = max([held.right for held in blocks] + [page.width * 0.85])
    # A line of a table or a frame is not crossed.
    walls = [rule[0] for rule in page.rules if rule[2] - rule[0] < 2 and rule[1] < line.y + line.size / 2 < rule[3] and rule[0] > line.right]
    return min([edge, page.width - 18] + [other - 0.8 * line.size for other in others] + [wall - 2 for wall in walls])


def _room(page: Page, blocks: list[Block], block: Block) -> int:
    """How many more lines there are below the paragraph before something else begins."""
    foot = block.lines[-1].y
    below = [line.y + 0.8 * line.size for held in blocks if held is not block for line in held.lines
             if line.y < foot and min(line.right, block.right) > max(line.left, block.left)]
    below += [picture.y + picture.height for picture in page.pictures if picture.y + picture.height < foot + 1 and picture.x < block.right and picture.x + picture.width > block.left]
    below += [rule[3] for rule in page.rules if rule[3] < foot and rule[0] < block.right and rule[2] > block.left and rule[2] - rule[0] > 5]
    lowest = min([line.y for held in blocks for line in held.lines] + [foot])
    free = foot - max([*below, min(lowest, 0.06 * page.height)])
    return max(0, int((free - 0.35 * block.size) / block.leading))


def _centered(blocks: list[Block], block: Block) -> bool:
    middles = [(line.left + line.right) / 2 for line in block.lines]
    if len(middles) == 1:
        # One line is centered when it stands in the middle of the page's text and does not begin where that does.
        left, right = min(held.left for held in blocks), max(held.right for held in blocks)
        return len(blocks) > 2 and abs(middles[0] - (left + right) / 2) < 3 and block.left > left + 2 * block.size
    lefts = [line.left for line in block.lines]
    return max(middles) - min(middles) < 0.6 * block.size and max(lefts) - min(lefts) > block.size


def _erase(page: Page, gone: set[int]) -> None:
    """Takes letters out of their operators. A gap as wide as the letter keeps the rest of the line where it is."""
    from pypdf.generic import ArrayObject, ByteStringObject, FloatObject

    held: dict[tuple[int, int], dict[int, list[Char]]] = {}
    contents = {id(content): content for content in page.contents}
    for content in page.contents:
        content.before = list(content.operations)
    for char in page.chars:
        if id(char) in gone:
            held.setdefault((id(char.content), char.operator), {}).setdefault(char.string, []).append(char)
    # A form may be drawn several times, and its operators are changed once.
    for (content_id, operator), strings in held.items():
        content = contents[content_id]
        operands, name = content.operations[operator]
        items = list(operands[0]) if name == b"TJ" else [operands[-1]]
        out = ArrayObject()
        for index, item in enumerate(items):
            chars = {char.byte: char for char in strings.get(index if name == b"TJ" else strings and next(iter(strings)), [])} if isinstance(item, bytes) else {}
            if not chars:
                out.append(item)
                continue
            raw, at = bytes(item), 0
            font = next(iter(chars.values())).font
            step = 2 if font.wide else 1
            kept = b""
            while at < len(raw):
                char = chars.get(at)
                if char is None:
                    kept += raw[at:at + step]
                else:
                    if kept:
                        out.append(ByteStringObject(kept))
                        kept = b""
                    width = next(iter(font.read(raw[at:at + char.length])))[2]
                    out.append(FloatObject(round(-1000 * width, 3)))
                    out.append(_Spacing(char))
                at += step
            if kept:
                out.append(ByteStringObject(kept))
        content.operations[operator:operator + 1] = [_Marked((operands, name, out))]
    for content in page.contents:
        _write_erased(content)


class _Spacing:
    """Stands for the space between letters (``Tc``, ``Tw``) that an erased letter had."""

    def __init__(self, char: Char):
        self.char = char


class _Marked(tuple):
    """An operator whose letters are partly gone: ``(operands, operator, what a TJ shows instead)``."""


def _write_erased(content: Content) -> None:
    """Puts a TJ in the place of each marked operator, with the space between letters in force there."""
    from pypdf.generic import ArrayObject, FloatObject

    spacing = words = size = 0.0
    kept: list[tuple[float, float, float]] = []
    out, moved = [], {}
    for index, item in enumerate(content.operations):
        moved[index] = len(out)
        operands, name = item[0], item[1]
        if name == b"q":
            kept.append((spacing, words, size))
        elif name == b"Q" and kept:
            spacing, words, size = kept.pop()
        elif name == b"Tc":
            spacing = float(operands[0])
        elif name == b"Tw":
            words = float(operands[0])
        elif name == b"Tf":
            size = float(operands[1])
        elif name == b'"':
            words, spacing = float(operands[0]), float(operands[1])
        if not isinstance(item, _Marked):
            out.append(item)
            continue
        if name == b'"':
            out += [([operands[0]], b"Tw"), ([operands[1]], b"Tc")]
        if name in (b"'", b'"'):
            out.append(([], b"T*"))
        row = ArrayObject()
        for part in item[2]:
            if isinstance(part, _Spacing):
                space = spacing + (words if part.char.text == " " and part.char.length == 1 else 0)
                if size and space:
                    row.append(FloatObject(round(-1000 * space / size, 3)))
            else:
                row.append(part)
        moved[index] = len(out)
        out.append(([row], b"TJ"))
    content.operations = out
    content.moved = moved


def _drawn(row: list[_Letter], x: float, y: float, scale: float, extra: float) -> list[tuple]:
    """``(first letter, x, y, size, bytes)`` for each run of letters in one font and colour."""
    out: list[list] = []
    before = None
    for letter in row:
        look = letter.face, letter.like.paint, round(letter.like.size, 2), round(letter.like.stretch, 3)
        code = letter.old is not None and _own_code(letter.old) or letter.face.code(letter.text)
        if letter.text == " " and (code is None or extra):
            before = None
        elif code is None:
            raise ValueError(f"the font of the page has no letter {letter.text!r}")
        elif before == look:
            out[-1][4] += code
        else:
            out.append([letter, x, y, letter.like.size * scale, code])
            before = look
        x += letter.width(scale) + (extra if letter.text == " " else 0)
    return [tuple(item) for item in out]


def _own_code(char: Char) -> bytes:
    content = char.content
    operands, name = content.before[char.operator]
    raw = operands[0][char.string] if name == b"TJ" else operands[-1]
    return bytes(raw)[char.byte:char.byte + char.length]


def _insert(anchor: Char, drawn: list[tuple]) -> None:
    """Draws the runs right behind the operator that held the old words, so that they lie, and are read, where those were."""
    from pypdf.generic import ArrayObject, ByteStringObject, FloatObject, NameObject

    content = anchor.content
    names = [operator for _operands, operator in content.before]
    # A text is parted where no marked content is open in it, else the runs follow its end.
    start = max(index for index in range(anchor.operator) if names[index] == b"BT")
    depth = sum({b"BDC": 1, b"BMC": 1, b"EMC": -1}.get(name, 0) for name in names[start:anchor.operator + 1])
    at = anchor.operator
    while depth and names[at] != b"ET":
        at += 1
        depth += {b"BDC": 1, b"BMC": 1, b"EMC": -1}.get(names[at], 0)
    matrix, text, line, size, scaling = content.after[at]

    def numbers(*values: float) -> list:
        return [FloatObject(round(value, 5)) for value in values]

    operations: list = [([], b"q"), (numbers(*inverse(matrix)), b"cm")]
    for letter, x, y, high, code in drawn:
        operations += [(list(operands), operator) for operands, operator in letter.like.paint]
        operations += [([], b"BT"), ([NameObject(letter.face.key), *numbers(high)], b"Tf"), (numbers(letter.like.stretch, 0, 0, 1, x, y), b"Tm")]
        operations += [(numbers(0), name) for name in (b"Tc", b"Tw", b"Ts")] + [(numbers(100), b"Tz")]
        operations += [([ByteStringObject(code)], b"Tj"), ([], b"ET")]
    operations.append(([], b"Q"))
    if names[at] != b"ET":
        # The text goes on where it was: on its line, and on it behind the last letter.
        behind = times(text, inverse(line))[4]
        operations = [([], b"ET"), *operations, ([], b"BT"), (numbers(*line), b"Tm")]
        if behind and size and scaling:
            operations.append(([ArrayObject(numbers(-1000 * behind / size / scaling))], b"TJ"))
    content.operations[content.moved[at] + 1:content.moved[at] + 1] = operations


def _store(writer, given, page: Page, added: dict[str, object]) -> None:
    from pypdf.generic import DictionaryObject, NameObject, StreamObject

    for content in page.contents:
        content.stream.operations = content.operations
        data = content.stream.get_data()
        if content.form is not None:
            content.form.set_data(data)
            holder = content.form
        else:
            stream = StreamObject()
            stream.set_data(data)
            given[NameObject("/Contents")] = writer._add_object(stream.flate_encode())
            holder = given
        if not added:
            continue
        resources = holder.get("/Resources")
        resources = resources.get_object() if resources is not None else DictionaryObject()
        if "/Resources" not in holder:
            holder[NameObject("/Resources")] = resources
        fonts = resources.get("/Font")
        fonts = fonts.get_object() if fonts is not None else DictionaryObject()
        if "/Font" not in resources:
            resources[NameObject("/Font")] = fonts
        for key, font in added.items():
            fonts[NameObject(key)] = font


def _check(source: str | Path, target: str | Path, number: int, new: str) -> None:
    """Reads the new file again: the words are there, and the other pages say what they said."""
    old, made = _open(source), _open(target)
    if len(old.pages) != len(made.pages):
        raise ValueError("the change would lose pages of the PDF")
    letters = _letters("".join(char.text for char in pdf_text.read_page(made.pages[number - 1], made).chars))
    pieces = [piece for piece in re.findall(r"\S+", new) if len(piece) > 1] or ([new.strip()] if new.strip() else [])
    if missing := [piece for piece in pieces if _letters(piece) not in letters and not is_cjk(piece[0])]:
        raise ValueError(f"the new file does not show {missing[0]!r}")
    for index in {max(0, number - 2), min(len(old.pages) - 1, number)} - {number - 1}:
        if old.pages[index].extract_text() != made.pages[index].extract_text():
            raise ValueError(f"the change would alter page {index + 1}")


# ---- fonts of the computer -------------------------------------------------------------------------------


def _folders() -> list[Path]:
    home = Path.home()
    if sys.platform == "win32":
        return [Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts", Path(os.environ.get("LOCALAPPDATA", home)) / "Microsoft" / "Windows" / "Fonts"]
    if sys.platform == "darwin":
        return [Path("/System/Library/Fonts"), Path("/System/Library/Fonts/Supplemental"), Path("/Library/Fonts"), home / "Library" / "Fonts"]
    return [Path("/usr/share/fonts"), Path("/usr/local/share/fonts"), home / ".local" / "share" / "fonts", home / ".fonts"]


#: Fonts with many languages, the first ones first: with and without serifs, regular and bold.
_KNOWN = {
    (False, False): ("msyh.ttc", "segoeui.ttf", "arial.ttf", "malgun.ttf", "YuGothM.ttc", "msgothic.ttc", "simhei.ttf", "Deng.ttf", "Arial Unicode.ttf", "STHeiti Light.ttc",
                     "Arial.ttf", "DejaVuSans.ttf", "wqy-microhei.ttc", "wqy-zenhei.ttc", "DroidSansFallbackFull.ttf", "DroidSansFallback.ttf", "LiberationSans-Regular.ttf",
                     "NotoSans-Regular.ttf"),
    (False, True): ("msyhbd.ttc", "segoeuib.ttf", "arialbd.ttf", "malgunbd.ttf", "YuGothB.ttc", "Dengb.ttf", "STHeiti Medium.ttc", "Arial Bold.ttf", "DejaVuSans-Bold.ttf",
                    "LiberationSans-Bold.ttf", "NotoSans-Bold.ttf"),
    (True, False): ("simsun.ttc", "times.ttf", "Songti.ttc", "Times New Roman.ttf", "DejaVuSerif.ttf", "LiberationSerif-Regular.ttf", "uming.ttc", "NotoSerif-Regular.ttf"),
    (True, True): ("timesbd.ttf", "simhei.ttf", "Times New Roman Bold.ttf", "DejaVuSerif-Bold.ttf", "LiberationSerif-Bold.ttf", "NotoSerif-Bold.ttf"),
}


@functools.lru_cache(maxsize=1)
def _installed() -> dict[str, str]:
    found: dict[str, str] = {}
    for folder in _folders():
        for base, _folders_, names in os.walk(folder):
            for name in names:
                if name.lower().endswith((".ttf", ".ttc")):
                    found.setdefault(name.lower(), os.path.join(base, name))
    return found


def _computer_fonts(serif: bool, bold: bool) -> list[tuple[str, int]]:
    installed = _installed()
    order = [(serif, bold), (serif, False), (not serif, bold), (not serif, False)]
    return [(installed[name.lower()], 0) for look in dict.fromkeys(order) for name in _KNOWN[look] if name.lower() in installed]


@functools.lru_cache(maxsize=1)
def _names() -> dict[str, tuple[str, int]]:
    """The installed fonts by the name a PDF calls them, such as ``Georgia-Bold``."""
    found: dict[str, tuple[str, int]] = {}
    for path in _installed().values():
        try:
            with open(path, "rb") as stream:
                head = stream.read(12)
                starts = [0]
                if head[:4] == b"ttcf":
                    count = min(struct.unpack(">I", head[8:12])[0], 40)
                    starts = list(struct.unpack(f">{count}I", stream.read(4 * count)))
                for index, start in enumerate(starts):
                    if name := _name_of(stream, start):
                        found.setdefault(name, (path, index))
        except (OSError, struct.error):
            continue
    return found


def _name_of(stream, start: int) -> str:
    stream.seek(start)
    kind, count = struct.unpack(">4sH", stream.read(6))
    if kind not in (b"\0\1\0\0", b"true"):
        return ""
    stream.seek(start + 12)
    for tag, _sum, at, size in struct.iter_unpack(">4sIII", stream.read(16 * count)):
        if tag == b"name":
            stream.seek(at)
            data = stream.read(size)
            rows, texts = struct.unpack(">2H", data[2:6])
            for platform, _encoding, _language, what, long, place in struct.iter_unpack(">6H", data[6:6 + 12 * rows]):
                if what == 6:
                    return data[texts + place:texts + place + long].decode("utf-16-be" if platform in (0, 3) else "latin-1", "ignore")
    return ""


class _TrueType:
    """A TrueType font file, as far as a PDF needs it."""

    def __init__(self, path: str, index: int = 0):
        data = Path(path).read_bytes()
        start = 0
        if data[:4] == b"ttcf":
            start = struct.unpack(">I", data[12 + 4 * index:16 + 4 * index])[0]
        if data[start:start + 4] not in (b"\0\1\0\0", b"true"):
            raise ValueError("the font has no TrueType outlines")
        count = struct.unpack(">H", data[start + 4:start + 6])[0]
        self.data = data
        self.tables = {}
        for number in range(count):
            tag, _sum, at, size = struct.unpack(">4sIII", data[start + 12 + 16 * number:start + 28 + 16 * number])
            self.tables[tag.decode("latin-1")] = at, size
        head = self.table("head")
        self.unit = struct.unpack(">H", head[18:20])[0]
        self.box = struct.unpack(">4h", head[36:44])
        self.long = struct.unpack(">h", head[50:52])[0] == 1
        hhea = self.table("hhea")
        self.ascent, self.descent = struct.unpack(">2h", hhea[4:8])
        self.measured = struct.unpack(">H", hhea[34:36])[0]
        self.glyphs = struct.unpack(">H", self.table("maxp")[4:6])[0]
        self.advance = self.table("hmtx")
        self.table("glyf")
        if self.table("OS/2")[8:10] and struct.unpack(">H", self.table("OS/2")[8:10])[0] & 0x000F == 2:
            raise ValueError("the font may not be put into a document")
        self.name = re.sub(r"[^A-Za-z0-9-]", "", Path(path).stem) or "Font"
        self._map = self._read_map()

    def table(self, tag: str) -> bytes:
        at, size = self.tables[tag]
        return self.data[at:at + size]

    def _read_map(self):
        cmap = self.table("cmap")
        best: dict[int, int] = {}
        for number in range(struct.unpack(">H", cmap[2:4])[0]):
            platform, _kind, at = struct.unpack(">HHI", cmap[4 + 8 * number:12 + 8 * number])
            form = struct.unpack(">H", cmap[at:at + 2])[0]
            if platform in (0, 3) and form in (4, 12):
                best[form] = at
        if 12 in best:
            at = best[12]
            count = struct.unpack(">I", cmap[at + 12:at + 16])[0]
            groups = list(struct.iter_unpack(">III", cmap[at + 16:at + 16 + 12 * count]))
            return lambda code: next((glyph + code - first for first, last, glyph in groups if first <= code <= last), 0)
        if 4 not in best:
            raise ValueError("the font has no table of its characters")
        at = best[4]
        double = struct.unpack(">H", cmap[at + 6:at + 8])[0]
        size = double // 2
        ends = struct.unpack(f">{size}H", cmap[at + 14:at + 14 + double])
        starts = struct.unpack(f">{size}H", cmap[at + 16 + double:at + 16 + 2 * double])
        deltas = struct.unpack(f">{size}H", cmap[at + 16 + 2 * double:at + 16 + 3 * double])
        base = at + 16 + 3 * double
        offsets = struct.unpack(f">{size}H", cmap[base:base + double])

        def glyph(code: int) -> int:
            for index in range(size):
                if code <= ends[index]:
                    if code < starts[index]:
                        return 0
                    if not offsets[index]:
                        return (code + deltas[index]) & 0xFFFF
                    place = base + 2 * index + offsets[index] + 2 * (code - starts[index])
                    found = struct.unpack(">H", cmap[place:place + 2])[0]
                    return (found + deltas[index]) & 0xFFFF if found else 0
            return 0

        return glyph

    @functools.lru_cache(maxsize=4096)
    def glyph(self, letter: str) -> int:
        return self._map(ord(letter))

    def _advance(self, glyph: int) -> int:
        at = 4 * min(glyph, self.measured - 1)
        return struct.unpack(">H", self.advance[at:at + 2])[0]

    def width(self, letter: str) -> float:
        return self._advance(self.glyph(letter)) / self.unit

    def _outline(self, glyph: int) -> bytes:
        size = 4 if self.long else 2
        at = self.tables["loca"][0] + size * glyph
        first, last = struct.unpack(">2I" if self.long else ">2H", self.data[at:at + 2 * size])
        if not self.long:
            first, last = 2 * first, 2 * last
        base = self.tables["glyf"][0]
        return self.data[base + first:base + last]

    def _parts(self, glyph: int) -> list[int]:
        """The glyphs a glyph is put together from."""
        data = self._outline(glyph)
        if len(data) < 10 or struct.unpack(">h", data[:2])[0] >= 0:
            return []
        out, at = [], 10
        while True:
            flags, part = struct.unpack(">2H", data[at:at + 4])
            out.append(part)
            at += 4 + (4 if flags & 1 else 2) + (2 if flags & 8 else 4 if flags & 64 else 8 if flags & 128 else 0)
            if not flags & 32:
                return out

    def _subset(self, wanted: set[int]) -> bytes:
        """The font with the outlines of these glyphs only."""
        waiting, needed = [0, *wanted], set()
        while waiting:
            glyph = waiting.pop()
            if glyph not in needed and glyph < self.glyphs:
                needed.add(glyph)
                waiting += self._parts(glyph)
        outlines, places = bytearray(), []
        for glyph in range(self.glyphs):
            places.append(len(outlines))
            if glyph in needed:
                outlines += self._outline(glyph)
                outlines += b"\0" * (-len(outlines) % 4)
        places.append(len(outlines))
        head = bytearray(self.table("head"))
        head[8:12] = b"\0\0\0\0"
        head[50:52] = b"\0\1"
        tables = {"head": bytes(head), "hhea": self.table("hhea"), "maxp": self.table("maxp"), "hmtx": self.advance,
                  "loca": struct.pack(f">{len(places)}I", *places), "glyf": bytes(outlines)}
        tables |= {tag: self.table(tag) for tag in ("cvt ", "fpgm", "prep") if tag in self.tables}
        power = 1
        while power * 2 <= len(tables):
            power *= 2
        out = struct.pack(">IHHHH", 0x00010000, len(tables), power * 16, power.bit_length() - 1, (len(tables) - power) * 16)
        at, body = 12 + 16 * len(tables), b""
        for tag, data in sorted(tables.items()):
            padded = data + b"\0" * (-len(data) % 4)
            total = sum(struct.unpack(f">{len(padded) // 4}I", padded)) & 0xFFFFFFFF
            out += struct.pack(">4sIII", tag.encode("latin-1"), total, at + len(body), len(data))
            body += padded
        return out + body

    def embedded(self, writer, letters: set[str]):
        from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject, NumberObject, StreamObject, TextStringObject

        glyphs = {self.glyph(letter): letter for letter in letters}
        name = NameObject("/OPNFNT+" + self.name)

        def number(value: float) -> NumberObject:
            return NumberObject(round(value * 1000 / self.unit))

        file = StreamObject()
        data = self._subset(set(glyphs))
        file.set_data(data)
        file = file.flate_encode()
        file[NameObject("/Length1")] = NumberObject(len(data))
        descriptor = DictionaryObject({
            NameObject("/Type"): NameObject("/FontDescriptor"), NameObject("/FontName"): name, NameObject("/Flags"): NumberObject(4),
            NameObject("/FontBBox"): ArrayObject(number(edge) for edge in self.box), NameObject("/ItalicAngle"): NumberObject(0),
            NameObject("/Ascent"): number(self.ascent), NameObject("/Descent"): number(self.descent), NameObject("/CapHeight"): number(self.ascent * 0.75),
            NameObject("/StemV"): NumberObject(80), NameObject("/FontFile2"): writer._add_object(file)})
        widths = ArrayObject()
        for glyph in sorted(glyphs):
            widths += [NumberObject(glyph), ArrayObject([FloatObject(round(self._advance(glyph) * 1000 / self.unit, 2))])]
        inner = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/CIDFontType2"), NameObject("/BaseFont"): name,
            NameObject("/CIDSystemInfo"): DictionaryObject({NameObject("/Registry"): TextStringObject("Adobe"), NameObject("/Ordering"): TextStringObject("Identity"),
                                                            NameObject("/Supplement"): NumberObject(0)}),
            NameObject("/FontDescriptor"): writer._add_object(descriptor), NameObject("/W"): widths, NameObject("/CIDToGIDMap"): NameObject("/Identity")})
        rows = [f"<{glyph:04X}> <{letter.encode('utf-16-be').hex().upper()}>" for glyph, letter in sorted(glyphs.items())]
        table = "".join(f"{len(rows[at:at + 100])} beginbfchar\n" + "\n".join(rows[at:at + 100]) + "\nendbfchar\n" for at in range(0, len(rows), 100))
        says = StreamObject()
        says.set_data(("/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n/CMapName /OP def\n/CMapType 2 def\n1 begincodespacerange\n"
                       f"<0000> <FFFF>\nendcodespacerange\n{table}endcmap\nend\nend\n").encode("ascii"))
        return writer._add_object(DictionaryObject({
            NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type0"), NameObject("/BaseFont"): name,
            NameObject("/Encoding"): NameObject("/Identity-H"), NameObject("/DescendantFonts"): ArrayObject([writer._add_object(inner)]),
            NameObject("/ToUnicode"): writer._add_object(says.flate_encode())}))


__all__ = ["Line", "read", "replace"]
