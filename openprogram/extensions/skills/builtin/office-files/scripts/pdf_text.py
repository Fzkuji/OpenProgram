"""The characters of a PDF page with their places, fonts and colours, and the lines and paragraphs they make.

Needs ``pypdf``, which ``execute_code`` has. Coordinates are in points from
the lower left corner of the page. ``pdf_places`` changes a text with it and
``pdf_to_word`` makes a Word file.
"""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
import re
import unicodedata

Matrix = tuple[float, float, float, float, float, float]
IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
#: A page with more operators than this is a drawing; reading it takes minutes.
MAX_OPERATORS = 400_000
_CJK = re.compile("[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef\U00020000-\U0003ffff]")


def times(a: Matrix, b: Matrix) -> Matrix:
    """The matrix that applies ``a`` and then ``b``."""
    return (a[0] * b[0] + a[1] * b[2], a[0] * b[1] + a[1] * b[3], a[2] * b[0] + a[3] * b[2], a[2] * b[1] + a[3] * b[3],
            a[4] * b[0] + a[5] * b[2] + b[4], a[4] * b[1] + a[5] * b[3] + b[5])


def inverse(m: Matrix) -> Matrix:
    size = m[0] * m[3] - m[1] * m[2]
    if not size:
        raise ValueError("the page draws its text in a form that cannot be changed")
    a, b, c, d = m[3] / size, -m[1] / size, -m[2] / size, m[0] / size
    return a, b, c, d, -(m[4] * a + m[5] * c), -(m[4] * b + m[5] * d)


def is_cjk(char: str) -> bool:
    return bool(_CJK.match(char))


# ---- fonts ----------------------------------------------------------------------


def _to_unicode(data: bytes) -> dict[int, str]:
    """The characters of the codes, from a font's ToUnicode table."""
    text = data.decode("latin-1")
    found: dict[int, str] = {}

    def said(code: str) -> str:
        raw = bytes.fromhex(code if len(code) % 2 == 0 else code + "0")
        return raw.decode("utf-16-be", "replace") if len(raw) > 1 else raw.decode("latin-1")

    for block in re.findall(r"beginbfchar(.*?)endbfchar", text, re.DOTALL):
        for code, char in re.findall(r"<([0-9A-Fa-f\s]+)>\s*<([0-9A-Fa-f\s]*)>", block):
            found[int(re.sub(r"\s", "", code), 16)] = said(re.sub(r"\s", "", char))
    for block in re.findall(r"beginbfrange(.*?)endbfrange", text, re.DOTALL):
        for first, last, char, several in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(?:<([0-9A-Fa-f]*)>|\[(.*?)\])", block, re.DOTALL):
            start, end = int(first, 16), min(int(last, 16), int(first, 16) + 0xFFFF)
            if several:
                for number, code in enumerate(re.findall(r"<([0-9A-Fa-f]*)>", several)):
                    if start + number <= end:
                        found[start + number] = said(code)
            elif char:
                head, tail = said(char)[:-1], said(char)[-1:]
                for number in range(end - start + 1):
                    if tail and ord(tail) + number < 0x110000:
                        found[start + number] = head + chr(ord(tail) + number)
    return found


def _glyph(name: str) -> str:
    """The character of a glyph's name such as ``eacute`` or ``uni00E9``."""
    from pypdf._codecs import adobe_glyphs

    known = adobe_glyphs.get("/" + name) or adobe_glyphs.get("/" + name.partition(".")[0])
    if known:
        return known
    if match := re.fullmatch(r"(?:uni|u)([0-9A-Fa-f]{4,6})", name):
        return chr(int(match[1], 16)) if int(match[1], 16) < 0x110000 else ""
    return ""


