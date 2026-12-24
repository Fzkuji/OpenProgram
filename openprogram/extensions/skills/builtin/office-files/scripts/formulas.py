"""Calculates the formulas of a new workbook, so that its file holds their results.

A program that does not calculate (a preview, a phone, the ``read`` tool)
shows the results a file holds. Covered are the operators, references
to cells and ranges of any sheet of the workbook, and the functions in
``FUNCTIONS``. A formula with anything else is written without a result, and
the program that opens the file calculates it.

    results = calculate({"Sales": [["Region", "Sales"], ["North", 1200], ["Total", "=SUM(B2:B2)"]]})
    results["Sales", 3, 2]      # 1200; a formula left out of the results was not calculated
"""
from __future__ import annotations

import datetime
import decimal
import functools
import math
import re
import statistics

EPOCH = datetime.datetime(1899, 12, 30)
LAST_ROW, LAST_COLUMN = 1_048_576, 16_384
#: The cells all formulas together may look up, a matter of seconds. What is left has no result.
MOST_CELLS = 20_000_000


class Error(str):
    """A result such as ``#DIV/0!``."""


class Said(str):
    """A text in a cell; it is no formula, also when it begins with ``=``."""


class Unknown(Exception):
    """The formula has something that is not calculated here."""


class _Failed(Exception):
    def __init__(self, error: str):
        super().__init__(error)
        self.error = Error(error)


class _Needed(Exception):
    """Cells whose results come first."""

    def __init__(self, cells: list):
        super().__init__(len(cells))
        self.cells = cells


_TOKEN = re.compile(r"""\s+
    |(?P<text>"(?:[^"]|"")*")
    |(?P<error>\#(?:NULL!|DIV/0!|VALUE!|REF!|NAME\?|NUM!|N/A))
    |(?P<area>(?:(?P<sheet>'(?:[^']|'')+'|[\w.]+)!)?
        (?:(?P<c1>\$?[A-Za-z]{1,3})(?P<r1>\$?[0-9]{1,7})(?::(?P<c2>\$?[A-Za-z]{1,3})(?P<r2>\$?[0-9]{1,7}))?
          |(?P<c3>\$?[A-Za-z]{1,3}):(?P<c4>\$?[A-Za-z]{1,3})
          |(?P<r3>\$?[0-9]{1,7}):(?P<r4>\$?[0-9]{1,7}))(?![\w.(!\[]))
    |(?P<number>[0-9]+(?:\.[0-9]*)?(?:[Ee][+-]?[0-9]+)?|\.[0-9]+(?:[Ee][+-]?[0-9]+)?)
    |(?P<name>(?:'(?:[^']|'')+'!|[\w.]+!)?[^\W\d][\w.\\]*)(?P<call>\s*\()?
    |(?P<sign><>|<=|>=|[-+*/^&=<>%(),;:{}\[\]@#!])""", re.VERBOSE)

#: Functions newer than the file format: Excel shows #NAME? unless their names are written with this prefix.
_NEWER = ("ACOT ARABIC BASE BITAND BITOR BITXOR CEILING.MATH CONCAT DAYS DECIMAL FLOOR.MATH FORECAST.LINEAR IFNA IFS "
          "ISFORMULA ISOWEEKNUM MAXIFS MINIFS MODE.MULT MODE.SNGL NUMBERVALUE PERCENTILE.EXC PERCENTILE.INC PERCENTRANK.INC "
          "QUARTILE.EXC QUARTILE.INC RANK.AVG RANK.EQ SHEET SHEETS STDEV.P STDEV.S SWITCH TEXTAFTER TEXTBEFORE TEXTJOIN "
          "UNICHAR UNICODE VAR.P VAR.S XLOOKUP XMATCH XOR COVARIANCE.P COVARIANCE.S NORM.DIST NORM.INV NORM.S.DIST "
          "NORM.S.INV T.DIST T.INV CONFIDENCE.NORM CONFIDENCE.T").split()
#: Functions whose result fills several cells, which a file must declare in a way this writer does not.
_FILLING = ("FILTER SORT SORTBY UNIQUE SEQUENCE RANDARRAY TEXTSPLIT TOCOL TOROW VSTACK HSTACK WRAPROWS WRAPCOLS TAKE DROP "
            "CHOOSEROWS CHOOSECOLS EXPAND LET LAMBDA MAP REDUCE SCAN BYROW BYCOL MAKEARRAY GROUPBY PIVOTBY").split()


def column_number(letters: str) -> int:
    number = 0
    for letter in letters.upper():
        number = number * 26 + ord(letter) - 64
    return number


def _tokens(formula: str) -> list[re.Match]:
    out, at = [], 0
    while at < len(formula):
        match = _TOKEN.match(formula, at)
        if match is None:
            raise ValueError(f"not a formula: ={formula} (at {formula[at:at + 20]!r})")
        if match.group().strip():
            out.append(match)
        at = match.end()
    return out


def written(formula: str, sheets: list[str]) -> str:
    """The formula (without ``=``) as a file holds it. A mistake that would make a program repair the file is an error."""
    tokens = _tokens(formula)
    open_, known = [], {name.casefold() for name in sheets}
    out, at = "", 0
    pairs = {"}": "{", ")": "(", "]": "["}
    for match in tokens:
        out += formula[at:match.start()]
        text, at = match.group(), match.end()
        name = (match["name"] or "").upper()
        if match["call"]:
            open_.append("(")
            if name in _FILLING:
                raise ValueError(f"={formula}: {name} fills several cells; write its results as values, or a formula in each cell")
            if name in _NEWER:
                text = "_xlfn." + text.upper()
        elif match["sign"] in ("(", "{", "["):
            open_.append(text)
        elif match["sign"] in pairs:
            if not open_ or open_.pop() != pairs[text]:
                raise ValueError(f"not a formula: ={formula} (a bracket too many)")
        elif match["sign"] == ";" and "{" not in open_:
            raise ValueError(f"not a formula: ={formula} (arguments are separated by commas in every language)")
        if match["sheet"]:
            sheet = match["sheet"]
            sheet = sheet[1:-1].replace("''", "'") if sheet[0] == "'" else sheet
            if sheet.casefold() not in known and "[" not in sheet:
                raise ValueError(f"={formula}: there is no sheet {sheet!r}; the sheets are {', '.join(sheets)}")
        out += text
    if open_:
        raise ValueError(f"not a formula: ={formula} (a bracket is not closed)")
    if not tokens or tokens[-1]["sign"] in ("+", "-", "*", "/", "^", "&", "=", "<", ">", "<>", "<=", ">=", ","):
        raise ValueError(f"not a formula: ={formula} (it is incomplete)")
    return out + formula[at:]


