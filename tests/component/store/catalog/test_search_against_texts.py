"""The search finds what reading every text finds."""
from __future__ import annotations

import random
import re
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

import pytest

from openprogram.state.store.catalog import Search
from openprogram.state.store.catalog.words import parse
from openprogram.state.store.record import OUTPUT, close_all, open_record
from tests.support.conversation_record import corpus

_PHRASES = [
    "正宗麻婆豆腐需要郫县豆瓣酱 doubanjiang 和花椒", "对，麻香扑鼻还有麻辣烫不同的风味", "数据库的版本号是 3.50，请先升级再迁移",
    "如何在macOS上安装OpenProgram？", "機械学習のモデルをテストする", "カタカナとひらがなの混ざった文章です", "데이터베이스를 백업하는 방법",
    "한국어와 English mixed 문장", "Straße nach München, café crème", "naïve façade ÀÉÎ", "it's `foo_bar(baz)` → done!",
    "C:\\Users\\name\\file.txt", "https://example.org/a/b?c=d&e=f#g", "e.g. v1.2.3-rc4+build", "emoji 🎉 party", "𠮷野家で𩸽を食べる",
    "a|b (c) [d] {e} ^f$ *g* +h+ ?i?", "snake_case and camelCase and kebab-case", "100% of 3,000 €", "!!!", "…—…",
    '<recorded-demonstration id="0123456789ab" path="/api/v1/users"> --flag=1',
]
_QUERIES = [
    "麻婆", "麻", "豆瓣酱", "douban", "banji", "banjiang 和", "数据", "据库的版", "上安装", "macOS上", "openprogram？", "学習", "テスト", "ひらが", "な",
    "데이터", "이터베", "문장", "mixed 문", "straße", "STRASSE", "münch", "cafe", "café", "crème", "naïve", "aïv", "foo_bar", "bar(baz)", "o_b",
    "users\\name", "example.org", "a/b?c", "v1.2.3", "rc4+b", "🎉", "party", "𠮷", "𠮷野", "を食", "(c)", "[d]", "snake", "camelc", "elcas", "and kebab",
    "100%", "3,000", "€", "!!!", "—", "it's", "s `foo", "nothing like this", "ZZZ", "return", "self", "import os", "def ", "eturn", "mpor",
    "<recorded-demonstration id=", '<recorded-demonstration id="0123456789ab"', "/api/v1/users", "--flag", "--flag=", "foo_", "_bar", "bar(", "(c",
    "douban.*花", r"foo\w+", r"v\d\.\d", "(麻|豆)腐", "麻.{1,3}腐", r"\bcafé\b", "^!!!$", r"\d{3}%", "rc[0-9]", "(camel|kebab)", "数据|データ",
    "テ.ト", "[a-z]_[a-z]", "foo(?=_)", "eturn.*alue",
]


WORDS_ONLY = re.compile(r"[^\W_]+( [^\W_]+)*").fullmatch


class _Message(NamedTuple):
    conversation: str
    id: str
    role: str
    text: str
    time: int


@pytest.fixture(scope="module")
def messages() -> list[_Message]:
    chance = random.Random(11)
    source = corpus()
    found, clock = [], 0
    for c in range(6):
        for i in range(40):
            clock += 1
            role = "user" if i % 4 == 0 else "llm" if i % 4 == 3 else "code"
            at, length = chance.randrange(len(source) - 5000), chance.choice((40, 200, 1500))
            texts = [chance.choice(_PHRASES), source[at:at + length], chance.choice(_PHRASES)]
            text = "\n".join(chance.sample(texts, chance.randint(1, 3))).replace("\0", "").strip() or "x"
            found.append(_Message(f"c{c}", f"c{c}.{i}", role, text, clock))
    return found


@pytest.fixture(scope="module")
def new(tmp_path_factory: pytest.TempPathFactory, messages: list[_Message]) -> Iterator[Search]:
    root = tmp_path_factory.mktemp("new") / "conversations"
    search = Search(root)
    for message in messages:
        record = open_record(message.conversation, create=True, root=root)
        with record.write(False) as w:
            called = message.role == "code"
            node = w.node(message.id, message.role, created=message.time, predecessor=None if called else w.head("main"),
                          caller=w.head("main") if called else None)
            if called:
                w.body(node, OUTPUT, message.text)
            else:
                w.part(node, "text", message.text)
                w.advance("main", node)
    for id in sorted({message.conversation for message in messages}):
        search.update(open_record(id, root=root))
    yield search
    close_all()


def _pieces(messages: list[_Message]) -> list[str]:
    """Pieces of the texts themselves: whole words, beginnings, middles, and several words."""
    chance = random.Random(7)
    found = []
    while len(found) < 150:
        text = chance.choice(messages).text
        start = chance.randrange(len(text))
        piece = text[start:start + chance.choice((1, 2, 3, 5, 8, 20, 60))].strip()
        if piece and "\n" not in piece:
            found.append(re.escape(piece) if chance.random() < .3 else piece)
    return found


