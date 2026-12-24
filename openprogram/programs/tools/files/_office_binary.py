"""Documents, workbooks and presentations of Office 97 to 2003 (.doc, .xls, .ppt), and those of WPS Office.

These files are compound files: a file system in one file, whose streams
hold binary records ([MS-CFB], [MS-DOC], [MS-XLS], [MS-PPT]). Read here are
the text with headings, lists, tables, notes and comments of a document; the
values, formulas, dates, merged ranges, comments and charts of a workbook; and
the slides with their speaker notes. An encrypted file and a format before Office 97 are
named as what they are.
"""
from __future__ import annotations

from collections.abc import Iterator
import contextlib
import struct

from ._office import (
    PASSWORD,
    Block,
    Cell,
    Document,
    Extras,
    NumberFormats,
    OlderFormat,
    Sheet,
    Slide,
    Unreadable,
    _counted,
    _range,
    flat,
    one_line,
)
from ._xls_formulas import Names, Unshown, chart


def from_compound(data: bytes) -> Document | _Xls | _Ppt:
    files = Compound(data)
    if files.has("EncryptedPackage"):
        raise Unreadable(PASSWORD, "password")
    if files.has("WordDocument"):
        return _Doc(files).document()
    if files.has("Workbook"):
        return _Xls(files.read("Workbook"))
    if files.has("Book"):
        return _Xls(files.read("Book"))
    if files.has("PowerPoint Document"):
        return _Ppt(files)
    if files.has("PP40") or files.has("PP97_DUALSTORAGE"):
        raise OlderFormat("it is a presentation of PowerPoint 95 or earlier", ".ppt")
    raise Unreadable("it holds no document, workbook or presentation")


def _u16(data: bytes, at: int) -> int:
    return struct.unpack_from("<H", data, at)[0]


def _u32(data: bytes, at: int) -> int:
    return struct.unpack_from("<I", data, at)[0]


