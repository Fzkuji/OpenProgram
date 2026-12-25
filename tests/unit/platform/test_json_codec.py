"""The one JSON module: ``orjson``'s speed with the values of the standard module."""
from __future__ import annotations

import collections
import dataclasses
import datetime
import enum
import json
import math
import os
import re
import time
from pathlib import Path
from types import SimpleNamespace

import orjson
import pytest

from openprogram.host._platform import json_codec
from openprogram.host._platform.json_codec import dumps, dumps_text, loads, members

ROOT = Path(__file__).resolve().parents[3]


class Plain(enum.Enum):
    RED = "red"


class Text(str, enum.Enum):
    RED = "red"


class Whole(enum.IntEnum):
    THREE = 3


class Word(str):
    pass


class Number(int):
    pass


class Share(float):
    pass


class Fields(dict):
    """A dict whose stored content is not what it hands on, as ``UnreadDict``."""

    def items(self):
        return [(key, "read") for key in self]


Point = collections.namedtuple("Point", "x y")


@dataclasses.dataclass
class Record:
    x: int = 1

    def __str__(self) -> str:
        return "a record"


MOMENT = datetime.datetime(2026, 1, 2, 3, 4, 5)
HALF = "\ud83d"


@pytest.fixture(params=["orjson", "standard module"])
def library(request, monkeypatch) -> None:
    """The rules hold whichever of the two does the work."""
    if request.param == "standard module":
        def refuse(value, **options):
            if options:
                raise TypeError("refused")
            return orjson.dumps(value)

        def unreadable(_data):
            raise ValueError("refused")
        monkeypatch.setattr(json_codec, "orjson", SimpleNamespace(
            dumps=refuse, loads=unreadable, OPT_SORT_KEYS=orjson.OPT_SORT_KEYS))


@pytest.mark.parametrize("value, text", [
    # Integers of any size, and floats without a number.
    (2**64 - 1, "18446744073709551615"), (2**70, str(2**70)), (-(2**63) - 1, str(-(2**63) - 1)),
    ({2**70: 1}, '{"%d":1}' % 2**70),
    (math.nan, "null"), ([math.inf, -math.inf], "[null,null]"), ({"a": {"b": math.nan}, "n": 2**70}, '{"a":{"b":null},"n":%d}' % 2**70),
    (-0.0, "-0.0"), (1e300, "1e+300"), (0.1, "0.1"),
    # Text: as it is, except half a surrogate pair.
    ("中\x7f\u2028/\0", '"中\x7f\u2028/\\u0000"'), (HALF, '"\\ud83d"'), ({HALF: "中" + HALF}, '{"\\ud83d":"中\\ud83d"}'),
    # Order of the keys, and keys that are no strings.
    ({"b": 1, "a": 2}, '{"b":1,"a":2}'),
    ({1: 1, 1.5: 2, True: 3, None: 4}, '{"1":3,"1.5":2,"null":4}'), ({math.nan: 1}, '{"null":1}'),
    ({Plain.RED: 1, Whole.THREE: 2}, '{"red":1,"3":2}'), ({(1, 2): 1, b"k": 2}, '{"(1, 2)":1,"b\'k\'":2}'),
    ({MOMENT: 1, MOMENT.date(): 2}, '{"2026-01-02T03:04:05":1,"2026-01-02":2}'),
    # Subclasses are their content.
    (Plain.RED, '"red"'), (Text.RED, '"red"'), (Whole.THREE, "3"), (Word("w"), '"w"'), (Number(3), "3"), (Share(1.5), "1.5"),
    (Point(1, 2), "[1,2]"), ((1, (2,)), "[1,[2]]"), (Fields(a=1), '{"a":"read"}'), ([Fields(a=1)], '[{"a":"read"}]'),
    (collections.OrderedDict(b=1, a=2), '{"b":1,"a":2}'),
    # Everything else is its ``str``.
    (b"ab", "\"b'ab'\""), (MOMENT, '"2026-01-02 03:04:05"'), (Record(), '"a record"'), ({3}, '"{3}"'), (Path("a"), '"a"'),
])
def test_what_is_written(library, value, text) -> None:
    if value == {math.nan: 1} and json_codec.orjson is not orjson:
        value = {math.nan: math.nan}  # The standard module is asked again only for what it refuses.
        text = '{"null":null}'
    assert dumps(value) == text.encode("utf-8")
    assert dumps_text(value) == text


def test_sorted_keys_are_in_the_order_of_their_text(library) -> None:
    value = {"é": 1, "a": {10: 1, 9: 2, "b": 3}, "Z": 1, "中": 1, "\U0001f600": 1, "\uffff": 1}
    assert list(loads(dumps(value, sort_keys=True))) == sorted(value)
    assert dumps({10: 1, 9: 2, "a": {"d": 1, "c": 2}}, sort_keys=True) == b'{"10":1,"9":2,"a":{"c":2,"d":1}}'


@pytest.mark.parametrize("text", [
    "0", "-0", "-0.0", "1e2", "18446744073709551615", "18446744073709551616", "-9223372036854775808", "-9223372036854775809",
    "1" * 400, '{"a": 123456789012345678901}', "[1,-123456789012345678901,2]", '{"a":\n\t123456789012345678901}',
    '["12345678901234567890123", ": 12345678901234567890123,", "a12345678901234567890123"]', "123456789012345678901.5",
    "0.1234567890123456789012", "1e400", "-1e400", "[NaN, Infinity, -Infinity]", '"\\ud83d"', '"\\ud83d\\ude00"', '{"a": 1, "b": 2, "a": 3}',
])
def test_what_is_read_is_what_the_standard_module_reads(library, text) -> None:
    expected = json.loads(text)
    for raw in (text, text.encode(), bytearray(text.encode()), memoryview(text.encode())):
        found = loads(raw)
        assert repr(found) == repr(expected)


