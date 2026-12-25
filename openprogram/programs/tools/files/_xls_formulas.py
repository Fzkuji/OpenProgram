"""The formulas and charts of an Excel 97 to 2003 workbook as text.

A formula is stored as tokens in the order in which they are calculated
([MS-XLS] 2.5.198), so its text is built on a stack: ``B2``, ``B3``, ``+``
gives ``B2+B3``. A bracket the user wrote is a token of its own.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
import re
import struct

from ._office import _letters, chart_text, one_line


class Unshown(Exception):
    """The formula has a token that is not known here."""


_SIGNS = {3: "+", 4: "-", 5: "*", 6: "/", 7: "^", 8: "&", 9: "<", 10: "<=", 11: "=", 12: ">=", 13: ">", 14: "<>",
          15: " ", 16: ",", 17: ":"}
#: The numbers of the functions, and how many arguments one has that always takes as many.
_FUNCTIONS: dict[int, tuple[str, int]] = {}
for _line in """
0 COUNT IF ISNA:1 ISERROR:1 SUM AVERAGE MIN MAX ROW COLUMN NA:0 NPV STDEV DOLLAR FIXED SIN:1 COS:1 TAN:1 ATAN:1 PI:0
20 SQRT:1 EXP:1 LN:1 LOG10:1 ABS:1 INT:1 SIGN:1 ROUND:2 LOOKUP INDEX REPT:2 MID:3 LEN:1 VALUE:1 TRUE:0 FALSE:0 AND OR NOT:1 MOD:2
40 DCOUNT:3 DSUM:3 DAVERAGE:3 DMIN:3 DMAX:3 DSTDEV:3 VAR DVAR:3 TEXT:2 LINEST TREND LOGEST GROWTH
56 PV FV NPER PMT RATE MIRR:3 IRR RAND:0 MATCH DATE:3 TIME:3 DAY:1 MONTH:1 YEAR:1 WEEKDAY HOUR:1 MINUTE:1 SECOND:1 NOW:0
75 AREAS:1 ROWS:1 COLUMNS:1 OFFSET
82 SEARCH TRANSPOSE:1
86 TYPE:1
97 ATAN2:2 ASIN:1 ACOS:1 CHOOSE HLOOKUP VLOOKUP
105 ISREF:1
109 LOG
111 CHAR:1 LOWER:1 UPPER:1 PROPER:1 LEFT RIGHT EXACT:2 TRIM:1 REPLACE:4 SUBSTITUTE CODE:1
124 FIND CELL ISERR:1 ISTEXT:1 ISNUMBER:1 ISBLANK:1 T:1 N:1
140 DATEVALUE:1 TIMEVALUE:1 SLN:3 SYD:4 DDB
148 INDIRECT
162 CLEAN:1 MDETERM:1 MINVERSE:1 MMULT:2
167 IPMT PPMT COUNTA
183 PRODUCT FACT:1
189 DPRODUCT:3 ISNONTEXT:1
193 STDEVP VARP DSTDEVP:3 DVARP:3 TRUNC ISLOGICAL:1 DCOUNTA:3
204 USDOLLAR FINDB SEARCHB REPLACEB:4 LEFTB RIGHTB MIDB:3 LENB:1 ROUNDUP:2 ROUNDDOWN:2 ASC:1 DBCS:1 RANK
219 ADDRESS DAYS360 TODAY:0 VDB
227 MEDIAN SUMPRODUCT SINH:1 COSH:1 TANH:1 ASINH:1 ACOSH:1 ATANH:1 DGET:3
244 INFO:1
247 DB
252 FREQUENCY:2
261 ERROR.TYPE:1
269 AVEDEV BETADIST GAMMALN:1 BETAINV BINOMDIST:4 CHIDIST:2 CHIINV:2 COMBIN:2 CONFIDENCE:3 CRITBINOM:3 EVEN:1 EXPONDIST:3
281 FDIST:3 FINV:3 FISHER:1 FISHERINV:1 FLOOR:2 GAMMADIST:4 GAMMAINV:3 CEILING:2 HYPGEOMDIST:4 LOGNORMDIST:3 LOGINV:3
292 NEGBINOMDIST:3 NORMDIST:4 NORMSDIST:1 NORMINV:3 NORMSINV:1 STANDARDIZE:3 ODD:1 PERMUT:2 POISSON:3 TDIST:3 WEIBULL:4
303 SUMXMY2:2 SUMX2MY2:2 SUMX2PY2:2 CHITEST:2 CORREL:2 COVAR:2 FORECAST:3 FTEST:2 INTERCEPT:2 PEARSON:2 RSQ:2 STEYX:2 SLOPE:2
316 TTEST:4 PROB DEVSQ GEOMEAN HARMEAN SUMSQ KURT SKEW ZTEST LARGE:2 SMALL:2 QUARTILE:2 PERCENTILE:2 PERCENTRANK MODE TRIMMEAN:2 TINV:2
336 CONCATENATE POWER:2
342 RADIANS:1 DEGREES:1 SUBTOTAL SUMIF COUNTIF:2 COUNTBLANK:1
350 ISPMT:4 DATEDIF:3 DATESTRING:1 NUMBERSTRING:2 ROMAN
358 GETPIVOTDATA HYPERLINK PHONETIC:1 AVERAGEA MAXA MINA STDEVPA VARPA STDEVA VARA BAHTTEXT:1
""".strip().splitlines():
    _first, *_names = _line.split()
    for _number, _item in enumerate(_names, int(_first)):
        _name, _, _count = _item.partition(":")
        _FUNCTIONS[_number] = _name, int(_count) if _count else -1
#: The number that stands for a function named by the first argument: an add-in's, or one newer than Excel 2003.
_NAMED = 255
#: The names the program itself gives, stored as one character.
_BUILT_IN = ("Consolidate_Area", "Auto_Open", "Auto_Close", "Extract", "Database", "Criteria", "Print_Area", "Print_Titles",
             "Recorder", "Data_Form", "Auto_Activate", "Auto_Deactivate", "Sheet_Title", "_FilterDatabase")
_LAST_ROW, _LAST_COLUMN = 0xFFFF, 0xFF


def _quoted(sheet: str) -> str:
    plain = re.fullmatch(r"[^\W\d][\w.]*", sheet) and not re.fullmatch(r"[A-Za-z]{1,3}\d+|[Rr]\d*([Cc]\d*)?|[Cc]\d*", sheet)
    return sheet if plain else "'" + sheet.replace("'", "''") + "'"


class Names:
    """What the workbook's own part says about sheets, names and other files; a formula refers to them by number."""

    def __init__(self, text_of: Callable[[bytes, int], tuple[str, int]], errors: dict[int, str]):
        #: ``(text, end)`` of a text with flags whose number of characters is known.
        self._text_of, self._errors = text_of, errors
        self.sheets: list[str] = []
        self._names: list[str] = []
        self._books: list[tuple[str, str, list[str], list[str]]] = []
        self._links: list[tuple[int, int, int]] = []

    def _text(self, data: bytes, at: int, wide: int = 1) -> tuple[str, int]:
        """The text at ``at``, whose length stands before it in ``wide`` bytes."""
        length = int.from_bytes(data[at:at + wide], "little")
        text, size = self._text_of(data[at + wide:], length)
        return text, at + wide + size

    def record(self, kind: int, data: bytes) -> None:
        """One record of the workbook's part: a name, another file, a name in it, or the references to sheets."""
        if kind == 0x18:
            text, _end = self._text_of(data[14:], data[3])
            built_in = struct.unpack_from("<H", data)[0] & 0x20 and text and ord(text[0]) < len(_BUILT_IN)
            self._names.append(_BUILT_IN[ord(text[0])] if built_in else text)
        elif kind == 0x1AE:
            count, mark = struct.unpack_from("<2H", data)
            if mark in (0x0401, 0x3A01):
                self._books.append(("own" if mark == 0x0401 else "add-in", "", [], []))
                return
            path, at = self._text(data, 2, 2)
            sheets = []
            while len(sheets) < count and at + 2 < len(data):
                text, at = self._text(data, at, 2)
                sheets.append(text)
            self._books.append(("file", re.split(r"[\x00-\x1f\\/|]", path)[-1], sheets, []))
        elif kind == 0x23 and self._books:
            self._books[-1][3].append(self._text(data, 6)[0])
        elif kind == 0x17:
            count = struct.unpack_from("<H", data)[0]
            self._links += [struct.unpack_from("<3H", data, 2 + 6 * n) for n in range(min(count, (len(data) - 2) // 6))]  # type: ignore[misc]

    def sheet(self, link: int) -> str:
        """``Sheet2!`` or ``'[Other.xls]Sheet 1'!`` of a reference to another sheet."""
        book, first, last = self._links[link]
        kind, name, sheets, _names = self._books[book]
        held = self.sheets if kind == "own" else sheets
        if first == 0xFFFF:
            return "#REF!"
        if first == 0xFFFE:
            return f"[{name}]!" if name else ""
        shown = held[first] + (f":{held[last]}" if last != first else "")
        return _quoted(f"[{name}]{shown}" if name else shown) + "!"

    def name(self, number: int, link: int | None = None) -> str:
        if link is not None:
            kind, file, _sheets, names = self._books[self._links[link][0]]
            if kind != "own":
                return (f"[{file}]!" if file else "") + names[number - 1]
        return re.sub(r"^_xl(fn|ws|udf)\.", "", self._names[number - 1])

    # ---- one formula ----------------------------------------------------------

    def text(self, tokens: bytes, more: bytes = b"", row: int = 0, column: int = 0) -> str:
        """The formula whose tokens these are, in the cell ``row``, ``column`` (from 0); ``more`` holds its constants."""
        try:
            return self._formula(tokens, more, row, column)
        except (IndexError, KeyError, struct.error, ValueError) as exc:
            raise Unshown(str(exc)) from exc

    def _formula(self, data: bytes, more: bytes, row: int, column: int) -> str:
        stack: list[str] = []
        at = 0

        def take(form: str) -> tuple:
            nonlocal at
            held = struct.unpack_from("<" + form, data, at)
            at += struct.calcsize("<" + form)
            return held

        def last(count: int) -> list[str]:
            if len(stack) < count:
                raise Unshown("arguments are missing")
            held = stack[len(stack) - count:]
            del stack[len(stack) - count:]
            return held

        def cell(line: int, held: int, near: bool = False) -> tuple[str, str]:
            """The column and the row of a reference; in a shared formula one without ``$`` is a distance."""
            across, down = held & 0x4000, held & 0x8000
            place = held & 0x3FFF
            if near and down:
                line = (line + row) & _LAST_ROW
            if near and across:
                place = ((held & 0xFF) + column) & _LAST_COLUMN
            return ("" if across else "$") + _letters(place + 1), ("" if down else "$") + str(line + 1)

        def area(top: int, bottom: int, left: int, right: int, near: bool = False) -> str:
            (c1, r1), (c2, r2) = cell(top, left, near), cell(bottom, right, near)
            if top == 0 and bottom == _LAST_ROW:
                return f"{c1}:{c2}"
            if left & 0x3FFF == 0 and right & 0x3FFF == _LAST_COLUMN and not near:
                return f"{r1}:{r2}"
            return f"{c1}{r1}:{c2}{r2}"

        while at < len(data):
            token = data[at]
            at += 1
            if token > 0x3F:  # the same token for another kind of value
                token = (token - 0x20) if token < 0x60 else token - 0x40
            if token in _SIGNS:
                left, right = last(2)
                stack.append(f"{left}{_SIGNS[token]}{right}")
            elif token in (0x12, 0x13):
                stack.append(("+", "-")[token - 0x12] + last(1)[0])
            elif token == 0x14:
                stack.append(last(1)[0] + "%")
            elif token == 0x15:
                stack.append(f"({last(1)[0]})")
            elif token == 0x16:
                stack.append("")
            elif token == 0x17:
                text, at = self._text(data, at)
                stack.append('"' + text.replace('"', '""') + '"')
            elif token == 0x19:
                kind, value = take("BH")
                if kind & 0x04:
                    at += 2 * (value + 1)
                elif kind & 0x10:
                    stack.append(f"SUM({last(1)[0]})")
            elif token == 0x1C:
                stack.append(self._errors[take("B")[0]])
            elif token == 0x1D:
                stack.append("TRUE" if take("B")[0] else "FALSE")
            elif token == 0x1E:
                stack.append(str(take("H")[0]))
            elif token == 0x1F:
                stack.append(format(take("d")[0], ".15g"))
            elif token == 0x20:
                take("7s")
                text, more = self._constant(more)
                stack.append(text)
            elif token in (0x21, 0x22):
                if token == 0x21:
                    name, count = _FUNCTIONS[take("H")[0]]
                    if count < 0:
                        raise Unshown(name)
                else:
                    count, number = take("BH")
                    count &= 0x7F
                    number &= 0x7FFF
                    name = "" if number == _NAMED else _FUNCTIONS[number][0]
                given = last(count)
                if not name:
                    name, *given = given
                stack.append(f"{name}({','.join(given)})")
            elif token == 0x23:
                stack.append(self.name(take("I")[0]))
            elif token in (0x24, 0x2C):
                stack.append("".join(cell(*take("2H"), near=token == 0x2C)))
            elif token in (0x25, 0x2D):
                stack.append(area(*take("4H"), near=token == 0x2D))
            elif token in (0x26, 0x27, 0x28):  # the reference that follows says the same
                take("IH")
                if token == 0x26:
                    more = more[2 + 8 * struct.unpack_from("<H", more)[0]:]
            elif token == 0x29:
                take("H")
            elif token in (0x2A, 0x2B):
                take("4s" if token == 0x2A else "8s")
                stack.append("#REF!")
            elif token == 0x39:
                link, number = take("HI")
                stack.append(self.name(number, link))
            elif token == 0x3A:
                link, line, held = take("3H")
                stack.append(self.sheet(link) + "".join(cell(line, held)))
            elif token == 0x3B:
                link, *box = take("5H")
                stack.append(self.sheet(link) + area(*box))
            elif token in (0x3C, 0x3D):
                link, _rest = take("H4s" if token == 0x3C else "H8s")
                sheet = self.sheet(link)
                stack.append(sheet if sheet == "#REF!" else sheet + "#REF!")
            else:
                raise Unshown(f"the token {token:#x}")
        if len(stack) != 1:
            raise Unshown("it is incomplete")
        return stack[0]

    def _constant(self, more: bytes) -> tuple[str, bytes]:
        """``{1,2;3,4}``, and what follows it."""
        wide, high = more[0] + 1, struct.unpack_from("<H", more, 1)[0] + 1
        at, held = 3, []
        for _ in range(wide * high):
            kind = more[at]
            if kind == 2:
                text, at = self._text(more, at + 1, 2)
                held.append('"' + text.replace('"', '""') + '"')
                continue
            value = more[at + 1:at + 9]
            held.append(format(struct.unpack("<d", value)[0], ".15g") if kind == 1 else ("FALSE", "TRUE")[value[0] & 1] if kind == 4
                        else self._errors[value[0]] if kind == 16 else "")
            at += 9
        return "{" + ";".join(",".join(held[n:n + wide]) for n in range(0, len(held), wide)) + "}", more[at:]


# ---- charts -------------------------------------------------------------------


def chart(records: Iterable[tuple[int, bytes]], text_of: Callable[[bytes, int], tuple[str, int]],
          number_of: Callable[[int, bytes], str]) -> str:
    """The title and the saved values of a chart, from the records of its own part.

    ``number_of`` gives the text of a cell record, as the values are kept in
    records like those of a sheet: the row is the point, the column the series.
    """
    title, said, depth = "", "", 0
    names: list[str] = []
    opened = -1  # the depth of the series that is being described
    held: dict[int, dict[int, dict[str, str]]] = {1: {}, 2: {}}
    index = 0
    for kind, body in records:
        if kind == 0x1033:
            depth += 1
        elif kind == 0x1034:
            depth -= 1
            opened = -1 if depth <= opened else opened
        elif kind == 0x1003:
            names.append("")
            opened = depth
        elif kind == 0x100D and len(body) > 3:
            said = text_of(body[3:], body[2])[0]
            if opened >= 0 and names and not names[-1]:
                names[-1] = one_line(said)
        elif kind == 0x1025:
            said = ""
        elif kind == 0x1027 and len(body) >= 2 and struct.unpack_from("<H", body)[0] == 1:
            title = one_line(said)
        elif kind == 0x1065 and len(body) >= 2:
            index = struct.unpack_from("<H", body)[0]
        elif index in held and kind in (0x203, 0x204, 0x205) and len(body) >= 7:
            point, series = struct.unpack_from("<2H", body)
            held[index].setdefault(series, {})[str(point)] = one_line(number_of(kind, body))
    return chart_text(title, [(name, held[2].get(n) or held[2].get(0) or {}, held[1].get(n, {}))
                              for n, name in enumerate(names) if held[1].get(n)])


__all__ = ["Names", "Unshown", "chart"]
