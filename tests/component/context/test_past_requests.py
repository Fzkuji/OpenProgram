"""What the model was sent for every past round is read from the record."""
from __future__ import annotations

import asyncio
import json

import pytest

from openprogram.runtime.context.past_requests import fork_groups, past_requests, request_items
from openprogram.state.store.session.session_store import SessionStore

SID = "talk"


@pytest.fixture
def store(tmp_path, monkeypatch):
    from openprogram.runtime.context import session_database
    store = SessionStore(tmp_path / "projects")
    monkeypatch.setattr(session_database, "default_db", lambda: store)
    store.create_session(SID, "main")
    yield store
    store.close()


def _say(store, id, role, text, before, **more):
    store.append_message(SID, {"id": id, "role": role, "content": text, "predecessor": before, "timestamp": more.pop("at", 1.0), **more})


def _rounds(*rounds):
    """The blocks of a reply: for each round its text and its calls with their results."""
    blocks = []
    for text, *calls in rounds:
        said = [{"type": "text", "text": text}] if text else []
        said += [{"type": "tool", "tool": "bash", "tool_call_id": id, "input": {"command": id}, "result": result, "is_error": False}
                 for id, result in calls]
        said[0]["round_start"] = True
        blocks += said
    return {"extra": json.dumps({"blocks": blocks}), "status": "completed"}


def _conversation(store):
    return store._open(SID)[1]


def _held(store, request_id):
    """Each item of a request as (role, state, text), a call by its result."""
    return [(item["role"], item["state"], item["rendered"].split("\n")[-1])
            for item in request_items(_conversation(store), request_id)]


def _requests(store):
    return [request["id"] for request in past_requests(_conversation(store))]


def test_every_round_of_every_reply_can_be_read(store):
    _say(store, "u1", "user", "look", "ROOT")
    _say(store, "a1", "assistant", "Done", "u1", **_rounds(("Reading", ("c1", "long"), ("c2", "other")), ("", ("c3", "third")), ("Done",)))
    _say(store, "u2", "user", "again", "a1")
    _say(store, "a2", "assistant", "Yes", "u2", **_rounds(("Yes",)))

    asked = past_requests(_conversation(store))
    assert [(request["head_node_id"], request["round"], request["rounds"]) for request in asked] == [
        ("a2", 1, 1), ("a1", 3, 3), ("a1", 2, 3), ("a1", 1, 3)]
    second, last, middle, first = [request["id"] for request in asked]
    assert _held(store, first) == [("user", "full", "look")]
    assert _held(store, middle) == [*_held(store, first), ("assistant", "full", "Reading"), ("tool", "full", "long"), ("tool", "full", "other")]
    assert _held(store, last) == [*_held(store, middle), ("tool", "full", "third")]
    assert _held(store, second) == [*_held(store, last), ("assistant", "full", "Done"), ("user", "full", "again")]


def test_each_round_has_the_state_an_earlier_result_had_then(store):
    _say(store, "u1", "user", "look", "ROOT")
    _say(store, "a1", "assistant", "", "u1", **_rounds(("", ("c1", "long"))))
    conversation = _conversation(store)
    call = conversation.ask(lambda db: db.execute("SELECT ref FROM part WHERE type='call'").fetchone()[0])
    for before, state in (("a1", "aged"), ("a2", "cleared"), ("a3", "full")):
        n = int(before[1]) + 1
        _say(store, f"u{n}", "user", "next", before)
        with conversation.writing() as w:
            reply = w.node(f"a{n}", "llm", predecessor=w.find(f"u{n}"))
            w.view(reply, {call: (state, None if state == "full" else f"[{state}]")})
            w.part(reply, "text", "ok")
            w.part(reply, "round")
            w.part(reply, "text", "and more")
            w.set(reply, status="done")
        conversation.forget()

    def seen(id):
        return [(state, text) for role, state, text in _held(store, id) if role == "tool"]
    assert {id.split("@")[0]: seen(id) for id in _requests(store)} == {
        "a1": [], "a2": [("aged", "[aged]")], "a3": [("cleared", "[cleared]")], "a4": [("full", "long")]}
    # The same state in both rounds of a reply.
    assert [seen(id) for id in _requests(store)[:2]] == [[("full", "long")]] * 2


def _summary(store, id, covers, at):
    store.append_message(SID, {
        "id": id, "role": "llm", "token_model": "context/summary", "content": f"recap {id}", "predecessor": None, "timestamp": 0.5,
        "type": "compactionSummary", "source": "compaction",
        "extra": {"compaction": True, "covers_ids": covers, "compacted_at": at}}, advance_head=False)


def test_a_round_does_not_show_a_summary_written_after_it(store):
    _say(store, "u1", "user", "one", "ROOT")
    _say(store, "a1", "assistant", "first", "u1", **_rounds(("first",)))
    _say(store, "u2", "user", "two", "a1", at=2.0)
    _say(store, "a2", "assistant", "second", "u2", at=2.0, **_rounds(("second",)))
    whole = {id: _held(store, id) for id in _requests(store)}
    _summary(store, "s1", ["u1", "a1"], at=3.0)
    assert {id: _held(store, id) for id in _requests(store)} == whole
    _say(store, "u3", "user", "three", "a2", at=4.0)
    _say(store, "a3", "assistant", "third", "u3", at=4.0, **_rounds(("third",)))
    assert _held(store, _requests(store)[0]) == [
        ("summary", "summary", "recap s1"), ("user", "full", "two"), ("assistant", "full", "second"), ("user", "full", "three")]
    assert {id: _held(store, id) for id in _requests(store)[1:]} == whole