@pytest.mark.parametrize("text", ["1797955091123456789", '{"id":"0123456789012345678901234567890a"}', '["f00000000000000000000000000"]'])
def test_ids_and_nanosecond_times_stay_on_the_fast_path(monkeypatch, text) -> None:
    """They are in every log, and only a number past 64 bits needs the standard module."""
    monkeypatch.setattr(json_codec.json, "loads", None)
    assert loads(text) == orjson.loads(text)


def test_bytes_that_are_not_utf8(library) -> None:
    raw = b'{"a":"\xff\xe4\xb8\xad"}'
    with pytest.raises(ValueError):
        loads(raw)
    assert loads(raw, errors="replace") == {"a": "\ufffd中"}
    # Half a pair as other programs write it, and the mark some editors put first.
    assert loads('"a\ud83d"'.encode("utf-8", "surrogatepass")) == "a\ud83d"
    assert loads(b"\xef\xbb\xbf[1]") == [1]


@pytest.mark.parametrize("raw", ["", "{", b"", "[1,]", '"\t"', "nan", b"\xff"])
def test_a_damaged_text_raises_value_error(library, raw) -> None:
    with pytest.raises(ValueError):
        loads(raw)


@pytest.mark.parametrize("text", [
    "{}", " { } ", '{"a": 1}', ' {"a" :1 ,\n"b":[{"c":"}"}], "a":123456789012345678901234, "\\u00e9": NaN}\n', '{"\\ud83d": "\U0001f600"}'])
def test_members_are_what_loads_gives(text) -> None:
    for raw in (text, text.encode(), b"\xef\xbb\xbf" + text.encode()):
        assert repr(dict(members(raw))) == repr(loads(raw))


def test_an_object_that_is_not_whole_raises_value_error() -> None:
    whole = '{"a":{"x":[1]},"b":"2"}'
    damaged = [whole[:end] for end in range(len(whole))]
    damaged += [whole + "x", "[]", '"a"', '{"a":1,}', "{,}", "{1:2}", '{"a" 1}', '{"a":1 "b":2}', '{"a":' + "[" * 200_000, b"\xff"]
    for raw in damaged:
        with pytest.raises(ValueError):
            dict(members(raw))
    assert next(members(whole[:-1])) == ("a", {"x": [1]})  # Each is read when it is asked for.


def test_a_value_that_contains_itself_is_refused(library) -> None:
    value: list = []
    value.append(value)
    fields = Fields(again=None)
    fields.items = lambda: [("again", fields)]
    for held in (value, {"n": 2**70, "again": value}, fields):
        for sort_keys in (False, True):
            with pytest.raises(ValueError):
                dumps(held, sort_keys=sort_keys)


def test_what_is_nested_too_deep_is_a_value_error_and_no_other(library) -> None:
    """Readers skip a line or a frame by its ``ValueError``; a ``RecursionError`` would end them."""
    with pytest.raises(ValueError):
        loads("[" * 200_000)
    with pytest.raises(ValueError):
        loads(b"[" * 200_000 + b"]" * 200_000, errors="replace")
    value: list = []
    for _ in range(100_000):
        value = [value]
    with pytest.raises(ValueError):
        dumps(value)


def test_a_value_that_must_not_be_written_is_never_written_as_text(library) -> None:
    from openprogram.state.store.session.unread import UNREAD, UnreadDict

    with pytest.raises(TypeError):
        dumps({"output": UNREAD})

    class Source:
        def value(self, name):
            return "from the log"

    held = UnreadDict({"id": "a", "output": UNREAD}, Source())
    assert dumps([held, {"node": held}]) == b'[{"id":"a","output":"from the log"},{"node":{"id":"a","output":"from the log"}}]'


def test_no_other_module_uses_orjson() -> None:
    """Each import used to have a fallback of its own, and the released App ran on those for months unnoticed."""
    importing = re.compile(r"^\s*(?:import|from)\s+orjson\b", re.M)
    found = [path.relative_to(ROOT).as_posix() for path in sorted((ROOT / "openprogram").rglob("*.py"))
             if importing.search(path.read_text(encoding="utf-8"))]
    assert found == ["openprogram/host/_platform/json_codec.py"]


def _conversation(megabytes: int) -> list[dict]:
    text = "Reading the file \"a/b.py\"\nreturn value  # 的结果\n" * 40
    return [{"id": f"{n:032x}", "role": "assistant", "ts": 1797955091.123 + n, "text": text, "n": [n, True, None]}
            for n in range(megabytes * 1_000_000 // len(text.encode()))]


def test_a_conversation_is_written_without_the_standard_module(monkeypatch) -> None:
    """What the speed rests on, as a count: ordinary data needs neither the fallback nor a call per value."""
    calls: list = []
    monkeypatch.setattr(json_codec, "_standard", lambda *a: calls.append(a))
    monkeypatch.setattr(json_codec, "_content", lambda *a: calls.append(a))
    value = _conversation(1)
    written = dumps(value)
    monkeypatch.setattr(json_codec.json, "loads", None)
    assert loads(written) == value and calls == []


def test_writing_a_conversation_takes_half_the_processor_time_of_the_standard_module_or_less() -> None:
    """A fifth where it was measured; the limit leaves room for a loaded computer."""
    value = _conversation(1)
    rounds = 25 if os.name == "nt" else 1   # Windows counts processor time in steps of 16 ms.

    def least(write) -> float:
        times = []
        for _ in range(7):
            began = time.thread_time()
            for _ in range(rounds):
                write(value)
            times.append(time.thread_time() - began)
        return min(times)

    assert least(dumps) < least(lambda v: json.dumps(v, ensure_ascii=False, separators=(",", ":")).encode()) / 2
