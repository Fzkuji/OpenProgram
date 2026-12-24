"""``openprogram compare`` against a scripted Worker: what it sends, prints and exits with."""
from __future__ import annotations

import json
import queue

import pytest

from openprogram.interfaces.cli.commands.conversations import compare
from openprogram.interfaces.cli.parser import build_parser
from openprogram.interfaces.cli.print_mode import worker_turn

OPTIONS = {
    "ok": True, "context_tokens": 100_000, "tools": "read_only",
    "models": [{"model": "lab/one", "name": "One", "price_in": 1.0, "price_out": 10.0, "included": False},
               {"model": "lab/two", "name": "Two", "price_in": None, "price_out": None, "included": True}],
    "columns": [{"model": "lab/one"}, {"model": "lab/two", "effort": "high"}],
}


def _column(name, status="done", **fields):
    return {"model": f"lab/{name}", "name": name.title(), "status": status, "started_at": 100.0, "finished_at": 112.0,
            "tokens": {"input": 1200, "output": 80}, "cost_usd": 0.002, "included": False, "text": f"Reply of {name}.", **fields}


class _Socket:
    """Answers each command with the frames ``worker`` gives for it."""

    def __init__(self, worker):
        self.worker, self.frames = worker, queue.Queue()

    def send(self, raw):
        command = json.loads(raw)
        self.worker.commands.append(command)
        for kind, data in self.worker.answer(command):
            self.frames.put(json.dumps({"type": kind, "data": {"request_id": command["request_id"], **data}}))

    def recv(self, timeout=None):
        try:
            frame = self.frames.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError from None
        if isinstance(frame, BaseException):
            raise frame
        return frame

    def close(self):
        pass


class _Scripted:
    def __init__(self):
        self.commands, self.states, self.opened = [], [], 0
        self.refuse, self.options = None, OPTIONS

    def answer(self, command):
        action = command["action"]
        if action == "compare_options":
            return [("compare_options", self.options)]
        if action == "chat":
            if self.refuse:
                return [("chat_response", {"type": "error", "session_id": command["session_id"], **self.refuse})]
            return [("chat_ack", {"client_request_id": command["client_request_id"], "msg_id": "m1"})]
        if action == "compare_state":
            state = self.states[0] if len(self.states) == 1 else self.states.pop(0)
            if isinstance(state, BaseException):
                raise state
            return [("compare_state", {"ok": True, "comparison": {"id": "m1", "tools": "none", "taken": None, "columns": state}})]
        return [({"compare_stop": "compare_stopped", "compare_take": "compare_taken",
                  "compare_retry": "compare_retried"}[action], {"ok": True})]

    def named(self, action):
        return [command for command in self.commands if command["action"] == action]


@pytest.fixture
def worker(monkeypatch):
    scripted = _Scripted()

    def opened(_endpoint, **_kwargs):
        scripted.opened += 1
        return _Socket(scripted)

    monkeypatch.setattr(worker_turn, "resolve_worker", lambda: object())
    monkeypatch.setattr(worker_turn, "_open", opened)
    monkeypatch.setattr(compare, "_POLL_S", 0.01)
    return scripted


def _run(*argv):
    parser = build_parser()
    return compare.dispatch_compare(parser.parse_args(["compare", *argv]), parser)


def test_each_reply_is_printed_once_as_it_ends(worker, capsys):
    worker.states = [[_column("one"), _column("two", "running", text="Half")],
                     # The Worker restarts in between.
                     OSError("closed"),
                     [_column("one"), _column("two", "failed", text="", tokens=None, error="Quota used up.")]]
    assert _run("Which is faster?", "--model", "lab/one", "--model", "lab/two=high", "--tools", "none") == 1
    sent = worker.named("chat")[0]
    assert sent["compare"] == {"columns": [{"model": "lab/one"}, {"model": "lab/two", "effort": "high"}], "tools": "none"}
    assert sent["interaction"] == "non-interactive" and sent["session_id"].startswith("local_")
    assert worker.opened == 2
    out, err = capsys.readouterr()
    assert out.count("Reply of one.") == 1 and "Half" not in out
    assert "[1] One" in out and "1.2k in, 80 out · $0.0020" in out
    assert "failed" in out and "Quota used up." in out
    # What it costs is said before it is sent, and how to go on after it.
    assert "One, Two (high): about $0.1" in err and "1 covered by a plan" in err and "no tools" in err
    assert f"--session {sent['session_id']} --take N" in err


def test_the_estimate_sends_nothing_and_the_last_choice_is_the_default(worker, capsys):
    assert _run("hello", "--estimate", "--json") == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["columns"] == OPTIONS["columns"] and shown["tools"] == "read_only"
    assert shown["estimate"]["included"] == 1 and shown["estimate"]["usd"] > 0.1
    assert not worker.named("chat")