class Font:
    """A font of a page: what its codes say, how wide they are, and the code of a character."""

    def __init__(self, given):
        self.given = given
        base = str(given.get("/BaseFont", "")).lstrip("/")
        #: A font whose name begins like ``ABCDEF+`` holds only the characters the file uses.
        self.partial = bool(re.match(r"[A-Z]{6}\+", base))
        self.name = re.sub(r"^[A-Z]{6}\+", "", base)
        low = self.name.lower()
        self.wide = given.get("/Subtype") == "/Type0"
        own = given["/DescendantFonts"].get_object()[0].get_object() if self.wide else given
        descriptor = own.get("/FontDescriptor")
        descriptor = descriptor.get_object() if descriptor is not None else {}
        flags = int(descriptor.get("/Flags", 0) or 0)
        self.bold = bool(re.search(r"bold|black|heavy|semibold|demi|[-,]bd", low)) or float(descriptor.get("/StemV", 0) or 0) >= 140
        self.italic = bool(re.search(r"italic|oblique|[-,]it\b", low)) or bool(flags & 64)
        self.mono = bool(flags & 1) or bool(re.search(r"mono|courier|consol|typewriter", low))
        self.serif = not self.mono and (bool(flags & 2) or bool(re.search(r"times|serif|roman|georgia|garamond|song|simsun|ming|cmr", low))) and "sans" not in low
        self.embedded = any(key in descriptor for key in ("/FontFile", "/FontFile2", "/FontFile3")) or given.get("/Subtype") == "/Type3"
        table = given.get("/ToUnicode")
        self.chars: dict[int, str] = {}
        if table is not None and hasattr(table.get_object(), "get_data"):
            self.chars = _to_unicode(table.get_object().get_data())
        self.decoder = ""
        self.widths: dict[int, float] = {}
        if self.wide:
            self._wide(own)
        else:
            self._simple(descriptor)
        self.scale = float(given["/FontMatrix"][0]) if given.get("/Subtype") == "/Type3" and "/FontMatrix" in given else 0.001
        self._codes: dict[str, int] | None = None

    def _wide(self, own) -> None:
        self.default = float(own.get("/DW", 1000))
        encoding = self.given.get("/Encoding", "")
        self.vertical = str(encoding).endswith("-V")
        if not self.chars and isinstance(encoding, str) and not encoding.startswith("/Identity"):
            from pypdf._cmap import _predefined_cmap

            self.decoder = _predefined_cmap.get(str(encoding), "")
        rows = own.get("/W")
        rows = list(rows.get_object()) if rows is not None else []
        at = 0
        while at + 1 < len(rows):
            first, second = int(rows[at]), rows[at + 1].get_object()
            if isinstance(second, list):
                for number, width in enumerate(second):
                    self.widths[first + number] = float(width.get_object())
                at += 2
            elif at + 2 < len(rows):
                for code in range(first, min(int(second), first + 0xFFFF) + 1):
                    self.widths[code] = float(rows[at + 2].get_object())
                at += 3
            else:
                break

    def _simple(self, descriptor) -> None:
        from pypdf._codecs import charset_encoding

        self.vertical = False
        self.default = float(descriptor.get("/MissingWidth", 0) or 0)
        encoding = self.given.get("/Encoding")
        encoding = encoding.get_object() if encoding is not None else None
        base, changes = "", []
        if isinstance(encoding, str):
            base = str(encoding)
        elif encoding is not None:
            base, changes = str(encoding.get("/BaseEncoding", "")), list(encoding.get("/Differences", []))
        table = charset_encoding.get(base) or charset_encoding.get("/" + self.name) or charset_encoding["/WinAnsiEncoding" if self.given.get("/Subtype") == "/TrueType" else "/StandardEncoding"]
        chars = {code: char for code, char in enumerate(table) if char}
        code = 0
        for item in changes:
            item = item.get_object()
            if isinstance(item, int):
                code = int(item)
            else:
                chars[code] = _glyph(str(item).lstrip("/")) or chars.get(code, "")
                code += 1
        self.chars = {**chars, **self.chars} if not self.partial else {**({} if self.chars else chars), **self.chars}
        self.known = chars
        first = int(self.given.get("/FirstChar", 0) or 0)
        rows = self.given.get("/Widths")
        if rows is not None:
            self.widths = {first + number: float(width.get_object()) for number, width in enumerate(rows.get_object())}
        elif not self.widths:
            table = standard_widths(standard(self))
            self.widths = {code: table.get(char, table["default"]) for code, char in self.chars.items()}

    def read(self, raw: bytes) -> Iterator[tuple[bytes, str, float]]:
        """``(code, character, width)`` of each code of a text; widths are for a size of 1."""
        if not self.wide:
            for number in raw:
                yield bytes([number]), self.chars.get(number, self.known.get(number, "")), self.widths.get(number, self.default) * self.scale
            return
        for at in range(0, len(raw) - 1, 2):
            code = raw[at:at + 2]
            number = int.from_bytes(code, "big")
            char = self.chars.get(number, "")
            if not char and self.decoder:
                char = code.decode(self.decoder, "ignore")
            yield code, char, self.widths.get(number, self.default) * 0.001

    def code(self, char: str, used: frozenset[str] = frozenset()) -> bytes | None:
        """The code of a character, or None when the font is not known to have it. ``used`` are those the page shows in it."""
        if self._codes is None:
            self._codes = {}
            for number, held in self.chars.items():
                if number in self.widths and self.widths[number] > 0:
                    self._codes.setdefault(held, number)
        if self.vertical or self.given.get("/Subtype") == "/Type3" and char not in used:
            return None
        if self.partial and not self.given.get("/ToUnicode") and char not in used:
            return None
        number = self._codes.get(char)
        return None if number is None else number.to_bytes(2 if self.wide else 1, "big")

    def width(self, char: str) -> float:
        code = self.code(char, frozenset(char))
        return next(iter(self.read(code)))[2] if code is not None else 0.5


