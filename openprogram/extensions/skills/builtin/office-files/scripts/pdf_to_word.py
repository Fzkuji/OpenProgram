"""Makes a Word file of a PDF: headings, paragraphs, lists, tables, pictures and links of the text, in the order the pages show them.

    python pdf_to_word.py in.pdf out.docx      (prints what could not be taken over)

A PDF has letters at fixed places and no paragraphs, so these are worked out
from the places, sizes and fonts of the letters. The Word file has the order,
the words, bold and italic letters, tables and pictures; it does not have the
same pages, and drawings made of lines are left out. Needs ``pypdf``, which
``execute_code`` has.
"""
from __future__ import annotations

import io
from pathlib import Path
import re
import sys

import pdf_text
from pdf_text import Block, Line, Page, Picture
import word

_FAMILIES = {"timesnewroman": "Times New Roman", "times": "Times New Roman", "arial": "Arial", "helvetica": "Arial", "courier": "Courier New", "calibri": "Calibri",
             "cambria": "Cambria", "georgia": "Georgia", "verdana": "Verdana", "segoeui": "Segoe UI", "garamond": "Garamond", "tahoma": "Tahoma"}
_ASIAN = {"simsun": "SimSun", "song": "SimSun", "simhei": "SimHei", "yahei": "Microsoft YaHei", "kaiti": "KaiTi", "fangsong": "FangSong", "deng": "DengXian",
          "msgothic": "MS Gothic", "msmincho": "MS Mincho", "yugothic": "Yu Gothic", "malgun": "Malgun Gothic", "batang": "Batang"}
_BULLET = re.compile(r"\s*[•◦▪‣●○■–—*·-]\s+")
_NUMBER = re.compile(r"\s*(\d{1,3})[.)]\s+")


class _Rich(str):
    """A text with the runs it is made of: ``(words, w:rPr content)``."""

    runs: list[tuple[str, str]]

    def __str__(self) -> str:
        return self


class _Document(word.Document):
    def _inline(self, text: str, look: str = "") -> str:
        runs = getattr(text, "runs", None) or [(str(text), "")]
        return "".join(self._run(said, own + look) for said, own in runs)


def _rich(rows: list[Line], bold: bool = True) -> _Rich:
    """The lines of a paragraph as one text. With ``bold`` off, bold letters are not marked: a heading is bold already."""
    whole = pdf_text.joined([line.text for line in rows])
    # The letters of the joined text are those of the lines without the spaces and hyphens the joining took away.
    letters = [(char, source) for line in rows for char, source in zip(line.text, line.source) if not char.isspace()]
    runs: list[list[str]] = []
    at, before = 0, ""
    for char in whole:
        if char.isspace():
            look = before
        else:
            while at < len(letters) and letters[at][0] != char:
                at += 1
            source = letters[at][1] if at < len(letters) else None
            at += 1
            look = before if source is None else ("<w:b/>" if bold and source.font.bold else "") + ("<w:i/>" if source.font.italic else "")
        if runs and runs[-1][1] == look:
            runs[-1][0] += char
        else:
            runs.append([char, look])
        before = look
    made = _Rich(whole)
    made.runs = [(said, look) for said, look in runs]
    return made


# ---- tables -----------------------------------------------------------------------------------


def _row(rows: list[Line], at: int) -> tuple[list[list[Line]], int]:
    """The cells of a table's row that begins at the line ``at``, and the line behind it. A page draws a row cell by cell."""
    cells = [[rows[at]]]
    first = rows[at]
    end = at + 1
    while end < len(rows):
        line, last = rows[end], cells[-1][-1]
        size = max(line.size, last.size)
        if 0.7 * size < last.y - line.y < 1.7 * size and line.left < last.right and line.right > last.left:
            cells[-1].append(line)
        elif line.left > max(held.right for held in cells[-1]) + 0.3 * size and line.y - first.y < 2.5 * size and first.y - line.y < 2.5 * size:
            cells.append([line])
        else:
            break
        end += 1
    # What follows the last cell is a row or a paragraph of its own when it begins left of that cell.
    return cells, end


