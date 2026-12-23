"""The new search finds what the search in ``session/reading/search_index.py`` finds, on the same conversations."""
from __future__ import annotations

import random
import re
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

import pytest

from openprogram.runtime.context.session_database import SessionDB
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
]
_QUERIES = [
    "麻婆", "麻", "豆瓣酱", "douban", "banji", "banjiang 和", "数据", "据库的版", "上安装", "macOS上", "openprogram？", "学習", "テスト", "ひらが", "な",
    "데이터", "이터베", "문장", "mixed 문", "straße", "STRASSE", "münch", "cafe", "café", "crème", "naïve", "aïv", "foo_bar", "bar(baz)", "o_b",
    "users\\name", "example.org", "a/b?c", "v1.2.3", "rc4+b", "🎉", "party", "𠮷", "𠮷野", "を食", "(c)", "[d]", "snake", "camelc", "elcas", "and kebab",
    "100%", "3,000", "€", "!!!", "—", "it's", "s `foo", "nothing like this", "ZZZ", "return", "self", "import os", "def ", "eturn", "mpor",
    "douban.*花", r"foo\w+", r"v\d\.\d", "(麻|豆)腐", "麻.{1,3}腐", r"\bcafé\b", "^!!!$", r"\d{3}%", "rc[0-9]", "(camel|kebab)", "数据|データ",
    "テ.ト", "[a-z]_[a-z]", "foo(?=_)", "eturn.*alue",
]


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
            # A stripped text without a zero byte: what the old store does to one is not the matter here.
            text = "\n".join(chance.sample(texts, chance.randint(1, 3))).replace("\0", "").strip() or "x"
            found.append(_Message(f"c{c}", f"c{c}.{i}", role, text, clock))
    return found


@pytest.fixture(scope="module")
def today(tmp_path_factory: pytest.TempPathFactory, messages: list[_Message]) -> SessionDB:
    db = SessionDB(tmp_path_factory.mktemp("today") / "sessions.sqlite")
    before: dict[str, str] = {}
    for message in messages:
        if message.conversation not in before:
            db.create_session(message.conversation, "main")
        db.append_message(message.conversation, {
            "id": message.id, "role": {"llm": "assistant", "code": "tool"}.get(message.role, "user"), "content": message.text,
            "timestamp": float(message.time), "predecessor": before.get(message.conversation)})
        before[message.conversation] = message.id
    return db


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


def test_it_finds_what_the_search_of_today_finds(
        messages: list[_Message], today: SessionDB, new: Search, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("openprogram.state.store.catalog.search.LONGEST_SEARCH", 60)
    monkeypatch.setattr("openprogram.state.store.session.reading.search_index._SCAN_SECONDS", 60)
    texts = {message.id: message for message in messages}
    lost, more = {}, 0
    for query in (*_QUERIES, *_pieces(messages)):
        old = [hit["id"] for hit in today.search_messages(query, limit=1000)]
        found = new.find(query, limit=None)
        assert found.complete
        hits = [hit.id for hit in found.hits]
        assert hits == sorted(hits, key=lambda id: -texts[id].time)
        phrase = parse(query).phrase
        # The old index drops accents, so `À` counts as a word that begins with `a` although the text then has
        # to hold an `a`. Such a hit is a piece of a word, which both show only when no word begins that way.
        if missing := {id for id in set(old) - set(hits) if phrase is None or phrase.search(texts[id].text)}:
            lost[query] = missing
        for id in set(hits) - set(old):
            # New are pieces of words in what a call returned, and in any text those a pattern matches: before, it
            # was content with words that begin that way. (Of a word with an accent, with those the accident gave it.)
            assert texts[id].role == "code" or phrase is None or not query.isascii(), (query, id)
            more += 1
        for hit in found.hits:
            assert hit.text[hit.start:hit.end].lower() in texts[hit.id].text.lower()
        old_sessions = [hit["session_id"] for hit in today.search_sessions(query)]
        by_conversation = new.find_conversations(query)
        assert set(old_sessions) <= {hit.conversation for hit in by_conversation.hits}, query
        if set(old) == set(hits):
            assert [hit["id"] for hit in today.search_sessions(query)] == [hit.id for hit in by_conversation.hits], query
    assert lost == {} and more > 0