def standard(font: Font) -> str:
    """The font every PDF program has that looks most like this one."""
    family = "Courier" if font.mono else "Times" if font.serif else "Helvetica"
    slanted = "Italic" if family == "Times" else "Oblique"
    look = ("Bold" if font.bold else "") + (slanted if font.italic else "")
    return f"{family}-{look or 'Roman'}" if family == "Times" else f"{family}-{look}" if look else family


def standard_widths(name: str) -> dict[str, float]:
    from pypdf._codecs.core_font_metrics import CORE_FONT_METRICS

    widths = CORE_FONT_METRICS[name].character_widths
    return widths if "default" in widths else {**widths, "default": 500}


# ---- characters -----------------------------------------------------------------------


@dataclass(eq=False)
class Char:
    text: str
    x: float
    y: float
    width: float
    #: The size of the text in points as it is seen, and how much wider than usual its letters are.
    size: float
    stretch: float
    font: Font
    key: str
    #: The operators that set its colour.
    paint: tuple
    #: The content it stands in, the operator there, the string of that operator and the first byte in it.
    content: Content
    operator: int
    string: int
    byte: int
    length: int
    upright: bool = True
    hidden: bool = False

    @property
    def right(self) -> float:
        return self.x + self.width


@dataclass(eq=False)
class Content:
    """The operators of a page or of a form drawn on it."""

    stream: object
    operations: list
    resources: object
    #: Behind each operator of a text: the page's matrix, those of the letter and of the line, the size and the scaling.
    after: dict[int, tuple[Matrix, Matrix, Matrix, float, float]] = field(default_factory=dict)
    #: The form these operators belong to; None for the page itself.
    form: object = None
    #: While letters are taken out: the operators as they were, and where each of them is now.
    before: list = field(default_factory=list)
    moved: dict[int, int] = field(default_factory=dict)


@dataclass
class Picture:
    name: str
    given: object
    x: float
    y: float
    width: float
    height: float


@dataclass
class Page:
    chars: list[Char]
    contents: list[Content]
    pictures: list[Picture]
    #: Lines and thin boxes: ``(left, bottom, right, top)``.
    rules: list[tuple[float, float, float, float]]
    width: float
    height: float


@dataclass
class _State:
    matrix: Matrix
    font: Font | None = None
    key: str = ""
    size: float = 0.0
    spacing: float = 0.0
    words: float = 0.0
    scaling: float = 1.0
    leading: float = 0.0
    rise: float = 0.0
    mode: int = 0
    paint: tuple = ()
    space: tuple = ()

    def copy(self) -> _State:
        return _State(**self.__dict__)


def read_page(page, reader, fonts: dict | None = None) -> Page:
    """What the page shows. ``fonts`` keeps the fonts between the pages of a file."""
    from pypdf.generic import ContentStream

    box = page.cropbox
    left, bottom = float(box.left), float(box.bottom)
    found = Page([], [], [], [], float(box.width), float(box.height))
    fonts = {} if fonts is None else fonts
    contents = page.get("/Contents")
    if contents is None or contents.get_object() is None:
        return found
    stream = ContentStream(contents.get_object(), reader, "bytes")
    if len(stream.operations) > MAX_OPERATORS:
        raise ValueError("the page is a drawing with too many parts")
    _read(Content(stream, stream.operations, page.get("/Resources", {})), (1, 0, 0, 1, -left, -bottom), found, reader, fonts, 0)
    return found


