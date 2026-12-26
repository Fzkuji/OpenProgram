"""JSON of the logs, sockets, imports and transcripts: ``orjson`` with exact rules.

``orjson`` writes five times as fast as the standard module and reads long
texts twice as fast (records of many small values at the same speed); neither
lets another thread run meanwhile. It gives other results for a few values, so
every reader and writer of large JSON goes through ``loads``, ``members`` and
``dumps`` here and none imports it itself
(``tests/unit/platform/test_json_codec.py``). The rules, whichever of the two
does the work:

Reading
    - An integer has its exact value at any size. ``orjson`` makes a float of
      one past 64 bits, so a text with such a run of digits is read by the
      standard module.
    - ``NaN``, ``Infinity``, numbers past the largest float, a byte order mark
      and half a surrogate pair are read as the standard module reads them.
    - Bytes are UTF-8. ``errors="replace"`` is for files other programs write.
    - Anything else raises ``ValueError``, a text nested too deep for the
      standard module too.
    - ``members`` reads one large object member by member, for a reader that
      keeps little of each.

Writing
    - Compact UTF-8. Keys keep their order; ``sort_keys`` orders them by text.
    - An integer is written in full at any size.
    - ``NaN`` and infinity become ``null``: browsers refuse ``NaN``.
    - Half a surrogate pair is written as its escape (``\\ud83d``), since UTF-8
      has no form for it, and is read back as it was.
    - A subclass of ``dict``, ``list``, ``tuple``, ``str``, ``int`` or
      ``float`` is written as its content, a dict through its own ``items``;
      an ``Enum`` as its value.
    - ``bytes``, dates, dataclasses, sets and everything else JSON has no form
      for become their ``str``.
    - A key is a string: numbers, booleans and ``None`` as JSON writes them,
      an ``Enum`` as its value, a date in ISO form, anything else as its ``str``.
    - A value that contains itself or is nested too deep raises ``ValueError``.
"""
from __future__ import annotations

import datetime
import enum
import json
from collections.abc import Iterator
from json.decoder import WHITESPACE
from typing import Any

import orjson

_OPTIONS = orjson.OPT_PASSTHROUGH_SUBCLASS | orjson.OPT_PASSTHROUGH_DATACLASS | orjson.OPT_PASSTHROUGH_DATETIME
# Records of small values take three quarters more time with this option, so only
# a value that has a key which is no string is written with it.
_ANY_KEY = _OPTIONS | orjson.OPT_NON_STR_KEYS

# Every digit as "0" and all else as a space: a run of digits is then one
# search for a constant, a tenth of what a pattern costs.
_DIGITS = bytes(48 if 48 <= byte <= 57 else 32 for byte in range(256))
_RUN = b"0" * 19  # From here on a negative integer may not fit, from 20 any.
_BEFORE_A_NUMBER = b":,[ \t\r\n"


def _past_64_bits(data: bytes | bytearray) -> bool:
    """Whether an integer in the text may be too large for ``orjson``.

    Digits inside a string, as in a hexadecimal id, follow a letter or a quote.
    """
    digits = data.translate(_DIGITS)
    at = digits.find(_RUN)
    while at >= 0:
        negative = data[at - 1:at] == b"-"
        start = at - negative
        if (negative or digits[at + 19:at + 20] == b"0") and (start == 0 or data[start - 1] in _BEFORE_A_NUMBER):
            return True
        at = digits.find(_RUN, at + 19)
    return False


def loads(raw: bytes | bytearray | memoryview | str, *, errors: str = "surrogatepass") -> Any:
    """The value of a JSON text."""
    if isinstance(raw, memoryview):
        raw = bytes(raw)
    try:
        data = raw.encode("utf-8") if isinstance(raw, str) else raw
        if not _past_64_bits(data):
            return orjson.loads(data)
    except ValueError:
        pass
    if errors != "surrogatepass" and not isinstance(raw, str):
        raw = raw.decode("utf-8", errors)
    try:
        return json.loads(raw)
    except RecursionError as too_deep:  # Callers skip a damaged line or frame by its ValueError.
        raise ValueError("a JSON text nested too deep") from too_deep


