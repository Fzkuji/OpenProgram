"""How a value becomes a cell and comes back."""
from __future__ import annotations

import math
import random
from types import SimpleNamespace

import pytest

from openprogram.host._platform import json_codec
from openprogram.state.store.record.packing import brief_of, dumps, loads, pack, plain, unpack, whole_pairs


@pytest.fixture(params=["orjson", "standard library"], autouse=True)
def json_library(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """A value ``orjson`` refuses is left to the standard library, and both have to give the same."""
    if request.param == "standard library":
        def refuse(*_arguments: object, **_options: object) -> None:
            raise ValueError("refused")

        monkeypatch.setattr(json_codec, "orjson", SimpleNamespace(dumps=refuse, loads=refuse))


@pytest.mark.parametrize("text", [
    "", "short", "a\0b", "half \ud83d", "\udc00", "\ud83d\ude00".encode("utf-16", "surrogatepass").decode("utf-16"),
    "long " * 500, "long half \ud83d" * 200, "\0" * 5000,
])
def test_a_text_comes_back_as_it_was(text: str) -> None:
    assert unpack(pack(text)) == text


@pytest.mark.parametrize("value", [
    2**70, -(2**63) - 1, 2**64 - 1, 1234567890123456789012, {"x": "\ud83d"}, {"a": "\0", "b": [None, True, 1.5]},
    {"text": "1234567890123456789"}, [], "", 1e300,
])
def test_a_json_value_comes_back_as_it_was(value: object) -> None:
    back = loads(unpack(pack(dumps(value))))
    assert back == value and type(back) is type(value)


def test_what_json_has_no_form_for() -> None:
    assert loads(dumps({"x": math.nan, "y": [math.inf]})) == {"x": None, "y": [None]}
    assert loads(dumps({1: "a"})) == {"1": "a"}
    assert "Exception" in loads(dumps({"error": type(Exception())}))["error"]


def test_only_a_text_that_gets_shorter_is_packed() -> None:
    assert isinstance(pack("x" * 511), str)
    assert isinstance(pack("x" * 512), bytes)
    # Random characters: packing saves less than a tenth.
    chance = random.Random(1)
    noise = "".join(chr(chance.randrange(128)) for _ in range(600))
    assert isinstance(pack(noise), str)
    # Half a surrogate pair cannot be a TEXT cell, however short.
    assert isinstance(pack("\ud83d"), bytes)


def test_two_halves_of_a_pair_become_one_character() -> None:
    assert whole_pairs("a\ud83d" + "\ude00b") == "a\U0001F600b"
    assert whole_pairs("a\ud83d") == "a\ud83d"


def test_the_line_of_a_closed_card() -> None:
    assert brief_of({"description": "x", "command": "ls -l"}) == "ls -l"
    assert brief_of({"n": 1}) == '{"n":1}'
    assert len(brief_of("x" * 1000)) == 160
    assert brief_of({"path": "a\ud83d"}) == plain("a\ud83d") == "a\ufffd"