def _read(content: Content, matrix: Matrix, found: Page, reader, fonts: dict, depth: int, state: _State | None = None) -> None:
    found.contents.append(content)
    resources = content.resources.get_object() if hasattr(content.resources, "get_object") else content.resources
    held = resources.get("/Font", {}) if resources else {}
    held = held.get_object() if hasattr(held, "get_object") else held
    objects = resources.get("/XObject", {}) if resources else {}
    objects = objects.get_object() if hasattr(objects, "get_object") else objects
    now = state.copy() if state else _State(matrix)
    now.matrix = matrix
    kept: list[_State] = []
    text = line = IDENTITY
    start = (0.0, 0.0)
    inside = False

    def font_of(key: str) -> Font | None:
        given = held.get(key)
        if given is None:
            return None
        number = getattr(given, "idnum", None)
        mark = ("ref", number, getattr(given, "generation", 0)) if number is not None else ("own", id(given.get_object()))
        if mark not in fonts:
            try:
                fonts[mark] = Font(given.get_object())
            except (KeyError, ValueError, TypeError, AttributeError, IndexError):
                fonts[mark] = None
        return fonts[mark]

    def show(raw: bytes, operator: int, string: int) -> None:
        nonlocal text
        if now.font is None or not isinstance(raw, bytes):
            return
        at = 0
        for code, char, width in now.font.read(raw):
            seen = times(text, now.matrix)
            high = (seen[2] ** 2 + seen[3] ** 2) ** 0.5
            along = (seen[0] ** 2 + seen[1] ** 2) ** 0.5
            size = now.size * high
            step = (width * now.size + now.spacing + (now.words if code == b" " else 0.0)) * now.scaling
            x, y = seen[4] + now.rise * seen[2], seen[5] + now.rise * seen[3]
            if char and size:
                found.chars.append(Char(
                    unicodedata.normalize("NFKC", char) if "\ufb00" <= char[0] <= "\ufb06" else char, x, y, width * now.size * now.scaling * along, abs(size),
                    now.scaling * along / high if high else 1.0, now.font, now.key, now.space + now.paint, content, operator, string, at, len(code),
                    upright=abs(seen[1]) < 0.01 * along and seen[0] > 0 and seen[3] > 0 and not now.font.vertical, hidden=now.mode in (3, 7)))
            at += len(code)
            text = times((1, 0, 0, 1, step, 0), text)

    for index, (operands, operator) in enumerate(content.operations):
        try:
            if operator == b"q":
                kept.append(now.copy())
            elif operator == b"Q":
                now = kept.pop() if kept else now
            elif operator == b"cm":
                now.matrix = times(tuple(float(number) for number in operands), now.matrix)
            elif operator == b"BT":
                text = line = IDENTITY
                inside = True
            elif operator == b"ET":
                content.after[index] = now.matrix, text, line, now.size, now.scaling
                inside = False
            elif operator == b"Tf":
                now.key, now.size, now.font = str(operands[0]), float(operands[1]), font_of(str(operands[0]))
            elif operator in (b"Td", b"TD"):
                if operator == b"TD":
                    now.leading = -float(operands[1])
                text = line = times((1, 0, 0, 1, float(operands[0]), float(operands[1])), line)
            elif operator == b"Tm":
                text = line = tuple(float(number) for number in operands)
            elif operator == b"T*":
                text = line = times((1, 0, 0, 1, 0, -now.leading), line)
            elif operator == b"Tj":
                show(operands[0], index, 0)
            elif operator == b"TJ":
                for number, item in enumerate(operands[0]):
                    if isinstance(item, bytes):
                        show(item, index, number)
                    else:
                        text = times((1, 0, 0, 1, -float(item) / 1000 * now.size * now.scaling, 0), text)
            elif operator in (b"'", b'"'):
                if operator == b'"':
                    now.words, now.spacing = float(operands[0]), float(operands[1])
                text = line = times((1, 0, 0, 1, 0, -now.leading), line)
                show(operands[-1], index, len(operands) - 1)
            elif operator in (b"Tc", b"Tw", b"TL", b"Ts"):
                setattr(now, {b"Tc": "spacing", b"Tw": "words", b"TL": "leading", b"Ts": "rise"}[operator], float(operands[0]))
            elif operator == b"Tz":
                now.scaling = float(operands[0]) / 100
            elif operator == b"Tr":
                now.mode = int(operands[0])
            elif operator in (b"g", b"rg", b"k"):
                now.space, now.paint = (), ((tuple(operands), operator),)
            elif operator == b"cs":
                now.space, now.paint = ((tuple(operands), operator),), ()
            elif operator in (b"sc", b"scn"):
                now.paint = ((tuple(operands), operator),)
            elif operator == b"m" or operator == b"l":
                point = times((1, 0, 0, 1, float(operands[0]), float(operands[1])), now.matrix)[4:]
                if operator == b"l" and (abs(point[0] - start[0]) < 1 or abs(point[1] - start[1]) < 1):
                    found.rules.append((min(start[0], point[0]), min(start[1], point[1]), max(start[0], point[0]), max(start[1], point[1])))
                start = point
            elif operator == b"re":
                x, y, wide, high = (float(number) for number in operands)
                ends = [times((1, 0, 0, 1, *corner), now.matrix)[4:] for corner in ((x, y), (x + wide, y + high))]
                found.rules.append((min(ends[0][0], ends[1][0]), min(ends[0][1], ends[1][1]), max(ends[0][0], ends[1][0]), max(ends[0][1], ends[1][1])))
            elif operator == b"Do" and depth < 8:
                item = objects.get(str(operands[0]))
                item = item.get_object() if item is not None else None
                if item is None:
                    continue
                if item.get("/Subtype") == "/Image":
                    corners = [times((1, 0, 0, 1, *corner), now.matrix)[4:] for corner in ((0, 0), (1, 1), (0, 1), (1, 0))]
                    xs, ys = [corner[0] for corner in corners], [corner[1] for corner in corners]
                    found.pictures.append(Picture(str(operands[0]), item, min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)))
                elif item.get("/Subtype") == "/Form":
                    from pypdf.generic import ContentStream

                    own = tuple(float(number) for number in item.get("/Matrix", IDENTITY))
                    stream = ContentStream(item, reader, "bytes")
                    inner = Content(stream, stream.operations, item.get("/Resources", content.resources), form=item)
                    _read(inner, times(own, now.matrix), found, reader, fonts, depth + 1, now)
        except (IndexError, ValueError, TypeError, KeyError, ZeroDivisionError):
            pass  # one operator that is written wrong does not hide the rest of the page
        if inside:
            content.after[index] = now.matrix, text, line, now.size, now.scaling