def _tables(rows: list[Line]) -> list[Line | list[list[list[Line]]]]:
    """The lines with each table as one item: its rows, each with the lines of its cells by column."""
    out: list = []
    at = 0
    while at < len(rows):
        found, end = [], at
        while end < len(rows):
            cells, behind = _row(rows, end)
            if len(cells) < 2 or any(len(cell) > 8 for cell in cells) or found and end < len(rows) and found[-1][0][0].y - cells[0][0].y > 9 * rows[end].size:
                break
            found.append(cells)
            end = behind
        columns = _columns(found) if len(found) > 1 else []
        if len(columns) > 1:
            table = []
            for cells in found:
                row: list[list[Line]] = [[] for _column in columns]
                for cell in cells:
                    middle = (min(line.left for line in cell) + max(line.right for line in cell)) / 2
                    row[min(range(len(columns)), key=lambda index: 0 if columns[index][0] <= middle <= columns[index][1]
                            else min(abs(columns[index][0] - middle), abs(columns[index][1] - middle)))] += cell
                table.append(row)
            out.append(table)
            at = end
        else:
            out.append(rows[at])
            at += 1
    return out


def _columns(found: list[list[list[Line]]]) -> list[tuple[float, float]]:
    spans = sorted((min(line.left for line in cell), max(line.right for line in cell)) for cells in found for cell in cells)
    columns: list[list[float]] = []
    for left, right in spans:
        if columns and left < columns[-1][1]:
            columns[-1][1] = max(columns[-1][1], right)
        else:
            columns.append([left, right])
    # Rows that do not agree about the columns are lines that happen to stand beside each other.
    if len(columns) < 2 or sum(len(cells) >= max(2, 0.6 * len(columns)) for cells in found) < 0.6 * len(found):
        return []
    return [(left, right) for left, right in columns]


# ---- pages ------------------------------------------------------------------------------------


def _running(pages: list[list[Line]], heights: list[float]) -> set[tuple[int, int]]:
    """The lines at the top and foot of the pages that come again on others: ``(page, line)``."""
    seen: dict[tuple[bool, str], list[tuple[int, int]]] = {}
    for number, (rows, high) in enumerate(zip(pages, heights)):
        for index, line in enumerate(rows):
            if line.y > 0.92 * high or line.y < 0.08 * high:
                seen.setdefault((line.y > high / 2, re.sub(r"\d+", "#", line.text.strip())), []).append((number, index))
    needed = max(2, 0.4 * len(pages)) if len(pages) > 1 else 99
    return {place for places in seen.values() if len({number for number, _index in places}) >= needed for place in places}


def _picture(picture: Picture, folder: Path, number: int) -> str:
    """The picture as a PNG or JPEG file, or "" when it cannot be read."""
    given = picture.given
    try:
        filters = given.get("/Filter")
        space = given.get("/ColorSpace")
        if str(filters) in ("/DCTDecode", "['/DCTDecode']") and str(space) in ("/DeviceRGB", "/DeviceGray") and "/SMask" not in given:
            path = folder / f"image{number}.jpg"
            path.write_bytes(given._data)
            return str(path)
        image = given.decode_as_image()
        if image is None:
            return ""
        held = io.BytesIO()
        (image if image.mode in ("RGB", "RGBA", "L", "P", "1") else image.convert("RGB")).save(held, "PNG")
        path = folder / f"image{number}.png"
        path.write_bytes(held.getvalue())
        return str(path)
    except Exception:  # Pillow and pypdf raise many kinds for a picture they do not know.
        return ""


