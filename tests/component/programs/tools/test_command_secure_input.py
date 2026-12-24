"""A command that asks for a password: the person's value reaches it and stands in no record of it."""
from __future__ import annotations

import base64
import socket
import sqlite3
import time

import pytest

from openprogram.host import processes
from openprogram.host.processes import channel
from openprogram.programs.tools.interaction import secure_input as tool
from openprogram.runtime.permissions.approvals import secure_input
from openprogram.runtime.permissions.approvals.secure_input import NotFilled, Outcome
from tests.component.programs.tools.test_command_sessions import _session_id, tools  # noqa: F401

SECRET = "hunter2-horse-9"


@pytest.fixture
def ask(tools, monkeypatch):  # noqa: F811
    """The tool with a person who fills in ``SECRET``; what the form showed."""
    session, run, _, _, store = tools
    shown = []

    def filled(request, names, deliver, *, look, cancelled):
        shown.append(request)
        assert look() == "" and not cancelled()
        deliver(dict.fromkeys(names, SECRET))
        return Outcome("filled")

    monkeypatch.setattr(processes, "ProcessStore", session.ProcessStore)
    monkeypatch.setattr(tool, "_nobody", lambda: "")
    monkeypatch.setattr(secure_input, "ask", filled)

    def call(**args):
        result, text = run(tool.request_secure_input, **args)
        return text, bool(result.is_error)

    return call, shown, store


def _waits_for(store, session_id: str, text: str) -> None:
    deadline = time.monotonic() + 20
    while text not in store.output(session_id, last=4096):
        assert time.monotonic() < deadline, store.output(session_id, last=4096)
        time.sleep(0.05)


def _nowhere(store, *texts: str) -> None:
    """``SECRET`` is in none of ``texts`` and in no file of the store."""
    for text in texts:
        assert SECRET not in text, text
    with sqlite3.connect(store.path) as db:
        rows = [str(row) for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                for row in db.execute(f'SELECT * FROM "{name}"').fetchall()]
    assert not [row for row in rows if SECRET in row]
    for path in store.path.parent.glob(store.path.name + "*"):
        content = path.read_bytes()
        assert SECRET.encode() not in content and base64.b64encode(SECRET.encode()) not in content, path


@pytest.mark.parametrize("read, hidden", [("read -rs -p 'Password for ann: ' line", True), ("read -r -p 'Password for ann: ' line", False)])
def test_the_value_reaches_the_command_and_no_record(tools, ask, read, hidden):  # noqa: F811
    _, call, bash, write_stdin, _ = tools
    fill, shown, store = ask
    _, text = call(bash, command=f"{read}; echo; echo length:${{#line}}; echo again:$line; sleep 1", tty=True, yield_time_ms=250)
    session_id = _session_id(text)
    _waits_for(store, session_id, "Password for ann:")
    said, failed = fill(session_id=session_id, reason="To clone the repository")
    assert not failed and "not shown to you" in said, said
    form = shown[0]["secure_form"]
    assert form["target"] == "command" and form["command"].startswith("read") and form["asks"] == "Password for ann:"
    assert form["fields"] == [{"name": "f1", "label": "Password for ann", "kind": "password"}]
    _, output = call(write_stdin, session_id=session_id, chars="", yield_time_ms=10_000)
    assert "Process exited with code 0" in output and f"length:{len(SECRET)}" in output
    assert "again:••••" in output
    _nowhere(store, said, output, store.output(session_id))


def test_a_command_that_went_on_ended_or_takes_no_input_is_refused(tools, ask, monkeypatch):  # noqa: F811
    _, call, bash, write_stdin, _ = tools
    fill, _, store = ask
    _, text = call(bash, command="read -p 'First: ' a; read -p 'Second: ' b", tty=True, yield_time_ms=250)
    session_id = _session_id(text)
    _waits_for(store, session_id, "First:")
    waiting = tool._Command(session_id, "")
    call(write_stdin, session_id=session_id, chars="x\n", yield_time_ms=250)
    _waits_for(store, session_id, "Second:")
    assert "something else" in waiting.look()
    with pytest.raises(NotFilled) as refused:
        waiting.deliver({"f1": SECRET})
    assert refused.value.code == "secure_input_moved_on" and refused.value.closes
    call(write_stdin, session_id=session_id, chars="y\n", yield_time_ms=5000)
    said, failed = fill(session_id=session_id)
    assert failed and "ended" in said
    said, failed = fill(session_id="nosuch")
    assert failed and "no command session" in said
    _, text = call(bash, command="sleep 20", yield_time_ms=250)
    said, failed = fill(session_id=_session_id(text))
    assert failed and "tty=true" in said
    _, text = call(bash, command="read -p 'Third: ' c", tty=True, yield_time_ms=250)
    store.update(_session_id(text), private_input=False)
    said, failed = fill(session_id=_session_id(text))
    assert failed and "earlier version" in said
    _nowhere(store)


def test_only_who_holds_the_token_can_type_and_a_broken_value_is_refused(tools, ask):  # noqa: F811
    _, call, bash, _, _ = tools
    _, _, store = ask
    _, text = call(bash, command="read -p 'Code: ' a; echo done", tty=True, yield_time_ms=250)
    session_id = _session_id(text)
    _waits_for(store, session_id, "Code:")
    record = store.get(session_id)
    assert channel.type_private({**record, "notify_token": "0" * 32}, SECRET) is False
    with socket.create_connection(("127.0.0.1", record["notify_port"]), timeout=5) as conn:
        conn.sendall(record["notify_token"].encode() + b" private ***\n")
        assert conn.recv(1) == b"-"
    assert store.get(session_id)["status"] == "running" and "done" not in store.output(session_id)
    assert channel.type_private(record, "1234") is True
    _waits_for(store, session_id, "done")
    # Its end is recorded before the fixture stops what still runs.
    deadline = time.monotonic() + 20
    while store.get(session_id)["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