def moved(formula: str, rows: int, columns: int) -> str:
    """The formula as it reads that many rows further down and columns further right."""
    out, at = "", 0
    for match in _tokens(formula):
        out += formula[at:match.start()]
        text, at = match.group(), match.end()
        if match["area"]:
            start = match.end("sheet") - match.start() + 1 if match["sheet"] else 0
            text = text[:start] + re.sub(
                r"(\$?)([A-Za-z]+)|(\$?)(\d+)",
                lambda part: (part[0] if part[1] or part[3] else letters(column_number(part[2]) + columns) if part[2]
                              else str(int(part[4]) + rows)), text[start:])
        out += text
    return out + formula[at:]


def letters(column: int) -> str:
    out = ""
    while column > 0:
        column, rest = divmod(column - 1, 26)
        out = chr(65 + rest) + out
    return out


class _Range:
    """Cells of a sheet; their values are looked up when a function asks."""

    def __init__(self, book: _Book, sheet: str, top: int, left: int, bottom: int, right: int, at: tuple[int, int] = (0, 0)):
        #: ``at`` is the row and column of the formula that names the cells.
        self.book, self.sheet, self.at = book, sheet, at
        self.top, self.left = min(top, bottom), min(left, right)
        self.bottom, self.right = max(top, bottom), max(left, right)

    def rows(self) -> list[list]:
        high, wide = self.book.size(self.sheet)
        # What lies beyond the sheet's data is empty; a range within it keeps its shape.
        bottom = min(self.bottom, max(high, self.top)) if self.bottom == LAST_ROW else self.bottom
        right = min(self.right, max(wide, self.left)) if self.right == LAST_COLUMN else self.right
        if (bottom - self.top + 1) * (right - self.left + 1) > 2_000_000:
            raise Unknown("a range of more than two million cells")
        return self.book.values(self.sheet, self.top, self.left, bottom, right)

    def holds(self, name: str) -> bool:
        """Whether a formula in the range uses a function."""
        rows = self.book.sheets[self.sheet][self.top - 1:self.bottom]
        return any(is_formula(value) and name in value.upper() for row in rows for value in row[self.left - 1:self.right])

    def flat(self) -> list:
        return [value for row in self.rows() for value in row]

    def single(self) -> object:
        """The one value; of a column or row of cells, the one beside the formula."""
        row, column = self.at
        if self.top == self.bottom:
            row = self.top
        if self.left == self.right:
            column = self.left
        if row == 0:
            raise Unknown("a range where one value belongs")
        if not (self.top <= row <= self.bottom and self.left <= column <= self.right):
            raise _Failed("#VALUE!")
        return self.book.values(self.sheet, row, column, row, column)[0][0]


def _plain(value: object) -> object:
    value = value.single() if isinstance(value, _Range) else value
    if isinstance(value, Error):
        raise _Failed(value)
    return value


def _number(value: object) -> float:
    value = _plain(value)
    if value is None:
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return value
    number = _read(str(value))
    if number is _UNSURE:
        raise Unknown("a text that may be a number")
    if number is None:
        raise _Failed("#VALUE!")
    return number


_PLAIN = re.compile(r"([+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?) *(%?)")
_ISO_DAY = re.compile(r"([0-9]{4})-([0-9]{1,2})-([0-9]{1,2})")
#: An amount, a date, a time or a fraction. Which number it is depends on the language of the system.
_READ_BY_LANGUAGE = re.compile(
    r"(?=.*[0-9])(?:[0-9\s.,:/()+$%\u20a0-\u20bf\u00a2-\u00a5\uffe5\u5e74\u6708\u65e5\u65f6\u5206\u79d2-]|[\u4e0a\u4e0b]\u5348"
    r"|jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?"
    r"|nov(?:ember)?|dec(?:ember)?|am|pm|usd|eur|gbp|cny|jpy)+", re.IGNORECASE | re.DOTALL)
_UNSURE = object()
#: Excel keeps fifteen digits of a number and makes the others zero.
_FIFTEEN = decimal.Context(prec=15, rounding=decimal.ROUND_DOWN)


@functools.lru_cache(maxsize=65536)
def _read(text: str) -> object:
    """The number a text stands for: None when it is no number, ``_UNSURE`` when that is not decided here."""
    text = text.strip(" ")
    if match := _PLAIN.fullmatch(text):
        number = float(_FIFTEEN.create_decimal(match[1]))
        return None if math.isinf(number) else number / 100 if match[2] else number
    if (match := _ISO_DAY.fullmatch(text)) and int(match[1]) > 1900:
        try:
            return serial(datetime.date(*map(int, match.groups())))
        except ValueError:
            return None
    return _UNSURE if _READ_BY_LANGUAGE.fullmatch(text) else None


def _text(value: object) -> str:
    value = _plain(value)
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float):
        return str(int(value)) if value == int(value) and abs(value) < 1e15 else format(value, ".15g")
    return str(value)


def _true(value: object) -> bool:
    value = _plain(value)
    if isinstance(value, str):
        if value.upper() in ("TRUE", "FALSE"):
            return value.upper() == "TRUE"
        raise _Failed("#VALUE!")
    return bool(value)