def members(raw: bytes | str) -> Iterator[tuple[str, Any]]:
    """The members of the object a JSON text holds, one after another.

    Each is read when it is asked for, so the whole object is never in memory.
    What is wrong with the text raises ``ValueError`` where it is met: a reader
    keeps nothing before it has read the last member.
    """
    text = raw if isinstance(raw, str) else raw.decode(json.detect_encoding(raw), "surrogatepass")
    del raw
    read = json.JSONDecoder().raw_decode

    def past(marks: str, at: int) -> tuple[str, int]:
        at = WHITESPACE.match(text, at).end()
        if at == len(text) or text[at] not in marks:
            raise json.JSONDecodeError(f"Expecting one of {marks}", text, at)
        return text[at], WHITESPACE.match(text, at + 1).end()

    mark, at = past("{", 0)
    if text[at:at + 1] == "}":
        mark, at = past("}", at)
    while mark != "}":
        if text[at:at + 1] != '"':
            raise json.JSONDecodeError("Expecting a key", text, at)
        key, at = read(text, at)
        at = past(":", at)[1]
        try:
            value, at = read(text, at)
        except RecursionError as too_deep:
            raise ValueError("a JSON text nested too deep") from too_deep
        yield key, value
        mark, at = past(",}", at)
    if at != len(text):
        raise json.JSONDecodeError("Extra data", text, at)


def _content(value: Any) -> Any:
    """What stands for a value ``orjson`` has no form for."""
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, str):
        return str.__str__(value)
    if isinstance(value, dict):
        return dict(value.items())
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    return str(value)


def _key(key: Any) -> str:
    if isinstance(key, enum.Enum):
        key = key.value
    if key is None or isinstance(key, (bool, int)):
        return json.dumps(key)
    if isinstance(key, float):
        return orjson.dumps(float(key)).decode()
    if isinstance(key, (datetime.date, datetime.time)):
        return key.isoformat()
    return str.__str__(key) if isinstance(key, str) else str(key)


def _tree(value: Any) -> Any:
    """``value`` made of the types JSON has, for what the standard module refuses."""
    while not (value is None or type(value) in (str, bool, int, float, dict, list, tuple)):
        value = _content(value)
    if type(value) is float:
        return value if value - value == 0 else None
    if type(value) is dict:
        return {_key(key): _tree(item) for key, item in value.items()}
    if type(value) in (list, tuple):
        return [_tree(item) for item in value]
    return value


def _standard(value: Any, sort_keys: bool) -> bytes:
    """The same text from the standard module: slower, but it knows every integer and half a pair."""
    try:
        # Sorted before they are text, 10 would come after 9.
        if sort_keys:
            value = _tree(value)
        text = json.dumps(value, ensure_ascii=False, allow_nan=False, default=_content,
                          separators=(",", ":"), sort_keys=sort_keys)
    except (TypeError, ValueError) as refused:  # NaN, or a key that is no string
        try:
            text = json.dumps(_tree(value), ensure_ascii=False, separators=(",", ":"), sort_keys=sort_keys)
        except RecursionError:
            raise refused from None  # The value contains itself.
    except RecursionError as too_deep:
        raise ValueError("a value that contains itself or is nested too deep") from too_deep
    # Only a string can hold half a pair, where this is its JSON escape.
    return text.encode("utf-8", "backslashreplace")


def dumps(value: Any, *, sort_keys: bool = False) -> bytes:
    """The JSON text of ``value``, in UTF-8."""
    for options in (_OPTIONS, _ANY_KEY):
        try:
            return orjson.dumps(value, default=_content, option=options | orjson.OPT_SORT_KEYS if sort_keys else options)
        except (TypeError, ValueError):
            continue
    return _standard(value, sort_keys)


def dumps_text(value: Any) -> str:
    """The JSON text of ``value``."""
    return dumps(value).decode("utf-8")


__all__ = ["dumps", "dumps_text", "loads", "members"]
