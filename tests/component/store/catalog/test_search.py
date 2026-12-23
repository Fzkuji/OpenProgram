"""The search over all conversations: what it finds, in which order, and what it reads for that."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import pytest

from openprogram.state.store.catalog import Search
from openprogram.state.store.catalog import search as search_module
from openprogram.state.store.record import OUTPUT, SEEN_OUTPUT, Busy, Record, copy, open_record, put_in_place, remove, restore
from openprogram.state.store.record.nodes import NewPart
from tests.support.conversation_catalog import conversation, ids, index
from tests.support.conversation_record import build, call, reply, result, summary, user


def _found(search: Search, query: str, **asked: Any) -> list[str]:
    return ids(search.find(query, **asked).hits)


# -- what is found -------------------------------------------------------------


def test_words_beginnings_and_pieces_in_messages_and_calls(root: Path, search: Search) -> None:
    record = conversation(root, "c", "正宗麻婆豆腐需要郫县豆瓣酱 doubanjiang 和花椒")
    node = reply(record, "a")
    result(record, call(record, node, "k", {"command": "grep -rn Zirconium src", "quiet": True}),
           "src/テスト.py: 한국어 textual\nsecond line")
    with record.write() as w:
        w.part(node, "thinking", "hidden thoughts")
        w.part(node, "text", "对，麻香扑鼻 `foo_bar()` It's ready")
        w.set(node, status="done")
    assert search.update(record) and not search.update(record)
    for query, expected in {
            "麻婆": ["u1"], "麻": ["a", "u1"], "豆瓣酱": ["u1"], "douban": ["u1"], "banji": ["u1"], r"douban.{5}": ["u1"],
            "zirconium": ["k"], "irconi": ["k"], "grep -rn zirc": ["k"], "rn grep": [], "スト": ["k"], "ト": ["k"], "한국": ["k"],
            "textual second": ["k"], r"textual\ssecond": ["k"], "foo_bar()": ["a"], "bar(": ["a"], "it's": ["a"], "`": ["a"],
            "ready|zircon.*": ["k", "a"], r"\(\)": ["a"], "command": [], "thoughts": [], "nothing": [], "  ": [],
            "酱 dou": ["u1"], "麻香 扑": []}.items():
        found = search.find(query)
        assert (ids(found.hits), found.complete) == (expected, True), query


def test_a_hit_says_where(root: Path, search: Search) -> None:
    text = "x" * 5000 + " needle " + "y" * 5000
    record = conversation(root, "Chat/1", text)
    search.update(record)
    hit = search.find("NEEDLE").hits[0]
    assert (hit.conversation, hit.id, hit.role, hit.created) == ("Chat/1", "u1", "user", record.node("u1").created)
    assert hit.text[hit.start:hit.end] == "needle" and len(hit.text) <= 1100 and hit.text in text
    assert search.find("x{4999}.*").hits[0].end <= len(text)


def test_a_result_that_is_more_than_text(root: Path, search: Search) -> None:
    record = conversation(root, "c")
    node = reply(record, "a")
    number = call(record, node, "k", {"text": "a\nbanana", "more": ["cherry", {"deep": "date"}]})
    result(record, number, {"stdout": "one\ntwo", "code": 7})
    search.update(record)
    for query in ("banana", "cherry", "date", "two", "stdout: one", '"code": 7', "code: 7"):
        assert _found(search, query) == ["k"], query


def test_what_the_model_saw_is_searched_too(root: Path, search: Search) -> None:
    record = conversation(root, "c")
    number = call(record, reply(record, "a"), "k", "in")
    search.update(record)
    assert _found(search, "in") == []       # a call is indexed when it is over
    result(record, number, "whole result")
    search.update(record)
    assert _found(search, "whole") == ["k"]
    with record.write() as w:
        w.body(number, SEEN_OUTPUT, "screened result")
        w.set(number, attrs={"screened": True})
    search.update(record)
    assert _found(search, "screened") == _found(search, "whole") == ["k"]
    assert len(index(search)[0]) == 2       # the row of the call was replaced


def test_a_pattern_may_span_the_parts_of_a_message(root: Path, search: Search) -> None:
    record = conversation(root, "c")
    node = reply(record, "a")
    with record.write() as w:
        for text in ("first alpha", "then omega"):
            w.part(node, "text", text)
        w.body(node, OUTPUT, "a text that is not the sum of its parts")
    search.update(record)
    assert _found(search, r"alpha\s+then") == ["a"] and _found(search, "alpha(.|\n)*omega") == ["a"]
    assert _found(search, "the sum") == []      # the reply is not over
    with record.write() as w:
        w.set(node, status="done")
    search.update(record)
    assert _found(search, "the sum") == ["a"]


def test_newest_first_in_pages_and_by_conversation(root: Path, search: Search) -> None:
    clock = 0
    for name in ("one", "two", "three"):
        record = open_record(name, create=True, root=root)
        for i in range(30):
            clock += 1
            with record.write(False) as w:
                w.part(w.node(f"{name}{i}", "user", created=clock), "text", f"needle {name} {i}")
        if name != "two":
            clock += 1
            with record.write(False) as w:
                number = w.node(f"{name}k", "code", created=clock)
                w.body(number, OUTPUT, "needle and thread")
        search.update(record)
    everything = _found(search, "needle", limit=None)
    assert len(everything) == 92 and everything[:2] == ["threek", "three29"] and everything[-1] == "one0"
    paged = [id for offset in range(0, 100, 7) for id in _found(search, "needle", limit=7, offset=offset)]
    assert paged == everything
    assert _found(search, "needle", offset=200) == []       # and not what holds it as a piece of a word
    assert ids(search.find_conversations("needle").hits) == ["three29", "two29", "one29"]
    assert ids(search.find_conversations("needle", limit=1, offset=1).hits) == ["two29"]
    assert ids(search.find_conversations("thread").hits) == ["threek", "onek"]
    assert _found(search, "needle", conversation="two", limit=2) == ["two29", "two28"]
    assert _found(search, "needle", accept=lambda id: id == "one", limit=2) == ["onek", "one29"]
    assert ids(search.find_conversations("needle", accept=lambda id: id != "three").hits) == ["two29", "one29"]
    assert search.find("needle", limit=0).hits == []


# -- what is not shown ---------------------------------------------------------


def test_the_record_decides_whether_a_candidate_is_shown(root: Path, search: Search) -> None:
    record = conversation(root, "c", "needle first")
    user(record, "u2", "needle second")
    search.update(record)
    with record.write() as w:
        w.set(w.find("u2"), hidden=True)
    assert _found(search, "needle") == ["u1"]       # the index does not know of it yet
    with record.write() as w:
        w.set(w.find("u2"), hidden=False)
    assert _found(search, "needle") == ["u2", "u1"]
    remove(record)
    assert _found(search, "needle") == []
    restore(record)
    assert _found(search, "needle") == ["u2", "u1"]


def test_notes_of_the_runtime_and_automatic_runs_are_left_out(root: Path, search: Search) -> None:
    record = conversation(root, "c", "needle typed")
    with record.write() as w:
        def node(id: str, role: str, before: int | None = None, **more: Any) -> int:
            number = w.node(id, role, predecessor=before, **more)
            w.part(number, "text", f"needle {id}") if role != "code" else w.body(number, OUTPUT, f"needle {id}")
            return number
        typed = w.find("u1")
        node("note", "user", typed, attrs={"display": "runtime"})
        node("root", "llm", typed, attrs={"display": "root"})
        node("structure", "llm", typed, attrs={"structural": True})
        node("context", "llm", typed, name="context/block")
        for id, attrs in {"scheduled": {"source": "scheduler"}, "checkin": {"speaker_id": "runtime/always_on"}}.items():
            prompt = node(id, "user", typed, attrs={**attrs, "speaker_kind": "runtime"})
            answer = node(f"{id}.answer", "llm", prompt)
            node(f"{id}.call", "code", caller=answer)
        answered = node("answered", "user", answer)
        node("after", "llm", answered)
    first = summary(record, "s", typed, typed, "needle summary")
    assert first and search.update(record)
    assert set(_found(search, "needle")) == {"u1", "answered", "after", "s"}
    assert not {place[1] for place in index(search)[0]} & {record.node("scheduled").n, record.node("checkin.call").n}


def test_a_merged_branch_is_left_out(root: Path, search: Search) -> None:
    record = conversation(root, "c", "needle shared")
    with record.write() as w:
        w.advance("side", w.head("main"))
    user(record, "side1", "needle side", branch="side")
    user(record, "main1", "needle main")
    search.update(record)
    assert set(_found(search, "needle")) == {"u1", "side1", "main1"}
    with record.write() as w:
        w.change("branch", "side", lambda facts: {**facts, "merged_into": "main"})
    assert set(_found(search, "needle")) == {"u1", "main1"}
    with record.write() as w:
        w.put("field", "branch", "side")        # the owner looks at it again
    assert set(_found(search, "needle")) == {"u1", "side1", "main1"}


# -- keeping it ----------------------------------------------------------------


def test_text_that_arrives_is_indexed_part_by_part(root: Path, search: Search) -> None:
    record = conversation(root, "c")
    node = reply(record, "a")
    with record.write() as w:
        w.part(node, "text", "alpha")
        idx = w.open_part(node, "text")
        w.add_text(node, idx, "bravo", 0)
    search.update(record)
    assert _found(search, "alpha") == ["a"] and _found(search, "bravo") == []
    with record.write() as w:
        w.close_part(node, idx)
        w.part(node, "text", "charlie")
    search.update(record)
    assert _found(search, "bravo") == _found(search, "charlie") == ["a"]
    assert [place[2] for place in index(search)[0] if place[1] == node] == [0, 1, 2]


def test_a_conversation_is_indexed_in_pages(
        root: Path, search: Search, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    record = open_record("c", create=True, root=root)
    build(record, 1, calls=100)
    whole = Search(tmp_path / "other" / "conversations")
    whole.update(record)
    monkeypatch.setattr(search_module, "_NODES", 7)
    search.update(record)
    assert index(search) == index(whole)
    monkeypatch.setattr(search_module, "_NODES", 500)
    monkeypatch.setattr(search_module, "_CHARACTERS", 20_000)
    search.forget("c")
    # It ends in the middle and goes on where it stopped.
    pages = []
    real = search._write_page

    def dies(*arguments: Any, **named: Any) -> bool:
        if len(pages) == 3:
            raise KeyboardInterrupt
        pages.append(1)
        return real(*arguments, **named)
    monkeypatch.setattr(search, "_write_page", dies)
    with pytest.raises(KeyboardInterrupt):
        search.update(record)
    monkeypatch.setattr(search, "_write_page", real)
    assert search.unindexed(["c", "d"]) == ["c", "d"] and search.due({"c": record.changes(0).stamp}) == ["c"]
    search.update(record)
    assert index(search) == index(whole)
    assert search.unindexed(["c"]) == [] and search.due({"c": record.changes(0).stamp}) == []
    whole.close()


def test_a_word_nobody_wrote_is_not_looked_for_by_reading(
        root: Path, search: Search, monkeypatch: pytest.MonkeyPatch) -> None:
    search.update(conversation(root, "c", "needle"))
    monkeypatch.setattr(search_module, "visit", lambda *_: pytest.fail("a record was opened"))
    for query in ("quartz", "quartz here", "数据", "quar.*tz", "(quartz|marble)"):
        assert search.find(query) == ([], True)


def test_a_word_is_found_by_the_index_alone(root: Path, search: Search, monkeypatch: pytest.MonkeyPatch) -> None:
    search.update(conversation(root, "c", "needle"))
    asked: list[str] = []
    ask = search._ask
    monkeypatch.setattr(search, "_ask", lambda statement, *rest: (asked.append(statement), ask(statement, *rest))[1])
    assert _found(search, "needle")
    texts = [statement for statement in asked if " MATCH " not in statement]
    assert len(asked) > len(texts) and texts == ["SELECT number, id FROM conversation"]


def test_an_index_that_is_locked_is_kept(root: Path, search: Search) -> None:
    """A lock is not damage: the file stays, and answers what it held."""
    record = conversation(root, "c", "needle")
    search.update(record)
    before = os.stat(search.path).st_ino
    other = Search(root)
    with other.write(durable=False):
        record_of_more = conversation(root, "d", "needle too")
        with pytest.raises(Busy):
            search.update(record_of_more, wait=0.05)
        assert ids(search.find("needle").hits)
    search.update(record_of_more)
    assert os.stat(search.path).st_ino == before and len(_found(search, "needle")) == 2
    other.close()


def test_two_that_index_the_same_write_it_once(root: Path, search: Search) -> None:
    record = conversation(root, "c", "needle")
    other = Search(root)
    known, page = record.visit(lambda db: search._page(record, db))
    assert other.update(record) and page is not None
    assert search.note(lambda w: search._write_page(w, record, known, page)) is False
    assert not search.update(record)
    assert len(index(search)[0]) == 1
    other.close()


def test_a_deleted_conversation_does_not_come_back(root: Path, search: Search) -> None:
    from openprogram.state.store.record.removal import delete
    record = conversation(root, "c", "needle")
    known, page = record.visit(lambda db: search._page(record, db))
    delete(record)
    search.forget("c")
    assert page is not None and search.note(lambda w: search._write_page(w, record, known, page)) is True
    assert index(search)[0] == [] and search.update(record)
    assert search.due({}) == [] and search.unindexed(["c"]) == ["c"]


def test_a_record_that_went_back_is_indexed_anew(root: Path, search: Search, tmp_path: Path) -> None:
    record = conversation(root, "c", "needle kept")
    copy(record, tmp_path / "backup.sqlite")
    user(record, "u2", "needle lost")
    search.update(record)
    put_in_place(tmp_path / "backup.sqlite", record.path)
    search.update(record)
    assert _found(search, "lost") == [] and _found(search, "kept") == ["u1"]
    assert "lost" not in {word for word, *_rest in index(search)[1]} or search.clean()
    copy(record, tmp_path / "backup.sqlite")
    user(record, "u2", "needle two")
    search.update(record)
    put_in_place(tmp_path / "backup.sqlite", record.path)
    user(record, "other", "needle other")       # with the number the lost one had, and a later stamp
    search.update(record)
    assert _found(search, "needle") == ["other", "u1"] and len(index(search)[0]) == 2


def test_a_rebuild_equals_what_was_kept(root: Path, search: Search) -> None:
    from openprogram.state.store.catalog import purge
    record = conversation(root, "c", "needle one")
    node = reply(record, "a")
    for i in range(5):
        with record.write() as w:
            w.part(node, "text", f"part {i}")
        result(record, call(record, node, f"k{i}", {"command": f"make {i}"}), f"out {i}")
        search.update(record)
    user(record, "u2", "to be purged")
    search.update(record)
    purge(record, ["u2", "k3"])
    kept = index(search)
    search.close()
    os.unlink(search.path)
    assert _found(search, "needle") == [] and search.unindexed(["c"]) == ["c"]
    assert search.update(record) and index(search) == kept


@pytest.mark.parametrize("later", [False, True], ids=["at once", "after another change"])
def test_what_an_import_corrects_is_indexed_anew(root: Path, search: Search, later: bool) -> None:
    record = conversation(root, "c")
    with record.write() as w:
        node = w.node("i", "llm", attrs={"source": "codex:1"})
        w.part(node, "text", "secretword before")
        w.part(node, "text", "second")
    search.update(record)
    with record.write() as w:
        w.correct(node, parts={0: NewPart("text", "clean after"), 1: None})
    if later:
        with record.write() as w:
            w.set(node, attrs={"model": "m"})
    search.update(record)
    assert _found(search, "secretword") == _found(search, "second") == [] and _found(search, "clean") == ["i"]


# -- limits --------------------------------------------------------------------


def test_a_search_ends_when_it_is_cancelled(root: Path, search: Search) -> None:
    record = conversation(root, "c", "needle")
    search.update(record)
    for query in ("needle", "eedl", "!!", "n.*e"):
        found = search.find(query, cancelled=lambda: True)
        assert found == ([], False), query
        assert not search.find_conversations(query, cancelled=lambda: True).complete
    assert _found(search, "needle") == ["u1"]       # the connection works on


def test_a_search_that_has_to_read_ends_in_time(root: Path, search: Search, monkeypatch: pytest.MonkeyPatch) -> None:
    record = open_record("c", create=True, root=root)
    build(record, 3, calls=200)
    search.update(record)
    monkeypatch.setattr(search_module, "LONGEST_SEARCH", 0.05)
    began = time.monotonic()
    found = search.find("if self the return")       # words of many results, which nowhere stand together
    assert not found.complete and time.monotonic() - began < 5


def test_a_damaged_or_missing_record_stops_no_search(root: Path, search: Search) -> None:
    import shutil
    for id in "abc":
        search.update(conversation(root, id, "needle"))
    Path(root / "a" / "record.sqlite").write_bytes(b"nothing" * 1000)
    shutil.rmtree(root / "b")
    found = search.find("needle")
    assert [hit.conversation for hit in found.hits] == ["c"] and found.complete


def test_many_words_hold_a_piece(root: Path, search: Search) -> None:
    record = conversation(root, "c", " ".join(f"a{i:05}middle{i}" for i in range(30_000)))
    search.update(record)
    for query in ("middle", "iddle29999", "iddle.*iddle777"):
        assert _found(search, query) == ["u1"], query
    assert _found(search, "|".join(f"iddle{i}x" for i in range(600)) + "|iddle77") == ["u1"]


def test_a_piece_that_too_many_words_hold(root: Path, search: Search, monkeypatch: pytest.MonkeyPatch) -> None:
    """Messages are then read. In calls it is found where a word begins with it, and the answer says that this is not all."""
    from openprogram.state.store.catalog import words as words_module
    for module in (search_module, words_module):
        monkeypatch.setattr(module, "MOST_WORDS", 5)
    record = conversation(root, "c", "the grid: 1 " + " ".join(f"grid{i}" for i in range(9)))
    node = reply(record, "a")
    for id, text in {"begins": "id: 22", "inside": "grid: 33", "many": " ".join(f"xid{i}" for i in range(9))}.items():
        result(record, call(record, node, id, {"command": "ls"}), text)
    search.update(record)
    found = search.find(r"id: \d+")
    assert sorted(ids(found.hits)) == ["begins", "u1"] and found.complete is False
    monkeypatch.undo()
    found = search.find(r"id: \d+")
    assert sorted(ids(found.hits)) == ["begins", "inside", "u1"] and found.complete is True


def test_an_older_sqlite_keeps_the_text_of_the_index(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Before 3.43 no row can be deleted from an index without its text, so it is stored there too."""
    monkeypatch.setattr(search_module, "_CONTENTLESS", False)
    monkeypatch.setattr(Search, "STEPS", (search_module._tables(),))
    search = Search(root)
    assert "contentless" not in search.ask(lambda db: db.execute("SELECT group_concat(sql) FROM sqlite_schema").fetchone()[0])
    record = conversation(root, "c", "needle one")
    result(record, call(record, reply(record, "a"), "k", {"command": "makefile"}), "output")
    user(record, "u2", "quartz two")
    search.update(record)
    assert _found(search, "eedle") == ["u1"] and _found(search, "makef") == ["k"]
    with record.write() as w:
        w.set(w.find("u2"), status="purged")
    search.update(record)
    assert _found(search, "quartz") == [] and search.clean()
    search.rest()
    assert b"quartz" not in Path(search.path).read_bytes()
