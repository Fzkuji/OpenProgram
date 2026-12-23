"""A client that comes back says where it stands and gets what changed since."""
from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from openprogram.interfaces.server.transcript import publisher, reader, resume, turn_index
from openprogram.interfaces.server.ws_errors import OperationError
from tests.component.webui.transcript.test_open_reply import REPLY, Writer, _long_reply, _one_more_call
from tests.support.transcript.client import Client, read_now
from tests.support.transcript.live_server import live_chat
from tests.support.transcript.old_shapes import Rows


@pytest.fixture
def chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Every write of a test is younger than the overlap; without it the stamps alone decide.
    monkeypatch.setattr(resume, "OVERLAP_MS", 0)
    with live_chat(tmp_path) as live:
        live.rows = Rows(live)
        live.rows.turn("a")
        live.rows.finish()
        yield live


def _restart(chat) -> None:
    """What a new Worker does not have of the one before: views, numbers and what holders were sent."""
    chat.wait_published()
    publisher.release(chat._read_socket)
    turn_index.forget_views()


def _said(reply: dict) -> dict[str, str]:
    """For each row of an answer whether it came as ``same``, as what follows the ``kept`` part, or whole."""
    return {row["id"]: "same" if row.get("same") else "kept" if "kept" in row else "whole" for turn in reply["turns"] for row in turn["rows"]}


def _agrees(client: Client, chat) -> None:
    assert client.rows() == read_now(chat)[-len(client.rows()):]


def _size(reply: dict) -> int:
    return len(json.dumps(reply["turns"]))


@pytest.mark.parametrize("seed", range(6))
def test_who_comes_back_has_what_a_read_shows(chat, seed) -> None:
    rng = random.Random(seed)
    writer = Writer(chat, rng)
    chat.wait_published()
    client, is_away, forms = Client(chat), False, set()
    for step in range(60):
        rng.choices([writer.text, lambda: writer.text("thinking"), writer.call, writer.end_call, writer.field, writer.card],
                    weights=[8, 3, 4, 4, 1, 0.3 if step > 30 else 0])[0]()
        if is_away and rng.random() < 0.3:
            if rng.random() < 0.3:
                _restart(chat)
            forms |= set(_said(client.come_back()).values())
            is_away = False
            _agrees(client, chat)
        elif not is_away and rng.random() < 0.6:
            client.follow()
            _agrees(client, chat)
            is_away = rng.random() < 0.4
    writer.end()
    forms |= set(_said(client.come_back()).values()) if is_away else set()
    client.follow()
    _agrees(client, chat)
    assert client.reads == 1 and {"same", "kept"} <= forms


@pytest.mark.parametrize("calls", [10, 400])
def test_a_reply_that_went_on_comes_from_the_part_the_client_has(chat, calls) -> None:
    _long_reply(chat, calls)
    client = Client(chat)
    _one_more_call(chat, calls)
    client.follow()
    _one_more_call(chat, calls + 1)
    _restart(chat)
    reply = client.come_back()
    assert _said(reply)[REPLY] == "kept" and _size(reply) < 2_500
    assert client.reads == 1
    _agrees(client, chat)


def test_a_reply_a_restart_ended_comes_from_the_part_the_client_has(chat) -> None:
    writer = Writer(chat, random.Random(1))
    for _ in range(30):
        writer.call(), writer.end_call()
    client = Client(chat)
    writer.text()
    chat.sessions.update_node(chat.session_id, REPLY, status="interrupted")
    _restart(chat)
    reply = client.come_back()
    assert _said(reply) == {"b": "same", REPLY: "kept"}
    assert client.rows()[-1]["status"] == "interrupted"
    _agrees(client, chat)


def test_text_that_is_another_now_comes_whole(chat) -> None:
    writer = Writer(chat, random.Random(1))
    writer._add({"type": "text", "text": "The first attempt."}, {"type": "text", "text": "More."})
    client = Client(chat)
    writer._grow({"from": 0, "blocks": [{"type": "text", "text": "The second attempt."}, {"type": "text", "text": "More of it."}]})
    reply = client.come_back()
    assert _said(reply)[REPLY] == "whole"
    _agrees(client, chat)


def test_text_before_a_steer_the_reply_has_not_taken_is_not_left_out(chat) -> None:
    writer = Writer(chat, random.Random(1))
    writer.call()
    writer._add({"type": "text", "text": "One "})
    chat.rows.add("steer", "user", "also this", chain=False, predecessor="b", steering=True)
    chat.sessions.update_node(chat.session_id, REPLY, predecessor="steer")
    client = Client(chat)
    assert client.rows()[-1]["blocks"][-1]["type"] == "steering"
    writer._grow({"text": [1, "two"]})
    assert _said(client.come_back())[REPLY] == "kept"
    assert client.rows()[-1]["blocks"][1]["text"] == "One two"
    _agrees(client, chat)


def test_the_steps_of_a_function_run_before_the_last_turn_come(chat) -> None:
    chat.rows.add("run", "tool", "", function="program", status="running", caller="ROOT")
    chat.rows.finish()
    chat.rows.turn("b")
    chat.rows.finish()
    client = Client(chat)
    chat.rows.add("step", "tool", "out", chain=False, caller="run", function="step", predecessor="")
    chat.rows.add("said", "assistant", "words", chain=False, caller="step", predecessor="")
    reply = client.come_back()
    assert _said(reply) == {"run": "whole", "b": "same", "b_reply": "same"}
    _agrees(client, chat)