def _family(rows: list[Line]) -> tuple[str, str]:
    weights: dict[tuple[bool, str, bool], int] = {}
    for line in rows:
        for char in line.chars:
            key = pdf_text.is_cjk(char.text[0]), re.sub(r"[^a-z]", "", char.font.name.lower()), char.font.serif
            weights[key] = weights.get(key, 0) + 1

    def name(asian: bool, known: dict[str, str], usual: dict[bool, str]) -> str:
        found = max((key for key in weights if key[0] == asian), key=lambda key: weights[key], default=(asian, "", False))
        return next((shown for held, shown in known.items() if held in found[1]), usual[found[2]])

    return name(False, _FAMILIES, {True: "Times New Roman", False: "Calibri"}), name(True, _ASIAN, {True: "SimSun", False: "Microsoft YaHei"})


def convert(source: str | Path, target: str | Path) -> list[str]:
    """Writes the Word file and returns what was not taken over, one sentence each. ValueError when the PDF has no text at all."""
    import tempfile

    from pypdf import PdfReader

    reader = PdfReader(str(source))
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("the PDF is protected by a password; ask for a copy without one")
    fonts: dict = {}
    pages: list[Page] = []
    remarks = []
    for number, page in enumerate(reader.pages, 1):
        try:
            pages.append(pdf_text.read_page(page, reader, fonts))
        except ValueError as exc:
            remarks.append(f"Page {number} is left out: {exc}.")
            pages.append(Page([], [], [], [], float(page.cropbox.width), float(page.cropbox.height)))
    lines = [pdf_text.lines(page) for page in pages]
    if not any(lines):
        raise ValueError("the PDF has no text: its pages are pictures, such as a scan")
    if blank := [str(number) for number, rows in enumerate(lines, 1) if not rows and pages[number - 1].pictures]:
        remarks.append(f"Page{'s' if len(blank) > 1 else ''} {', '.join(blank)} hold{'' if len(blank) > 1 else 's'} a picture without text; what it says was not read.")
    dropped = _running(lines, [page.height for page in pages])
    sizes: dict[float, int] = {}
    for rows in lines:
        for line in rows:
            sizes[line.size] = sizes.get(line.size, 0) + len(line.chars)
    body = max(sizes, key=lambda size: sizes[size])
    font, asian = _family([line for rows in lines for line in rows])
    first = pages[0]
    doc = _Document(str((reader.metadata or {}).get("/Title", "") or ""), font=font, east_asian_font=asian, color="000000", size=min(16, max(8, round(body * 2) / 2)),
                    landscape=first.width > first.height)
    doc.page = round(first.width * 20), round(first.height * 20)
    edges = [min(line.left for line in rows) for rows in lines if rows]
    doc.margin = round(min(max(sorted(edges)[len(edges) // 2], 36), 0.2 * first.width) * 20)
    doc.width = doc.page[0] - 2 * doc.margin
    heads = sorted({block.size for rows, page in zip(lines, pages) for block in pdf_text.blocks(rows, page) if block.size > 1.12 * body and len(block.text) < 200}, reverse=True)
    header = next((rows[index].text.strip() for number, rows in enumerate(lines) for index in range(len(rows))
                   if (number, index) in dropped and rows[index].y > pages[number].height / 2 and re.search(r"[^\W\d]", rows[index].text)), "")
    doc.running(header=header)
    with tempfile.TemporaryDirectory(prefix="openprogram-pdf-") as folder:
        items: list = []
        lost = 0
        for number, (page, rows) in enumerate(zip(pages, lines)):
            own = [line for index, line in enumerate(rows) if (number, index) not in dropped]
            waiting: list[Line] = []
            here: list = []
            for item in [*_tables(own), None]:
                if isinstance(item, Line):
                    waiting.append(item)
                    continue
                here += pdf_text.blocks(waiting, page)
                waiting = []
                if item is not None:
                    here.append(item)
            for picture in page.pictures:
                if picture.width < 16 or picture.height < 16 or own and picture.width * picture.height > 0.85 * page.width * page.height:
                    continue  # a mark, a line or the paper behind the text
                path = _picture(picture, Path(folder), len(items) + len(here))
                if not path:
                    lost += 1
                    continue
                at = next((index for index, item in enumerate(here) if isinstance(item, Block) and item.lines[0].y < picture.y + picture.height / 2
                           and item.left < picture.x + picture.width and item.right > picture.x), len(here))
                here.insert(at, (path, picture.width / 28.35))
            for index, item in enumerate(here):
                above = items[-1] if items else None
                # A paragraph goes on in the next column or on the next page.
                if isinstance(above, Block) and isinstance(item, Block) and (index == 0 or item.lines[0].y > above.lines[-1].y) and _continues(above, item):
                    above.lines += item.lines
                else:
                    items.append(item)
        if lost:
            remarks.append(f"{lost} picture{'s' if lost > 1 else ''} could not be read and {'are' if lost > 1 else 'is'} missing.")
        _write(doc, items, body, heads)
        doc.save(target)
    return remarks


def _continues(above: Block, below: Block) -> bool:
    end, start = above.text[-1:], below.text[:1]
    return abs(above.size - below.size) < 0.5 and end not in ".!?:。！？：" and (start.islower() or pdf_text.is_cjk(start) and pdf_text.is_cjk(end)) and len(above.lines) > 1


def _write(doc: _Document, items: list, body: float, heads: list[float]) -> None:
    listed: list[_Rich] = []
    kind = ""

    def flush() -> None:
        nonlocal listed, kind
        if listed:
            (doc.bullets if kind == "bullet" else doc.numbers)(listed)
        listed, kind = [], ""

    for number, item in enumerate(items):
        if isinstance(item, tuple):
            flush()
            doc.image(item[0], width_cm=item[1])
            continue
        if isinstance(item, list):
            flush()
            head = all(pdf_text.bold_of(line) for cell in item[0] for line in cell) and any(item[0])
            wide = [max([2.0, *(max(line.right for line in row[column]) - min(line.left for line in row[column]) for row in item if row[column])])
                    for column in range(len(item[0]))]
            doc.table([[_rich(cell, bold=bool(row) or not head) if cell else "" for cell in cells] for row, cells in enumerate(item)], header=head, widths=wide)
            continue
        text = item.text
        if not text:
            continue
        mark = _BULLET.match(text), _NUMBER.match(text)
        level = heads.index(item.size) + 1 if item.size in heads and len(text) < 200 else 0
        short = len(text) < 120 and len(item.lines) < 3 and text[-1] not in ".。,，;；:："
        if not level and short and all(pdf_text.bold_of(line) for line in item.lines):
            level = len(heads) + 1
        if level:
            flush()
            if number == 0 and level == 1 and len(heads) > 1:
                doc.title(_rich(item.lines, bold=False))
            else:
                doc.heading(_rich(item.lines, bold=False), min(4, level))
        elif mark[0] or mark[1] and (int(mark[1][1]) == len(listed) + 1 and kind != "bullet" or int(mark[1][1]) == 1):
            own = "bullet" if mark[0] else "number"
            if kind != own or own == "number" and int(mark[1][1]) == 1:
                flush()
            kind = own
            listed.append(_cut(_rich(item.lines), (mark[0] or mark[1]).end()))
        else:
            flush()
            doc.body.append(doc._paragraph(doc._inline(_rich(item.lines)), more='<w:jc w:val="center"/>' if _centered(item) else ""))
    flush()


def _cut(text: _Rich, count: int) -> _Rich:
    """The text without its first characters."""
    made = _Rich(text[count:])
    runs = []
    for said, look in text.runs:
        if count >= len(said):
            count -= len(said)
        else:
            runs.append((said[count:], look))
            count = 0
    made.runs = runs or [("", "")]
    return made


def _centered(block: Block) -> bool:
    if len(block.lines) < 2:
        return False
    middles = [(line.left + line.right) / 2 for line in block.lines]
    lefts = [line.left for line in block.lines]
    return max(middles) - min(middles) < 0.6 * block.size and max(lefts) - min(lefts) > block.size


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__)
        sys.exit(2)
    print("\n".join(convert(*sys.argv[1:])) or "everything was taken over")