def test_it_finds_what_reading_every_text_finds(
        messages: list[_Message], new: Search, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("openprogram.state.store.catalog.search.LONGEST_SEARCH", 60)
    texts = {message.id: message for message in messages}
    asked = found_by_words = 0
    for query in (*_QUERIES, *_pieces(messages)):
        found = new.find(query, limit=None)
        assert found.complete
        hits = [hit.id for hit in found.hits]
        assert hits == sorted(hits, key=lambda id: -texts[id].time)
        for hit in found.hits:
            assert hit.text[hit.start:hit.end].lower() in texts[hit.id].text.lower()
        phrase = parse(query).phrase
        if phrase is not None:
            # A piece in the middle of a word is a hit only where no word begins that way, so the texts that
            # hold the phrase at all may be more than the hits; there is a hit whenever there is such a text.
            # Of a query with other signs those that hold it with its signs come alone.
            holding = {id for id, message in texts.items() if message.role != "code" and phrase.search(message.text)}
            begun = re.compile(rf"(?<!\w)(?:{phrase.pattern})", phrase.flags)
            missing = {id for id in holding if begun.search(texts[id].text)} - set(hits) if WORDS_ONLY(query) else set()
            assert not missing, (query, missing)
            assert bool(hits) or not holding, query
            asked, found_by_words = asked + 1, found_by_words + bool(hits)
        assert {texts[id].conversation for id in hits} == {
            hit.conversation for hit in new.find_conversations(query).hits}, query
    assert asked > 100 and found_by_words > 100


def test_words_are_found_whatever_stands_between_them(tmp_path: Path) -> None:
    root = tmp_path / "conversations"
    search = Search(root)
    texts = ["red green", "Red, \"green\"", "red\ngreen apples", "red and green", "redgreen", "green red"]
    record = open_record("c", create=True, root=root)
    with record.write(False) as w:
        for i, text in enumerate(texts):
            node = w.node(f"m{i}", "user", predecessor=w.head("main"), created=i)
            w.part(node, "text", text)
            w.advance("main", node)
    search.update(record)
    assert [hit.id for hit in search.find("red green").hits] == ["m2", "m1", "m0"]
    assert [hit.id for hit in search.find('red, "green"').hits] == ["m1"]
    close_all()


def test_a_space_beside_a_chinese_word_makes_no_difference(tmp_path: Path) -> None:
    root = tmp_path / "conversations"
    search = Search(root)
    record = open_record("c", create=True, root=root)
    with record.write(False) as w:
        for i, text in enumerate(["在macOS上安装", "macOS 上的 App", "macOS，然后上", "macOS 以上", "数据迁移", "数，据"]):
            node = w.node(f"m{i}", "user", predecessor=w.head("main"), created=i)
            w.part(node, "text", text)
            w.advance("main", node)
    search.update(record)
    for query in ("macOS上", "macos 上"):
        assert [hit.id for hit in search.find(query).hits] == ["m1", "m0"]
    assert [hit.id for hit in search.find("数据 迁移").hits] == []
    assert [hit.id for hit in search.find("数据").hits] == ["m4"]
    close_all()


def test_pieces_of_and_remove_are_batched(tmp_path: Path) -> None:
    root = tmp_path / "conversations"
    search = Search(root)
    record = open_record("bulk", create=True, root=root)
    total_nodes = 450
    with record.write(False) as w:
        for i in range(total_nodes):
            node = w.node(f"m{i}", "user", predecessor=w.head("main"), created=i)
            w.part(node, "text", f"hello word{i}")
            if i % 10 == 0:
                w.body(node, OUTPUT, f"output body {i}")
            w.advance("main", node)
    search.update(record)
    known = search.ask(lambda db: search._known(db, "bulk"))
    assert known is not None

    real_ask = search.ask
    seen_sql: list[str] = []

    def counting_ask(fn):
        def wrap(db):
            class _Proxy:
                def execute(self, sql, params=()):
                    seen_sql.append(sql)
                    return db.execute(sql, params)
            return fn(_Proxy())
        return real_ask(wrap)

    search.ask = counting_ask  # type: ignore[method-assign]
    have = search._pieces_of(known.number, list(range(1, total_nodes + 1)))
    search.ask = real_ask  # type: ignore[method-assign]
    # 450 nodes in chunks of 400 -> 2 chunks * 2 queries = 4 queries (not 900).
    assert len(seen_sql) == 4
    assert len(have) == total_nodes
    assert all(0 in parts for parts in have.values())
    assert sum(1 for parts in have.values() if any(p < 0 for p in parts)) == total_nodes // 10

    remove_sql: list[str] = []

    class _Tx:
        def __init__(self, real):
            self._real = real

        def sql(self, query, params=()):
            remove_sql.append(query)
            return self._real.sql(query, params)

    def remove_all(w):
        search._remove(_Tx(w), "conversation=?", (known.number,))

    search.note(remove_all, wait=5.0)
    deletes = [q for q in remove_sql if q.startswith("DELETE ")]
    # 495 rows deleted in chunks of 400 -> <= 5 DELETE statements (not 990).
    assert len(deletes) <= 5
    remaining = search.ask(lambda db: db.execute("SELECT count(*) FROM piece WHERE conversation=?", (known.number,)).fetchone()[0])
    assert remaining == 0
    close_all()
