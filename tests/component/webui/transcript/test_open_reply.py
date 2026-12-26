"""A running reply is followed by what it gained, and ends as a read shows it."""
from __future__ import annotations

import json
import random
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.interfaces.server.transcript import publisher, turn_index
from openprogram.interfaces.server.transcript.turns import TurnReader
from openprogram.runtime.conversation.turn_runtime.call_records import record_call
from openprogram.runtime.execution.turn_record import TurnRecord
from openprogram.runtime.permissions import refusal
from openprogram.state.store.session.conversation import Conversation
from tests.support.transcript.client import Client, read_now
from tests.support.transcript.live_server import live_chat
from tests.support.transcript.old_shapes import Rows

REPLY = "b_reply"


class PublisherWork:
    """What the publisher's thread asks of the store."""

    def __init__(self, monkeypatch) -> None:
        self.steps = self.statements = self.nodes = 0
        ask, node = Conversation.ask, Conversation._node

        def asked(conversation, fn):
            if threading.current_thread().name != "openprogram-transcript-publisher":
                return ask(conversation, fn)

            def counted(db):
                db.set_progress_handler(self._step, 1)
                db.set_trace_callback(self._statement)
                try:
                    return fn(db)
                finally:
                    db.set_progress_handler(None, 1)
                    db.set_trace_callback(None)
            return ask(conversation, counted)

        def made(conversation, row):
            if threading.current_thread().name == "openprogram-transcript-publisher":
                self.nodes += 1
            return node(conversation, row)

        monkeypatch.setattr(Conversation, "ask", asked)
        monkeypatch.setattr(Conversation, "_node", made)

    def _step(self) -> int:
        self.steps += 1
        return 0

    def _statement(self, _text: str) -> None:
        self.statements += 1

    def done(self) -> tuple[int, int, int]:
        return self.steps, self.statements, self.nodes


@pytest.fixture
def chat(tmp_path: Path):
    with live_chat(tmp_path) as live:
        live.rows = Rows(live)
        live.rows.turn("a")
        live.rows.finish()
        yield live


class Writer:
    """A turn that writes its reply, here with no tap: the text reaches a client only through the record."""

    def __init__(self, chat, rng: random.Random) -> None:
        self.chat, self.rng, self.store, self.session_id = chat, rng, chat.sessions, chat.session_id
        self.blocks: list[dict] = []
        self.seq = self.calls = 0
        self.running: list[int] = []
        chat.rows.add("b", "user", "go")
        chat.rows.add(REPLY, "assistant", "", status="streaming", extra={"blocks": [], "stream_seq": 0})
        chat.rows.finish()

    def _grow(self, change: dict) -> None:
        self.seq += 1
        self.store.update_stream_progress(self.session_id, REPLY, quiet=False, change={**change, "stream_seq": self.seq})

    def text(self, kind: str = "text") -> None:
        piece = self.rng.choice(["word ", " ", "\n", "\U0001f642", "a longer passage of it. "])
        if self.blocks and self.blocks[-1]["type"] == kind:
            self.blocks[-1]["text"] += piece
            self._grow({"text": [len(self.blocks) - 1, piece]})
        else:
            self._add({"type": kind, "text": piece})

    def _add(self, *blocks: dict) -> None:
        start = len(self.blocks)
        self.blocks += blocks
        self._grow({"from": start, "blocks": [dict(block) for block in blocks]})

    def call(self) -> None:
        at = self.calls = self.calls + 1
        self.running.append(len(self.blocks))
        self._add({"type": "tool", "tool": self.rng.choice(["lookup", "bash"]), "tool_call_id": f"k{at}", "input": f'{{"n": {at}}}',
                   "result": None, "is_error": False})

    def end_call(self) -> None:
        if not self.running:
            return
        at = self.running.pop(self.rng.randrange(len(self.running)))
        block = self.blocks[at]
        block.update(result="r" * self.rng.choice([3, 40, 40_000]), is_error=self.rng.random() < 0.2,
                     **({"outcome": "cancelled"} if self.rng.random() < 0.2 else {}))
        self.chat.rows.add(f"{REPLY}_t_{block['tool_call_id']}", "tool", block["result"], chain=False, caller=REPLY,
                           function=block["tool"], predecessor=REPLY, is_error=block["is_error"],
                           extra={"tool_use": {"tool_call_id": block["tool_call_id"]}})
        if self.rng.random() < 0.7:
            self._grow({"from": at, "blocks": [dict(each) for each in self.blocks[at:]]})

    def card(self) -> None:
        name = f"card{self.calls}-{self.seq}"
        self.chat.rows.add(name, "assistant", "agent", chain=False, predecessor=REPLY, display="runtime", function="attach",
                           attach={"session_id": self.session_id, "status": "running", "job_id": name})

    def field(self) -> None:
        self.store.update_node(self.session_id, REPLY, usage={"input": self.seq})

    def end(self) -> None:
        self.store.update_node(self.session_id, REPLY, status="done", extra={"blocks": self.blocks, "stream_seq": self.seq})


