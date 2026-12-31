"""A message sent while its branch is busy waits in the Worker, which starts it.

It starts once, with no client connected and after a restart; it goes into the
running turn when the person asks for that; a stop, an edit or a withdrawal
keeps it from starting. ``waiting.sweep`` is called by hand here, as the
Worker's notice loop does after each signal.
See docs/reference/design/ui/turn-lifecycle/send-queue-reliability.html.
"""
from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import threading
import time
from pathlib import Path

import pytest

from openprogram.interfaces.server.websocket_actions.chat import waiting as service
from openprogram.runtime.conversation.session_settings.session_config import save_session_run_config
from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.state.store.record import removal
from openprogram.state.store.record.record import record_at
from openprogram.state.store.session import waiting_messages
from tests.component.agent.execution.test_agent_continuation_real import (  # noqa: F401
    _command,
    _WebSocket,
    _wait,
    real_agent_chat,
)
from tests.component.providers.scripted_provider import ScriptedError, ScriptedText, ScriptedToolCall
from tests.component.webui.chat.test_branch_run_slots import two_branches  # noqa: F401
from tests.component.webui.chat.test_repeated_and_deleted_sends import _user_texts
from tests.component.webui.chat.test_restart_undecided import _load, h  # noqa: F401


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(service, "_due", set())
    monkeypatch.setattr(service, "_told", {})
    monkeypatch.setattr(service, "_running", set())
    waiting_messages._editing.clear()


def _send(h, text: str, request_id: str, **fields) -> dict:  # noqa: F811
    """Send as a client of a Worker with ``waiting_messages`` does; the frame that answers."""
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    ws = _WebSocket()
    asyncio.run(handle_chat(ws, {"text": text, "session_id": h.session_id, "client_request_id": request_id,
                                 "wait": True, **fields}))
    return next(frame for frame in ws.frames if frame["type"] in ("chat_ack", "chat_waiting")
                or frame["data"].get("type") in ("error", "local_command"))


def _change(h, entry_id: str, do: str, ws=None, **fields) -> dict:  # noqa: F811
    ws = ws or _WebSocket()
    asyncio.run(service.handle_waiting_message(ws, {
        "session_id": h.session_id, "id": entry_id, "do": do, "request_id": f"{do}-1", **fields}))
    frame = ws.frames[-1]
    assert (frame["type"], frame["data"]["request_id"]) == ("waiting_messages", f"{do}-1")
    return frame["data"]


def _busy(h, *steps) -> None:  # noqa: F811
    """A turn that runs until ``_free``."""
    h.provider.add_response(*(steps or (ScriptedText("first reply"),)))
    h.provider.block_calls.add(0)
    assert _send(h, "first", "req-1")["type"] == "chat_ack"
    assert h.provider.entered.wait(30)


def _idle(h) -> bool:  # noqa: F811
    return not h.server._is_run_active(h.session_id) and not service._running


def _free(h) -> None:  # noqa: F811
    h.provider.release.set()
    _wait(lambda: not h.server._is_run_active(h.session_id))


def _swept(h, until) -> None:  # noqa: F811
    """Sweep, as the Worker's loop does, until ``until()``."""
    def look():
        service.sweep()
        return until()
    _wait(look)
    _wait(lambda: _idle(h))


def _list(h) -> list[dict]:  # noqa: F811
    return service.listed(h.session_id)["messages"]


def _entry(h, entry_id: str) -> dict:  # noqa: F811
    return waiting_messages.find(waiting_messages.read(h.session_id), entry_id)