# ---- lines and paragraphs --------------------------------------------------------------------


@dataclass(eq=False)
class Line:
    """Characters next to each other on one baseline. ``text`` has a space wherever the page shows a gap."""

    chars: list[Char]
    text: str = ""
    #: For each character of ``text``, the one of the page; None for a space the page only leaves open.
    source: list[Char | None] = field(default_factory=list)

    def __post_init__(self) -> None:
        said, before = [], None
        for char in self.chars:
            if before is not None and char.x - before.right > 0.17 * max(char.size, before.size) and not before.text.isspace() and not char.text.isspace() \
                    and not (is_cjk(before.text[-1]) and is_cjk(char.text[0]) and char.x - before.right < 0.6 * char.size):
                said.append(" ")
                self.source.append(None)
            for letter in char.text:
                said.append(" " if letter.isspace() else letter)
                self.source.append(char)
            before = char
        self.text = "".join(said)

    @property
    def left(self) -> float:
        return next((char.x for char in self.chars if not char.text.isspace()), self.chars[0].x)

    @property
    def right(self) -> float:
        return next((char.right for char in reversed(self.chars) if not char.text.isspace()), self.chars[-1].right)

    @property
    def y(self) -> float:
        sizes = [char.size for char in self.chars]
        return self.chars[sizes.index(max(sizes))].y

    @property
    def size(self) -> float:
        weights: dict[float, int] = {}
        for char in self.chars:
            size = round(char.size, 1)
            weights[size] = weights.get(size, 0) + 1
        return max(weights, key=lambda size: (weights[size], size))


def lines(page: Page) -> list[Line]:
    """The lines of the page, in the order the page draws them. Text that is turned or not seen is left out."""
    rows: list[list[Char]] = []
    # Upright lines, and the sides of boxes: a page draws the cells of a table in either way.
    walls = [(side, rule[1], side, rule[3]) for rule in page.rules if 5 < rule[3] - rule[1] < 0.5 * page.height
             for side in ({rule[0], rule[2]} if rule[2] - rule[0] > 2 else {rule[0]})]

    def follows(before: Char, char: Char, gap: float) -> bool:
        """Whether two letters stand on one line, at most ``gap`` times their size apart and without the line of a table between them."""
        size = max(before.size, char.size)
        away = char.x - before.right
        level = abs(char.y - before.y) < 0.15 * size
        raised = abs(char.y - before.y) < 0.5 * size and min(before.size, char.size) < 0.8 * size
        if not (level and -0.6 * size < away < gap * size or raised and -0.6 * size < away < 0.3 * size):
            return False
        return away < 1 or not any(before.right - 1 < wall[0] < char.x + 1 and wall[1] < char.y + size / 3 < wall[3] for wall in walls)

    for char in page.chars:
        if not char.upright or char.hidden:
            continue
        row = rows[-1] if rows else None
        if row is not None and follows(row[-1], char, 1.2):
            row.append(char)
        elif not (char.text.isspace() and row is not None):
            rows.append([char])
    # Pieces of one line that are drawn at different times belong together.
    rows = [row for row in rows if any(not char.text.isspace() for char in row)]
    rows.sort(key=lambda row: (-round(row[0].y), row[0].x))
    out: list[list[Char]] = []
    for row in rows:
        joined = next((held for held in reversed(out[-12:]) if follows(held[-1], row[0], 0.35) and row[0].x >= held[0].x), None)
        if joined is not None:
            joined.extend(row)
        else:
            out.append(list(row))
    order = {id(char): number for number, char in enumerate(page.chars)}
    out.sort(key=lambda row: min(order[id(char)] for char in row))
    return [Line(row) for row in out]