@pytest.mark.parametrize("seed", range(8))
def test_who_watched_and_who_was_away_have_what_a_read_shows(chat, seed) -> None:
    rng = random.Random(seed)
    watched = Client(chat)
    writer = Writer(chat, rng)
    chat.wait_published()
    away, is_away = Client(chat), False
    for step in range(60):
        rng.choices([writer.text, lambda: writer.text("thinking"), writer.call, writer.end_call, writer.field, writer.card],
                    weights=[8, 3, 4, 4, 1, 0.3 if step > 30 else 0])[0]()
        if rng.random() < 0.5:
            continue
        watched.follow()
        now = read_now(chat)
        assert watched.rows() == now, (seed, step)
        if is_away:
            if rng.random() < 0.4:      # what was sent meanwhile never reached it
                is_away = away.read()
        else:
            away.follow()
            is_away = rng.random() < 0.2
        if not is_away:
            assert away.rows() == now[-len(away.rows()):], (seed, step)     # a first read may leave the first turn out
    if is_away:
        away.read()
    writer.end()
    watched.follow(), away.follow()
    now = read_now(chat)
    assert watched.rows() == now and away.rows() == now[-len(away.rows()):]
    assert watched.reads == 1, "a running reply never makes its client read again"


def test_the_arrows_of_a_steer_wait_until_its_row_was_sent(chat, monkeypatch) -> None:
    """The reply moves under the steer while the view is built: the row of the steer goes out a step later."""
    writer = Writer(chat, random.Random(1))
    writer._add({"type": "text", "text": "One "})
    client = Client(chat)
    rows_of, moves = turn_index.branch_row_ids, [REPLY]

    def reply_moves_first(db, session_id, head):
        if moves and db.transcript_rows(session_id, ["steer"], texts=False):
            chat.sessions.update_node(session_id, moves.pop(), predecessor="steer")
        return rows_of(db, session_id, head)

    monkeypatch.setattr(turn_index, "branch_row_ids", reply_moves_first)
    monkeypatch.setattr(publisher, "TICK_SECONDS", 0.3)
    writer.call()
    chat.rows.add("steer", "user", "also this", chain=False, predecessor="b", steering=True)
    client.follow()
    assert not moves and client.rows() == read_now(chat) and client.reads == 1


def test_text_that_comes_while_a_card_is_told_of_reaches_who_watches(chat, monkeypatch) -> None:
    """The card makes the turn be read again, and that reading already has the text: nothing sends it afterwards."""
    writer = Writer(chat, random.Random(0))
    writer._add({"type": "text", "text": "One "})
    client = Client(chat)
    layouts, late = type(chat.sessions).reply_layouts, ["two "]

    def text_comes_first(*args, **fields):
        if late:
            writer._grow({"text": [0, late.pop()]})
        return layouts(*args, **fields)

    monkeypatch.setattr(type(chat.sessions), "reply_layouts", text_comes_first)
    writer.card()
    client.follow()
    assert not late and client.rows() == read_now(chat)
    writer._grow({"text": [0, "three"]})
    client.follow()
    assert client.rows() == read_now(chat) and client.reads == 1