PIXEL = base64.b64encode(base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")).decode()


def test_a_message_sent_during_a_turn_starts_after_it_with_its_files_and_no_client(h):  # noqa: F811
    h.model.input = ["text", "image"]
    _busy(h)
    kept = _send(h, "look at this", "req-2",
                 attachments=[{"type": "image", "media_type": "image/png", "filename": "dot.png", "data": PIXEL}])
    assert (kept["type"], kept["data"]["client_request_id"]) == ("chat_waiting", "req-2")
    message = kept["data"]["message"]
    assert (message["id"], message["state"], message["waits_for"]) == ("req-2", "waiting", "turn")
    assert [(file["name"], file["media_type"]) for file in message["files"]] == [("dot.png", "image/png")]
    assert _load(h)["waiting_messages"]["messages"] == [message]
    told = [frame["data"] for frame in h.frames if frame["type"] == "waiting_messages"]
    assert told[-1]["messages"] == [message]
    # Repeating the send while it waits is that send; other words under its id are not.
    assert _send(h, "other", "req-2")["data"]["code"] == "request_conflict"
    service.sweep()
    assert _user_texts(h) == ["first"]

    h.provider.add_response(ScriptedText("second reply"))
    _free(h)
    _swept(h, lambda: not _list(h))
    assert _user_texts(h) == ["first", message["text"]] and h.provider.call_count == 2
    (row,) = [row for row in h.sessions.get_messages(h.session_id) if row.get("client_request_id") == "req-2"]
    assert row["content"] == message["text"]
    revisions = [frame["data"]["revision"] for frame in h.frames if frame["type"] == "waiting_messages"]
    assert revisions == sorted(set(revisions)) and h.frames[-1]["data"].get("messages", []) == []
    # The answer was lost: the repeat is told of the turn, and nothing starts.
    service.sweep()
    again = _send(h, "look at this", "req-2",
                  attachments=[{"type": "image", "media_type": "image/png", "filename": "dot.png", "data": PIXEL}])
    assert again["data"]["code"] == "request_admitted" and h.provider.call_count == 2


def test_a_start_cut_off_after_its_admission_is_not_repeated(h):  # noqa: F811
    _busy(h)
    _send(h, "second", "req-2")
    _send(h, "third", "req-3")
    h.provider.add_response(ScriptedText("second reply"))
    _free(h)
    # The Worker ended between the admission of the turn and the change of the list.
    remove, waiting_messages.remove = waiting_messages.remove, lambda *_a, **_k: None
    try:
        service.sweep()
        _wait(lambda: h.provider.call_count == 2 and _idle(h))
    finally:
        waiting_messages.remove = remove
    assert [entry["state"] for entry in waiting_messages.read(h.session_id)["entries"]] == ["starting", "waiting"]
    # And one ended before the admission: that message waits again.
    waiting_messages.change(h.session_id, lambda content: content["entries"][1].update(state="starting"))
    h.provider.add_response(ScriptedText("third reply"))
    _swept(h, lambda: not _list(h))
    assert _user_texts(h) == ["first", "second", "third"] and h.provider.call_count == 3


def test_a_message_for_now_is_read_by_the_running_turn_once(h):  # noqa: F811
    _busy(h, ScriptedToolCall("first", {}, "call-1"))
    _wait(lambda: h.store.list_nonterminal(session_id=h.session_id)[0].status is ExecutionStatus.RUNNING)
    sent = _send(h, "also this", "req-2", now=True)["data"]["message"]
    assert sent["state"] == "into_turn"
    h.provider.add_response(ScriptedText("read both"))
    _free(h)
    _swept(h, lambda: not _list(h))
    assert _user_texts(h).count("also this") == 1 and h.provider.call_count == 2
    (row,) = [row for row in h.sessions.get_messages(h.session_id) if row["content"] == "also this"]
    assert row["client_request_id"] == "req-2" and row["steering"] is True
    repeat = _send(h, "also this", "req-2", now=True)["data"]
    assert (repeat["code"], repeat["original_msg_id"]) == ("request_admitted", row["id"])


def _in_a_tool(h) -> None:  # noqa: F811
    """A turn whose tool runs until it is released: it reads a message only after that."""
    h.tools.blocked.add("first")
    h.provider.add_response(ScriptedToolCall("first", {}, "call-1"))
    assert _send(h, "first", "req-1")["type"] == "chat_ack"
    _wait(lambda: h.tools.calls)


def test_a_message_for_now_that_the_turn_did_not_read_is_the_next_turn(h):  # noqa: F811
    _in_a_tool(h)
    assert _send(h, "also this", "req-2", now=True)["data"]["message"]["state"] == "into_turn"
    h.store.withdraw_steer(_entry(h, "req-2")["steer"]["command_id"])   # as a turn that ends refuses it
    service.sweep()
    assert [(m["state"], m["waits_for"]) for m in _list(h)] == [("waiting", "turn")]
    h.provider.add_response(ScriptedText("first reply"))
    h.provider.add_response(ScriptedText("second reply"))
    h.tools.release["first"].set()
    _free(h)
    _swept(h, lambda: not _list(h))
    assert _user_texts(h) == ["first", "also this"] and h.provider.call_count == 3


def test_a_stop_of_the_turn_holds_the_message_it_had_not_read(h):  # noqa: F811
    _in_a_tool(h)
    _send(h, "also this", "req-2", now=True)
    _send(h, "afterwards", "req-3")
    (execution,) = h.store.list_nonterminal(session_id=h.session_id)
    _command(h, "execution.cancel", execution, "stop-1")
    h.tools.release["first"].set()
    _free(h)
    h.provider.add_response(ScriptedText("second reply"))
    _swept(h, lambda: [m["id"] for m in _list(h)] == ["req-2"])
    assert [(m["state"], m["code"]) for m in _list(h)] == [("held", "stopped")]
    assert _user_texts(h) == ["first", "afterwards"]


def test_a_stop_and_the_person_keep_messages_from_starting(h):  # noqa: F811
    from openprogram.interfaces.server.websocket_actions import runtime

    _busy(h)
    for number in (2, 3, 4):
        _send(h, f"message {number}", f"req-{number}")
    # The stop that names the send holds it, and leaves no mark for a later start.
    stop = _WebSocket()
    asyncio.run(runtime.ACTIONS["execution.cancel"](stop, {
        "type": "execution.command", "action": "execution.cancel", "command_id": "stop-1", "expected_version": 0,
        "session_id": h.session_id, "client_request_id": "req-2", "payload": {}}))
    assert stop.frames[-1]["command"]["status"] == "marked"
    _change(h, "req-3", "withdraw")
    assert _send(h, "message 3", "req-3")["data"]["code"] == "request_withdrawn"
    client = _WebSocket()
    assert _change(h, "req-4", "edit", client)["messages"][-1]["editing"] is True
    assert [(m["id"], m["state"], m.get("code")) for m in _list(h)] == [
        ("req-2", "held", "stopped"), ("req-4", "waiting", None)]
    _free(h)
    service.sweep()
    assert h.provider.call_count == 1 and not waiting_messages.in_line(h.session_id)

    # The edit is sent: the message goes with its new words. One released goes too.
    h.provider.add_response(ScriptedText("second reply"))
    h.provider.add_response(ScriptedText("third reply"))
    _change(h, "req-4", "edit", client, text="message four")
    _swept(h, lambda: [m["id"] for m in _list(h)] == ["req-2"])
    _change(h, "req-2", "release")
    _swept(h, lambda: not _list(h))
    assert _user_texts(h) == ["first", "message four", "message 2"]
    assert _change(h, "req-2", "edit", text="too late")["code"] == "waiting_message_gone"


def test_a_message_goes_to_the_branch_it_was_sent_on(two_branches):  # noqa: F811
    b = two_branches
    names = {"session_id": b.session_id, "wait": True, "permission_mode": "bypass", "expected_branch_id": b.branch_a}
    gate = b.provider.gate("on one")
    assert _send(b, "on one", "req-1", **names)["type"] == "chat_ack"
    assert b.provider.entered["on one"].wait(30)
    # Another branch was selected before the messages arrived: they still go to the one they name.
    b.sessions.set_head(b.session_id, "r2")
    assert b.sessions.get_session(b.session_id)["active_branch_id"] == b.branch_b
    for request_id, text in (("req-2", "on two"), ("req-3", "on three")):
        assert _send(b, text, request_id, **names)["data"]["message"]["branch_id"] == b.branch_a
    assert not waiting_messages.in_line(b.session_id) and waiting_messages.in_line(b.session_id, b.branch_a)
    b.provider.gate("on two").set()
    gate.set()
    _swept(b, lambda: [m["id"] for m in _list(b)] == ["req-3"])
    b.provider.gate("on three").set()
    _swept(b, lambda: not _list(b))
    assert "reply to on one" in " ".join(b.provider.contexts["on two"])
    assert b.sessions.get_session(b.session_id)["active_branch_id"] == b.branch_b


def test_a_message_of_a_deleted_branch_is_held(h):  # noqa: F811
    _busy(h)
    _send(h, "second", "req-2")
    waiting_messages.change(h.session_id, lambda content: content["entries"][0].update(branch_id="deleted"))
    _free(h)
    service.sweep()
    assert service.sweep() is None
    assert [(m["state"], m["code"]) for m in _list(h)] == [("held", "branch_gone")]


def test_an_edit_ends_with_its_connection_and_files_can_be_dropped(h, monkeypatch):  # noqa: F811
    _busy(h)
    pictures = [{"type": "image", "media_type": "image/png", "filename": name, "data": data}
                for name, data in (("a.png", PIXEL), ("b.png", PIXEL[:-4] + "AAAA"))]
    files = _send(h, "two files", "req-2", attachments=pictures)["data"]["message"]["files"]
    client = _WebSocket()
    _change(h, "req-2", "edit", client)
    waiting_messages.end_edits_of(client)
    assert "editing" not in _list(h)[0]
    data = _change(h, "req-2", "edit", text="one file", files=[files[1]["path"]])
    (message,) = data["messages"]
    assert [file["name"] for file in message["files"]] == ["b.png"] and message["text"].startswith("one file")
    assert [file["name"] for file in _entry(h, "req-2")["files"]] == ["b.png"]
    assert _change(h, "req-2", "edit", text="", files=[])["code"] == "empty_message"
    # What nobody named goes after a week; a message that waits longer keeps its files.
    folder = h.sessions._session_dir(h.session_id)
    path = Path(_entry(h, "req-2")["files"][0]["path"])
    monkeypatch.setattr(removal, "now", lambda: time.time_ns() // 1_000_000 + 8 * 24 * 3600 * 1000)
    os.utime(path, (1, 1))
    removal.sweep_files(record_at(folder))
    assert path.is_file()
    _change(h, "req-2", "withdraw")
    removal.sweep_files(record_at(folder))
    assert not path.exists()
    _free(h)


def test_order_limit_and_archive(h, monkeypatch):  # noqa: F811
    from openprogram.runtime.conversation import limit_continuation

    _busy(h)
    monkeypatch.setattr(waiting_messages, "MAX_WAITING", 2)
    _send(h, "second", "req-2")
    _send(h, "third", "req-3")
    assert _send(h, "fourth", "req-4")["data"]["code"] == "waiting_full"
    assert [m["id"] for m in _change(h, "req-3", "move", before="req-2")["messages"]] == ["req-3", "req-2"]
    reset = time.time() + 600
    monkeypatch.setattr(limit_continuation, "messages_wait_until", lambda *_a: reset)
    _free(h)
    assert service.sweep() == pytest.approx(reset)
    assert {(m["waits_for"], m["until"]) for m in _list(h)} == {("limit", reset)}
    assert not waiting_messages.in_line(h.session_id)
    # Archived, it waits as long as that lasts and is not brought back by the message.
    monkeypatch.setattr(limit_continuation, "messages_wait_until", lambda *_a: None)
    h.sessions.update_session(h.session_id, archived=True)
    service.sweep()
    assert {m["waits_for"] for m in _list(h)} == {"archived"} and h.provider.call_count == 1
    h.sessions.update_session(h.session_id, archived=False)
    for reply in ("one", "two"):
        h.provider.add_response(ScriptedText(reply))
    _swept(h, lambda: not _list(h))
    assert _user_texts(h) == ["first", "third", "second"]


def test_messages_are_held_together_when_the_key_has_no_credit_left(h, monkeypatch):  # noqa: F811
    from openprogram.interfaces.server import owner_notices
    from openprogram.state.messages.failure_text import headline

    spent = {"cause": "quota_exhausted", "resets_at": None}
    said, said_zh = headline("rate_limit", spent)
    notified = []
    monkeypatch.setattr(owner_notices, "tell", lambda kind, key, body, **_k: notified.append((key, body, body.zh)))
    _busy(h, ScriptedError("429 insufficient_quota", error_reason="rate_limit", cause=spent))
    _send(h, "second", "req-2")
    _send(h, "third", "req-3")
    _free(h)
    _swept(h, lambda: {m["state"] for m in _list(h)} == {"held"})
    assert _user_texts(h) == ["first"] and len(_list(h)) == 2
    assert {(m["code"], m["note"]) for m in _list(h)} == {("model_unavailable", said)}
    waiting = [notice for notice in notified if notice[0].startswith("waiting:")]
    assert len(waiting) == 1 and said in waiting[0][1] and said_zh in waiting[0][2]
    # The person topped up and lets them go.
    for reply in ("one", "two"):
        h.provider.add_response(ScriptedText(reply))
    _change(h, "req-2", "release")
    _change(h, "req-3", "release")
    _swept(h, lambda: not _list(h))
    assert _user_texts(h) == ["first", "second", "third"]


def test_a_failing_start_is_tried_again_and_a_refused_one_is_held(h, monkeypatch):  # noqa: F811
    from openprogram.interfaces.server import owner_notices
    from openprogram.runtime.jobs import notices

    notified = []
    monkeypatch.setattr(owner_notices, "tell", lambda kind, _key, body, **_k: notified.append((kind, body)))
    _busy(h)
    kept = _send(h, "picture", "req-2", attachments=[
        {"type": "image", "media_type": "image/png", "filename": "gone.png", "data": PIXEL}])
    _send(h, "words", "req-3")
    _free(h)
    Path(_entry(h, "req-2")["files"][0]["path"]).unlink()
    monkeypatch.setattr(notices, "next_try", lambda _n: time.time())
    from openprogram.interfaces.server.websocket_actions.chat import turn

    opened, failures = turn._open_session, []

    def fails_once(*args):
        if not failures:
            failures.append(1)
            raise OSError("disk")
        return opened(*args)

    monkeypatch.setattr(turn, "_open_session", fails_once)
    h.provider.add_response(ScriptedText("second reply"))
    _swept(h, lambda: [m["id"] for m in _list(h)] == ["req-2"])
    (message,) = _list(h)
    assert (message["state"], message["code"]) == ("held", "attachment_refused") and message["note"]
    assert [kind for kind, body in notified if message["note"] in body] == ["attention"] and failures and _user_texts(h) == ["first", "words"]
    assert kept["data"]["message"]["id"] == "req-2"


def test_a_command_that_has_run_is_not_run_again_by_another_try(h, monkeypatch):  # noqa: F811
    from openprogram.runtime.conversation.turn_admission import local_commands

    ran = []

    def goal(_command, _session_id, **_kwargs):
        ran.append(1)
        return local_commands.LocalOutcome("goal", "Goal saved", send_text="write the file", starts_goal=True)

    monkeypatch.setattr(local_commands, "run", goal)
    _busy(h)
    assert _send(h, "/goal write the file", "req-2")["type"] == "chat_waiting"
    _free(h)
    reserve, refusals = h.server.reserve_operation, []

    def locked_once(*args, **kwargs):
        if not refusals:
            refusals.append(1)
            return {"code": "conversation_locked", "error": "locked"}, None
        return reserve(*args, **kwargs)

    monkeypatch.setattr(h.server, "reserve_operation", locked_once)
    h.provider.add_response(ScriptedText("written"))
    _swept(h, lambda: not _list(h))
    assert ran == refusals == [1] and _user_texts(h) == ["first", "write the file"]
    (row,) = [row for row in h.sessions.get_messages(h.session_id) if row.get("client_request_id") == "req-2"]
    assert row["starts_goal"] is True


def test_a_setting_changed_while_the_message_waits_is_kept(h, monkeypatch, tmp_path):  # noqa: F811
    from openprogram.runtime.conversation.session_settings import session_config

    monkeypatch.setattr(session_config, "save_session_run_config", save_session_run_config)
    one, two = str(tmp_path / "one"), str(tmp_path / "two")
    for folder in (one, two):
        os.mkdir(folder)
    save_session_run_config(h.session_id, additional_working_dirs=[one], web_search=True)
    _busy(h)
    _send(h, "second", "req-2", additional_working_dirs=[one], web_search=True, thinking_effort="high")
    save_session_run_config(h.session_id, additional_working_dirs=[one, two], web_search=False)
    h.provider.add_response(ScriptedText("second reply"))
    _free(h)
    _swept(h, lambda: not _list(h))
    row = h.sessions.get_session(h.session_id)
    assert _user_texts(h) == ["first", "second"]
    # What was not changed meanwhile is as the message brought it.
    assert (row["additional_working_dirs"], row["web_search"], row["thinking_effort"]) == ([one, two], False, "high")


def test_a_file_attached_by_its_path_is_kept_when_the_message_waits(h, monkeypatch):  # noqa: F811
    monkeypatch.setattr(service, "files_of_this_computer", lambda _session_id, text: text.replace("/here/", "/kept/"))
    marker = '@json "/here/{}.txt"'
    _busy(h)
    _send(h, "read " + marker.format("a"), "req-2")
    assert _entry(h, "req-2")["text"] == 'read @json "/kept/a.txt"'
    _change(h, "req-2", "edit", text="read " + marker.format("b"), files=[])
    assert _entry(h, "req-2")["text"] == 'read @json "/kept/b.txt"'
    # A limited caller may name a file here, and it is not read for it: not either when the owner edits.
    waiting_messages.change(h.session_id, lambda content: content["entries"][0].update(
        authority={"kind": "pat", "principal_id": "someone", "scopes": ["chat"]}))
    _change(h, "req-2", "edit", text="read " + marker.format("c"), files=[])
    assert _entry(h, "req-2")["text"] == 'read @json "/here/c.txt"'
    _change(h, "req-2", "withdraw")
    _free(h)


def test_a_turn_of_another_process_is_looked_at_again_soon(h):  # noqa: F811
    from openprogram.host._platform.processes import process_start_token

    _busy(h)
    _send(h, "second", "req-2")
    assert service.sweep() == math.inf      # the end of a turn of this process is signalled
    (execution,) = h.store.list_nonterminal(session_id=h.session_id)
    other = {"instance": "another", "pid": os.getppid(), "started": process_start_token(os.getppid())}

    def owned_by(owner: dict) -> None:
        with h.store._transaction() as connection:
            connection.update("executions", {"owner_lease_json": json.dumps(owner)}, execution_id=execution.execution_id)

    owned_by({**execution.owner_lease, "process_owner": other})
    assert time.time() < service.sweep() < time.time() + 5
    assert [message["waits_for"] for message in _list(h)] == ["turn"]
    owned_by(execution.owner_lease)
    _change(h, "req-2", "withdraw")
    _free(h)


def test_the_list_names_the_models_of_a_message_to_several(h):  # noqa: F811
    _busy(h)
    _send(h, "to both", "req-2")
    models = {"columns": [{"model": "lab/one"}, {"model": "lab/two"}], "tools": "none"}
    waiting_messages.change(h.session_id, lambda content: waiting_messages.find(
        content, "req-2")["frame"].update(compare=models))
    assert [message["compare"] for message in _list(h)] == [models]
    _change(h, "req-2", "withdraw")
    _free(h)


def test_commands_that_start_no_turn_and_older_clients_never_wait(h):  # noqa: F811
    _busy(h)
    assert _send(h, "/goal pause", "req-2")["type"] != "chat_waiting"
    old = _send(h, "older client", "req-3", wait=False)["data"]
    assert (old["code"], old["retry_query"]) == ("run_active", "older client") and not _list(h)
    # What nobody typed gives way to a message in line.
    assert _send(h, "/review", "req-4")["type"] == "chat_waiting"
    from openprogram.runtime.conversation.run_control import priority

    assert priority.user_waiting(h.session_id)
    _change(h, "req-4", "withdraw")
    assert not waiting_messages.in_line(h.session_id)
    _free(h)


def test_a_limited_caller_changes_only_its_own_messages(h):  # noqa: F811
    _busy(h)
    _send(h, "from the owner", "req-2")
    guest = _WebSocket()
    guest.scope = {"state": {"authority": {"kind": "pat", "principal_id": "someone", "scopes": ["chat"]}}}
    assert _change(h, "req-2", "withdraw", guest)["code"] == "forbidden"
    assert [m["id"] for m in _list(h)] == ["req-2"]
    _change(h, "req-2", "withdraw")
    _free(h)


def test_the_worker_loop_starts_a_message_as_soon_as_the_turn_ends(h, monkeypatch):  # noqa: F811
    from openprogram.runtime import interface_link
    from openprogram.runtime.jobs import notices

    monkeypatch.setattr(interface_link, "start_waiting_messages", service.sweep)
    monkeypatch.setattr(notices, "sweep", lambda: None)
    _busy(h)
    _send(h, "second", "req-2")
    stop = threading.Event()
    loop = threading.Thread(target=lambda: asyncio.run(notices.run_job_notices(_Stop(stop))), daemon=True)
    h.provider.add_response(ScriptedText("second reply"))
    loop.start()
    try:
        _free(h)
        _wait(lambda: not _list(h) and h.provider.call_count == 2, timeout=8)
    finally:
        stop.set()
        notices.announce_due()
        loop.join(10)
    _wait(lambda: _idle(h))
    assert json.dumps(_user_texts(h)) == json.dumps(["first", "second"])


class _Stop:
    """The stop event of the loop, set from another thread."""

    def __init__(self, event: threading.Event) -> None:
        self._event = event

    def is_set(self) -> bool:
        return self._event.is_set()

    async def wait(self) -> None:
        while not self._event.is_set():
            await asyncio.sleep(0.05)
