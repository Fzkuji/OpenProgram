"""How texts and queries are split into the words of the search index."""
from __future__ import annotations

import re

import pytest

from openprogram.state.store.catalog import words
from openprogram.state.store.catalog.words import All, Either, LONGEST_WORD, expression, parse, pieces, words_ran, words_said


def test_each_character_of_a_text_without_spaces_is_a_word() -> None:
    assert words_said("How 如何用 Straße_2 テスト。한국") == "how 如 何 用 straße 2 テ ス ト 한 국"
    assert words_ran("How 如何用 x") == "how 如何 何用 用 x"
    ascii = "What `foo_bar(1)` Does"
    assert words_said(ascii) is ascii       # SQLite splits it the same way


def test_a_word_is_the_same_word_wherever_a_pattern_that_ignores_case_says_so() -> None:
    """The record is compared with ``re.IGNORECASE``; what the index does not lead to is never compared."""
    letters = [letter for letter in map(chr, range(0x110000))
               if (letter.upper() != letter or letter.lower() != letter) and letter.isalnum()]
    everything = "".join(letters)
    unusual = [letter for letter in letters if len(letter.lower()) > 1 or words_said(f"é{letter}")[1:] != letter.lower()]
    assert {"İ", "ı", "ſ", "ς", "µ"} <= set(unusual)
    pairs = [(letter, other) for letter in {*unusual, *(letter.upper() for letter in unusual if len(letter.upper()) == 1)}
             for other in re.findall(re.escape(letter), everything, re.IGNORECASE)]
    assert len(pairs) > 60
    assert [pair for pair in pairs if words_said(f"é{pair[0]}") != words_said(f"é{pair[1]}")] == []
    assert words_said("İstanbul ΟΔΟΣ όδος") == "istanbul οδοσ όδοσ" and words_ran("İstanbul é") == "istanbul é"
    assert expression(parse("x"), "ΟΔΟΣ", pairs=False) == '"οδοσ"*'


def test_long_words_of_calls_are_cut() -> None:
    data = "A1" * 500
    assert words_ran(f"x {data} y") == f"x {data[:LONGEST_WORD]} y"
    assert words_ran(f"é {data}") == f"é {data[:LONGEST_WORD].lower()}"
    assert words_said(data) == data


@pytest.mark.parametrize(("pattern", "tree"), [
    ("zirc.*", "zirc"),
    (r"\d+", None),
    ("foo.*bar", All(("foo", "bar"))),
    ("foo(bar)baz", "foobarbaz"),
    ("(foo|bar)x", All((Either(("foo", "bar")), "x"))),
    ("foo|b.r|", None),
    ("ab?c", All(("a", "c"))),
    ("ab+c", All(("a", "b", "c"))),
    ("(?:ab){2,}c", All(("ab", "c"))),
    ("^foo$", "foo"),
    (r"foo\.bar", "foo.bar"),
    ("foo(?=bar)", All(("foo", "bar"))),
    ("foo(?!bar)", "foo"),
    ("[fb]oo", "oo"),
    ("a.bcd.ef.g.h.i.j.k", All(("bcd", "ef", "a", "g", "h", "i"))),
    ("(a|bcd)..ef", All(("ef", Either(("a", "bcd"))))),
    ("|".join("abcdefghij"[i % 10] * (i + 1) for i in range(101)), None),
])
def test_what_every_match_of_a_pattern_holds(pattern: str, tree: words.Tree) -> None:
    query = parse(pattern)
    assert query.pattern and query.tree == tree


def test_a_query_that_is_no_pattern_is_a_text() -> None:
    for text in ("foo(", "a[", "*x", "  a b "):
        query = parse(text)
        assert query.tree == text.strip() and query.matches.search(f"--{text.strip().upper()}--") and not query.pattern


def test_without_the_parser_of_python_a_pattern_is_looked_for_by_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(words, "parser", None)
    assert parse("zirc.*").tree is None and parse("zirc").tree == "zirc"


def test_the_words_of_a_text_one_after_the_other() -> None:
    for text, there, not_there in [
            ("0，请", ("a 0，请", "x-0请"), ("50，请", "0 a 请")),
            ("The disk", ("all the  DISKS", "the_disk"), ("bathe disk", "thedisk", "the big disk")),
            ("麻婆 dou", ("香麻婆dou", "麻-婆 (doubanjiang)"), ("麻 x 婆 dou",))]:
        phrase = parse(text).phrase
        assert phrase is not None and all(map(phrase.search, there)) and not any(map(phrase.search, not_there)), text
    assert parse("!!").phrase is None and parse("a.*b").phrase is None


def test_the_expression_for_a_text() -> None:
    plain = parse("x")
    for text, said, ran in [
            ("zirc", '"zirc"*', '("zirc"*)'),
            ("The Disk", '"the disk"*', '("the") AND ("disk"*)'),
            ("麻婆 dou", '"麻 婆 dou"*', '("麻婆") AND ("dou"*)'),
            ("麻婆豆", '"麻 婆 豆"*', '("麻婆") AND ("婆豆")'),
            ("麻", '"麻"*', '("麻"*)'),
            ("!!", None, None)]:
        assert expression(plain, text, pairs=False) == said
        assert expression(plain, text, pairs=True) == ran


def test_the_expression_for_a_piece_of_a_word() -> None:
    known = ["schema", "schemas", "chemab", "xchem", "table"]

    def lookup(piece: str) -> list[str]:
        return [word for word in known if piece in word]
    text = parse("chem")
    assert expression(text, "chema", pairs=False, lookup=lookup) == '("schema" OR "schemas" OR "chemab")'
    assert expression(text, "chem tab", pairs=False, lookup=lookup) == '("xchem") AND ("tab"*)'
    assert expression(text, "nothing", pairs=False, lookup=lookup) == ""
    assert pieces(parse("chem tab"), cut=False) == {"chem"}
    assert pieces(parse("chem.*(tab|le)"), cut=False) == {"chem", "tab", "le"}