@dataclass(eq=False)
class Block:
    """The lines of a paragraph."""

    lines: list[Line]

    @property
    def left(self) -> float:
        return min(line.left for line in self.lines)

    @property
    def right(self) -> float:
        return max(line.right for line in self.lines)

    @property
    def size(self) -> float:
        return self.lines[0].size

    @property
    def leading(self) -> float:
        steps = [above.y - below.y for above, below in zip(self.lines, self.lines[1:])]
        return sum(steps) / len(steps) if steps else self.size * 1.2

    @property
    def text(self) -> str:
        return joined([line.text for line in self.lines])


def joined(texts: list[str]) -> str:
    """The lines of a paragraph as one text; a word cut at the end of a line is whole again."""
    out = ""
    for text in texts:
        text = text.strip()
        if not text:
            continue
        if re.search(r"[^\W\d_]-$", out) and text[0].islower():
            out = out[:-1] + text
        elif not out or is_cjk(out[-1]) and is_cjk(text[0]):
            out += text
        else:
            out += " " + text
    return out


_ITEM = re.compile(r"\s*(?:[•◦▪‣●○■–—*·-]|\(?\d{1,3}[.)、]|\(?[a-zA-Z][.)]|[（(][一二三四五六七八九十\d]+[）)]|[一二三四五六七八九十]+、)\s+\S")


def blocks(rows: list[Line], page: Page) -> list[Block]:
    """The paragraphs, in the order of the lines. A drawn line between two lines of text parts them, as in a table."""
    floors = [(edge, rule[0], rule[2]) for rule in page.rules if rule[2] - rule[0] > 5 for edge in {rule[1], rule[3]}]

    def parted(above: Line, below: Line) -> bool:
        return any(below.y + 0.6 * below.size < edge < above.y - 0.22 * above.size and left < below.right and right > below.left for edge, left, right in floors)

    out: list[Block] = []
    for line in rows:
        block = next((held for held in reversed(out[-6:]) if _goes_on(held, line) and not parted(held.lines[-1], line)), None)
        if block is not None:
            block.lines.append(line)
        else:
            out.append(Block([line]))
    return out


def _goes_on(block: Block, line: Line) -> bool:
    last = block.lines[-1]
    size = last.size
    step = last.y - line.y
    if abs(line.size - size) > 0.1 * size + 0.3 or not 0.7 * size < step < 1.95 * size:
        return False
    if len(block.lines) > 1 and step > 1.25 * block.leading:
        return False
    if min(line.right, block.right) - max(line.left, block.left) < 0.3 * min(line.right - line.left, block.right - block.left):
        return False
    if _ITEM.match(line.text) and not (line.left > block.lines[0].left + 0.5 * size):
        return False
    # A first line further in, and a last line that ends early, are the marks of a paragraph.
    body = block.lines[1].left if len(block.lines) > 1 else last.left
    if len(block.lines) > 1 and line.left > body + 0.8 * size:
        return False
    wide = block.right - block.left
    first_word = line.text.split(" ")[0]
    room = block.right - last.right
    if len(block.lines) > 1 and room > 0.25 * wide and room > 0.6 * size * len(first_word):
        return False
    middle = abs((line.left + line.right) / 2 - (last.left + last.right) / 2) < size
    return abs(line.left - last.left) < 3.5 * size or middle


def bold_of(line: Line) -> bool:
    letters = [char for char in line.chars if not char.text.isspace()]
    return bool(letters) and sum(char.font.bold for char in letters) > 0.7 * len(letters)