def _order(value: object) -> tuple:
    """Numbers come before texts and texts before truth values; case does not count."""
    if isinstance(value, bool):
        return 2, value
    if isinstance(value, str):
        return 1, value.casefold()
    return 0, value or 0


def _compared(sign: str, left: object, right: object) -> bool:
    left, right = _plain(left), _plain(right)
    if left is None:
        left = "" if isinstance(right, str) else 0
    if right is None:
        right = "" if isinstance(left, str) else 0
    a, b = _order(left), _order(right)
    return {"=": a == b, "<>": a != b, "<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[sign]


def _numbers(arguments: list) -> list:
    """The numbers of the arguments. In a range, texts and truth values are passed over."""
    out = []
    for argument in arguments:
        if isinstance(argument, _Range):
            for value in argument.flat():
                if isinstance(value, Error):
                    raise _Failed(value)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    out.append(value)
        else:
            out.append(_number(argument))
    return out


def _pattern(text: str, marks: bool = True):
    """Whether a cell holds the text; ``*``, ``?`` and ``~`` have their meaning with ``marks``. Case does not count."""
    parts = re.findall(r"~[*?~]|.", text, re.DOTALL) if marks else []
    pattern = "".join(re.escape(mark[1:]) if len(mark) > 1 else {"*": ".*", "?": "."}.get(mark, re.escape(mark)) for mark in parts)
    fits = re.compile(pattern if marks else re.escape(text), re.IGNORECASE | re.DOTALL)
    return lambda value: isinstance(value, str) and not isinstance(value, Error) and fits.fullmatch(value) is not None


def _alike(wanted: object):
    """Whether a cell counts as equal to ``wanted`` in a condition: a text that is a number equals that number."""
    fits = _pattern(wanted) if isinstance(wanted, str) else lambda _value: False
    number = _read(wanted) if isinstance(wanted, str) else wanted

    def test(value: object) -> bool:
        if value is None:
            return False
        if isinstance(value, (bool, Error)) or isinstance(wanted, bool):
            return isinstance(value, (bool, Error)) and _text(wanted).upper() == (value if isinstance(value, Error) else _text(value))
        if fits(value) or number is None:
            return fits(value)
        other = _read(value) if isinstance(value, str) else value
        if other is None:
            return False
        if number is _UNSURE and other is _UNSURE:
            # Two dates or amounts written in the same way are different when their digits are.
            forms = [re.sub("[0-9]+", "0", text.casefold()) for text in (wanted, value)]
            digits = [[int(part) for part in re.findall("[0-9]+", text)] for text in (wanted, value)]
            if forms[0] == forms[1] and digits[0] != digits[1]:
                return False
        if number is _UNSURE or other is _UNSURE:
            raise Unknown("a text that may be a number")
        return other == number

    return test


def _condition(rule: object):
    """The test ``">=10"``, ``"north*"`` or ``5`` of SUMIF, COUNTIF and their like."""
    rule = _plain(rule)
    sign, wanted = "=", 0 if rule is None else rule
    if isinstance(rule, str) and (match := re.match(r"<>|<=|>=|=|<|>", rule)):
        sign, wanted = match.group(), rule[match.end():]
    if rule in ("=", "<>"):
        # These two ask whether the cell is empty. A formula that gives an empty text fills it.
        return lambda value: (value is None) == (sign == "=")
    if wanted == "":
        return lambda value: (value in (None, "")) == (sign == "=")
    if sign in ("=", "<>"):
        same = _alike(wanted)
        return lambda value: same(value) == (sign == "=")
    number = _read(wanted)

    def test(value: object) -> bool:
        if value is None or isinstance(value, (bool, Error)):
            return False
        if number is _UNSURE:
            raise Unknown("a condition that may be a number")
        if isinstance(value, str) != (number is None):
            return False
        return _compared(sign, value, wanted if number is None else number)

    return test


def _chosen(arguments: list) -> list[bool]:
    """Which cells fit every ``range, condition`` pair."""
    out: list[bool] = []
    for area, rule in zip(arguments[::2], arguments[1::2]):
        if not isinstance(area, _Range):
            raise Unknown("a condition on something else than a range")
        test = _condition(rule)
        fits = [test(value) for value in area.flat()]
        if out and len(fits) != len(out):
            raise _Failed("#VALUE!")
        out = [a and b for a, b in zip(out, fits)] if out else fits
    return out


def _picked(area: object, chosen: list[bool]) -> list:
    if not isinstance(area, _Range):
        raise Unknown("values that are not a range")
    # The range to add up has the size of the tested one, whatever is written.
    values = area.flat()
    if len(values) != len(chosen):
        raise Unknown("ranges of different sizes")
    held = [value for value, fits in zip(values, chosen) if fits]
    for value in held:
        if isinstance(value, Error):
            raise _Failed(value)
    return [value for value in held if isinstance(value, (int, float)) and not isinstance(value, bool)]


def _round(value: float, digits: float, how: str = "near") -> float:
    scale = 10.0 ** int(digits)
    # Fifteen digits, as the program shows them: 1.005 counts as 1.005 and not as the binary number below it.
    scaled = float(format(abs(value) * scale, ".15g"))
    whole = {"near": math.floor(scaled + 0.5), "up": math.ceil(scaled), "down": math.floor(scaled)}[how]
    out = math.copysign(whole / scale, value) if whole else 0
    return int(out) if out == int(out) and abs(out) < 1e15 else out


def _divided(above: float, below: float) -> float:
    if not below:
        raise _Failed("#DIV/0!")
    return above / below


def _mean(values: list) -> float:
    return _divided(sum(values), len(values))


def _spread(values: list, sample: bool, root: bool) -> float:
    if len(values) < (2 if sample else 1):
        raise _Failed("#DIV/0!")
    result = statistics.variance(values) if sample else statistics.pvariance(values)
    return math.sqrt(result) if root else result


def _quantile(values: list, part: float) -> float:
    if not values or not 0 <= part <= 1:
        raise _Failed("#NUM!")
    held, at = sorted(values), part * (len(values) - 1)
    low = math.floor(at)
    return held[low] + (held[min(low + 1, len(held) - 1)] - held[low]) * (at - low)


def _day(value: object) -> datetime.datetime:
    number = _number(value)
    if not 0 <= number < 2_958_466:
        raise _Failed("#NUM!")
    # A day before March 1900 is one day later: the program counts a 29 February 1900.
    return EPOCH + datetime.timedelta(days=int(number) + (1 if number < 60 else 0), seconds=round(number % 1 * 86400))


def serial(moment: datetime.date) -> float:
    full = moment if isinstance(moment, datetime.datetime) else datetime.datetime(moment.year, moment.month, moment.day)
    gap = full.replace(tzinfo=None) - EPOCH
    return gap.days + gap.seconds / 86400 if gap.seconds else gap.days


def _date(year: float, month: float, day: float) -> float:
    year, month = int(year), int(month)
    year += 1900 if 0 <= year < 1900 else 0
    year, month = year + (month - 1) // 12, (month - 1) % 12 + 1
    if not 1900 <= year <= 9999:
        raise _Failed("#NUM!")
    return serial(datetime.datetime(year, month, 1)) + int(day) - 1


def _month_later(value: object, months: float, last: bool) -> float:
    day = _day(value)
    first = _date(day.year, day.month + int(months), 1)
    length = _date(day.year, day.month + int(months) + 1, 1) - first
    return first + (length if last else min(day.day, length)) - 1


def _between(start: object, end: object, unit: object) -> float:
    a, b = _day(start), _day(end)
    if a > b:
        raise _Failed("#NUM!")
    months = (b.year - a.year) * 12 + b.month - a.month - (b.day < a.day)
    kind = _text(unit).upper()
    if kind not in ("D", "M", "Y", "YM"):
        raise Unknown("DATEDIF")
    return {"D": (b - a).days, "M": months, "Y": months // 12, "YM": months % 12}[kind]


def _workdays(start: object, end: object, free: object = None) -> int:
    a, b = _day(start).date(), _day(end).date()
    sign, (a, b) = (1, (a, b)) if a <= b else (-1, (b, a))
    off = {_day(value).date() for value in (free.flat() if isinstance(free, _Range) else [free]) if value is not None}
    return sign * sum(1 for n in range((b - a).days + 1)
                      if (day := a + datetime.timedelta(days=n)).weekday() < 5 and day not in off)


def _weekday(value: object, kind: object = 1) -> int:
    day, kind = _day(value).weekday(), int(_number(kind))
    if kind not in (1, 2, 3):
        raise Unknown("WEEKDAY")
    return {1: (day + 1) % 7 + 1, 2: day + 1, 3: day}[kind]


def _match(wanted: object, area: object, kind: float = 1, marks: bool = True) -> int:
    if not isinstance(area, _Range):
        raise Unknown("MATCH in something else than a range")
    wanted, values = _plain(wanted), area.flat()
    if kind == 0:
        # A text finds that text and never a number, in contrast to a condition.
        test = _pattern(wanted, marks) if isinstance(wanted, str) else (
            lambda value: value is not None and _order(value) == _order(wanted))
        found = next((n for n, value in enumerate(values, 1) if test(value)), 0)
    else:
        fits = [n for n, value in enumerate(values, 1) if value is not None and _order(value)[0] == _order(wanted)[0]
                and (_order(value) <= _order(wanted) if kind > 0 else _order(value) >= _order(wanted))]
        found = fits[-1] if fits else 0
    if not found:
        raise _Failed("#N/A")
    return found


def _index(area: object, row: float = 0, column: float | None = None) -> object:
    if not isinstance(area, _Range):
        raise Unknown("INDEX of something else than a range")
    high, wide = area.bottom - area.top + 1, area.right - area.left + 1
    row, column = int(row), None if column is None else int(column)
    if column is None:
        row, column = (1, row) if high == 1 and wide > 1 else (row, 1 if wide == 1 else 0)
    if row < 0 or column < 0 or row > high or column > wide:
        raise _Failed("#REF!")
    return _Range(area.book, area.sheet, area.top + (row or 1) - 1, area.left + (column or 1) - 1,
                  area.top + (row or high) - 1, area.left + (column or wide) - 1, area.at)


def _lookup(wanted: object, area: object, number: float, near: object, across: bool) -> object:
    if not isinstance(area, _Range):
        raise Unknown("a lookup in something else than a range")
    number = int(number)
    if number < 1:
        raise _Failed("#VALUE!")
    keys = _Range(area.book, area.sheet, area.top, area.left, area.top if across else area.bottom, area.right if across else area.left)
    at = _match(wanted, keys, 1 if _true(near) else 0)
    return _index(area, number, at) if across else _index(area, at, number)


def _xlookup(wanted: object, keys: object, area: object, missing: object = None, mode: object = 0) -> object:
    if _number(mode) != 0 or not isinstance(area, _Range) or not isinstance(keys, _Range):
        raise Unknown("XLOOKUP")
    try:
        at = _match(wanted, keys, 0, marks=False)
    except _Failed:
        if missing is None:
            raise
        return _plain(missing)
    return _index(area, at, None if min(area.bottom - area.top, area.right - area.left) == 0 else 0)


def _subtotal(kind: object, *areas: object) -> object:
    number = int(_number(kind)) % 100
    name = {1: "AVERAGE", 2: "COUNT", 3: "COUNTA", 4: "MAX", 5: "MIN", 6: "PRODUCT", 7: "STDEV", 9: "SUM"}.get(number)
    for area in areas:
        if not isinstance(area, _Range) or area.holds("SUBTOTAL"):  # one inside the range is not counted again
            raise Unknown("SUBTOTAL")
    if name is None:
        raise Unknown("SUBTOTAL")
    return FUNCTIONS[name](*areas)


def _products(arguments: list) -> float:
    held = [argument.rows() if isinstance(argument, _Range) else None for argument in arguments]
    if any(rows is None for rows in held):
        raise Unknown("SUMPRODUCT of a calculation")
    if len({(len(rows), len(rows[0])) for rows in held}) > 1:
        raise _Failed("#VALUE!")
    total = 0.0
    for values in zip(*([value for row in rows for value in row] for rows in held)):
        for value in values:
            if isinstance(value, Error):
                raise _Failed(value)
        total += math.prod(value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0 for value in values)
    return total


def _joined(between: object, skip: object, *texts: object) -> str:
    held = [value for text in texts for value in (text.flat() if isinstance(text, _Range) else [text])]
    shown = [_text(value) for value in held]
    return _text(between).join(text for text in shown if text or not _true(skip))


def _formatted(value: object, form: object) -> str:
    """The number formats TEXT is mostly used with; others are not calculated."""
    form, number = _text(form), _number(value)
    if match := re.fullmatch(r"(#,##)?0(?:\.(0+))?(%?)", form):
        number = _round(number * (100 if match[3] else 1), len(match[2] or ""))
        return f"{number:{',' if match[1] else ''}.{len(match[2] or '')}f}{match[3]}"
    if re.fullmatch(r"[ymd\-/. ]+", form, re.IGNORECASE):
        day = _day(value)
        parts = {"yyyy": f"{day.year:04d}", "yy": f"{day.year % 100:02d}", "mmmm": None, "mmm": None, "mm": f"{day.month:02d}",
                 "m": str(day.month), "dddd": None, "ddd": None, "dd": f"{day.day:02d}", "d": str(day.day)}
        out = re.sub(r"y+|m+|d+", lambda part: parts.get(part[0].lower()) or "\0", form, flags=re.IGNORECASE)
        if "\0" not in out:
            return out
    raise Unknown("TEXT with this format")


def _payment(rate: float, count: float, present: float, future: float = 0, due: float = 0) -> float:
    if not count:
        raise _Failed("#NUM!")
    if not rate:
        return -(present + future) / count
    growth = (1 + rate) ** count
    return -(present * growth + future) * rate / ((growth - 1) * (1 + rate * due))


def _each(function, *kinds):
    """A function of single values, each turned into what it takes: a number, a text or a truth value."""
    def call(*arguments: object) -> object:
        if len(arguments) > len(kinds):
            raise _Failed("#VALUE!")
        return function(*(kind(argument) for kind, argument in zip(kinds, arguments)))
    return call


def _checked(function):
    def call(*values: float) -> float:
        try:
            return function(*values)
        except (ValueError, OverflowError):
            raise _Failed("#NUM!") from None
    return call


def _rank(value: object, area: object, rising: object = 0) -> int:
    held, wanted = _numbers([area]), _number(value)
    if wanted not in held:
        raise _Failed("#N/A")
    return 1 + sum(other < wanted if _number(rising) else other > wanted for other in held)


def _counted(arguments: list) -> int:
    return sum(value is not None for argument in arguments
               for value in (argument.flat() if isinstance(argument, _Range) else [argument]))


def _nth(values: list, number: object, largest: bool) -> float:
    at = int(_number(number))
    if not 1 <= at <= len(values):
        raise _Failed("#NUM!")
    return sorted(values, reverse=largest)[at - 1]


def _found(part: object, text: object, start: object = 1, exact: bool = True) -> int:
    part, text = _text(part), _text(text)
    at = (text if exact else text.lower()).find(part if exact else part.lower(), int(_number(start)) - 1)
    if at < 0:
        raise _Failed("#VALUE!")
    return at + 1


def _substituted(text: object, old: object, new: object, number: object = None) -> str:
    text, old, new = _text(text), _text(old), _text(new)
    if not old or number is None:
        return text.replace(old, new) if old else text
    parts, at = text.split(old), int(_number(number))
    return old.join(parts[:at]) + new + old.join(parts[at:]) if 0 < at < len(parts) else text


_N, _T = _number, _text
#: Functions that take their arguments calculated. IF and its like, which leave some out, are in ``_Parser``.
FUNCTIONS = {
    "SUM": lambda *a: math.fsum(_numbers(list(a))), "PRODUCT": lambda *a: math.prod(_numbers(list(a))),
    "AVERAGE": lambda *a: _mean(_numbers(list(a))), "MEDIAN": lambda *a: _quantile(_numbers(list(a)), 0.5),
    "MIN": lambda *a: min(_numbers(list(a)), default=0), "MAX": lambda *a: max(_numbers(list(a)), default=0),
    "COUNT": lambda *a: sum(isinstance(v, (int, float)) and not isinstance(v, bool)
                            for x in a for v in (x.flat() if isinstance(x, _Range) else [x])),
    "COUNTA": lambda *a: _counted(list(a)),
    "COUNTBLANK": lambda area: sum(value in (None, "") for value in area.flat()),
    "SUMIF": lambda area, rule, values=None: math.fsum(_picked(values or area, _chosen([area, rule]))),
    "SUMIFS": lambda values, *rules: math.fsum(_picked(values, _chosen(list(rules)))),
    "COUNTIF": lambda area, rule: sum(_chosen([area, rule])), "COUNTIFS": lambda *rules: sum(_chosen(list(rules))),
    "AVERAGEIF": lambda area, rule, values=None: _mean(_picked(values or area, _chosen([area, rule]))),
    "AVERAGEIFS": lambda values, *rules: _mean(_picked(values, _chosen(list(rules)))),
    "MAXIFS": lambda values, *rules: max(_picked(values, _chosen(list(rules))), default=0),
    "MINIFS": lambda values, *rules: min(_picked(values, _chosen(list(rules))), default=0),
    "SUBTOTAL": _subtotal, "SUMPRODUCT": lambda *a: _products(list(a)), "SUMSQ": lambda *a: math.fsum(v * v for v in _numbers(list(a))),
    "STDEV": lambda *a: _spread(_numbers(list(a)), True, True), "STDEV.S": lambda *a: _spread(_numbers(list(a)), True, True),
    "STDEVP": lambda *a: _spread(_numbers(list(a)), False, True), "STDEV.P": lambda *a: _spread(_numbers(list(a)), False, True),
    "VAR": lambda *a: _spread(_numbers(list(a)), True, False), "VAR.S": lambda *a: _spread(_numbers(list(a)), True, False),
    "VARP": lambda *a: _spread(_numbers(list(a)), False, False), "VAR.P": lambda *a: _spread(_numbers(list(a)), False, False),
    "LARGE": lambda area, n: _nth(_numbers([area]), n, True), "SMALL": lambda area, n: _nth(_numbers([area]), n, False),
    "PERCENTILE": lambda area, part: _quantile(_numbers([area]), _N(part)),
    "PERCENTILE.INC": lambda area, part: _quantile(_numbers([area]), _N(part)),
    "QUARTILE": lambda area, part: _quantile(_numbers([area]), int(_N(part)) / 4),
    "QUARTILE.INC": lambda area, part: _quantile(_numbers([area]), int(_N(part)) / 4),
    "RANK": _rank, "RANK.EQ": _rank,
    "ROUND": _each(_round, _N, _N), "ROUNDUP": _each(lambda v, d=0: _round(v, d, "up"), _N, _N),
    "ROUNDDOWN": _each(lambda v, d=0: _round(v, d, "down"), _N, _N), "TRUNC": _each(lambda v, d=0: _round(v, d, "down"), _N, _N),
    "ABS": _each(abs, _N), "INT": _each(math.floor, _N), "SIGN": _each(lambda v: (v > 0) - (v < 0), _N),
    "MOD": _each(lambda a, b: a - b * math.floor(_divided(a, b)), _N, _N), "QUOTIENT": _each(lambda a, b: int(_divided(a, b)), _N, _N),
    "POWER": _each(_checked(lambda a, b: float(a) ** b if a or b > 0 else _divided(1, 0)), _N, _N),
    "SQRT": _each(_checked(math.sqrt), _N), "EXP": _each(_checked(math.exp), _N), "LN": _each(_checked(math.log), _N),
    "LOG": _each(_checked(lambda v, b=10: math.log(v) / math.log(b)), _N, _N), "LOG10": _each(_checked(math.log10), _N),
    "PI": lambda: math.pi, "SIN": _each(math.sin, _N), "COS": _each(math.cos, _N), "TAN": _each(math.tan, _N),
    "CEILING": _each(lambda v, s: math.ceil(round(v / s, 12)) * s if s else 0, _N, _N),
    "FLOOR": _each(lambda v, s: math.floor(round(_divided(v, s), 12)) * s, _N, _N),
    "NOT": lambda v: not _true(v), "TRUE": lambda: True, "FALSE": lambda: False, "NA": lambda: Error("#N/A"),
    "XOR": lambda *a: sum(_true(v) for v in a) % 2 == 1,
    "ISBLANK": lambda v: (v.single() if isinstance(v, _Range) else v) is None,
    "ISNUMBER": lambda v: isinstance(v := v.single() if isinstance(v, _Range) else v, (int, float)) and not isinstance(v, bool),
    "ISTEXT": lambda v: isinstance(v := v.single() if isinstance(v, _Range) else v, str) and not isinstance(v, Error),
    "ISERROR": lambda v: isinstance(v.single() if isinstance(v, _Range) else v, Error),
    "ISNA": lambda v: (v.single() if isinstance(v, _Range) else v) == "#N/A",
    "ISEVEN": _each(lambda v: int(v) % 2 == 0, _N), "ISODD": _each(lambda v: int(v) % 2 == 1, _N),
    "LEN": _each(len, _T), "UPPER": _each(str.upper, _T), "LOWER": _each(str.lower, _T), "PROPER": _each(str.title, _T),
    "TRIM": _each(lambda t: re.sub(" +", " ", t.strip(" ")), _T), "LEFT": _each(lambda t, n=1: t[:int(n)], _T, _N),
    "RIGHT": _each(lambda t, n=1: t[max(0, len(t) - int(n)):], _T, _N),
    "MID": _each(lambda t, at, n: t[int(at) - 1:int(at) - 1 + int(n)], _T, _N, _N), "REPT": _each(lambda t, n: t * int(n), _T, _N),
    "CONCATENATE": lambda *a: "".join(map(_T, a)), "CONCAT": lambda *a: _joined("", False, *a), "TEXTJOIN": _joined,
    "FIND": _found, "SEARCH": lambda part, text, start=1: _found(part, text, start, False), "SUBSTITUTE": _substituted,
    "REPLACE": _each(lambda t, at, n, new: t[:int(at) - 1] + new + t[int(at) - 1 + int(n):], _T, _N, _N, _T),
    "EXACT": lambda a, b: _T(a) == _T(b), "VALUE": _N, "TEXT": _formatted, "CHAR": _each(lambda n: chr(int(n)), _N),
    "DATE": _each(_date, _N, _N, _N), "YEAR": lambda v: _day(v).year, "MONTH": lambda v: _day(v).month, "DAY": lambda v: _day(v).day,
    "HOUR": lambda v: _day(v).hour, "MINUTE": lambda v: _day(v).minute, "SECOND": lambda v: _day(v).second,
    "TIME": _each(lambda h, m, s: (int(h) * 3600 + int(m) * 60 + int(s)) % 86400 / 86400, _N, _N, _N),
    "DAYS": lambda end, start: int(_N(end)) - int(_N(start)), "DATEDIF": _between, "NETWORKDAYS": _workdays,
    "EDATE": lambda v, n: _month_later(v, _N(n), False), "EOMONTH": lambda v, n: _month_later(v, _N(n), True),
    "WEEKDAY": _weekday,
    "ISOWEEKNUM": lambda v: _day(v).isocalendar()[1],
    "TODAY": lambda: serial(datetime.date.today()), "NOW": lambda: serial(datetime.datetime.now().replace(microsecond=0)),
    "MATCH": lambda wanted, area, kind=1: _match(wanted, area, _N(kind)),
    "INDEX": lambda area, row=0, column=None: _index(area, _N(row), None if column is None else _N(column)),
    "VLOOKUP": lambda wanted, area, n, near=True: _lookup(wanted, area, _N(n), near, False),
    "HLOOKUP": lambda wanted, area, n, near=True: _lookup(wanted, area, _N(n), near, True), "XLOOKUP": _xlookup,
    "ROW": lambda area: area.top, "COLUMN": lambda area: area.left,
    "ROWS": lambda area: area.bottom - area.top + 1, "COLUMNS": lambda area: area.right - area.left + 1,
    "PMT": _each(_payment, _N, _N, _N, _N, _N),
    "NPV": lambda rate, *a: math.fsum(v / (1 + _N(rate)) ** n for n, v in enumerate(_numbers(list(a)), 1)),
}


class _Parser:
    """One formula, calculated while it is read. The operators bind as in Excel: a sign before ``^``."""

    def __init__(self, book: _Book, sheet: str, formula: str, cell: tuple[int, int] = (0, 0)):
        self.book, self.sheet, self.tokens, self.at, self.cell = book, sheet, _tokens(formula), 0, cell

    def _sign(self, *signs: str) -> str:
        if self.at < len(self.tokens) and self.tokens[self.at]["sign"] in signs:
            self.at += 1
            return self.tokens[self.at - 1]["sign"]
        return ""

    def _left(self, below, signs: tuple, apply) -> object:
        value = below()
        while sign := self._sign(*signs):
            value = self._tried(apply, sign, value, below())
        return value

    @staticmethod
    def _tried(call, *values: object) -> object:
        """An error goes on as a value, so that IFERROR and an argument not used can pass over it."""
        try:
            return call(*values)
        except _Failed as failed:
            return failed.error

    def result(self) -> object:
        value = self.comparison()
        if self.at < len(self.tokens):
            raise Unknown("the formula's form")
        if isinstance(value, _Range):
            value = value.single()
        return 0 if value is None else value

    def comparison(self) -> object:
        return self._left(self.joining, ("=", "<>", "<", ">", "<=", ">="), _compared)

    def joining(self) -> object:
        return self._left(self.adding, ("&",), lambda _s, a, b: _text(a) + _text(b))

    def adding(self) -> object:
        return self._left(self.multiplying, ("+", "-"), lambda s, a, b: _number(a) + _number(b) * (1 if s == "+" else -1))

    def multiplying(self) -> object:
        return self._left(self.power, ("*", "/"),
                          lambda s, a, b: _number(a) * _number(b) if s == "*" else _divided(_number(a), _number(b)))

    def power(self) -> object:
        return self._left(self.signed, ("^",), lambda _s, a, b: FUNCTIONS["POWER"](a, b))

    def signed(self) -> object:
        if sign := self._sign("+", "-"):
            value = self.signed()
            return self._tried(lambda held: -_number(held), value) if sign == "-" else value
        value = self.single()
        while self._sign("%"):
            value = self._tried(lambda held: _number(held) / 100, value)
        return value

    def single(self) -> object:
        if self.at >= len(self.tokens):
            raise Unknown("the formula's form")
        token = self.tokens[self.at]
        self.at += 1
        if token["text"]:
            return token["text"][1:-1].replace('""', '"')
        if token["number"]:
            return float(token["number"]) if re.search("[.Ee]", token["number"]) else int(token["number"])
        if token["error"]:
            return Error(token["error"])
        if token["area"]:
            return self._area(token)
        if token["sign"] == "(":
            value = self.comparison()
            if not self._sign(")"):
                raise Unknown("the formula's form")
            return value
        name = (token["name"] or "").upper()
        if token["call"]:
            return self._call(name)
        if name in ("TRUE", "FALSE"):
            return name == "TRUE"
        held = self.book.defined.get((self.sheet.casefold(), name.casefold()), self.book.defined.get(("", name.casefold())))
        # A name that holds a reference without "$" means another cell in each cell that uses it.
        if held and all(part.startswith("$") for used in _tokens(held) if used["area"]
                        for part in used.group("c1", "r1", "c2", "r2", "c3", "c4", "r3", "r4") if part):
            return _Parser(self.book, self.sheet, held, self.cell).comparison()
        raise Unknown(name or token.group())

    def _area(self, token: re.Match) -> _Range:
        sheet = token["sheet"] or self.sheet
        sheet = sheet[1:-1].replace("''", "'") if sheet[0] == "'" else sheet
        name = self.book.names.get(sheet.casefold())
        if name is None:
            raise Unknown(f"sheet {sheet}")

        def row(text: str) -> int:
            return int(text.lstrip("$"))

        def column(text: str) -> int:
            return column_number(text.lstrip("$"))

        if token["c1"]:
            top, left = row(token["r1"]), column(token["c1"])
            bottom, right = (row(token["r2"]), column(token["c2"])) if token["c2"] else (top, left)
        elif token["c3"]:
            top, left, bottom, right = 1, column(token["c3"]), LAST_ROW, column(token["c4"])
        else:
            top, left, bottom, right = row(token["r3"]), 1, row(token["r4"]), LAST_COLUMN
        return _Range(self.book, name, top, left, bottom, right, self.cell)

    def _arguments(self) -> list:
        """The arguments, each calculated; one that is left empty is None."""
        out: list = []
        if self._sign(")"):
            return out
        while True:
            if self.at < len(self.tokens) and self.tokens[self.at]["sign"] in (",", ")"):
                out.append(None)
            else:
                out.append(self.comparison())
            if self._sign(")"):
                return out
            if not self._sign(","):
                raise Unknown("the formula's form")

    def _call(self, name: str) -> object:
        arguments = self._arguments()

        def shown(value: object) -> object:
            return value.single() if isinstance(value, _Range) else value

        def call() -> object:
            if name == "IF":
                return arguments[1] if _true(arguments[0]) else arguments[2] if len(arguments) > 2 else False
            if name in ("IFERROR", "IFNA"):
                value = shown(arguments[0])
                return arguments[1] if isinstance(value, Error) and (name == "IFERROR" or value == "#N/A") else value
            if name == "IFS":
                return next((then for test, then in zip(arguments[::2], arguments[1::2]) if _true(test)), Error("#N/A"))
            if name == "SWITCH":
                pairs = list(zip(arguments[1::2], arguments[2::2]))
                other = arguments[-1] if len(arguments) % 2 == 0 else Error("#N/A")
                return next((then for case, then in pairs if _compared("=", arguments[0], case)), other)
            if name == "CHOOSE":
                at = int(_number(arguments[0]))
                return arguments[at] if 1 <= at < len(arguments) else Error("#VALUE!")
            if name in ("AND", "OR"):
                values = [value for argument in arguments for value in (argument.flat() if isinstance(argument, _Range) else [argument])]
                tests = [_true(value) for value in values if value is not None and (isinstance(value, Error) or not isinstance(value, str))]
                return all(tests) if name == "AND" else any(tests)
            function = FUNCTIONS.get(name)
            if function is None:
                raise Unknown(name)
            if not name.startswith("IS"):
                for argument in arguments:
                    if isinstance(argument, Error):
                        return argument
            return function(*arguments)

        try:
            return self._tried(call)
        except (TypeError, AttributeError, IndexError) as exc:  # arguments of a number or kind the function does not take
            raise Unknown(f"{name}: {exc}") from exc


class _Book:
    def __init__(self, sheets: dict[str, list[list]], defined: dict[tuple[str, str], str] | None = None):
        self.sheets = sheets
        #: The formulas that have a name, by the sheet the name belongs to ("" for the workbook) and the name.
        self.defined = defined or {}
        self.names = {name.casefold(): name for name in sheets}
        self.results: dict[tuple[str, int, int], object] = {}
        self.unknown: set[tuple[str, int, int]] = set()
        self.looked_up = 0

    def size(self, sheet: str) -> tuple[int, int]:
        rows = self.sheets[sheet]
        return len(rows), max((len(row) for row in rows), default=0)

    def values(self, sheet: str, top: int, left: int, bottom: int, right: int) -> list[list]:
        self.looked_up += (bottom - top + 1) * (right - left + 1)
        if self.looked_up > MOST_CELLS:
            raise Unknown("the workbook takes too long")
        rows, missing, out = self.sheets[sheet], [], []
        for number in range(top, bottom + 1):
            row = rows[number - 1] if number <= len(rows) else []
            line = []
            for column in range(left, right + 1):
                value = row[column - 1] if column <= len(row) else None
                if is_formula(value):
                    cell = (sheet, number, column)
                    if cell in self.unknown:
                        raise Unknown("a cell that was not calculated")
                    if cell not in self.results:
                        missing.append(cell)
                    value = self.results.get(cell)
                elif isinstance(value, datetime.date):
                    value = serial(value)
                line.append(None if value == "" and not is_formula(row[column - 1]) else value)
            out.append(line)
        if missing:
            raise _Needed(missing)
        return out

    def calculate(self, cell: tuple[str, int, int]) -> None:
        waiting = [cell]
        #: Those that wait for the ones above them.
        begun: set[tuple[str, int, int]] = set()
        while waiting:
            cell = waiting[-1]
            if cell not in self.results and cell not in self.unknown:
                sheet, row, column = cell
                try:
                    value = _Parser(self, sheet, self.sheets[sheet][row - 1][column - 1][1:], (row, column)).result()
                    if isinstance(value, float) and not math.isfinite(value):
                        value = Error("#NUM!")
                    self.results[cell] = int(value) if isinstance(value, float) and value == int(value) and abs(value) < 1e15 else value
                except _Needed as needed:
                    begun.add(cell)
                    if any(other in begun for other in needed.cells):  # the formulas refer to one another in a circle
                        self.unknown.add(cell)
                    else:
                        waiting += needed.cells
                        continue
                except (Unknown, OverflowError, ZeroDivisionError, RecursionError, ValueError):
                    self.unknown.add(cell)
            waiting.pop()
            begun.discard(cell)


def is_formula(value: object) -> bool:
    return isinstance(value, str) and value.startswith("=") and len(value) > 1 and not isinstance(value, Said)


def shown(ref: str, sheets: dict[str, list[list]], results: dict[tuple[str, int, int], object]) -> list | None:
    """The values of a range such as ``Sales!$B$2:$B$5``; None when it is something else or holds a formula without a result."""
    book = _Book(sheets)
    book.results = dict(results)
    try:
        area = _Parser(book, next(iter(sheets), ""), ref).comparison()
        return area.flat() if isinstance(area, _Range) else None
    except (Unknown, _Needed, ValueError):
        return None


def calculate(sheets: dict[str, list[list]], defined: dict[tuple[str, str], str] | None = None) -> dict[tuple[str, int, int], object]:
    """The result of each formula, by sheet, row and column (both counted from 1): a number, text, truth value or Error.

    ``defined`` holds the names of the workbook: ``{("", "rate"): "Notes!$B$2"}``, with "" or the sheet a name belongs to.
    """
    book = _Book(sheets, defined)
    for name, rows in sheets.items():
        for row, values in enumerate(rows, 1):
            for column, value in enumerate(values, 1):
                if is_formula(value):
                    book.calculate((name, row, column))
    return book.results