def test_new_turns_come_whole_and_the_held_ones_by_name(chat) -> None:
    for name in "bcd":
        chat.rows.turn(name, "long " * 2_000)
    chat.rows.finish()
    client = Client(chat)
    chat.rows.turn("e")
    chat.rows.finish()
    reply = client.come_back()
    assert _said(reply) == {"d": "same", "d_reply": "same", "e": "whole", "e_reply": "whole"}
    _agrees(client, chat)
    again = client.come_back()
    assert _said(again) == {"e": "same", "e_reply": "same"} and _size(again) < 200, "nothing changed"
    chat.sessions.update_node(chat.session_id, "b", chapter={"pinned_at": 5.0})
    assert _said(client.come_back())["b"] == "whole"
    _agrees(client, chat)
    # The updates that follow are applied: the client's number is the view's.
    chat.rows.turn("f")
    chat.rows.finish()
    client.follow()
    _agrees(client, chat)
    assert client.reads == 1


def test_a_version_on_another_branch_moves_the_arrow_that_leads_to_it(chat) -> None:
    chat.rows.last = "ROOT"
    chat.rows.turn("b")
    chat.rows.turn("b2")
    chat.rows.finish()
    client = Client(chat)
    chat.rows.add("a2", "user", "a2 prompt", chain=False, predecessor="a_reply")
    reply = client.come_back()
    assert next(row for row in reply["turns"][0]["rows"] if row["id"] == "b") == {
        "id": "b", "same": True, "siblingIndex": 2, "siblingTotal": 2, "prevSiblingId": "a2"}
    _agrees(client, chat)


def test_what_a_position_does_not_say_is_a_first_read(chat, monkeypatch: pytest.MonkeyPatch) -> None:
    for at in range(4):
        chat.rows.turn(f"b{at}", "long " * 200)
    chat.rows.finish()

    def whole(client: Client) -> None:
        reply = client.come_back()
        assert set(_said(reply).values()) == {"whole"}
        _agrees(client, chat)

    behind = Client(chat)
    chat.sessions.set_head(chat.session_id, "b1_reply")
    whole(behind)                                       # the last turn it holds is on no branch it is shown
    chat.sessions.set_head(chat.session_id, "b3_reply")
    ahead = Client(chat)
    chat.sessions.delete_nodes(chat.session_id, ["b3_reply"])
    whole(ahead)
    other = Client(chat)
    other.stamp = "another record:1"
    whole(other)
    many = Client(chat)
    chat.filler(reader.INITIAL_PAGE_TURNS + 1)
    whole(many)
    # What changed weighs more than the newest page.
    monkeypatch.setattr(resume, "INITIAL_PAGE_BYTES", 1_000)
    monkeypatch.setattr(reader, "INITIAL_PAGE_BYTES", 1_000)
    large = Client(chat)
    large.turns.insert(0, {"id": "b0", "rows": []})
    chat.sessions.update_node(chat.session_id, "b0_reply", content="longer " * 2_000)
    reply = large.come_back()
    assert _size(reply) < 2_000 and "b0_reply" not in _said(reply)


def test_a_first_read_instead_replaces_what_the_client_holds(chat) -> None:
    chat.filler(reader.PAGE_TURNS + 4)
    client = Client(chat)
    [older] = [frame["data"]["turns"] for frame in chat.read(history_before=client.turns[0]["id"]) if frame["type"] == "session_history_page"]
    client.turns = [*older, *client.turns]
    assert client.turns[0]["id"] == "a" and len(client.turns) > reader.PAGE_TURNS
    chat.sessions.update_node(chat.session_id, "a_reply", content="another")    # too far back to be among what changed
    assert "joins" not in client.come_back()["window"]
    assert len(client.turns) == reader.INITIAL_PAGE_TURNS
    _agrees(client, chat)
    assert client.come_back()["window"]["joins"] is True


@pytest.mark.parametrize("since", ["x", {}, {"stamp": "a", "first": "a", "last": "a"}, {"stamp": "a:1", "first": 1, "last": "a"},
                                   {"stamp": "a:1", "first": "a", "last": "a", "replies": {"a": {"blocks": -1, "last": "x"}}},
                                   {"stamp": "a:1", "first": "a", "last": "a", "replies": {"a": {"blocks": 1}}}])
def test_a_position_that_is_none_is_refused(chat, since) -> None:
    with pytest.raises(OperationError) as refused:
        chat.read(since=since)
    assert refused.value.code == "invalid_request"


def test_every_read_and_update_names_the_stamp(chat) -> None:
    client = Client(chat)
    read = client.stamp
    record, _, stamp = read.partition(":")
    assert str(chat.sessions.root_path) not in read and int(stamp) == chat.sessions.stamp_of(chat.session_id)
    page = next(frame["data"] for frame in chat.read(history_latest=True) if frame["type"] == "session_history_page")
    assert page["window"]["stamp"] == read
    chat.rows.turn("b")
    chat.rows.finish()
    client.follow()
    assert client.stamp.partition(":")[0] == record and int(stamp) <= int(client.stamp.partition(":")[2]) \
        <= chat.sessions.stamp_of(chat.session_id)