def test_the_state_of_a_call_is_the_same_live_after_a_loss_and_on_a_read(chat) -> None:
    store, session_id = chat.sessions, chat.session_id
    chat.rows.add("b", "user", "go")
    chat.rows.add(REPLY, "assistant", "", status="running")
    chat.rows.finish()
    watched, away = Client(chat), Client(chat)
    record = TurnRecord(session_id, "e1", sessions=store)
    record.record_snapshot({"contract": 1})
    record.record_decision({
        "role": "assistant", "api": "f", "provider": "f", "model": "f", "timestamp": 1, "stop_reason": "toolUse",
        "content": [{"type": "text", "text": "Look"}] + [
            {"type": "toolCall", "id": call, "name": "bash", "arguments": {}} for call in ("asks", "behind")],
    }, action_id="p1", turn={"user_message_id": "b", "assistant_message_id": REPLY, "base_history_head_id": "b"})
    watched.follow(), away.follow()

    def shown(asks: dict, behind: dict) -> None:
        watched.follow()
        # The loss is one step long, so what came back joins what the client has.
        away.come_back()
        now = read_now(chat)
        assert watched.rows() == now and away.rows()[-1] == now[-1]
        assert "call_states" not in now[-1]
        calls = [block for block in now[-1]["blocks"] if block["type"] == "tool"]
        assert [{key: call[key] for key in ("state", "reason", "note") if key in call} for call in calls] == [asks, behind]

    def end(call: str, text: str, outcome: str, details: dict | None = None) -> None:
        failed = outcome != "completed"
        node_id = record.call_id(call)
        record.record_tool_result(
            call, {"role": "toolResult", "tool_call_id": call, "tool_name": "bash", "timestamp": 1, "is_error": failed,
                   "content": [{"type": "text", "text": text}], "details": details or {}},
            is_error=failed, outcome=outcome, repeat_failures={}, write_call=lambda: record_call(
                store, SimpleNamespace(session_id=session_id), REPLY, call, name="bash", sent="{}", result=text, programs={},
                is_error=failed, outcome=outcome, node_id=node_id))

    shown({"state": "queued"}, {"state": "queued"})
    record.record_tool_suspended("asks", "approval")
    shown({"state": "waiting", "reason": "approval"}, {"state": "queued"})
    no = refusal.declined("bash", {}, note="use rg")
    end("asks", no.text, "not_started", refusal.details(no))
    declined = {"state": "not_run", "reason": "declined", "note": "use rg"}
    shown(declined, {"state": "queued"})
    record.record_tool_started("behind", "bash", {})
    shown(declined, {"state": "running"})
    end("behind", "ok", "completed")
    shown(declined, {"state": "done"})
    assert watched.reads == 1, "a call that goes on never makes its client read again"
    store.update_node(session_id, REPLY, status="done")
    shown(declined, {"state": "done"})


#: Another process of the same store: it does what each line it is given says, and answers when it is done.
ANOTHER_PROCESS = """
import json, sys
from openprogram.state.store import SessionStore
store = SessionStore(sys.argv[1])
for line in sys.stdin:
    method, args, fields = json.loads(line)
    getattr(store, method)(sys.argv[2], *args, **fields)
    print("done", flush=True)
"""