class Compound:
    """The streams of a compound file."""

    _END = 0xFFFFFFFA  # this value and those above it are marks, not sectors

    def __init__(self, data: bytes):
        self.data = data
        if len(data) < 512:
            raise Unreadable("it is shorter than its header")
        self.size, self.small = 1 << _u16(data, 30), 1 << _u16(data, 32)
        if self.size not in (512, 4096) or self.small != 64:
            raise Unreadable("its header is damaged")
        self.limit = _u32(data, 56)
        tables = list(struct.unpack_from("<109I", data, 76))
        more, seen = _u32(data, 68), 0
        while more < self._END and seen < len(data) // self.size:
            entries = struct.unpack(f"<{self.size // 4}I", self._sector(more))
            tables += entries[:-1]
            more, seen = entries[-1], seen + 1
        self.table: list[int] = []
        for sector in tables:
            if sector < self._END:
                self.table += struct.unpack(f"<{self.size // 4}I", self._sector(sector))
        directory = self._chain(_u32(data, 48))
        self.entries: dict[str, tuple[int, int]] = {}
        root = None
        for at in range(0, len(directory) - 127, 128):
            kind, length = directory[at + 66], _u16(directory, at + 64)
            name = directory[at:at + max(0, length - 2)].decode("utf-16-le", "replace")
            entry = (_u32(directory, at + 116), _u32(directory, at + 120))
            if kind == 5:
                root = entry
            elif kind == 2:
                self.entries.setdefault(name, entry)
        self._small = self._chain(root[0]) if root else b""
        self._small_table: list[int] = []
        if _u32(data, 60) < self._END:
            held = self._chain(_u32(data, 60))
            self._small_table = list(struct.unpack(f"<{len(held) // 4}I", held[:len(held) // 4 * 4]))

    def _sector(self, number: int) -> bytes:
        start = (number + 1) * self.size
        found = self.data[start:start + self.size]
        if not found:
            raise Unreadable("it is incomplete")
        return found.ljust(self.size, b"\0")

    def _chain(self, first: int) -> bytes:
        out, number = [], first
        while number < self._END and number < len(self.table) and len(out) <= len(self.table):
            out.append(self._sector(number))
            number = self.table[number]
        return b"".join(out)

    def has(self, name: str) -> bool:
        return name in self.entries

    def read(self, name: str) -> bytes:
        first, size = self.entries.get(name, (self._END, 0))
        if size >= self.limit:
            return self._chain(first)[:size]
        out, number = [], first
        while number < len(self._small_table) and len(out) <= len(self._small_table):
            out.append(self._small[number * 64:number * 64 + 64])
            number = self._small_table[number]
        return b"".join(out)[:size]


# ---- Word 97 to 2003 -------------------------------------------------------

_BULLET, _NO_NUMBER = 23, 255
_NUMBERS = {0: "decimal", 1: "upperRoman", 2: "lowerRoman", 3: "upperLetter", 4: "lowerLetter", 22: "decimalZero"}


class _Doc:
    """The main text with its notes and comments. Text of a tracked deletion reads as kept."""

    def __init__(self, files: Compound):
        self.stream = files.read("WordDocument")
        flags = _u16(self.stream, 10)
        if flags & 0x0100:
            raise Unreadable(PASSWORD, "password")
        if _u16(self.stream, 2) < 193:
            raise OlderFormat("it is a document of Word 95 or earlier", ".doc")
        self.table = files.read("1Table" if flags & 0x0200 else "0Table")
        #: The lengths of the main text, footnotes and headers, then comments, endnotes and text boxes.
        self.lengths = (*struct.unpack_from("<3I", self.stream, 0x4C), *struct.unpack_from("<3I", self.stream, 0x5C))
        self.pieces = self._read_pieces()
        self.levels: dict[int, list[tuple[int, int, str]]] = {}
        self.lists: list[int] = []
        self._read_lists()
        self.counts: dict[int, list[int | None]] = {}
        self.properties = self._read_properties()

    def _held(self, index: int) -> bytes:
        """What the pair ``index`` of the file information block names in the table stream."""
        at, size = struct.unpack_from("<2I", self.stream, 154 + 8 * index)
        return self.table[at:at + size] if size else b""

    def _read_pieces(self) -> list[tuple[int, int, int, bool]]:
        """``(first character, end, place in the stream, one byte a character)`` of each piece of the text."""
        held, at = self._held(33), 0
        while at < len(held) and held[at] == 1:
            at += 3 + _u16(held, at + 1)
        if at >= len(held) or held[at] != 2:
            raise Unreadable("its text is damaged")
        size = _u32(held, at + 1)
        held = held[at + 5:at + 5 + size]
        count = (size - 4) // 12
        ends = struct.unpack_from(f"<{count + 1}I", held)
        out = []
        for number in range(count):
            place = _u32(held, 4 * (count + 1) + 8 * number + 2)
            single = bool(place & 0x40000000)
            out.append((ends[number], ends[number + 1], (place & 0x3FFFFFFF) // (2 if single else 1), single))
        return out

    def characters(self, start: int, end: int) -> str:
        out = []
        for first, last, place, single in self.pieces:
            low, high = max(first, start), min(last, end)
            if low < high:
                width = 1 if single else 2
                raw = self.stream[place + (low - first) * width:place + (high - first) * width]
                out.append(raw.decode("cp1252" if single else "utf-16-le", "replace"))
        return "".join(out)

    def _place(self, character: int) -> int:
        for first, last, place, single in self.pieces:
            if first <= character < last:
                return place + (character - first) * (1 if single else 2)
        return -1

    def _read_properties(self) -> list[tuple[int, int, int, bytes]]:
        """``(place, end, style, exceptions)`` of every paragraph, by its place in the stream."""
        held = self._held(13)
        count = (len(held) - 4) // 8
        out = []
        for number in range(count):
            page_at = (_u32(held, 4 * (count + 1) + 4 * number) & 0x3FFFFF) * 512
            page = self.stream[page_at:page_at + 512]
            if len(page) < 512:
                continue
            runs = page[511]
            for run in range(runs):
                start, end = struct.unpack_from("<2I", page, 4 * run)
                at = page[4 * (runs + 1) + 13 * run] * 2
                if not at or at >= 510:
                    out.append((start, end, 0, b""))
                    continue
                size = page[at] * 2 - 1
                if not page[at]:
                    at, size = at + 1, page[at + 1] * 2
                out.append((start, end, _u16(page, at + 1), page[at + 3:at + 1 + size]))
        return sorted(out)

    def _read_lists(self) -> None:
        held = self._held(73)
        if len(held) < 2:
            return
        place = _u32(self.stream, 154 + 8 * 73) + len(held)
        for number in range(_u16(held, 0)):
            at = 2 + 28 * number
            if at + 28 > len(held):
                return
            levels = []
            for _level in range(1 if held[at + 26] & 1 else 9):
                if place + 28 > len(self.table):
                    return
                start, form = _u32(self.table, place), self.table[place + 4]
                place += 28 + self.table[place + 25] + self.table[place + 24]
                size = _u16(self.table, place)
                levels.append((start, form, self.table[place + 2:place + 2 + 2 * size].decode("utf-16-le", "replace")))
                place += 2 + 2 * size
            self.levels[_u32(held, at)] = levels
        named = self._held(74)
        if len(named) >= 4:
            self.lists = [_u32(named, 4 + 16 * n) for n in range(min(_u32(named, 0), (len(named) - 4) // 16))]

    def _paragraph(self, character: int) -> tuple[int, int, int, bool, bool]:
        """``(heading, list, level, in a table, end of a row)`` of the paragraph whose mark is at ``character``."""
        place = self._place(character)
        low, high = 0, len(self.properties)
        while low < high:
            middle = (low + high) // 2
            if self.properties[middle][1] <= place:
                low = middle + 1
            else:
                high = middle
        style, held = (self.properties[low][2:] if low < len(self.properties) and self.properties[low][0] <= place
                       else (0, b""))
        found = {0x2416: 0, 0x2417: 0, 0x460B: 0, 0x260A: 0, 0x2640: 9, 0x6649: 0}
        at = 0
        while at + 2 <= len(held):
            code = _u16(held, at)
            at += 2
            size = (1, 1, 2, 4, 2, 2, 0, 3)[code >> 13]
            if code >> 13 == 6:
                if at >= len(held):
                    break
                size = 1 + held[at] + (1 if code == 0xD608 else 0)
                if code == 0xD608 and at + 2 <= len(held):
                    size = 1 + _u16(held, at)
            if code in found and at + size <= len(held):
                found[code] = int.from_bytes(held[at:at + size], "little")
            at += size
        # The built-in styles 1 to 9 are the headings, in every language.
        heading = style if 1 <= style <= 9 else found[0x2640] + 1 if found[0x2640] < 9 else 0
        return heading, found[0x460B], found[0x260A], bool(found[0x2416] or found[0x6649]), bool(found[0x2417])

    def _label(self, number: int, level: int) -> str:
        if not 0 < number <= len(self.lists) or not (levels := self.levels.get(self.lists[number - 1])):
            return ""
        level = min(level, len(levels) - 1)
        start, form, text = levels[level]
        if form == _BULLET:
            return "-"
        if form == _NO_NUMBER and not any(ord(mark) > 8 for mark in text):
            return ""
        counts = self.counts.setdefault(self.lists[number - 1], [None] * 9)
        held = counts[level]
        counts[level] = start if held is None else held + 1
        counts[level + 1:] = [None] * (8 - level)

        def shown(of: int) -> str:
            value = counts[of] if counts[of] is not None else levels[of][0]
            return _counted(value or 0, _NUMBERS.get(levels[of][1], "decimal"))

        # The characters 0 to 8 stand for the numbers of the levels.
        return "".join(shown(ord(mark)) if ord(mark) < len(levels) else mark for mark in text).strip()

    def _text(self, text: str, notes: dict[str, Iterator[int]]) -> str:
        """The text as a reader sees it: a field shows its result, and an address behind its link."""
        out: list[str] = []
        fields: list[list] = []
        for mark in text:
            if mark == "\x13":
                fields.append([[], False, len(out)])
            elif mark == "\x14" and fields:
                fields[-1][1], fields[-1][2] = True, len(out)
            elif mark == "\x15" and fields:
                code, _shown, at = fields.pop()
                parts = "".join(code).split('"')
                shown = "".join(out[at:])
                if parts[0].strip().upper().startswith("HYPERLINK") and "\\L" not in parts[0].upper() and len(parts) > 1 \
                        and parts[1] != shown and shown:
                    out[at:] = [f"[{shown}]({parts[1]})"]
            elif fields and not fields[-1][1]:
                fields[-1][0].append(mark)
            elif mark == "\x02":
                out.append(f"[^{number}]" if (number := next(notes["note"], None)) is not None else "")
            elif mark == "\x05":
                out.append(f"[comment {number}]" if (number := next(notes["comment"], None)) is not None else "")
            elif mark == "\x01":
                out.append("[image]")
            elif mark in "\x0b":
                out.append("\n")
            elif mark == "\x1e":
                out.append("-")
            elif mark >= " " or mark == "\t":
                out.append(mark)
        return "".join(out)

    def _blocks(self, start: int, end: int, notes: dict[str, Iterator[int]]) -> list[Block]:
        text = self.characters(start, end)
        out: list[Block] = []
        rows: list[list[str]] = []
        row: list[str] = []
        cell: list[Block] = []

        def close() -> None:
            nonlocal rows, row, cell
            if row or cell:
                rows.append([*row, *([flat(cell)] if cell else [])])
            if rows:
                out.append(Block(rows=rows))
            rows, row, cell = [], [], []

        at = 0
        while at < len(text):
            stop = at
            while stop < len(text) and text[stop] not in "\r\x07\x0c":
                stop += 1
            mark = text[stop:stop + 1]
            heading, number, level, in_table, row_end = self._paragraph(start + stop)
            said = self._text(text[at:stop], notes).strip(" ").rstrip()
            at = stop + 1
            if not in_table and mark != "\x07":
                close()
            if row_end and mark == "\x07":
                rows.append(row)
                row, cell = [], []
                continue
            if said:
                label = self._label(number, level) if number and number != 0x7FF else ""
                block = Block(said, heading, level if label else 0, label)
                (cell if in_table or mark == "\x07" else out).append(block)
            if mark == "\x07":
                row.append(flat(cell))
                cell = []
        close()
        return out

    def _notes(self, index: int, length: int, start: int, size: int = 0) -> list[str]:
        """The texts of the footnotes, comments, endnotes or text boxes: the pair ``index`` holds where each
        begins, with ``size`` bytes about each."""
        held = self._held(index)
        if len(held) < 8 or not length:
            return []
        places = struct.unpack_from(f"<{(len(held) - 4) // (4 + size) + 1}I", held)
        return [flat(self._blocks(start + first, start + last, {"note": iter(()), "comment": iter(())})).strip()
                for first, last in zip(places, places[1:]) if first < last <= length]

    def _marks(self, index: int, size: int) -> int:
        held = self._held(index)
        return max(0, (len(held) - 4) // (4 + size)) if held else 0

    def document(self) -> Document:
        text, foot, head, comment, end, boxes = self.lengths
        # Footnotes and endnotes have the same mark; they are numbered in the order of the text.
        foots, ends = ([value for value, in struct.iter_unpack("<I", self._held(index)[:4 * self._marks(index, 2)])]
                       for index in (2, 46))
        order = [name for _place, name in sorted([(place, str(n)) for n, place in enumerate(foots, 1)]
                                                 + [(place, f"e{n}") for n, place in enumerate(ends, 1)])]
        blocks = self._blocks(0, text, {"note": iter(order), "comment": iter(range(1, self._marks(4, 30) + 1))})
        notes = [f"[^{n}]: {said}" for n, said in enumerate(self._notes(3, foot, text), 1) if said]
        at = text + foot + head
        people = self._authors()
        comments = self._notes(5, comment, at)
        notes_end = [f"[^e{n}]: {said}" for n, said in enumerate(self._notes(47, end, at + comment), 1) if said]
        notes += notes_end + [f"[comment {n}] {people.get(n, '')}: {said}".replace("] : ", "] ")
                              for n, said in enumerate(comments, 1) if said]
        notes += [f"[text box] {said}" for said in self._notes(56, boxes, at + comment + end, 22) if said]
        notes += self._headers(text + foot, head)
        return Document("Word document", blocks, notes)

    def _authors(self) -> dict[int, str]:
        """The initials of each comment's author."""
        held, count = self._held(4), self._marks(4, 30)
        out = {}
        for number in range(count):
            at = 4 * (count + 1) + 30 * number
            size = min(_u16(held, at), 9)
            out[number + 1] = held[at + 2:at + 2 + 2 * size].decode("utf-16-le", "replace")
        return out

    def _headers(self, start: int, length: int) -> list[str]:
        held = self._held(11)
        if len(held) < 8 or not length:
            return []
        places = struct.unpack_from(f"<{len(held) // 4}I", held)
        found: dict[str, None] = {}
        # After six texts for separators, each section has six: header and footer of even, odd and first pages.
        for number, (first, last) in enumerate(zip(places[6:], places[7:])):
            if first < last <= length:
                said = flat(self._blocks(start + first, start + last, {"note": iter(()), "comment": iter(())}))
                if said:
                    kind = "header" if number % 6 in (0, 1, 4) else "footer"
                    found[f"[page {kind}] {said}"] = None
        return list(found)


# ---- Excel 5 to 2003 -------------------------------------------------------

_ERRORS = {0: "#NULL!", 7: "#DIV/0!", 15: "#VALUE!", 23: "#REF!", 29: "#NAME?", 36: "#NUM!", 42: "#N/A"}


class _Records:
    """A record's data with those that continue it. A text that goes on there repeats its first byte."""

    def __init__(self, chunks: list[bytes]):
        self.chunks, self.chunk, self.at = chunks, 0, 0

    def _next(self) -> bool:
        while self.at >= len(self.chunks[self.chunk]) and self.chunk + 1 < len(self.chunks):
            self.chunk, self.at = self.chunk + 1, 0
        return self.at < len(self.chunks[self.chunk])

    def take(self, size: int) -> bytes:
        out = b""
        while size and self._next():
            held = self.chunks[self.chunk][self.at:self.at + size]
            out, size, self.at = out + held, size - len(held), self.at + len(held)
        if size:
            raise Unreadable("its texts are damaged")
        return out

    def number(self, size: int) -> int:
        return int.from_bytes(self.take(size), "little")

    def text(self, length: int) -> str:
        """A text of BIFF8: flags, then its characters of one byte or two; formatting is skipped."""
        flags = self.number(1)
        runs = self.number(2) if flags & 8 else 0
        more = self.number(4) if flags & 4 else 0
        out = []
        while length:
            if self.at >= len(self.chunks[self.chunk]):
                flags = self.number(1)
                continue
            width = 2 if flags & 1 else 1
            count = min(length, (len(self.chunks[self.chunk]) - self.at) // width)
            if not count:
                raise Unreadable("its texts are damaged")
            out.append(self.take(count * width).decode("utf-16-le" if flags & 1 else "latin-1", "replace"))
            length -= count
        self.take(4 * runs + more)
        return "".join(out)


class _Xls:
    form = "Excel 97-2003"

    def __init__(self, data: bytes):
        self.data = data
        if len(data) < 8 or _u16(data, 0) != 0x0809:
            raise OlderFormat("it is a workbook of Excel 4 or earlier", ".xls")
        self.new = _u16(data, 4) == 0x0600
        self.page = "cp1252"
        self.formats = NumberFormats()
        self.sheets: list[Sheet] = []
        self.texts: list[str] = []
        self.remark = "" if self.new else "a formula shows the value it had when the file was saved; of an Excel 95 file the formula itself is not shown"
        self.names = Names(self._flagged, _ERRORS)
        for kind, chunks in self._records(0):
            body = chunks[0]
            if kind == 0x2F:
                raise Unreadable(PASSWORD, "password")
            if kind == 0x42:
                self._code_page(_u16(body, 0))
            elif kind == 0x22 and _u16(body, 0):
                styles, self.formats = self.formats.styles, NumberFormats(base1904=True)
                self.formats.styles = styles
            elif kind == 0x85:
                held = _Records([body[6:]])
                name = held.text(held.number(1)) if self.new else body[7:7 + body[6]].decode(self.page, "replace")
                self.names.sheets.append(name)
                if body[5] & 0x0F in (0, 2):  # a sheet with cells, or one that is a chart
                    self.sheets.append(Sheet(name, _u32(body, 0), bool(body[4] & 3), body[5] & 0x0F == 2))
            elif self.new and kind in (0x17, 0x18, 0x23, 0x1AE):
                with contextlib.suppress(IndexError, struct.error, Unreadable):
                    self.names.record(kind, b"".join(chunks))
            elif kind == 0x41E:
                held = _Records([body[2:]])
                code = held.text(held.number(2)) if self.new else body[3:3 + body[2]].decode(self.page, "replace")
                self.formats.define(_u16(body, 0), code)
            elif kind == 0xE0:
                self.formats.styles.append(_u16(body, 2))
            elif kind == 0xFC:
                held = _Records(chunks)
                held.take(4)
                self.texts = [held.text(held.number(2)) for _ in range(held.number(4))]

    def _code_page(self, number: int) -> None:
        name = {1200: "cp1252", 32768: "mac_roman", 32769: "cp1252", 10000: "mac_roman"}.get(number, f"cp{number}")
        try:
            "".encode(name)
        except LookupError:
            return
        self.page = name

    @staticmethod
    def _flagged(data: bytes, length: int) -> tuple[str, int]:
        """``(text, size)`` of a text that begins with its flags."""
        held = _Records([data])
        return held.text(length), held.at

    def _records(self, at: int, charts: list[list[tuple[int, bytes]]] | None = None) -> Iterator[tuple[int, list[bytes]]]:
        """The records from a sheet's or the workbook's start to its end. The records of a chart inside a sheet
        are put into ``charts``; one of kind 0x809 stands where the chart does."""
        depth = 0
        held: tuple[int, list[bytes]] | None = None
        while at + 4 <= len(self.data):
            kind, size = struct.unpack_from("<2H", self.data, at)
            body = self.data[at + 4:at + 4 + size]
            at += 4 + size
            if kind == 0x3C and held is not None:
                held[1].append(body)
                continue
            if held is not None:
                yield held
                held = None
            if kind == 0x0809:
                depth += 1
                if depth == 2 and charts is not None:
                    charts.append([])
                    held = kind, [body]
            elif kind == 0x0A:
                depth -= 1
                if depth <= 0:
                    return
            elif depth == 1:
                held = kind, [body]
            elif charts:
                charts[-1].append((kind, body))
        if held is not None:
            yield held

    def dimension(self, key: int) -> str:
        for kind, (body, *_more) in self._records(key):
            if kind == 0x200:
                if self.new:
                    top, bottom, left, right = struct.unpack_from("<2I2H", body)
                else:
                    top, bottom, left, right = struct.unpack_from("<4H", body)
                return _range((top + 1, left + 1, bottom, right)) if bottom > top and right > left else ""
        return ""

    def _short(self, body: bytes, at: int) -> str:
        """A text of a cell itself: its length in two bytes, then its characters."""
        if self.new:
            return _Records([body[at + 2:]]).text(_u16(body, at))
        return body[at + 2:at + 2 + _u16(body, at)].decode(self.page, "replace")

    def rows(self, key: int) -> Iterator[tuple[int, dict[int, Cell]]]:
        # Rows are written in blocks, and in one block a row's cells may stand in another order.
        rows: dict[int, dict[int, Cell]] = {}
        waiting: tuple[int, int] | None = None
        formulas: list[tuple[int, int, bytes, bytes]] = []
        shared: list[tuple[tuple[int, ...], bytes, bytes]] = []

        def put(row: int, column: int, text: str) -> None:
            if text:
                rows.setdefault(row + 1, {})[column + 1] = Cell(one_line(text))

        for kind, chunks in self._records(key):
            body = chunks[0]
            if kind == 0x06 and self.new:
                whole = b"".join(chunks)
                end = 22 + _u16(whole, 20) if len(whole) >= 22 else 0
                formulas.append((_u16(whole, 0), _u16(whole, 2), whole[22:end], whole[end:]))
            elif kind in (0x4BC, 0x221) and self.new and len(body) >= 14:  # the formula of several cells
                whole, start = b"".join(chunks), 10 if kind == 0x4BC else 14
                end = start + _u16(whole, start - 2)
                shared.append((struct.unpack_from("<2H2B", whole), whole[start:end], whole[end:]))
            if kind == 0x207 and waiting:
                put(*waiting, self._short(body, 0))
                waiting = None
            elif kind == 0xBD and len(body) >= 6:
                row, column = struct.unpack_from("<2H", body)
                for number in range((len(body) - 6) // 6):
                    style, value = struct.unpack_from("<HI", body, 4 + 6 * number)
                    put(row, column + number, self._number(_packed(value), style))
            elif kind in (0xFD, 0x203, 0x27E, 0x204, 0xD6, 0x205, 0x06) and len(body) >= 7:
                row, column, style = struct.unpack_from("<3H", body)
                if kind == 0xFD:
                    index = _u32(body, 6)
                    put(row, column, self.texts[index] if index < len(self.texts) else "")
                elif kind == 0x203:
                    put(row, column, self._number(struct.unpack_from("<d", body, 6)[0], style))
                elif kind == 0x27E:
                    put(row, column, self._number(_packed(_u32(body, 6)), style))
                elif kind in (0x204, 0xD6):
                    put(row, column, self._short(body, 6))
                elif kind == 0x205:
                    put(row, column, _ERRORS.get(body[6], "#N/A") if body[7] else ("FALSE", "TRUE")[body[6] & 1])
                elif _u16(body, 12) != 0xFFFF:
                    put(row, column, self._number(struct.unpack_from("<d", body, 6)[0], style))
                elif body[6] == 0:
                    waiting = row, column
                elif body[6] == 1:
                    put(row, column, ("FALSE", "TRUE")[body[8] & 1])
                elif body[6] == 2:
                    put(row, column, _ERRORS.get(body[8], "#N/A"))
        for row, column, tokens, more in formulas:
            said = self._formula(row, column, tokens, more, shared)
            line = rows.setdefault(row + 1, {})
            line[column + 1] = Cell(line[column + 1].value if column + 1 in line else "", said)
        for row in sorted(rows):
            yield row, rows[row]

    def _formula(self, row: int, column: int, tokens: bytes, more: bytes, shared: list) -> str:
        if tokens[:1] == b"\x01":  # it stands in the record of the cells that share it
            tokens, more = next(((held, rest) for (top, bottom, left, right), held, rest in shared
                                 if top <= row <= bottom and left <= column <= right), (b"", b""))
        try:
            return self.names.text(tokens, more, row, column)
        except (Unshown, Unreadable):
            return "(a formula that cannot be shown)"

    def _number(self, value: float, style: int) -> str:
        return self.formats.text(str(int(value)) if value == int(value) and abs(value) < 1e15 else repr(value), style) \
            if value == value and abs(value) != float("inf") else "#NUM!"

    def extras(self, key: int) -> Extras:
        found = Extras()
        texts: dict[int, str] = {}
        boxes: dict[int, tuple[int, int]] = {}
        drawn = None
        charts: list[list[tuple[int, bytes]]] = []
        places: list[tuple[int, int]] = []
        place = 1, 1
        for kind, chunks in self._records(key, charts):
            body = chunks[0]
            if kind == 0xEC:
                # A drawing's place: the column and row where it begins, each with a distance into the cell.
                at = body.rfind(b"\x10\xf0\x12\0\0\0")
                if at >= 0 and len(body) >= at + 14:
                    place = _u16(body, at + 12) + 1, _u16(body, at + 8) + 1
            elif kind == 0x0809:
                places.append(place)
            elif kind == 0xE5:
                for number in range(min(_u16(body, 0), (len(body) - 2) // 8)):
                    top, bottom, left, right = struct.unpack_from("<4H", body, 2 + 8 * number)
                    found.merged.append((top + 1, left + 1, bottom + 1, right + 1))
            elif kind == 0x5D and len(body) >= 8:
                drawn = _u16(body, 6)
                if _u16(body, 4) != 0x19:  # anything but a comment's box
                    boxes[drawn] = place
            elif kind == 0x1B6 and drawn is not None and len(body) >= 12 and len(chunks) > 1:
                texts[drawn] = _Records(chunks[1:]).text(_u16(body, 10))
            elif kind == 0x1C and self.new and len(body) >= 11:
                row, column, _flags, number = struct.unpack_from("<4H", body)
                who = _Records([body[10:]]).text(_u16(body, 8))
                said = texts.get(number, "")
                if said:
                    found.comments.append((row + 1, column + 1, one_line(said if said.startswith(who) else f"{who}: {said}")))
            elif kind == 0x1C and not self.new and len(body) >= 6:
                row, column, size = struct.unpack_from("<3H", body)
                found.comments.append((row + 1, column + 1, one_line(body[6:6 + size].decode(self.page, "replace"))))
        found.charts += [(*boxes[number], f"[text box: {one_line(said)}]") for number, said in texts.items()
                         if number in boxes and said.strip()]
        if any(sheet.key == key and sheet.chart for sheet in self.sheets):
            places, charts = [(1, 1)], [[(kind, body) for kind, (body, *_more) in self._records(key)]]
        if self.new:
            for (row, column), records in zip(places, charts):
                with contextlib.suppress(IndexError, struct.error, Unreadable):
                    found.charts.append((row, column, chart(records, self._flagged, self._charted)))
        return found

    def _charted(self, kind: int, body: bytes) -> str:
        if kind == 0x204:
            return self._short(body, 6)
        if kind == 0x205:
            return _ERRORS.get(body[6], "#N/A") if body[7] else ("FALSE", "TRUE")[body[6] & 1]
        value = struct.unpack_from("<d", body, 6)[0]
        return format(value, ".15g") if value == value else ""


def _packed(value: int) -> float:
    """A number in the four bytes of an RK record."""
    if value & 2:
        number = float(struct.unpack("<i", struct.pack("<I", value))[0] >> 2)
    else:
        number = struct.unpack("<d", b"\0\0\0\0" + struct.pack("<I", value & 0xFFFFFFFC))[0]
    return number / 100 if value & 1 else number


# ---- PowerPoint 97 to 2003 -------------------------------------------------

_SLIDE, _TEXT_KIND, _CHARACTERS, _BYTES, _OUTLINE = 0x03EE, 0x0F9F, 0x0FA0, 0x0FA8, 0x0F9E


class _Ppt:
    """The slides in their order. A title and a slide's main texts stand in the presentation's outline."""

    form = "PowerPoint 97-2003"

    def __init__(self, files: Compound):
        self.data = files.read("PowerPoint Document")
        user = files.read("Current User")
        if len(user) >= 20 and _u32(user, 12) == 0xF3D1C4DF:
            raise Unreadable(PASSWORD, "password")
        self.places = self._persisted(_u32(user, 16) if len(user) >= 20 else 0)
        self.outline: list[tuple[int, list[tuple[int, str]]]] = []
        notes: dict[int, int] = {}
        document = next((at for at in self.places.values() if self._kind(at) == 0x03E8), None)
        if document is None:
            raise Unreadable("it has no presentation")
        for kind, instance, start, end in self._children(document + 8, document + 8 + _u32(self.data, document + 4)):
            if kind == 0x0FF0 and instance == 0:
                for item, _instance, at, said in self._texts(start, end):
                    if item == 0x03F3:
                        self.outline.append((_u32(self.data, at), []))
                    elif self.outline:
                        self.outline[-1][1].append((item, said))
            elif kind == 0x0FF0 and instance == 2:
                for item, _instance, at, _end in self._children(start, end):
                    if item == 0x03F3:
                        notes[_u32(self.data, at + 12)] = _u32(self.data, at)
        self.notes = notes
        self.count = len(self.outline)

    def _kind(self, at: int) -> int:
        return _u16(self.data, at + 2) if 0 <= at <= len(self.data) - 8 else 0

    def _persisted(self, edit: int) -> dict[int, int]:
        """The place of every object that was saved, from the latest edit back to the first."""
        places: dict[int, int] = {}
        seen: set[int] = set()
        while self._kind(edit) == 0x0FF5 and edit not in seen:
            seen.add(edit)
            earlier, at = struct.unpack_from("<2I", self.data, edit + 16)
            if self._kind(at) == 0x1772:
                stop, at = at + 8 + _u32(self.data, at + 4), at + 8
                while at + 4 <= min(stop, len(self.data)):
                    head = _u32(self.data, at)
                    first, count = head & 0xFFFFF, head >> 20
                    for number in range(count):
                        if at + 8 + 4 * number <= len(self.data):
                            places.setdefault(first + number, _u32(self.data, at + 4 + 4 * number))
                    at += 4 + 4 * count
            edit = earlier or -1
        return places

    def _children(self, start: int, end: int) -> Iterator[tuple[int, int, int, int]]:
        """``(kind, instance, start, end)`` of the records between two places."""
        while start + 8 <= min(end, len(self.data)):
            head, kind, size = struct.unpack_from("<2HI", self.data, start)
            start += 8
            yield kind, head >> 4, start, min(start + size, end)
            start += size

    def _texts(self, start: int, end: int) -> Iterator[tuple[int, int, int, str]]:
        """The slides' marks (kind 0x03F3) and the texts: ``(kind of text, …, text)``."""
        said = 4
        for kind, instance, at, stop in self._children(start, end):
            if kind == 0x03F3:
                yield kind, instance, at, ""
            elif kind == _TEXT_KIND:
                said = _u32(self.data, at)
            elif kind == _CHARACTERS:
                yield said, instance, at, self.data[at:stop].decode("utf-16-le", "replace")
            elif kind == _BYTES:
                yield said, instance, at, self.data[at:stop].decode("latin-1")

    def _shapes(self, start: int, end: int, depth: int = 0) -> Iterator[tuple[int, int]]:
        """The text boxes of a drawing, in their order."""
        for kind, _instance, at, stop in self._children(start, end):
            if kind == 0xF00D:
                yield at, stop
            elif depth < 40 and kind in (0x040C, 0xF002, 0xF003, 0xF004):
                yield from self._shapes(at, stop, depth + 1)

    def _said(self, place: int | None, outline: list[tuple[int, str]]) -> tuple[list[tuple[int, str]], bool]:
        """The texts of a slide or a page of notes, and whether it is hidden."""
        if place is None or self._kind(place) not in (_SLIDE, 0x03F0):
            return outline, False
        end = place + 8 + _u32(self.data, place + 4)
        found: list[tuple[int, str]] = []
        used: set[int] = set()
        hidden = False
        for kind, _instance, at, _stop in self._children(place + 8, end):
            if kind == 0x03F9 and at + 12 <= len(self.data):
                hidden = bool(_u16(self.data, at + 10) & 4)
        for start, stop in self._shapes(place + 8, end):
            for kind, _instance, at, _stop in self._children(start, stop):
                if kind == _OUTLINE and (index := _u32(self.data, at)) < len(outline):
                    found.append(outline[index])
                    used.add(index)
            found += [(kind, text) for kind, _instance, _at, text in self._texts(start, stop)]
        return [*found, *(text for index, text in enumerate(outline) if index not in used)], hidden

    def slide(self, number: int) -> Slide:
        identifier, outline = self.outline[number - 1]
        place = self.places.get(identifier)
        texts, hidden = self._said(place, outline)
        blocks: list[Block] = []
        for kind, text in texts:
            lines = [line.strip() for line in text.replace("\x0b", " ").split("\r") if line.strip(" *\x0b")]
            if kind in (0, 6) and lines:
                blocks.append(Block(" ".join(lines), heading=1))
            else:
                blocks += [Block(line) for line in lines]
        said = ""
        if place is not None:
            for kind, _instance, at, _stop in self._children(place + 8, place + 8 + _u32(self.data, place + 4)):
                if kind == 0x03EF and (page := self.notes.get(_u32(self.data, at + 16))) is not None:
                    texts, _hidden = self._said(self.places.get(page), [])
                    said = "\n".join(line.strip() for kind, text in texts if kind == 2
                                     for line in text.replace("\x0b", "\n").split("\r") if line.strip())
        return Slide(blocks, said, hidden)


__all__ = ["Compound", "from_compound"]
