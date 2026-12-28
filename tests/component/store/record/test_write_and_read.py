"""What a record keeps, and what each read gives back."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from openprogram.host._platform.filesystem import remove_tree
from openprogram.state.store.record import (
    INPUT, OUTPUT, PRINTED, SEEN_INPUT, SEEN_OUTPUT, NeedsNewer, NewPart, Record, folder_name, open_record, purge)
from openprogram.state.store.record.files import LARGE
from openprogram.state.store.record.record import id_of
from tests.support.conversation_record import call, reply, result, summary, texts, user


def _long(seed: str) -> str:
    """A text that stays longer than ``LARGE`` when it is packed."""
    import random
    chance = random.Random(seed)
    return "".join(chr(chance.randrange(0x4E00, 0x9FFF)) for _ in range(LARGE))


# -- values --------------------------------------------------------------------


@pytest.mark.parametrize("value", [
    "text", "", "a\0b", "half \ud83d", {"x": "\ud83d"}, {"n": 2**70}, {"x": "a\0b"}, [1, None], None, 5,
    {"long": "z" * 100_000},
])
def test_a_body_reads_back_equal(record: Record, value: Any) -> None:
    number = call(record, reply(record, "a"), "c", {})
    with record.write() as w:
        w.body(number, OUTPUT, value)
    found = record.node("c")
    assert found is not None and found.output == value and type(found.output) is type(value)


def test_names_and_briefs_stay_readable_in_sql(record: Record) -> None:
    with record.write() as w:
        w.node("a", "code", name="t\ud83d", brief="x" * 300 + "\ud83d")
    found = record.node("a")
    assert found is not None
    assert found.name == "t\ufffd" and found.brief == "x" * 160


def test_a_large_value_is_a_file(record: Record) -> None:
    text = _long("a")
    packed = record.packed({"text": text})
    assert packed.form == "json-file"
    node = reply(record, "a")
    call(record, node, "c", packed)
    with record.write() as w:
        w.part(node, "text", text)
    found = record.node("c")
    assert found is not None and found.input == {"text": text}
    assert record.screen()[-1].text == text
    assert len(list(record.files.path("0" * 64).parent.glob("*.zst"))) == 2


@pytest.mark.parametrize("damaged", [False, True])
def test_a_lost_file_costs_only_its_text(record: Record, damaged: bool) -> None:
    user(record, "u", "before")
    with record.write() as w:
        w.part(w.node("a", "llm"), "text", _long("a"))
        w.advance("main", w.node("b", "llm", predecessor=w.find("a")))
    path, = record.files.path("0" * 64).parent.glob("*.zst")
    if damaged:
        path.write_bytes(path.read_bytes()[:-1000] + bytes(1000))
    else:
        path.unlink()
    assert texts(record) == [f"[missing: files/{path.name}]", ""]


def test_attrs_are_merged_by_key(record: Record) -> None:
    with record.write() as w:
        node = w.node("a", "llm", status="running", attrs={"usage": {"in": 1}, "model": "m", "long": "x" * 5000})
    with record.write() as w:
        w.set(node, attrs={"usage": {"out": 2}, "model": None, "n": 2**70})
    found = record.node("a")
    assert found is not None and found.attrs == {"usage": {"out": 2}, "long": "x" * 5000, "n": 2**70}


def test_a_status_that_is_over_sets_its_end(record: Record) -> None:
    node = reply(record, "a")
    assert [found.id for found in record.unfinished()] == ["a"]
    with record.write() as w:
        w.set(node, status="stopped")
    assert record.unfinished() == []
    with record.write() as w:
        w.set(node, status="running")
    assert [found.id for found in record.unfinished()] == ["a"]


# -- what is refused -----------------------------------------------------------


@pytest.mark.parametrize("statement", [
    "UPDATE node SET id='x'", "UPDATE node SET role='user'", "UPDATE node SET predecessor=5", "UPDATE node SET depth=9",
    "UPDATE part SET text='x'", "UPDATE body SET data='x'",
])
def test_what_happened_is_written_once(record: Record, statement: str) -> None:
    user(record, "u", "x")
    call(record, reply(record, "a"), "c", {"x": 1})
    with pytest.raises(sqlite3.IntegrityError, match="once"):
        with record.write() as w:
            w.sql(statement)


def test_wrong_writes_are_refused(record: Record) -> None:
    asked, answer = user(record, "u", "x"), reply(record, "a")
    number = call(record, answer, "c", {})
    note = summary(record, "s", asked, asked, "S")

    def refused(error: type[Exception], write: Any) -> None:
        with pytest.raises(error):
            with record.write() as w:
                write(w)
    refused(ValueError, lambda w: w.node("x", "robot"))
    refused(ValueError, lambda w: w.node("x", "user", status="finished"))
    refused(LookupError, lambda w: w.node("x", "user", predecessor=99))
    refused(LookupError, lambda w: w.node("x", "code", caller=99))
    refused(sqlite3.IntegrityError, lambda w: w.node("u", "user"))
    refused(LookupError, lambda w: w.part(99, "text", "x"))
    refused(LookupError, lambda w: w.body(99, INPUT, "x"))
    refused(LookupError, lambda w: w.set(99, status="done"))
    refused(ValueError, lambda w: w.part(answer, "call"))
    refused(ValueError, lambda w: w.part(answer, "text", "x", ref=number))
    refused(TypeError, lambda w: w.part(answer, "text", {"no": "text"}))
    refused(ValueError, lambda w: w.body(number, 16, "x"))
    refused(ValueError, lambda w: w.advance("main", note))
    refused(ValueError, lambda w: w.advance("main", number))
    refused(LookupError, lambda w: w.advance("main", 99))
    # A summary of messages that do not follow each other would cover something else than it says.
    refused(ValueError, lambda w: w.node("x", "llm", kind="summary", attrs={"first": answer, "last": asked}))
    refused(ValueError, lambda w: w.node("x", "llm", kind="summary"))


def test_the_head_moves_only_from_where_the_writer_saw_it(record: Record) -> None:
    first = user(record, "a", "1")
    with record.write() as w:
        mine = w.node("b", "llm", predecessor=first)
    other = user(record, "c", "2")
    with record.write() as w:
        assert w.advance("main", mine, expected=first) is False
        assert w.head("main") == other
        assert w.advance("main", mine, expected=other) is True
        assert w.advance("new", mine, expected=None) is True
        assert w.advance("new", mine, expected=None) is False


# -- streaming -----------------------------------------------------------------


def test_text_that_arrives_in_pieces(record: Record) -> None:
    node = reply(record, "a")
    with record.write() as w:
        idx = w.open_part(node, "text", attrs={"signature": "s"})
    stamp = record.changes(0).stamp
    for frame, piece in enumerate(["one ", "two \ud83d", "\ude00 three"]):
        with record.write(False) as w:
            w.add_text(node, idx, piece, frame)
    assert record.changes(stamp).nodes == []        # a piece is not a change
    part, = record.parts("a")
    assert (part.open, part.text, part.frame) == (True, "one two \U0001F600 three", 2)
    assert record.live("a", after=0) == {idx: ("two \U0001F600 three", 2)}
    with record.write(False) as w:
        w.close_part(node, idx, attrs={"cut": True})
    part, = record.parts("a")
    assert (part.open, part.text, part.attrs) == (False, "one two \U0001F600 three", {"signature": "s", "cut": True})
    assert record.live("a") == {}
    assert [found.id for found in record.changes(stamp).nodes] == ["a"]
    with pytest.raises(sqlite3.IntegrityError, match="once"):
        with record.write() as w:
            w.close_part(node, idx, "again")


def test_what_a_running_call_prints(record: Record) -> None:
    number = call(record, reply(record, "a"), "c", {"command": "make"})
    for frame in range(3):
        with record.write(False) as w:
            w.add_text(number, PRINTED, f"{frame}\n", frame)
    assert record.live("c") == {PRINTED: ("0\n1\n2\n", 2)}
    result(record, number, "0\n1\n2\ndone")
    assert record.live("c") == {}


def test_a_piece_that_comes_too_late_is_refused(record: Record) -> None:
    """It would belong to nothing: no read shows it, and a fork could not say what the call printed."""
    node = reply(record, "a")
    number = call(record, node, "c", {})
    with record.write() as w:
        idx = w.open_part(node, "text")
        w.close_part(node, idx, "whole")
    result(record, number, "done")
    for where, at in ((node, idx), (number, PRINTED)):
        with pytest.raises(ValueError, match="still written"):
            with record.write(False) as w:
                w.add_text(where, at, "late", 0)
    with pytest.raises(LookupError):
        with record.write(False) as w:
            w.add_text(99, 0, "nowhere", 0)
    assert record.live("a") == record.live("c") == {}


def test_what_is_printed_is_apart_from_the_parts(record: Record) -> None:
    """Any node may have parts and an output: neither takes the pieces of the other."""
    number = call(record, reply(record, "a"), "c", {})
    with record.write() as w:
        w.part(number, "x.note", "first")
        idx = w.open_part(number, "x.note")
        w.add_text(number, idx, "note", 0)
        w.add_text(number, PRINTED, "printed", 0)
    assert record.live("c") == {PRINTED: ("printed", 0), idx: ("note", 0)}
    result(record, number, "output")
    assert record.live("c") == {idx: ("note", 0)}
    assert [part.text for part in record.parts("c")] == ["first", "note"]


# -- the reads -----------------------------------------------------------------


def _turns(record: Record, turns: int, calls: int) -> None:
    for turn in range(turns):
        user(record, f"u{turn}", f"question {turn}")
        node = reply(record, f"a{turn}")
        for i in range(calls):
            result(record, call(record, node, f"c{turn}.{i}", {"command": f"ls {i}"}), f"out {i}")
        with record.write(False) as w:
            w.part(node, "text", f"answer {turn}")
            w.set(node, status="done")


def test_whole_nodes_together_match_individual_reads(record: Record) -> None:
    from openprogram.state.store.record import reading

    question = user(record, "u", "question")
    answer = reply(record, "a")
    tool = call(record, answer, "c", {"command": ["a", "b"]})
    with record.write(False) as w:
        w.file(question, b"x" * (LARGE + 1), name="large.txt", type="text/plain")
        w.body(tool, OUTPUT, {"raw": "tool response"})
        w.body(tool, SEEN_INPUT, {"command": ["a"]})
        w.body(tool, SEEN_OUTPUT, "short")
        w.set(tool, status="done")
        steer = w.node("s", "user", attrs={"during": "a"})
        w.part(steer, "text", "additional detail")
        w.part(answer, "steer", ref=steer)
        idx = w.open_part(answer, "text")
        w.add_text(answer, idx, "still writing", 0)
    numbers = [answer, question, tool, answer]
    first, message, called, last = record.read(
        lambda db: list(reading.contents(db, record.files, numbers, {answer, question})))
    assert first == last == ({}, record.parts("a", bodies=True))
    assert message == ({}, record.parts("u", bodies=True))
    assert called == (record.node("c").bodies, [])
    assert first[1][0].node.seen_output == "short"
    first[1][0].node.bodies[INPUT]["command"].append("local edit")
    assert last[1][0].node.bodies[INPUT] == called[0][INPUT] == {"command": ["a", "b"]}


def test_a_batch_can_refer_to_many_calls(record: Record) -> None:
    from openprogram.state.store.record import reading

    _turns(record, 1, 501)
    answer = record.node("a0").n
    contents, = record.read(lambda db: list(reading.contents(db, record.files, [answer], {answer})))
    assert contents == ({}, record.parts("a0", bodies=True))


def test_screens_join_without_a_gap(record: Record) -> None:
    _turns(record, 6, 9)
    seen: list[tuple[str, int]] = []
    before = None
    while screen := record.screen("main", 7, before):
        assert sum(max(1, len(message.parts)) for message in screen) <= 7
        seen = [(message.node.id, part.idx) for message in screen for part in message.parts] + seen
        before = screen[0].place
    assert seen == [(message.node.id, part.idx) for message in record.request() for part in message.parts]
    card = record.screen()[-1].parts[-2]
    assert card.node is not None
    assert card.node.brief == "ls 8" and card.node.bodies == {} and card.node.sizes == {INPUT: 18, OUTPUT: 5}


def test_a_message_without_parts_is_on_the_screen(record: Record) -> None:
    user(record, "u", "x")
    reply(record, "a")
    first, second = record.screen()
    assert second.parts == []
    assert [message.node.id for message in record.screen(before=second.place)] == ["u"]
    assert record.screen("no such branch") == []


def test_a_request_holds_what_the_model_read(record: Record) -> None:
    user(record, "u", "question")
    node = reply(record, "a")
    number = call(record, node, "c", {"key": "real"})
    with record.write() as w:
        w.body(number, OUTPUT, {"text": "real", "details": 1})
        w.body(number, SEEN_INPUT, {"key": "sent"})
        w.body(number, SEEN_OUTPUT, "screened")
        w.set(number, status="done")
    *_, message = record.request()
    called = message.parts[0].node
    assert called is not None
    assert called.bodies == {SEEN_INPUT: {"key": "sent"}, SEEN_OUTPUT: "screened"}
    assert (called.seen_input, message.parts[0].seen) == ({"key": "sent"}, "screened")
    opened = record.node("c")
    assert opened is not None and set(opened.bodies) == {INPUT, OUTPUT, SEEN_INPUT, SEEN_OUTPUT}


def test_a_round_that_was_asked_again_is_not_sent(record: Record) -> None:
    node = reply(record, "a")
    with record.write() as w:
        w.part(node, "text", "one")
        w.part(node, "round", attrs={"model": "m"})
        w.part(node, "text", "broken")
        w.part(node, "round", attrs={"failed": True})
        w.part(node, "text", "two")
        end = w.part(node, "round", attrs={"model": "m"})
        w.part(node, "text", "three")
    assert texts(record) == ["onetwothree"]
    assert [part.text for part in record.parts("a") if part.type == "text"] == ["one", "broken", "two", "three"]
    message, = record.request("main", until=end - 1)        # what the second round was asked with
    assert message.text == "one"


def test_what_the_user_said_before_a_failed_round_is_still_sent(record: Record) -> None:
    node = reply(record, "a")
    with record.write() as w:
        w.part(node, "text", "one")
        w.part(node, "round")
        said = w.node("u2", "user", attrs={"during": "a"})
        w.part(said, "text", "also this")
        w.part(node, "steer", ref=said)
        for text, attrs in (("broken", {"failed": True}), ("broken again", {"failed": True}), ("two", {})):
            w.part(node, "text", text)
            w.part(node, "round", attrs=attrs)
    message, = record.request()
    assert [(part.type, part.text) for part in message.parts if part.type != "round"] == [
        ("text", "one"), ("steer", "also this"), ("text", "two")]


def test_a_result_that_is_read_shortened(record: Record) -> None:
    node = reply(record, "a")
    first, second = (call(record, node, id, {}) for id in "bc")
    result(record, first, "long")
    result(record, second, "other")
    with record.write() as w:
        at = w.view(node, {first: ("cleared", "[cleared]")})
    with record.write() as w:
        w.view(node, {first: ("spilled", "[see file]"), second: ("full", None)})
        w.part(node, "round")

    def seen(**options: Any) -> list[Any]:
        return [part.seen for message in record.request(**options) for part in message.parts if part.type == "call"]
    assert seen() == ["[see file]", "other"]
    assert seen(until=at + 1) == ["[cleared]", "other"]
    assert seen(until=at) == ["long", "other"]
    # Views count from every earlier message of the chain.
    user(record, "u", "next")
    assert seen() == ["[see file]", "other"]


def test_a_message_that_arrives_during_a_turn(record: Record) -> None:
    user(record, "u", "start")
    node = reply(record, "a")
    with record.write() as w:
        steer = w.node("u2", "user", attrs={"during": "a"})
        w.part(steer, "text", "also do this")
        w.part(node, "steer", ref=steer)
    *_, message = record.request()
    assert [(part.type, part.text) for part in message.parts] == [("steer", "also do this")]
    assert record.screen()[-1].parts[0].text == "also do this"


def test_an_attached_file(record: Record, tmp_path: Path) -> None:
    (tmp_path / "picture.png").write_bytes(b"png")
    kept = record.keep(tmp_path / "picture.png", name="picture.png", type="image/png")
    with record.write() as w:
        node = w.node("u", "user")
        stored = w.file(node, kept)
        assert w.file(node, b"png", name="copy.png") == stored     # the same content once
        w.advance("main", node)
    assert record.files.read(stored) == b"png"
    part = record.screen()[-1].parts[0]
    assert part.file is not None
    assert (part.type, part.file.name, part.file.type, part.file.size) == ("file", "picture.png", "image/png", 3)
    assert [path.name for path in record.files.path(stored).parent.iterdir()] == [stored]


def test_changes_name_every_node_with_new_content(record: Record) -> None:
    user(record, "u", "x")
    node = reply(record, "a")
    number = call(record, node, "c", {})
    stamp = record.changes(0).stamp
    assert [found.id for found in record.changes(0).nodes] == ["u", "a", "c"]
    with record.write() as w:
        w.body(number, OUTPUT, "a body alone")
    changes = record.changes(stamp)
    assert [found.id for found in changes.nodes] == ["c"]
    with record.write() as w:
        w.put("field", "title", "T")
        w.put("field", "gone", None)
    assert [(item.key, item.value) for item in record.changes(changes.stamp).items] == [("gone", None), ("title", "T")]
    last = record.changes(changes.stamp).stamp
    assert record.changes(last) == ([], [], last)


def test_everything_in_the_order_it_was_written(record: Record) -> None:
    _turns(record, 3, 4)
    walked = list(record.walk())
    assert [message.node.n for message in walked] == [row.n for row in record.structure()]
    assert {message.node.id: message.node.output for message in walked}["c1.2"] == "out 2"
    assert [message.node.n for message in record.walk(after=10)] == list(range(11, len(walked) + 1))


# -- items ---------------------------------------------------------------------


def test_named_values(record: Record) -> None:
    with record.write() as w:
        w.put("field", "title", "one")
        assert w.change("x.counter", "n", lambda n: (n or 0) + 1) == 1
        assert w.change("x.counter", "n", lambda n: (n or 0) + 1) == 2
    assert record.item("x.counter", "n") == 2
    assert record.items("field") == {"id": "test", "title": "one"}
    with record.write() as w:
        w.put("field", "title", None)
    assert record.items("field") == {"id": "test"}


def test_an_operation_answers_a_repeated_request(record: Record) -> None:
    with record.write() as w:
        first = w.operation("key-1", "rewind", nodes=[1, 2], state="prepared", old_head=2)
    assert first.new
    with record.write() as w:
        again = w.operation("key-1", "rewind", nodes=[3])
        assert not again.new and again.nodes == [1, 2] and again.stamp == first.stamp
        w.settle("key-1", "done", moved=["main"])
    found = record.operation("key-1")
    assert found is not None
    assert (found.state, found.facts) == ("done", {"old_head": 2, "moved": ["main"]})
    assert record.operation("key-2") is None
    with pytest.raises(LookupError):
        with record.write() as w:
            w.settle("key-2", "done")


# -- summaries -----------------------------------------------------------------


def test_the_summary_that_reaches_furthest_applies(record: Record) -> None:
    u = [user(record, f"u{i}", str(i)) for i in range(12)]
    summary(record, "s1", u[1], u[3], "S1-3")
    summary(record, "s2", u[1], u[8], "S1-8")
    assert texts(record) == ["0", "S1-8", "9", "10", "11"]
    assert [node.id for node in record.chain(to_summary=False)] == [f"u{i}" for i in range(12)]

    with record.write() as w:       # a rewind into the range of the second one
        for node in u[7:]:
            w.set(node, hidden=True)
        w.advance("main", u[6])
    assert texts(record) == ["0", "S1-3", "4", "5", "6"]
    with record.write() as w:       # and its undoing
        for node in u[7:]:
            w.set(node, hidden=False)
        w.advance("main", u[11])
    assert texts(record) == ["0", "S1-8", "9", "10", "11"]

    with record.write() as w:       # another branch leaves between the two
        node = w.node("b", "user", predecessor=u[5])
        w.part(node, "text", "edit")
        w.advance("other", node)
    assert texts(record, "other") == ["0", "S1-3", "4", "5", "edit"]
    assert texts(record, "u2") == ["0", "1", "2"]


def test_deleting_the_last_message_a_summary_covers_keeps_it(record: Record) -> None:
    """In the first prototype the next request then held the whole history again."""
    u = [user(record, f"u{i}", str(i)) for i in range(6)]
    summary(record, "s", u[0], u[3], "S")
    with record.write() as w:
        w.set(u[3], hidden=True)
    assert texts(record) == ["S", "4", "5"]


def test_a_later_summary_of_the_same_messages_applies(record: Record) -> None:
    u = [user(record, f"u{i}", str(i)) for i in range(4)]
    summary(record, "s1", u[0], u[2], "first")
    summary(record, "s2", u[0], u[2], "second")
    assert texts(record) == ["second", "3"]


# -- imported turns ------------------------------------------------------------


def test_an_imported_turn_is_corrected_in_place(record: Record) -> None:
    with record.write() as w:
        node = w.node("a", "llm", attrs={"source": "agent"})
        w.part(node, "text", "secret-text")
        w.part(node, "text", "stays")
        number = w.node("c", "code", name="tool", caller=node, attrs={"source": "agent"})
        w.part(node, "call", ref=number)
        w.body(number, OUTPUT, "secret-output")
        w.advance("main", node)
    stamp = record.changes(0).stamp
    with record.write() as w:
        w.correct(node, parts={0: NewPart("text", "clean")})
        w.correct(number, name="bash", bodies={OUTPUT: "done", INPUT: {"command": "ls"}})
    assert [part.text for part in record.parts("a")] == ["clean", "stays", None]
    found = record.node("c")
    assert found is not None and (found.name, found.input, found.output) == ("bash", {"command": "ls"}, "done")
    assert [node.id for node in record.changes(stamp).nodes] == ["a", "c"]
    with record.write() as w:
        w.correct(number, bodies={INPUT: None})
        w.correct(node, parts={1: None})
    assert [part.idx for part in record.parts("a")] == [0, 2]


def test_a_correction_keeps_the_files_that_are_still_named(record: Record) -> None:
    from openprogram.state.store.record import clean
    text = _long("a")
    with record.write() as w:
        number = w.node("c", "code", attrs={"source": "agent"})
        w.body(number, INPUT, text)
        w.body(number, OUTPUT, text)
        attached = w.file(number, b"attached", name="a.txt")
    with record.write() as w:
        w.correct(number, bodies={OUTPUT: text})        # the source was read again and says the same
    assert clean(record)
    with record.write() as w:
        w.correct(number, bodies={OUTPUT: "short"})     # the input is the same text and stays
    assert clean(record)
    found = record.node("c")
    assert found is not None and found.input == text and found.output == "short"
    with record.write() as w:
        w.correct(number, bodies={INPUT: None}, parts={0: None})
    assert clean(record)
    assert not record.files.path(attached).exists()
    assert list(record.files.path(attached).parent.iterdir()) == []
    with pytest.raises(ValueError, match="attached"):
        with record.write() as w:
            w.correct(number, parts={0: NewPart("file", attrs={"file": attached})})


def test_a_reply_that_is_over_is_corrected_only_when_it_was_imported(record: Record) -> None:
    node = reply(record, "a")
    with record.write() as w:
        w.part(node, "text", "first")
        w.correct(node, parts={0: NewPart("text", "while it runs")})
        w.set(node, status="done")
    with pytest.raises(PermissionError):
        with record.write() as w:
            w.correct(node, parts={0: NewPart("text", "x")})
    assert [part.text for part in record.parts("a")] == ["while it runs"]
    with record.write() as w:       # what the session store may do for its callers
        w.correct(node, parts={0: NewPart("text", "x")}, revised=True)
    found = record.node("a")
    assert [part.text for part in record.parts("a")] == ["x"] and found is not None
    assert found.attrs["corrected"] == found.changed


# -- other versions ------------------------------------------------------------


def test_what_is_not_known_survives(record: Record) -> None:
    node = reply(record, "a")
    with record.write() as w:
        idx = w.part(node, "x.poll", "Which one?", attrs={"x.poll": {"options": [1, 2]}})
        w.set(node, attrs={"x.other": 1})
        w.put("x.poll", "votes", {"1": 3}, node=node)
    with record.write() as w:
        w.set(node, status="done", attrs={"usage": 1})
    part = record.parts("a")[idx]
    assert (part.type, part.text, part.attrs) == ("x.poll", "Which one?", {"x.poll": {"options": [1, 2]}})
    found = record.node("a")
    assert found is not None and found.attrs == {"x.other": 1, "usage": 1}
    assert record.item("x.poll", "votes") == {"1": 3}
    assert [part.type for part in list(record.request())[-1].parts] == ["x.poll"]


@pytest.mark.parametrize("needs", ["write", "read"])
def test_a_feature_of_a_later_version_stops_an_open_file(record: Record, needs: str) -> None:
    """Another program adds it while this one has the file open, so each transaction asks."""
    user(record, "u", "x")
    assert texts(record) == ["x"]
    other = Record(record.folder)
    with other.write() as w:
        w.put("format", "tides", {"needs": needs, "since": "9.1"})
    other.close()
    with pytest.raises(NeedsNewer, match=r"tides.*9\.1"):
        user(record, "v", "y")
    if needs == "write":
        assert texts(record) == ["x"]
    else:
        with pytest.raises(NeedsNewer):
            record.screen()
        with pytest.raises(NeedsNewer):
            Record(record.folder).visit(lambda db: None)


def test_a_program_does_not_lock_itself_out(record: Record) -> None:
    with pytest.raises(ValueError, match="FEATURES"):
        with record.write() as w:
            w.require("tides", "read", "9.1")


def test_a_column_of_a_later_version_does_not_disturb(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    """A later version adds columns; this one goes on writing, and the later one finds an older file."""
    user(record, "u", "x")
    folder = record.folder
    record.rest()

    class Later(Record):
        STEPS = (*Record.STEPS, "ALTER TABLE node ADD COLUMN mood TEXT; ALTER TABLE item ADD COLUMN mood TEXT")
    later = Later(folder)
    assert later.read(lambda db: db.execute("SELECT mood FROM node").fetchall()) == [(None,)]
    later.rest()
    user(record, "v", "y")
    assert texts(record) == ["x", "y"]
    with record._locked():
        assert record._writer().execute("PRAGMA user_version").fetchone()[0] == 2


# -- names ---------------------------------------------------------------------


def test_the_folder_of_an_id() -> None:
    assert folder_name("local_0a1b-c.d") == "local_0a1b-c.d"
    assert folder_name("telegram:42") == "telegram%3a42"
    ids = ["a", "A", "%41", "%2541", "..", ".", ".trash", ".deleted", "a.", "a%2e", "CON", "con", "con.txt", "nul", "a/b",
           "a\\b", "\u00e4", "a ", "\ud83d", "x" * 300, "x" * 299 + "y", "com1.a", "a:b", "a*b"]
    names = [folder_name(id) for id in ids]
    assert [id_of(name) for name in names if len(name) < 100] == [id for id in ids if len(id) < 100]
    # A shortened name ends with a digest, which may look like the bytes of a character.
    shortened = [folder_name(f"{i} " * 60) for i in range(50)]
    assert [id_of(name) for name in shortened] == shortened
    assert len({name.lower() for name in names}) == len(ids)
    for name in names:
        assert name == name.lower() and len(name) <= 100 and name[0] != "." and name[-1] not in ". "
        assert not set(name) & set('<>:"/\\|?*') and name.partition(".")[0] not in ("con", "nul", "com1")
    with pytest.raises(ValueError, match="id"):
        folder_name("")


def test_a_record_knows_its_id(root: Path) -> None:
    record = open_record("App:One", create=True, root=root)
    assert record.session_id == "App:One"
    assert Record(record.folder).session_id == "App:One"


def test_a_repeated_purge_of_nothing(record: Record) -> None:
    assert purge(record, ["nobody"]) is True


def test_the_sizes_of_calls_that_are_far_apart(record: Record) -> None:
    """Two replies are written at the same time, or a call calls others: the numbers of the calls have gaps."""
    first, second = reply(record, "a", branch="one"), reply(record, "b", branch="two")
    for i in range(12):
        result(record, call(record, first if i % 4 == 0 else second, f"c{i}", {}), "x" * i)
    sizes = [part.node.sizes[OUTPUT] for part in record.parts("a") if part.node is not None]
    assert sizes == [0, 4, 8]
    assert [part.node.sizes[OUTPUT] for part in record.parts("b") if part.node is not None] == [
        i for i in range(12) if i % 4]


def test_a_file_lies_past_the_260_characters_windows_allows(tmp_path: Path) -> None:
    folder = Path(str(tmp_path / "d").ljust(200, "d"))
    one, other = (Record(folder / name, create=True) for name in ("one", "two"))
    kept = one.keep(b"content", name="a.txt")
    with one.write() as w:
        w.file(w.node("u1", "user"), kept)
    assert len(str(one.files.path(kept.stored))) > 260 and one.files.read(kept.stored) == b"content"
    other.files.share(kept.stored, one.files)
    assert other.files.read(kept.stored) == b"content"
    assert one.files.discard(str(one.files.path(kept.stored))) and other.files.read(kept.stored) == b"content"
    for record in (one, other):
        record.close()
    remove_tree(folder)
