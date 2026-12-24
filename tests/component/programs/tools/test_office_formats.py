"""What ``read`` and the file viewer show of OpenDocument, RTF and Office 97-2003 files, and why a file gives nothing.

The files are made here, byte by byte, as [MS-CFB], [MS-DOC], [MS-XLS], [MS-PPT],
the RTF specification and OpenDocument lay them down.
"""
from __future__ import annotations

import importlib
from pathlib import Path
import struct
import sys
import threading
from types import SimpleNamespace
import zipfile

import pytest

from openprogram.interfaces.server.routes.files.office_fallback import OfficeFallbackError, extract_office_preview
from openprogram.programs.tools.files import _office

FIXTURES = Path(__file__).resolve().parents[3] / "e2e" / "web" / "files" / "fixtures"


def read_file(path, **kw):
    return importlib.import_module("openprogram.programs.tools.files.read").execute(str(path), **kw)


def lines_of(text: str) -> list[str]:
    return [line.split("\t", 1)[1] for line in text.splitlines()[1:] if "\t" in line]


# ---- compound files ---------------------------------------------------------


def compound(streams: dict[str, bytes]) -> bytes:
    """A compound file; every stream is long enough to lie in ordinary sectors."""
    held = {name: data.ljust(4096, b"\0") for name, data in streams.items()}
    sectors, table, entries = [], [], []

    def chain(data: bytes) -> int:
        first = len(sectors)
        parts = [data[at:at + 512].ljust(512, b"\0") for at in range(0, len(data), 512)]
        sectors.extend(parts)
        table.extend([*range(first + 1, first + len(parts)), 0xFFFFFFFE])
        return first

    def entry(name: str, kind: int, first: int, size: int, child: int = 0xFFFFFFFF, right: int = 0xFFFFFFFF) -> bytes:
        text = (name + "\0").encode("utf-16-le")
        return (text.ljust(64, b"\0") + struct.pack("<HBB3I", len(text), kind, 1, 0xFFFFFFFF, right, child)).ljust(116, b"\0") \
            + struct.pack("<3I", first, size, 0)

    names = list(held)
    for number, name in enumerate(names):
        right = number + 2 if number + 1 < len(names) else 0xFFFFFFFF
        entries.append(entry(name, 2, chain(held[name]), len(held[name]), right=right))
    directory = b"".join([entry("Root Entry", 5, 0xFFFFFFFE, 0, child=1), *entries])
    start = chain(directory.ljust(-(-len(directory) // 512) * 512, b"\0"))
    size = len(table) // 128 + 1
    while (len(table) + size) > size * 128:
        size += 1
    first = len(sectors)
    table += [0xFFFFFFFD] * size
    table += [0xFFFFFFFF] * (size * 128 - len(table))
    sectors += [struct.pack("<128I", *table[at:at + 128]) for at in range(0, len(table), 128)]
    places = [*range(first, first + size)]
    header = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(16) + struct.pack("<5H6x", 0x3E, 3, 0xFFFE, 9, 6)
    header += struct.pack("<9I", 0, size, start, 0, 4096, 0xFFFFFFFE, 0, 0xFFFFFFFE, 0)
    return header + struct.pack("<109I", *places, *[0xFFFFFFFF] * (109 - size)) + b"".join(sectors)


# ---- Word 97-2003 -----------------------------------------------------------


def word(paragraphs: list[tuple[str, int, bytes]], *, notes: list[str] = (), comments: list[tuple[str, str]] = (),
         header: str = "", version: int = 193, encrypted: bool = False, lists: bytes = b"", list_names: bytes = b"") -> bytes:
    """Paragraphs are ``(text with its mark, style number, exceptions)``."""
    main = "".join(text for text, _style, _more in paragraphs)
    foot = "".join(f"\x02 {note}\r" for note in notes) + ("\r" if notes else "")
    head = f"{header}\r\r" if header else ""
    said = "".join(f"\x05{text}\r" for _who, text in comments) + ("\r" if comments else "")
    text = main + foot + head + said + "\r"
    place = 1024
    raw = text.encode("utf-16-le")
    page_at = -(-(place + len(raw)) // 512) * 512
    # One page of paragraph properties: the ends, then a place for each, then the properties from its end.
    runs, page, free = [], bytearray(512), 510
    marks = [place]
    for held, style, more in [*paragraphs, *((part, 0, b"") for part in (foot, head, said + "\r") if part)]:
        marks.append(marks[-1] + 2 * len(held))
        body = struct.pack("<H", style) + more
        body += b"\0" * ((len(body) + 1) % 2)
        free -= len(body) + 1
        page[free:free + len(body) + 1] = bytes([(len(body) + 1) // 2]) + body
        runs.append(free // 2)
    struct.pack_into(f"<{len(marks)}I", page, 0, *marks)
    for number, at in enumerate(runs):
        page[4 * len(marks) + 13 * number] = at
    page[511] = len(runs)
    table, pairs = b"", {}

    def put(index: int, data: bytes) -> None:
        nonlocal table
        pairs[index] = (len(table), len(data))
        table += data

    put(33, b"\x02" + struct.pack("<I", 16) + struct.pack("<2I", 0, len(text)) + struct.pack("<HIH", 0, place, 0))
    put(13, struct.pack("<3I", place, marks[-1], page_at // 512))
    if notes:
        at = [n for n, mark in enumerate(main) if mark == "\x02"]
        put(2, struct.pack(f"<{len(at) + 1}I", *at, len(main)) + bytes(2 * len(at)))
        starts = [0]
        for note in notes:
            starts.append(starts[-1] + len(note) + 3)
        put(3, struct.pack(f"<{len(starts) + 1}I", *starts, len(foot)))
    if comments:
        at = [n for n, mark in enumerate(main) if mark == "\x05"]
        put(4, struct.pack(f"<{len(at) + 1}I", *at, len(main))
            + b"".join((struct.pack("<H", len(who)) + who.encode("utf-16-le")).ljust(30, b"\0") for who, _said in comments))
        starts = [0]
        for _who, comment in comments:
            starts.append(starts[-1] + len(comment) + 2)
        put(5, struct.pack(f"<{len(starts) + 1}I", *starts, len(said)))
    if header:
        put(11, struct.pack("<14I", *[0] * 8, *[len(header) + 1] * 5, len(header) + 2))
    if lists:
        levels = lists[2 + 28 * struct.unpack_from("<H", lists)[0]:]
        put(73, lists[:len(lists) - len(levels)])
        table += levels
        put(74, list_names)
    stream = bytearray(place) + raw
    stream = stream.ljust(page_at, b"\0") + page
    struct.pack_into("<2H", stream, 0, 0xA5EC, version)
    struct.pack_into("<H", stream, 10, 0x0200 | (0x0100 if encrypted else 0))
    struct.pack_into("<7I", stream, 0x4C, len(main), len(foot), len(head), 0, len(said), 0, 0)
    for index, pair in pairs.items():
        struct.pack_into("<2I", stream, 154 + 8 * index, *pair)
    return compound({"WordDocument": bytes(stream), "1Table": table})


IN_TABLE, ROW_END = struct.pack("<HB", 0x2416, 1), struct.pack("<HBHB", 0x2416, 1, 0x2417, 1)


def listed(level: int, number: int = 1) -> bytes:
    return struct.pack("<HBHH", 0x260A, level, 0x460B, number)


def test_a_word_97_document_has_headings_lists_tables_links_notes_and_comments(tmp_path):
    def level(form: int, text: str) -> bytes:
        return struct.pack("<iB", 1, form).ljust(28, b"\0") + struct.pack("<H", len(text)) + text.encode("utf-16-le")

    levels = level(0, "\0.") + level(4, "(\1)") + level(23, "·") * 7
    lists = struct.pack("<H", 1) + struct.pack("<I", 77).ljust(28, b"\0") + levels
    names = struct.pack("<I", 1) + struct.pack("<I", 77).ljust(16, b"\0")
    data = word([
        ("概述\r", 1, b""), ("See \x13 HYPERLINK \"https://example.com/a\" \x14here\x15 now\x02.\x05\r", 0, b""),
        ("One\r", 0, listed(0)), ("Inner\r", 0, listed(1)), ("Two\r", 0, listed(0)), ("Outline\r", 0, struct.pack("<HB", 0x2640, 1)),
        ("A\x07", 0, IN_TABLE), ("B\r", 0, IN_TABLE), ("b\x07", 0, IN_TABLE), ("\x07", 0, ROW_END),
        ("1\x07", 0, IN_TABLE), ("2\x07", 0, IN_TABLE), ("\x07", 0, ROW_END), ("After\x0bbreak\r", 0, b"")],
        notes=["A note"], comments=[("Ann", "Why?")], header="Top", lists=lists, list_names=names)
    path = tmp_path / "a.doc"
    path.write_bytes(data)
    assert [line for line in lines_of(read_file(path)) if line] == [
        "# 概述", "See [here](https://example.com/a) now[^1].[comment 1]", "1. One", "  (a) Inner", "2. Two", "## Outline",
        "| A | B / b |", "| --- | --- |", "| 1 | 2 |", "After", "break", "[^1]: A note", "[comment 1] Ann: Why?", "[page header] Top"]
    preview = extract_office_preview(path)
    assert preview["blocks"][0] == {"type": "heading", "level": 1, "text": "概述"}
    assert preview["blocks"][3] == {"type": "paragraph", "text": "Inner", "indent": 1, "label": "(a)"}
    assert preview["notes"][-1] == "[page header] Top"


def test_the_legacy_fixtures_written_by_other_programs_are_read():
    assert lines_of(read_file(FIXTURES / "office-legacy.doc")) == ["Legacy document fixture"]
    assert "[slide 1]\n# Legacy presentation fixture" in read_file(FIXTURES / "office-legacy.ppt")
    assert '"legacy" A1:B2' in (text := read_file(FIXTURES / "office-legacy.xls")) and "2\tNexolyra legacy fixture\t1" in text


# ---- Excel 97-2003 ----------------------------------------------------------


def record(kind: int, data: bytes = b"") -> bytes:
    return struct.pack("<2H", kind, len(data)) + data


def brief(text: str) -> bytes:
    """A text with two bytes for its length and one byte a character."""
    return struct.pack("<HB", len(text), 0) + text.encode("latin-1")


def excel(cells: bytes, *, texts: bytes = b"", first: bytes = b"", more: bytes = b"") -> bytes:
    sheet = record(0x809, struct.pack("<2H", 0x600, 0x10) + bytes(12)) + cells + record(0x0A)
    head = record(0x809, struct.pack("<2H", 0x600, 5) + bytes(12)) + first
    head += record(0x41E, struct.pack("<H", 164) + brief("[h]:mm")) + b"".join(
        record(0xE0, struct.pack("<2H", 0, form).ljust(20, b"\0")) for form in (0, 14, 164))
    name = "数据".encode("utf-16-le")
    size = len(head) + 4 + 8 + len(name) + len(texts) + 4
    head += record(0x85, struct.pack("<I2B2B", size, 0, 0, 2, 1) + name) + texts + record(0x0A)
    return compound({"Workbook": head + sheet + more})


def formula(row: int, column: int, tokens: bytes, result: bytes = bytes(8), more: bytes = b"") -> bytes:
    return record(0x06, struct.pack("<3H", row, column, 0) + result + bytes(6) + struct.pack("<H", len(tokens)) + tokens + more)


def cell_token(kind: int, *numbers: int) -> bytes:
    return struct.pack(f"<B{len(numbers)}H", kind, *numbers)


def test_the_formulas_of_an_excel_97_workbook_are_shown_as_excel_writes_them(tmp_path):
    near, down = 0xC000, 0x8000  # neither the column nor the row has a "$"; only the row has none
    first = (record(0x1AE, struct.pack("<2H", 1, 0x0401)) + record(0x1AE, struct.pack("<2H", 1, 0x3A01))
             + record(0x23, bytes(6) + b"\5\0EDATE\0") + record(0x1AE, struct.pack("<2H", 1, 10) + b"\0\1Old\3b.xls" + brief("My sheet"))
             + record(0x17, struct.pack("<H", 3) + struct.pack("<9H", 0, 0, 0, 1, 0xFFFE, 0xFFFE, 2, 0, 0))
             + record(0x18, struct.pack("<H2B", 0, 0, 4) + bytes(10) + b"\0Rate"))
    wanted = {
        "SUM(A1:$B2)*Rate%": cell_token(0x25, 0, 1, near, 1 | down) + b"\x22\1" + struct.pack("<H", 4) + b"\x23\1\0\0\0\x14\5",
        "(1.5-2)^-A1": b"\x1f" + struct.pack("<d", 1.5) + b"\x1e\2\0\4\x15" + cell_token(0x44, 0, near) + b"\x13\7",
        "SUM(数据!A:A)": cell_token(0x3B, 0, 0, 0xFFFF, near, near) + b"\x19\x10\0\0",
        "'[b.xls]My sheet'!A2": cell_token(0x5A, 2, 1, near),
        "EDATE(A1,1)": b"\x39" + struct.pack("<HI", 1, 1) + cell_token(0x44, 0, near) + b"\x1e\1\0\x42\3\xff\0",
        'IF(A1>=#N/A,TRUE,"a""b")': cell_token(0x44, 0, near) + b"\x1c\x2a\x0c\x19\2\0\0\x1d\1\x19\x08\0\0\x17\3\0a\"b\x22\3\1\0",
        "ROUND(#REF!,)": b"\x2a\0\0\0\0\x16\x21" + struct.pack("<H", 27),
        "(a formula that cannot be shown)": b"\x18\0",
    }
    cells = b"".join(formula(row, 0, tokens, struct.pack("<d", 1)) for row, tokens in enumerate(wanted.values()))
    constant = b"\1\1\0\1" + struct.pack("<d", 1) + b"\2" + brief("x") + b"\4\1" + bytes(7) + b"\0" + bytes(8)
    cells += formula(20, 0, b"\x60" + bytes(7), more=constant)
    # One formula of the cells B31:B33, written for its first: twice the cell on its left, plus the one above that is held.
    shared = cell_token(0x4C, 0, 0xFF | near) + b"\x1e\2\0\5" + cell_token(0x4C, 0xFFFF, 0 | down) + b"\3"
    cells += formula(30, 1, b"\1" + struct.pack("<2H", 30, 1), struct.pack("<d", 6))
    cells += record(0x4BC, struct.pack("<2H4BH", 30, 32, 1, 1, 0, 3, len(shared)) + shared)
    cells += formula(32, 1, b"\1" + struct.pack("<2H", 30, 1), struct.pack("<d", 8))
    path = tmp_path / "a.xls"
    path.write_bytes(excel(cells, first=first))
    lines = read_file(path).splitlines()
    assert [line for line in lines if line[:1].isdigit()] == [
        *(f"{row}\t1 (={text})" for row, text in enumerate(wanted, 1)), '21\t0 (={1,"x";TRUE,})', "31\t\t6 (=A31*2+$A30)", "33\t\t8 (=A33*2+$A32)"]


def test_the_charts_and_text_boxes_of_an_excel_97_workbook_are_shown(tmp_path):
    def named(text: str) -> bytes:
        return record(0x1033) + record(0x100D, struct.pack("<H2B", 0, len(text), 0) + text.encode()) + record(0x1034)

    chart = (record(0x809, struct.pack("<2H", 0x600, 0x20) + bytes(12)) + record(0x1003, bytes(12)) + named("2026")
             + record(0x1025, bytes(32)) + record(0x1033) + record(0x100D, struct.pack("<H2B", 0, 5, 0) + b"Sales")
             + record(0x1027, struct.pack("<3H", 1, 0, 0)) + record(0x1034)
             + record(0x1065, struct.pack("<H", 1)) + record(0x203, struct.pack("<3Hd", 0, 0, 0, 4)) + record(0x203, struct.pack("<3Hd", 1, 0, 0, 2.5))
             + record(0x1065, struct.pack("<H", 2)) + record(0x204, struct.pack("<3H", 0, 0, 0) + brief("North"))
             + record(0x204, struct.pack("<3H", 1, 0, 0) + brief("South")) + record(0x0A))
    place = b"\0\0\x10\xf0\x12\0\0\0" + struct.pack("<9H", 0, 3, 0, 1, 0, 6, 0, 9, 0)
    cells = (record(0x203, struct.pack("<3Hd", 0, 0, 0, 7)) + record(0xEC, place) + record(0x5D, struct.pack("<4H", 0x15, 18, 5, 1) + bytes(14)) + chart
             + record(0xEC, place) + record(0x5D, struct.pack("<4H", 0x15, 18, 6, 2) + bytes(14))
             + record(0x1B6, struct.pack("<6H", 0, 0, 0, 0, 0, 5).ljust(18, b"\0")) + record(0x3C, b"\0Notes"))
    path = tmp_path / "a.xls"
    path.write_bytes(excel(cells))
    assert read_file(path).splitlines()[4:] == ["1\t7", "[text box: Notes] at D2", "[chart: Sales; 2026: North=4, South=2.5] at D2"]
    assert extract_office_preview(path)["sheets"][0]["charts"] == [
        "[text box: Notes]", {"title": "Sales", "series": ["2026"], "rows": [["North", "4"], ["South", "2.5"]]}]


def test_an_excel_97_workbook_shows_values_dates_elapsed_times_merged_cells_and_comments(tmp_path):
    # The second text goes on in the next record, where its characters take two bytes.
    strings = record(0xFC, struct.pack("<2I", 2, 2) + brief("Name") + struct.pack("<HB", 6, 0) + b"to") \
        + record(0x3C, b"\1" + "tal量".encode("utf-16-le"))
    assert len("total量") == 6
    cells = (record(0x200, struct.pack("<2I2HH", 0, 4, 0, 4, 0))
             + record(0xFD, struct.pack("<3HI", 0, 0, 0, 0)) + record(0xFD, struct.pack("<3HI", 0, 1, 0, 1))
             + record(0xBD, struct.pack("<2H", 1, 0) + struct.pack("<HI", 0, 12 << 2 | 2) + struct.pack("<HI", 0, 150 << 2 | 3) + struct.pack("<H", 1))
             + record(0x203, struct.pack("<3Hd", 2, 0, 1, 46082)) + record(0x203, struct.pack("<3Hd", 2, 1, 2, 1.5))
             + formula(3, 0, b"\x17\2\0sa\x17\2\0id\x08", b"\0" + bytes(5) + b"\xff\xff") + record(0x207, brief("said"))
             + formula(3, 1, b"\x1e\1\0\x1e\4\0\x06", struct.pack("<d", 0.25)) + record(0x205, struct.pack("<3H2B", 3, 2, 0, 7, 1))
             + record(0x205, struct.pack("<3H2B", 3, 3, 0, 1, 0)) + record(0xE5, struct.pack("<5H", 1, 0, 0, 1, 3))
             + record(0x5D, struct.pack("<4H", 0x15, 18, 0x19, 9) + bytes(14)) + record(0x1B6, struct.pack("<6H", 0, 0, 0, 0, 0, 4).ljust(18, b"\0"))
             + record(0x3C, b"\0Why?") + record(0x1C, struct.pack("<4H", 2, 1, 0, 9) + brief("Ann")))
    path = tmp_path / "a.xls"
    path.write_bytes(excel(cells, texts=strings))
    text = read_file(path)
    assert text.splitlines()[0].endswith('(Excel 97-2003, 1 sheet: "数据" A1:D4)')
    assert text.splitlines()[3:] == ["\tA\tB\tC\tD", "1\tName\ttotal量", "2\t12\t1.5", "3\t2026-03-01\t36:00:00",
                                     '4\tsaid (="sa"&"id")\t0.25 (=1/4)\t#DIV/0!\tTRUE', "[merged cells: B1:D1]", "[comment B3] Ann: Why?"]
    assert "3\t36:00:00" in read_file(path, cells="B3")
    sheet, = extract_office_preview(path)["sheets"]
    assert sheet["merged"] == [{"row": 1, "column": 2, "rows": 1, "columns": 3}]
    assert sheet["comments"] == [{"cell": "B3", "text": "Ann: Why?"}] and sheet["rows"][1]["cells"][1] == {"text": "1.5"}


# ---- PowerPoint 97-2003 -----------------------------------------------------


def part(kind: int, data: bytes, instance: int = 0, holds: bool = False) -> bytes:
    return struct.pack("<2HI", instance << 4 | (15 if holds else 0), kind, len(data)) + data


def said(kind: int, text: str) -> bytes:
    return part(0x0F9F, struct.pack("<I", kind)) + part(0x0FA0, text.encode("utf-16-le"))


def test_a_powerpoint_97_presentation_has_its_slides_in_order_with_boxes_and_notes(tmp_path):
    def drawing(*boxes: bytes) -> bytes:
        shapes = b"".join(part(0xF004, part(0xF00D, box, holds=True), holds=True) for box in boxes)
        return part(0x040C, part(0xF002, part(0xF003, shapes, holds=True), holds=True), holds=True)

    def slide(notes: int, *boxes: bytes, hidden: bool = False) -> bytes:
        return part(0x03EE, part(0x03EF, bytes(16) + struct.pack("<I", notes) + bytes(4))
                    + part(0x03F9, bytes(10) + struct.pack("<H", 4 if hidden else 0) + bytes(4)) + drawing(*boxes), holds=True)

    def persist(number: int, identifier: int) -> bytes:
        return part(0x03F3, struct.pack("<5I", number, 0, 0, identifier, 0))

    outline = persist(3, 257) + said(0, "Second in the file") + said(1, "One\rTwo\x0bmore") + persist(2, 256) + said(0, "Later")
    document = part(0x03E8, part(0x0FF0, outline, holds=True) + part(0x0FF0, persist(4, 300), instance=2, holds=True), holds=True)
    objects = [document, slide(0, part(0x0F9E, struct.pack("<I", 0)), hidden=True),
               slide(300, part(0x0F9E, struct.pack("<I", 1)), said(4, "A box"), part(0x0F9E, struct.pack("<I", 0))),
               part(0x03F0, drawing(said(2, "Say it")), holds=True)]
    stream, places = b"", []
    for held in objects:
        places.append(len(stream))
        stream += held
    table = len(stream)
    stream += part(0x1772, struct.pack("<5I", len(places) << 20 | 1, *places))
    edit = len(stream)
    stream += part(0x0FF5, struct.pack("<7I", 0, 0, 0, table, 1, 5, 0))
    user = part(0x0FF6, struct.pack("<3I", 20, 0xE391C05F, edit) + bytes(12))
    path = tmp_path / "a.ppt"
    path.write_bytes(compound({"PowerPoint Document": stream, "Current User": user}))
    text = read_file(path)
    assert "(PowerPoint 97-2003, slides 1-2 of 2; offset/limit are slides)" in text
    assert "[slide 1]\nOne\nTwo more\nA box\n# Second in the file\nSpeaker notes: Say it\n\n[slide 2, hidden]\n# Later" in text
    first, second = extract_office_preview(path)["slides"]
    assert first["title"] == "Second in the file" and first["notes"] == "Say it" and second["hidden"]


# ---- Rich Text Format -------------------------------------------------------

RTF = r"""{\rtf1\ansi\ansicpg936\deff0{\fonttbl{\f0\froman\fcharset0 Times;}{\f1\fnil\fcharset134 SimSun;}}
{\stylesheet{\s0 Normal;}{\s1\sb240\outlinelevel0 heading 1;}}{\info{\title X}{\author Y}}{\header\pard Top\par}
\pard\s1 Intro\par\pard Plain \b bold\b0  and {\f1\'b8\'c5\'ca\'f6} \u8364? \u-10179?\u-8704? end{\footnote\pard\chftn A note\par}.\par
See {\field{\*\fldinst{HYPERLINK "https://example.com/a"}}{\fldrslt{link}}} now{\*\atnid AB}{\*\atnauthor Ann}\chatn{\*\annotation\pard Why?\par}\par
\pard{\listtext\tab 1.\tab}\ls1\ilvl0 One\par{\listtext a)\tab}\ls1\ilvl1 Two\par{\v hidden}{\*\unknown gone}
\trowd\cellx1\cellx2\pard\intbl A\cell B\cell\row\pard\intbl 1\cell 2\cell\row\pard After\par{\pict\pngblip 89504e47}\par}"""


def test_a_rich_text_document_is_read_with_or_without_its_own_suffix(tmp_path):
    for name in ("a.rtf", "a.doc"):
        (tmp_path / name).write_bytes(RTF.replace("\n", "\r\n").encode("ascii"))
        assert [line for line in lines_of(read_file(tmp_path / name)) if line] == [
            "# Intro", "Plain bold and 概述 € 😀 end[^1].", "See [link](https://example.com/a) now[comment 1]", "1. One", "  a) Two",
            "| A | B |", "| --- | --- |", "| 1 | 2 |", "After", "[image]", "[^1]: A note", "[comment 1] Ann: Why?", "[page header] Top"]


# ---- OpenDocument -----------------------------------------------------------

SPACES = " ".join(f'xmlns:{name}="urn:oasis:names:tc:opendocument:xmlns:{name}:1.0"' for name in ("office", "text", "table", "style", "presentation")) \
    + ' xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" xmlns:xlink="http://www.w3.org/1999/xlink" ' \
    'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:chart="urn:oasis:names:tc:opendocument:xmlns:chart:1.0"'


def opendocument(path: Path, kind: str, body: str, styles: str = "", shared: str = "", **more: str) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", f"application/vnd.oasis.opendocument.{kind}")
        archive.writestr("content.xml", f"<office:document-content {SPACES}><office:automatic-styles>{styles}</office:automatic-styles>"
                                        f"<office:body><office:{kind}>{body}</office:{kind}></office:body></office:document-content>")
        archive.writestr("styles.xml", f"<office:document-styles {SPACES}>{shared}</office:document-styles>")
        for name, text in more.items():
            archive.writestr(name.replace("__", "/"), text)
    return path


def test_an_opendocument_text_has_headings_lists_tables_notes_and_comments(tmp_path):
    styles = ('<text:list-style style:name="L"><text:list-level-style-number text:level="1" style:num-format="1" style:num-suffix="."/>'
              '<text:list-level-style-number text:level="2" style:num-format="a" style:num-suffix=")" text:display-levels="2"/></text:list-style>')
    body = ('<text:h text:outline-level="2">Head</text:h><text:p>a<text:s text:c="2"/>b<text:line-break/>c '
            '<text:a xlink:href="https://example.com/a">link</text:a><text:note text:note-class="footnote"><text:note-citation>1</text:note-citation>'
            '<text:note-body><text:p>A note</text:p></text:note-body></text:note><office:annotation><dc:creator>Ann</dc:creator><text:p>Why?</text:p>'
            '</office:annotation></text:p><text:list text:style-name="L"><text:list-item><text:p>One</text:p><text:list><text:list-item>'
            '<text:p>Inner</text:p></text:list-item></text:list></text:list-item><text:list-item><text:p>Two</text:p></text:list-item></text:list>'
            '<table:table><table:table-header-rows><table:table-row><table:table-cell table:number-columns-spanned="2"><text:p>Wide</text:p>'
            '</table:table-cell><table:covered-table-cell/></table:table-row></table:table-header-rows><table:table-row><table:table-cell><text:p>x</text:p>'
            '</table:table-cell><table:table-cell><text:p>y</text:p></table:table-cell></table:table-row></table:table>')
    path = opendocument(tmp_path / "a.odt", "text", body, styles, '<office:master-styles><style:master-page><style:footer><text:p>Foot</text:p>'
                                                                  '</style:footer></style:master-page></office:master-styles>')
    assert [line for line in lines_of(read_file(path)) if line] == [
        "## Head", "a  b", "c [link](https://example.com/a)[^1][comment 1]", "1. One", "  1.a) Inner", "2. Two", "| Wide |  |",
        "| --- | --- |", "| x | y |", "[^1]: A note", "[comment 1] Ann: Why?", "[page footer] Foot"]


def test_an_opendocument_spreadsheet_shows_values_formulas_repetitions_and_a_chart(tmp_path):
    def cell(kind: str, value: str, more: str = "", inner: str = "") -> str:
        name = {"date": "date-value", "time": "time-value", "boolean": "boolean-value"}.get(kind, "value")
        return f'<table:table-cell office:value-type="{kind}" office:{name}="{value}" {more}>{inner}</table:table-cell>'

    chart = (f'<office:document-content {SPACES}><office:body><office:chart><chart:chart><chart:title><text:p>Sales</text:p></chart:title><table:table>'
             '<table:table-row><table:table-cell/><table:table-cell><text:p>2026</text:p></table:table-cell></table:table-row><table:table-row>'
             '<table:table-cell><text:p>Q1</text:p></table:table-cell><table:table-cell office:value-type="float" office:value="3"/></table:table-row>'
             '</table:table></chart:chart></office:chart></office:body></office:document-content>')
    body = ('<table:table table:name="One"><table:table-row><table:table-cell office:value-type="string" table:number-columns-spanned="2"><text:p>Title</text:p>'
            '</table:table-cell><table:covered-table-cell/></table:table-row><table:table-row table:number-rows-repeated="2"><table:table-cell/>'
            '</table:table-row><table:table-row>' + cell("float", "0.30000000000000004", 'table:formula="of:=SUM([.B2:.B3])+[$Two.A1]"')
            + cell("date", "2026-03-01T00:00:00") + cell("time", "PT36H15M00S") + cell("boolean", "true")
            + '<table:table-cell table:number-columns-repeated="2" office:value-type="float" office:value="7"><office:annotation><dc:creator>Ann</dc:creator>'
            '<text:p>Why?</text:p></office:annotation></table:table-cell></table:table-row><table:table-row table:number-rows-repeated="1048000">'
            '<table:table-cell table:number-columns-repeated="1024"/></table:table-row><table:shapes><draw:frame><draw:object xlink:href="./Object 1"/>'
            '</draw:frame></table:shapes></table:table><table:table table:name="Two" table:style-name="h"/>')
    path = opendocument(tmp_path / "a.ods", "spreadsheet", body, '<style:style style:name="h"><style:table-properties table:display="false"/></style:style>',
                        **{"Object 1__content.xml": chart})
    text = read_file(path)
    assert '"One", "Two" (hidden)' in text
    assert "\tA\tB\tC\tD\tE\tF\n1\tTitle\n4\t0.3 (=SUM(B2:B3)+Two!A1)\t2026-03-01\t36:15:00\tTRUE\t7\t7\n" in text
    assert "[merged cells: A1:B1]\n[comment E4] Ann: Why?\n[chart: Sales; 2026: Q1=3] at A1" in text


def test_an_opendocument_presentation_has_titles_notes_and_hidden_slides(tmp_path):
    def frame(kind: str, inner: str) -> str:
        return f'<draw:frame presentation:class="{kind}"><draw:text-box>{inner}</draw:text-box></draw:frame>'

    body = ('<draw:page draw:style-name="off">' + frame("title", "<text:p>Head</text:p>") + frame("outline", "<text:list><text:list-item>"
            "<text:p>Point</text:p></text:list-item></text:list>") + frame("page-number", "<text:p>1</text:p>")
            + "<presentation:notes>" + frame("notes", "<text:p>Say it</text:p>") + "</presentation:notes></draw:page>")
    path = opendocument(tmp_path / "a.odp", "presentation", body, '<style:style style:name="off"><style:drawing-page-properties presentation:visibility="hidden"/></style:style>')
    assert "[slide 1, hidden]\n# Head\n- Point\nSpeaker notes: Say it" in read_file(path)


# ---- files that give no text, and files that only look like Office files ----


def test_a_password_is_named_for_every_format(tmp_path):
    from pypdf import PdfWriter

    files = {"a.docx": compound({"EncryptedPackage": b"x", "EncryptionInfo": b"x"}), "a.doc": word([("x\r", 0, b"")], encrypted=True),
             "a.xls": excel(b"", first=record(0x2F, bytes(6))),
             "a.ppt": compound({"PowerPoint Document": b"x", "Current User": part(0x0FF6, struct.pack("<3I", 20, 0xF3D1C4DF, 0))})}
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    opendocument(tmp_path / "a.odt", "text", "", **{"META-INF__manifest.xml": '<m xmlns="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0"><encryption-data/></m>'})
    with zipfile.ZipFile(tmp_path / "whole.odt", "w") as archive:  # as LibreOffice 24.2 and later encrypt a file
        archive.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        archive.writestr("encrypted-package", b"x")
    for name in (*files, "a.odt", "whole.odt"):
        assert "protected by a password" in read_file(tmp_path / name), name
        with pytest.raises(OfficeFallbackError) as caught:
            extract_office_preview(tmp_path / name)
        assert caught.value.code == "password", name
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    writer.encrypt("secret", algorithm="RC4-128")
    writer.write(tmp_path / "a.pdf")
    assert "protected by a password" in read_file(tmp_path / "a.pdf")


def test_other_files_with_an_old_suffix_stay_text(tmp_path):
    for name, text in {"graph.dot": "digraph { a -> b }", "messages.pot": 'msgid "x"', "export.xls": "<table><tr><td>1</td></tr></table>", "empty.doc": ""}.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
        assert text in read_file(tmp_path / name) and "cannot be read" not in read_file(tmp_path / name), name


def test_a_file_with_the_suffix_of_another_format_is_read_as_what_it_holds(tmp_path):
    (tmp_path / "a.xls").write_bytes((FIXTURES / "office-baseline.xlsx").read_bytes())
    assert '[sheet "local"]' in read_file(tmp_path / "a.xls")


def test_a_file_from_a_chat_app_is_read_also_when_its_name_was_long_or_lost(tmp_path):
    from openprogram.interfaces.channels.inbound._attachments import _dest_name

    for name in ("office-baseline.docx", "office-baseline.ods", "office-legacy.ppt"):
        path = tmp_path / _dest_name("季度报告" * 40 + Path(name).suffix, "application/octet-stream")
        assert path.suffix == Path(name).suffix and len(path.name) < 120
        for held in (path, tmp_path / name.replace(".", "-")):
            held.write_bytes((FIXTURES / name).read_bytes())
            assert "cannot be read" not in read_file(held) and "(binary" not in read_file(held), held.name
    (tmp_path / "book").write_bytes((FIXTURES / "office-baseline.xlsx").read_bytes())
    assert "\n1\t" in read_file(tmp_path / "book", cells="A1:B2"), "a part of a workbook whose name says nothing"
    (tmp_path / "text").write_bytes((FIXTURES / "office-baseline.docx").read_bytes())
    assert "is not one" in read_file(tmp_path / "text", cells="A1")
    with zipfile.ZipFile(tmp_path / "archive", "w") as archive:
        archive.writestr("content.xml", "<x/>")
    assert "(binary" in read_file(tmp_path / "archive"), "an ordinary archive is not a document"


def test_a_format_before_office_97_is_converted_or_says_what_to_install(tmp_path, monkeypatch):
    old = tmp_path / "old.doc"
    old.write_bytes(word([("x\r", 0, b"")], version=104))
    ran = []

    def run(command, **_options):
        ran.append(command)
        return importlib.import_module("subprocess").CompletedProcess(command, answers.pop(0), "", "soffice: no filter\n")

    answers = [3, 1]
    monkeypatch.setattr("openprogram.host.backend.process.run_command", run)
    text = read_file(old)
    assert "Word 95 or earlier" in text and "libreoffice.org" in text and "neither was found" in text
    assert ran[0][:2] == [sys.executable, "-B"] and ran[0][3] == "modern" and Path(ran[0][2]).is_file()
    assert "could not be converted (soffice: no filter)" in read_file(old)

    def convert(command, **_options):
        ran.append(command)
        Path(command[5]).write_bytes((FIXTURES / "office-baseline.docx").read_bytes())
        return importlib.import_module("subprocess").CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("openprogram.host.backend.process.run_command", convert)
    before = len(ran)
    assert "起始内容" in read_file(old) and "起始内容" in read_file(old, offset=1) and extract_office_preview(old)["blocks"]
    assert len(ran) == before + 1, "the next pages of a file do not convert it again"
    old.write_bytes(word([("y\r", 0, b"")], version=104))
    with pytest.raises(OfficeFallbackError) as caught:
        monkeypatch.setattr("openprogram.host.backend.process.run_command", run)
        answers.append(3)
        extract_office_preview(old)
    assert caught.value.code == "needs_program"


def test_a_stop_ends_the_conversion_and_the_next_read_starts_it_again(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from openprogram.host.cancellation import Cancelled, cancel_scope

    begun = tmp_path / "begun"
    ended = tmp_path / "ended"
    (tmp_path / "convert.py").write_text(
        f"import sys, time\nif sys.argv[1] == 'leftovers': sys.exit(open({str(ended)!r}, 'w').close())\n"
        f"open({str(begun)!r}, 'w').close(); time.sleep(60)", encoding="utf-8")
    monkeypatch.setattr(_office, "_CONVERTER", tmp_path / "convert.py")
    old = tmp_path / "old.doc"
    old.write_bytes(word([("z\r", 0, b"")], version=104))
    with cancel_scope(SimpleNamespace(is_set=begun.exists)), pytest.raises(Cancelled):
        read_file(old)
    assert ended.exists() == (sys.platform == "win32"), "the Office program is no child of the converter"
    (tmp_path / "convert.py").write_text(f"import shutil, sys; shutil.copyfile({str(FIXTURES / 'office-baseline.docx')!r}, sys.argv[3])", encoding="utf-8")
    assert "起始内容" in read_file(old)


def test_a_conversion_waits_for_no_other_file_and_the_wait_ends_with_a_stop(monkeypatch):
    from openprogram.host.cancellation import Cancelled, cancel_scope

    monkeypatch.setattr(_office, "_CONVERTED", type(_office._CONVERTED)())
    begun, goes_on, made = threading.Semaphore(0), threading.Event(), []

    def convert(data, suffix, _reason):
        begun.release()
        if data != b"quick":
            assert goes_on.wait(30)
        made.append(data)
        return data, "new" + suffix

    monkeypatch.setattr(_office, "_convert", convert)
    results = []
    slow = [threading.Thread(target=lambda: results.append(_office._converted(b"slow", ".doc", ""))) for _ in range(2)]
    for thread in slow:
        thread.start()
    try:
        assert begun.acquire(timeout=10)
        assert _office._converted(b"quick", ".xlsb", "")[0] == b"quick", "while the other goes on"
        third = threading.Thread(target=_office._converted, args=(b"second", ".ppt", ""))
        third.start()
        slow.append(third)
        assert begun.acquire(timeout=10) and begun.acquire(timeout=10)
        stop = threading.Event()
        threading.Timer(0.3, stop.set).start()
        with cancel_scope(stop), pytest.raises(Cancelled):
            _office._converted(b"later", ".doc", "")
    finally:
        goes_on.set()
        for thread in slow:
            thread.join(30)
    assert len(results) == 2 and sorted(made) == [b"quick", b"second", b"slow"], "two readers of a file convert it once"


def test_a_conversion_that_failed_after_a_long_time_is_not_tried_again_at_once(monkeypatch):
    now, ran = [1000.0], []

    def convert(_data, _suffix, _reason):
        ran.append(now[0])
        now[0] += took
        raise _office.Unreadable("it hangs", "needs_program")

    monkeypatch.setattr(_office, "_convert", convert)
    monkeypatch.setattr(_office, "_FAILED", type(_office._FAILED)())
    monkeypatch.setattr(_office, "time", SimpleNamespace(monotonic=lambda: now[0]))
    for took, tries in ((1, 2), (180, 3), (180, 3)):
        with pytest.raises(_office.Unreadable, match="it hangs") as caught:
            _office._converted(b"hangs", ".xlsb", "")
        assert caught.value.code == "needs_program"
        if took == 1:
            ran.append(0)
        assert len(ran) == tries
    now[0] += 601
    with pytest.raises(_office.Unreadable):
        _office._converted(b"hangs", ".xlsb", "")
    assert len(ran) == 4


@pytest.mark.parametrize("name, at", [("office-legacy.xls", 2838), ("office-legacy.doc", 17783)])
def test_a_file_whose_numbers_are_cut_is_named_as_damaged(tmp_path, name, at):
    """Bytes of the list of streams are changed: a record ends within a number, which ``struct`` refuses."""
    data = bytearray((FIXTURES / name).read_bytes())
    data[at:at + 2] = b"\0\0" if name.endswith("xls") else b"\xff\xff"
    (tmp_path / name).write_bytes(data)
    assert "Its text cannot be read: unpack_from" in read_file(tmp_path / name)
    with pytest.raises(OfficeFallbackError) as caught:
        extract_office_preview(tmp_path / name)
    assert caught.value.code == "damaged"


@pytest.mark.parametrize("name", ["a.doc", "a.xls", "a.ppt", "a.rtf", "a.odt"])
def test_a_damaged_file_never_ends_in_an_error_of_the_reader(tmp_path, name):
    whole = {"a.doc": word([("Text\r", 0, b"")]), "a.xls": (FIXTURES / "office-legacy.xls").read_bytes(), "a.rtf": RTF.encode(),
             "a.ppt": (FIXTURES / "office-legacy.ppt").read_bytes(), "a.odt": (FIXTURES / "office-baseline.odt").read_bytes()}[name]
    for step in range(1, 40):
        damaged = bytearray(whole[:len(whole) * step // 40])
        for at in range(600 + step, len(damaged), 97):
            damaged[at] ^= step
        (tmp_path / name).write_bytes(damaged)
        assert isinstance(read_file(tmp_path / name), str)