def test_a_turn_of_another_process_is_shown_as_it_grows(chat) -> None:
    """Its rows, its calls and its text are read from the record; nothing of it is announced in this process."""
    client = Client(chat)
    child = subprocess.Popen([sys.executable, "-c", ANOTHER_PROCESS, str(chat.sessions.root_path), chat.session_id],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def there(method: str, *args, **fields) -> None:
        child.stdin.write(json.dumps([method, args, fields]) + "\n")
        child.stdin.flush()
        assert child.stdout.readline() == "done\n"
        publisher.current().notice_look((chat.session_id,))      # what the notice of the changed file does
        client.follow()
        assert client.rows() == read_now(chat)

    try:
        there("append_after_head", {"id": "b", "role": "user", "content": "go", "predecessor": "a_reply"})
        there("append_after_head", {"id": REPLY, "role": "assistant", "content": "", "status": "streaming", "predecessor": "b",
                                    "extra": json.dumps({"blocks": [], "stream_seq": 0})})
        there("update_stream_progress", REPLY, change={"from": 0, "blocks": [{"type": "text", "text": "Look"}], "stream_seq": 1})
        chat.timeline.clear()
        client.at = 0
        there("update_stream_progress", REPLY, change={"text": [0, "ing \U0001f642"], "stream_seq": 2})
        there("update_stream_progress", REPLY, change={"text": [0, " here."], "stream_seq": 3})
        assert [step["frame"]["data"]["event"]["text"] for step in chat.timeline if step["frame"]["type"] == "chat_response"] == [
            "ing \U0001f642", " here."]
        call = {"type": "tool", "tool": "lookup", "tool_call_id": "k1", "input": "{}", "result": None, "is_error": False}
        there("update_stream_progress", REPLY, change={"from": 1, "blocks": [call], "stream_seq": 4})
        there("update_stream_progress", REPLY, change={"from": 1, "blocks": [{**call, "result": "found"}], "stream_seq": 5})
        there("update_node", REPLY, status="done")
    finally:
        child.stdin.close()
        child.wait(30)
        child.stdout.close()
    assert client.rows()[-1]["status"] == "done" and client.rows()[-1]["content"] == "Looking \U0001f642 here."
    assert client.reads == 1


def _long_reply(chat, calls: int) -> list[dict]:
    blocks = [{"type": "tool", "tool": "lookup", "tool_call_id": f"k{at}", "input": "{}", "result": "ok", "is_error": False}
              for at in range(calls)]
    chat.rows.add("b", "user", "go")
    chat.rows.add(REPLY, "assistant", "", status="streaming", extra={"blocks": blocks, "stream_seq": 1})
    chat.rows.finish()
    chat.wait_published()
    return blocks


def _one_more_call(chat, at: int) -> None:
    store, session_id = chat.sessions, chat.session_id
    call = {"type": "tool", "tool": "lookup", "tool_call_id": f"k{at}", "input": "{}", "result": None, "is_error": False}
    store.update_stream_progress(session_id, REPLY, change={"from": at, "blocks": [call], "stream_seq": 2}, quiet=False)
    chat.wait_published()
    chat.rows.add(f"{REPLY}_t_k{at}", "tool", "found", chain=False, caller=REPLY, function="lookup", predecessor=REPLY,
                  extra={"tool_use": {"tool_call_id": f"k{at}"}})
    chat.wait_published()


#: Steps of SQLite's machine, statements and nodes read by the publisher for one call and its result.
LIMIT = (2_600, 80, 8)


@pytest.mark.parametrize("calls", [10, 1_800])
def test_one_more_call_reads_and_sends_only_that_call(chat, calls, monkeypatch) -> None:
    _long_reply(chat, calls)
    client = Client(chat)
    _one_more_call(chat, calls)
    client.follow()
    chat.timeline.clear()
    client.at = 0
    projected = []
    monkeypatch.setattr(TurnReader, "project", lambda self, entry, real=TurnReader.project: projected.append(entry.id) or real(self, entry))
    work = PublisherWork(monkeypatch)
    _one_more_call(chat, calls + 1)
    assert all(done <= limit for done, limit in zip(work.done(), LIMIT)), work.done()
    items = [(change["list"], change["index"], change["item"].get("result")) for step in chat.timeline
             for change in step["frame"]["data"].get("changes", ()) if change["kind"] == "item_upsert"]
    assert items == [("blocks", calls + 1, None), ("tools", calls + 1, None), ("blocks", calls + 1, "found"), ("tools", calls + 1, None)]
    assert projected == []
    client.follow()
    assert client.rows() == read_now(chat)[-len(client.rows()):] and client.reads == 1