def test_a_summary_written_between_two_rounds_is_in_the_second(store):
    _say(store, "u1", "user", "one", "ROOT")
    _say(store, "a1", "assistant", "first", "u1", **_rounds(("first",)))
    _say(store, "u2", "user", "two", "a1")
    _say(store, "a2", "assistant", "", "u2", extra=_rounds(("", ("c1", "r1")))["extra"], status="streaming")
    _summary(store, "s1", ["u1", "a1"], at=1.0)
    store.update_node(SID, "a2", metadata=_rounds(("", ("c1", "r1")), ("", ("c2", "r2")), ("Done",)))
    last, middle, first = _requests(store)[:3]
    assert ("summary", "summary", "recap s1") not in _held(store, first)
    assert _held(store, middle)[0] == _held(store, last)[0] == ("summary", "summary", "recap s1")


def test_a_withdrawn_reply_and_a_card_are_no_request(store):
    _say(store, "u1", "user", "one", "ROOT")
    _say(store, "a1", "assistant", "first", "u1", **_rounds(("first",)))
    _say(store, "card", "assistant", "report", "a1", function="attach", attach={"session_id": SID, "head_id": "a1"})
    _say(store, "u2", "user", "two", "a1")
    _say(store, "a2", "assistant", "second", "u2", **_rounds(("second",)))
    gone = _requests(store)[0]
    assert len(_requests(store)) == 2
    store.delete_nodes(SID, ["a2"])
    assert [id.split("@")[0] for id in _requests(store)] == ["a1"]
    assert request_items(_conversation(store), gone) is None
    assert request_items(_conversation(store), "nobody@0") is None and request_items(_conversation(store), "a1") is None


def test_requests_behind_one_fork_are_grouped(store):
    """A turn a rewind took back is no attempt to switch to, a deleted message no step, and a card no next message."""
    _say(store, "u1", "user", "one", "ROOT")
    _say(store, "a1", "assistant", "first", "u1")
    _say(store, "card", "assistant", "report", "a1", function="attach", attach={"session_id": SID, "head_id": "a1"})
    for n, before in ((2, "a1"), (3, "a2")):
        _say(store, f"u{n}", "user", "next", before)
        _say(store, f"a{n}", "assistant", "said", f"u{n}")
    replies = ["a3", "a2", "a1"]
    assert fork_groups(_conversation(store), replies) == {id: f"single:{id}" for id in replies}
    _say(store, "u2b", "user", "again", "a1")
    _say(store, "a2b", "assistant", "said", "u2b")
    assert fork_groups(_conversation(store), [*replies, "a2b"]) == {
        "a3": "fork:a1", "a2": "fork:a1", "a1": "single:a1", "a2b": "fork:a1"}
    store.delete_nodes(SID, ["a1"])
    assert fork_groups(_conversation(store), ["a3", "a2b"]) == {"a3": "fork:u1", "a2b": "fork:u1"}
    conversation = _conversation(store)
    with conversation.writing() as w:
        for id in ("u2b", "a2b"):
            w.set(w.find(id), hidden=True)
    conversation.forget()
    assert fork_groups(conversation, ["a3"]) == {"a3": "single:a3"}
    _say(store, "u0", "user", "from the start", "ROOT")
    assert fork_groups(_conversation(store), ["a3"]) == {"a3": "fork:ROOT"}


def test_the_context_tab_reads_them(store):
    from openprogram.interfaces.server.websocket_actions.context_commits import ACTIONS
    _say(store, "u1", "user", "one", "ROOT")
    _say(store, "a1", "assistant", "first", "u1", token_model="m-1", **_rounds(("first",)))
    frames = []

    class Socket:
        async def send_text(self, text):
            frames.append(json.loads(text))

    def ask(action, **command):
        asyncio.run(ACTIONS[action](Socket(), {"action": action, **command}))
        return frames.pop()["data"]
    listed = ask("list_context_commits", session_id=SID)
    row, = listed["commits"]
    assert listed["error"] is None and (row["round"], row["rounds"], row["turn_group_id"]) == (1, 1, "single:a1")
    detail = ask("get_context_commit_detail", session_id=SID, commit_id=row["id"])
    assert detail["error"] is None and [item["rendered"] for item in detail["items"]] == ["one"]
    assert ask("get_context_commit_detail", session_id=SID, commit_id="gone@0")["error"]
    assert ask("get_context_commit_detail", session_id="no-such", commit_id=row["id"])["error"]
    assert ask("list_context_commits", session_id="no-such") == {"session_id": "no-such", "commits": [], "error": None}


def test_the_list_reads_no_more_than_it_shows(store):
    """The list of a long conversation reads its newest replies, not all of them."""
    before = "ROOT"
    for turn in range(120):
        _say(store, f"u{turn}", "user", "ask", before)
        _say(store, f"a{turn}", "assistant", "said", f"u{turn}", **_rounds(("said",)))
        before = f"a{turn}"
    conversation, read = _conversation(store), []
    everything = []
    ask = conversation.ask

    def counting(fn):
        def counted(db):
            db.set_trace_callback(lambda statement: read.append(statement) if "FROM part" in statement else None)
            try:
                return fn(db)
            finally:
                db.set_trace_callback(None)
        return ask(counted)
    conversation.ask = counting
    found = past_requests(conversation)
    assert len(found) == 50
    assert len(read) <= 100
    conversation.ask = lambda fn: everything.append(fn) or ask(fn)
    fork_groups(conversation, [request["head_node_id"] for request in found])
    assert len(everything) == 1     # one read, not a walk for each of them