def test_a_stop_ends_every_model(worker, monkeypatch, capsys):
    worker.states = [[_column("one", "running"), _column("two", "running")], [_column("one", "stopped"), _column("two", "stopped")]]
    follow = compare._follow

    def interrupted(*args):
        monkeypatch.setattr(compare, "_follow", follow)
        raise KeyboardInterrupt

    monkeypatch.setattr(compare, "_follow", interrupted)
    assert _run("hello") == 130
    assert worker.named("compare_stop")[0]["message_id"] == "m1"
    assert "Stopped." in capsys.readouterr().err


def test_a_refused_message_says_why(worker, capsys):
    worker.refuse = {"code": "compare_unknown_model", "content": "lab/three is not available."}
    assert _run("hello", "--model", "lab/one", "--model", "lab/three", "--json") == 1
    assert json.loads(capsys.readouterr().out) == {"error": "lab/three is not available."}


def test_the_newest_comparison_is_shown_again_and_one_reply_taken_over(worker, capsys):
    worker.states = [[_column("one"), _column("two", effort="high")]]
    assert _run("--session", "s1") == 0
    assert "Reply of two." in capsys.readouterr().out
    assert "message_id" not in worker.named("compare_state")[0]
    assert _run("--session", "s1", "--take", "2") == 0
    assert worker.named("compare_take")[0] | {"request_id": ""} == {
        "action": "compare_take", "request_id": "", "session_id": "s1", "message_id": "m1", "column": 1}
    assert "goes on from the reply of Two (high)" in capsys.readouterr().out
    assert _run("--session", "s1", "--take", "3") == 2
    assert _run("--take", "1") == 2


def test_one_model_is_asked_again_or_another_in_its_place(worker, capsys):
    worker.states = [[_column("one"), _column("two", "failed", error="Quota used up.")],
                     [_column("one"), _column("two", "running")], [_column("one"), _column("two")]]
    assert _run("--session", "s1", "--again", "2", "--model", "lab/two=high") == 0
    assert worker.named("compare_retry")[0] | {"request_id": ""} == {
        "action": "compare_retry", "request_id": "", "session_id": "s1", "message_id": "m1", "column": 1,
        "model": "lab/two", "effort": "high"}
    out = capsys.readouterr().out
    assert "Reply of two." in out and "Reply of one." not in out
    assert _run("--session", "s1", "--again", "3") == 2
    assert _run("--again", "1") == 2


@pytest.mark.parametrize("options, argv, says", [
    ({"models": [], "columns": []}, ["hi"], "No model is enabled."),
    ({"columns": OPTIONS["columns"][:1]}, ["hi", "--estimate"], "Only one model is enabled"),
    ({}, ["hi", "--model", "lab/one"], "Name two to four models"),
    ({"stored": False}, ["hi", "--session", "typo"], "No conversation typo."),
])
def test_what_cannot_be_asked_is_said_before_it_is_sent(worker, capsys, options, argv, says):
    worker.options = {**OPTIONS, **options}
    assert _run(*argv) in (1, 2)
    assert says in capsys.readouterr().err
    assert not worker.named("chat")


def test_a_stop_before_the_confirmation_finds_the_message(worker, monkeypatch, capsys):
    worker.states = [[_column("one", "running"), _column("two", "running")], [_column("one", "stopped"), _column("two", "stopped")]]
    monkeypatch.setattr(compare._Worker, "send", lambda *_a: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert _run("hello") == 130
    assert worker.named("compare_stop")[0]["message_id"] == "m1"
    assert "Stopped." in capsys.readouterr().err


def test_without_a_worker_it_says_how_to_start_one(monkeypatch, capsys):
    monkeypatch.setattr(worker_turn, "resolve_worker", lambda: None)
    assert _run("hello") == 1
    assert "openprogram restart" in capsys.readouterr().err


def test_the_plain_chat_compares_in_its_conversation(worker, capsys):
    from rich.console import Console

    from openprogram.interfaces.cli.repl.handlers import _handle_slash

    worker.states = [[_column("one"), _column("two")]]
    assert _handle_slash("/compare which one?", Console(), None, session_id="s1") is False
    sent = worker.named("chat")[0]
    assert (sent["session_id"], sent["text"], sent["compare"]["columns"]) == ("s1", "which one?", OPTIONS["columns"])
    assert "Reply of two." in capsys.readouterr().out
    _handle_slash("/compare take 2", Console(), None, session_id="s1")
    assert worker.named("compare_take")[0]["column"] == 1
