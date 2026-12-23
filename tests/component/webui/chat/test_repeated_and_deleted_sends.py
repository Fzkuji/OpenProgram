"""A repeated send, and a send to a deleted conversation.

A client that lost its connection before the ``chat_ack`` repeats the send
with the same ``client_request_id``: it is answered ``request_admitted``
with the first one's execution while it runs, after it ends, and after a
restart. Until the first admission can be confirmed, the answer is
``request_pending``. A Worker that stopped between
the admission and the write of the message writes it when it starts again.
A deleted conversation starts no turn, however the deletion and the send
interleave.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from types import SimpleNamespace

import pytest

from openprogram.runtime.execution import AttemptStore, ExecutionStore, RuntimeControlService
from openprogram.runtime.execution.driver import DriverRegistry
from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.state.store.session import session_store
from openprogram.state.store.session.session_store import SessionStore
from tests.component.agent.execution.test_agent_continuation_real import (  # noqa: F401
    _WebSocket,
    _wait,
    real_agent_chat,
)
from tests.component.providers.scripted_provider import ScriptedText


async def _handle(h, text: str, client_request_id: str | None, **fields) -> dict:
    """Handle one send and return the frame that answers it."""
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    ws = _WebSocket()
    await handle_chat(ws, {
        "text": text, "session_id": h.session_id, "permission_mode": "bypass",
        **({"client_request_id": client_request_id} if client_request_id else {}), **fields,
    })
    return next(frame for frame in ws.frames
                if frame["type"] == "chat_ack" or frame["data"].get("type") == "error")


def _send(h, text: str, client_request_id: str | None, **fields) -> dict:
    """Send, wait for the turn to end and return the frame that answers the send."""
    frame = asyncio.run(_handle(h, text, client_request_id, **fields))
    _wait(lambda: not h.server._is_run_active(h.session_id))
    return frame


def _user_texts(h) -> list[str]:
    return [m["content"] for m in h.sessions.get_messages(h.session_id) if m["role"] == "user"]


@pytest.mark.parametrize("restarted", [False, True])
def test_a_send_repeated_after_its_turn_ended_is_that_send(real_agent_chat, monkeypatch, restarted):  # noqa: F811
    h = real_agent_chat
    h.provider.add_response(ScriptedText("first"))
    h.provider.add_response(ScriptedText("second"))
    first = _send(h, "do it", "req-1")
    assert first["type"] == "chat_ack"
    if restarted:
        reopened = ExecutionStore(h.store.path)
        monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: reopened)

    repeat = _send(h, "do it", "req-1", request_id="new-connection")["data"]
    assert (repeat["code"], repeat["client_request_id"], repeat["execution_id"]) == (
        "request_admitted", "req-1", first["data"]["execution_id"])
    assert repeat["original_msg_id"] == first["data"]["msg_id"]
    assert repeat["status"] == "completed" and repeat["status_version"] > 0
    conflict = _send(h, "other input", "req-1")["data"]
    assert (conflict["code"], conflict["execution_id"]) == ("request_conflict", repeat["execution_id"])
    assert "admitted_branch_id" not in conflict
    moved = _send(h, "do it", "req-1", request_id="another", expected_branch_id="elsewhere")["data"]
    assert moved["code"] == "request_conflict" and "admitted_branch_id" not in moved
    for reply in (repeat, conflict, moved):
        assert "retry_query" not in reply and "client_request_fingerprint" not in reply
        assert "other input" not in str(reply) and "do it" not in str(reply)
    assert (_user_texts(h), h.provider.call_count) == (["do it"], 1)

    # The same words under a new id are a second message.
    assert _send(h, "do it", "req-2")["type"] == "chat_ack"
    assert (_user_texts(h), h.provider.call_count) == (["do it", "do it"], 2)


def _is_repeat_of(frame: dict, first: dict) -> bool:
    """The repeat is answered as the send it repeats, and no client queues it."""
    data = frame["data"]
    return (data.get("code"), data.get("execution_id"), "retry_query" in data) == (
        "request_admitted", first["data"]["execution_id"], False)


def test_a_send_repeated_while_its_turn_runs_is_that_send(real_agent_chat):  # noqa: F811
    h = real_agent_chat
    h.provider.add_response(ScriptedText("first"))
    h.provider.block_calls.add(0)
    first = asyncio.run(_handle(h, "do it", "req-1"))
    assert h.provider.entered.wait(30)
    repeat = asyncio.run(_handle(h, "do it", "req-1"))
    h.provider.release.set()
    _wait(lambda: not h.server._is_run_active(h.session_id))
    assert _is_repeat_of(repeat, first)
    assert (_user_texts(h), h.provider.call_count) == (["do it"], 1)


def test_a_send_that_arrives_twice_at_once_is_one_send(real_agent_chat, monkeypatch):  # noqa: F811
    """The repeat arrives while the first is prepared: it waits for the
    outcome and names the execution, which did not exist when it came."""
    from openprogram.interfaces.server.websocket_actions.chat import turn

    h = real_agent_chat
    h.provider.add_response(ScriptedText("first"))
    original = turn._persist_turn_attachments

    async def slow(*args):
        await asyncio.sleep(0.2)
        await original(*args)

    monkeypatch.setattr(turn, "_persist_turn_attachments", slow)

    async def both():
        return await asyncio.gather(_handle(h, "do it", "req-1"), _handle(h, "do it", "req-1"))

    frames = asyncio.run(both())
    _wait(lambda: not h.server._is_run_active(h.session_id))
    first = next(frame for frame in frames if frame["type"] == "chat_ack")
    repeat = next(frame for frame in frames if frame is not first)
    assert _is_repeat_of(repeat, first)
    assert (_user_texts(h), h.provider.call_count) == (["do it"], 1)


def test_an_id_stored_without_its_input_does_not_authorize_a_new_send(tmp_path, monkeypatch):
    from openprogram.interfaces.server.websocket_actions.chat.turn_repeat import admitted_send
    from tests.component.execution.control.test_stop_by_request import SESSION, _admit, _world

    store, _ = _world(tmp_path, monkeypatch)
    _admit(store, "old-request", execution_id="old-execution")
    assert store.execution_for_request(SESSION, "old-request") == "old-execution"
    refusal = admitted_send(SESSION, "old-request", "unverified")
    assert refusal["code"] == "request_conflict" and set(refusal) == {"code", "error"}


def test_a_timed_out_duplicate_can_only_read_a_receipt(real_agent_chat, monkeypatch):  # noqa: F811
    from openprogram.interfaces.server.routes import chat_branches
    from openprogram.interfaces.server.websocket_actions.chat import turn_repeat

    h = real_agent_chat
    h.provider.add_response(ScriptedText("done"))
    first = _send(h, "original", "committed")["data"]
    monkeypatch.setattr(turn_repeat, "FIRST_ATTEMPT_WAIT_SECONDS", 0)
    monkeypatch.setattr(h.server, "_get_or_create_session", lambda *a, **kw: pytest.fail("session reopened"))

    async def check():
        # The owner still holds its key, but its admission already committed.
        async with turn_repeat.one_attempt_at_a_time(h.session_id, "committed"):
            replay = await _handle(h, "original", "committed")
            conflict = await _handle(h, "changed", "committed")
            assert replay["data"]["code"] == "request_admitted"
            assert replay["data"]["execution_id"] == first["execution_id"]
            assert conflict["data"]["code"] == "request_conflict"

        # No durable receipt and no slot yet. Neither a duplicate chat send
        # nor an edit can pass this point to open a session or fork the DAG.
        async with turn_repeat.one_attempt_at_a_time(h.session_id, "inflight"):
            pending = await _handle(h, "new message", "inflight")
            edit = await chat_branches.post_chat_edit({
                "session_id": h.session_id, "msg_id": first["msg_id"],
                "content": "replacement", "client_request_id": "inflight",
            })
            assert edit.status_code == 409
            for refusal in (pending["data"], json.loads(edit.body)):
                assert refusal["code"] == "request_pending" and refusal["retry_after_ms"] == 1000
                assert "execution_id" not in refusal and "retry_query" not in refusal

    asyncio.run(check())
    assert (_user_texts(h), h.provider.call_count) == (["original"], 1)


def test_cancellation_only_releases_a_key_after_its_writer_finishes(monkeypatch):
    from openprogram.interfaces.server.websocket_actions.chat import turn_repeat

    entered, release = threading.Event(), threading.Event()
    key = ("test-session", "cancelled-writer")
    calls = []

    def writing(*, lookup_only=False):
        calls.append(lookup_only)
        if not lookup_only:
            entered.set()
            assert release.wait(10)
        return lookup_only

    async def check():
        owner = asyncio.create_task(turn_repeat.run_one_attempt(*key, writing))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            waiter = asyncio.create_task(turn_repeat.run_one_attempt(*key, writing))
            await asyncio.sleep(0)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            owner.cancel()
            await asyncio.sleep(0)
            assert not owner.done()
            monkeypatch.setattr(turn_repeat, "FIRST_ATTEMPT_WAIT_SECONDS", 0)
            # A second event loop must not steal a disconnected writer's key.
            assert await asyncio.to_thread(asyncio.run, turn_repeat.run_one_attempt(*key, writing))
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await owner
        async with turn_repeat.one_attempt_at_a_time(*key) as permitted:
            assert permitted

    asyncio.run(check())
    assert calls == [False, True]


def test_a_repeat_whose_first_attempt_is_refused_is_the_send_that_counts(real_agent_chat, monkeypatch):  # noqa: F811
    from openprogram.interfaces.server.websocket_actions.chat import turn
    from openprogram.runtime.conversation.production_driver import AgentDriverError

    h = real_agent_chat
    h.provider.add_response(ScriptedText("first"))
    original, calls = turn._admit_turn, []

    def refused_once(*args):
        calls.append(None)
        if len(calls) == 1:
            h.server._release_run_reservation(h.session_id, args[3])
            raise AgentDriverError("input_too_large", "refused")
        return original(*args)

    monkeypatch.setattr(turn, "_admit_turn", refused_once)

    async def both():
        return await asyncio.gather(_handle(h, "do it", "req-1"), _handle(h, "do it", "req-1"))

    frames = asyncio.run(both())
    _wait(lambda: not h.server._is_run_active(h.session_id))
    assert [frame["data"].get("code") for frame in frames] == ["input_too_large", None]
    assert (_user_texts(h), h.provider.call_count) == (["do it"], 1)


@pytest.mark.parametrize("still_admitting", [False, True])
@pytest.mark.parametrize("lost", ["recording", "permission"])
def test_a_repeat_is_recognised_before_its_content_is_read_again(real_agent_chat, monkeypatch, lost, still_admitting):  # noqa: F811
    """What the first attempt used can be gone since: a refusal for that
    would say that nothing ran, and the message would run a second time."""
    from openprogram.interfaces.server.websocket_actions.chat import turn_repeat, turn_request
    from openprogram.interfaces.server.websocket_actions.chat.message_input import MessageRefused

    h = real_agent_chat
    h.provider.add_response(ScriptedText("done"))
    fields = {"recording": "abc"} if lost == "recording" else {"turn_permission_mode": "ask"}
    monkeypatch.setattr(turn_request, "_with_recording", lambda text, _id: (text, {}, []))
    first = _send(h, "do it", "req-1", **fields)
    assert first["type"] == "chat_ack"

    def gone(_text, _id):
        raise MessageRefused("recording_unavailable", "The recording no longer exists")

    monkeypatch.setattr(turn_request, "_with_recording", gone)
    monkeypatch.setattr(turn_request, "_permitted_overrides", lambda _ws, overrides: (overrides, lost == "permission"))
    refused = {"recording": "recording_unavailable", "permission": "permission_mode_forbidden"}[lost]

    async def repeats():
        if not still_admitting:
            return [await _handle(h, "do it", request_id, **fields) for request_id in ("req-1", "req-2")]
        monkeypatch.setattr(turn_repeat, "FIRST_ATTEMPT_WAIT_SECONDS", 0)
        async with turn_repeat.one_attempt_at_a_time(h.session_id, "req-2"):
            return [await _handle(h, "do it", request_id, **fields) for request_id in ("req-1", "req-2")]

    repeat, other = asyncio.run(repeats())
    assert _is_repeat_of(repeat, first)
    assert other["data"]["code"] == ("request_pending" if still_admitting else refused)
    assert h.provider.call_count == 1


def test_sends_without_an_id_are_separate_sends(real_agent_chat):  # noqa: F811
    h = real_agent_chat
    for _ in range(2):
        h.provider.add_response(ScriptedText("done"))
        assert _send(h, "do it", None)["type"] == "chat_ack"
    assert (_user_texts(h), h.provider.call_count) == (["do it", "do it"], 2)


def test_a_repeat_admitted_while_it_was_being_prepared_is_refused(real_agent_chat, monkeypatch):  # noqa: F811
    """Both copies pass the first look before either is admitted."""
    from openprogram.interfaces.server.websocket_actions.chat import turn

    h = real_agent_chat
    h.provider.add_response(ScriptedText("first"))
    monkeypatch.setattr(turn, "refusal_before_open", lambda *_a: {})
    assert _send(h, "do it", "req-1")["type"] == "chat_ack"
    assert _send(h, "do it", "req-1")["data"]["code"] == "request_admitted"
    assert (_user_texts(h), h.provider.call_count) == (["do it"], 1)


def test_a_repeat_of_a_send_whose_message_was_not_written_keeps_the_text(real_agent_chat, monkeypatch):  # noqa: F811
    h = real_agent_chat

    def full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(h.server, "_append_msg", full)
        with pytest.raises(OSError):
            _send(h, "do it", "req-1")
    assert _send(h, "do it", "req-1")["data"]["code"] == "send_not_saved"
    assert _user_texts(h) == []


def test_a_repeat_of_a_failed_turn_that_a_retry_replaced_is_that_send(real_agent_chat, monkeypatch):  # noqa: F811
    """The retry removes the failed turn's messages; the send was stored, and
    sent again it would run beside its retry."""
    from openprogram.interfaces.server.routes import chat_branches

    h = real_agent_chat
    first = _send(h, "do it", "req-1")  # no scripted reply: the turn fails
    assert h.store.get_execution(first["data"]["execution_id"]).status is ExecutionStatus.FAILED
    monkeypatch.setitem(h.server._sessions, h.session_id, {"id": h.session_id, "messages": []})
    monkeypatch.setattr(h.server, "_save_session", lambda *_a, **_k: None)
    monkeypatch.setattr(h.server, "_append_msg", _write(h))
    h.provider.add_response(ScriptedText("done"))
    asyncio.run(chat_branches.post_chat_retry(
        {"session_id": h.session_id, "msg_id": first["data"]["msg_id"]}))
    _wait(lambda: not h.server._is_run_active(h.session_id))
    assert not h.sessions.message_exists(h.session_id, first["data"]["msg_id"])
    calls = h.provider.call_count
    assert _is_repeat_of(_send(h, "do it", "req-1"), first)
    assert (_user_texts(h), h.provider.call_count) == (["do it"], calls)


class _ProcessStopped(BaseException):
    """Stands for the end of the process: nothing after it runs."""


def _stop_before_the_message(h, monkeypatch, send) -> str:
    """Run ``send`` in a process that stops after the admission and before the
    message is written, then open the stores as the next Worker does.
    Returns the admitted execution's id."""
    from openprogram.interfaces.server.websocket_actions.chat import turn
    from openprogram.runtime.conversation.production_driver import AgentProductionDriver
    from openprogram.runtime.execution import process_owner

    stopped = []

    def stop(*_args, **_kwargs):
        stopped.append(True)
        raise _ProcessStopped

    with monkeypatch.context() as patch:
        patch.setattr(turn, "_commit_user_message", stop)
        patch.setattr(h.server, "_append_msg", stop)
        # What the stopped process would still have written on its way out.
        patch.setattr(AgentProductionDriver, "fail_admission", lambda *_a, **_k: False)
        with contextlib.suppress(_ProcessStopped):
            send()
    assert stopped
    with h.server._running_tasks_lock:
        for key in [key for key in h.server._run_slots if key[0] == h.session_id]:
            h.server._run_slots.pop(key)
    monkeypatch.setattr(process_owner, "_instance", None)
    h.sessions.close()
    h.sessions = SessionStore(h.sessions.root_path)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: h.sessions)
    monkeypatch.setattr(session_store.shared, "_default_store", h.sessions)
    store = ExecutionStore(h.store.path)
    control = RuntimeControlService(store, AttemptStore(store), DriverRegistry())
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: store)
    monkeypatch.setattr("openprogram.runtime.execution.default_control_service", lambda: control)

    async def activate(attempt, activation):
        driver = AgentProductionDriver(store, control_service=control, question_registry=h.registry)
        return await driver.activate(attempt, activation)

    control.activator = activate
    h.store, h.control = store, control
    (execution,) = store.list_nonterminal(session_id=h.session_id)
    return execution.execution_id


def _restart(h, execution_id: str) -> None:
    from openprogram.runtime.execution.recovery.restart import reconcile

    h.control.recover_startup()
    reconcile(SimpleNamespace(_execution_store=h.store, _execution_control=h.control))
    _wait(lambda: h.store.get_execution(execution_id).status is ExecutionStatus.COMPLETED,
          detail=lambda: str(h.store.get_execution(execution_id)))


def test_a_message_lost_with_the_process_is_written_when_its_turn_restarts(real_agent_chat, monkeypatch):  # noqa: F811
    h = real_agent_chat
    h.provider.add_response(ScriptedText("earlier reply"))
    _send(h, "earlier", "req-0")
    h.provider.add_response(ScriptedText("done"))
    execution_id = _stop_before_the_message(
        h, monkeypatch, lambda: asyncio.run(_handle(h, "do it", "req-1")))
    assert _user_texts(h) == ["earlier"]

    # Before the restart is decided, and while the turn waits for it.
    first = {"data": {"execution_id": execution_id}}
    assert _is_repeat_of(asyncio.run(_handle(h, "do it", "req-1")), first)
    h.control.recover_startup()
    assert h.store.get_execution(execution_id).status is ExecutionStatus.PAUSED
    assert _is_repeat_of(asyncio.run(_handle(h, "do it", "req-1")), first)
    assert (_user_texts(h), h.provider.call_count) == (["earlier"], 1)

    _restart(h, execution_id)
    assert _is_repeat_of(asyncio.run(_handle(h, "do it", "req-1")), first)
    assert (_user_texts(h), h.provider.call_count) == (["earlier", "do it"], 2)
    saved = h.store.get_execution_input(execution_id)
    rows = h.sessions.get_branch(h.session_id)
    assert [row["id"] for row in rows[-2:]] == [saved.user_message_id, saved.assistant_message_id]
    assert (rows[-2]["client_request_id"], rows[-2]["origin"]) == ("req-1", "person")
    # One execution per send.
    assert len(h.store.list_inputs_for_session(h.session_id)) == 2


_PICTURE = [{
    "type": "image", "media_type": "image/png", "filename": "a.png",
    "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
}]


def test_a_lost_message_keeps_its_picture_and_is_announced_with_its_request(real_agent_chat, monkeypatch):  # noqa: F811
    """The request id is on the row from its first write: a process that
    stops right after the write leaves nothing to add."""
    from openprogram.runtime.conversation import production_driver
    from openprogram.state.store.session.session_store import SessionStore as Store

    h = real_agent_chat
    execution_id = _stop_before_the_message(
        h, monkeypatch, lambda: asyncio.run(_handle(h, "look", "req-1", attachments=_PICTURE)))
    frames, driver_type = [], production_driver.AgentProductionDriver

    async def activate(attempt, activation):
        driver = driver_type(h.store, control_service=h.control, question_registry=h.registry,
                             event_sink=frames.append)
        return await driver.activate(attempt, activation)

    h.control.activator = activate
    patched = []
    monkeypatch.setattr(Store, "merge_node_metadata", lambda _self, _sid, _node, patch: patched.append(patch))
    from openprogram.runtime.execution.recovery.restart import reconcile
    h.control.recover_startup()
    reconcile(SimpleNamespace(_execution_store=h.store, _execution_control=h.control))
    # The scripted model reads no images, so the turn itself fails.
    _wait(lambda: h.store.get_execution(execution_id).status is ExecutionStatus.FAILED)
    (row,) = [m for m in h.sessions.get_messages(h.session_id) if m["role"] == "user"]
    assert row["client_request_id"] == "req-1"
    assert [record["mime"] for record in row["media"]] == ["image/png"]
    assert not any("client_request_id" in patch for patch in patched)
    announced = [frame["data"] for frame in frames
                 if frame["type"] == "chat_ack" or frame["data"].get("type") == "user_message"]
    assert [data["client_request_id"] for data in announced] == ["req-1", "req-1"]


def _another_branch(h) -> tuple[str, str]:
    """An earlier exchange, then an edit of it selected; ``(first, second)``."""
    from openprogram.state.store.session.branch_config import branch_identity

    db, sid = h.sessions, h.session_id
    for user, reply in (("u1", "r1"), ("u2", "r2")):
        db.append_message(sid, {"id": user, "role": "user", "content": user, "predecessor": "ROOT"})
        db.set_head(sid, user)
        db.append_message(sid, {"id": reply, "role": "assistant", "content": reply, "predecessor": user})
        db.set_head(sid, reply)
    row = db.get_session(sid)
    first = next(key for key, ref in row["branch_refs"].items()
                 if ref.get("head_id") == "r1" and key != row["active_branch_id"])
    assert branch_identity(sid, "u2") == row["active_branch_id"]
    return first, row["active_branch_id"]


def test_a_lost_message_to_an_unselected_branch_is_written_on_it(real_agent_chat, monkeypatch):  # noqa: F811
    h = real_agent_chat
    first, selected = _another_branch(h)
    h.provider.add_response(ScriptedText("done"))
    execution_id = _stop_before_the_message(
        h, monkeypatch, lambda: asyncio.run(_handle(h, "do it", "req-1", branch_id=first)))
    _restart(h, execution_id)
    saved = h.store.get_execution_input(execution_id)
    row = h.sessions.get_session(h.session_id)
    assert (row["active_branch_id"], row["head_id"]) == (selected, "r2")
    assert row["branch_refs"][first]["head_id"] == saved.assistant_message_id
    assert [item["id"] for item in h.sessions.get_branch(h.session_id, saved.assistant_message_id)] == [
        "u1", "r1", saved.user_message_id, saved.assistant_message_id]


def test_a_lost_edit_is_written_as_the_edit_it_was(real_agent_chat, monkeypatch):  # noqa: F811
    from openprogram.interfaces.server.routes import chat_branches

    h = real_agent_chat
    h.provider.add_response(ScriptedText("earlier reply"))
    _send(h, "earlier", "req-0")
    (original,) = [m for m in h.sessions.get_messages(h.session_id) if m["role"] == "user"]
    monkeypatch.setitem(h.server._sessions, h.session_id, {"id": h.session_id, "messages": []})
    h.provider.add_response(ScriptedText("done"))
    execution_id = _stop_before_the_message(h, monkeypatch, lambda: _refusal_or_result(
        chat_branches.post_chat_edit, h, msg_id=original["id"], content="edited"))
    _restart(h, execution_id)
    saved = h.store.get_execution_input(execution_id)
    rows = h.sessions.get_branch(h.session_id)
    assert [(row["id"], row["content"]) for row in rows] == [
        (saved.user_message_id, "edited"), (saved.assistant_message_id, "done")]
    assert sorted(_user_texts(h)) == ["earlier", "edited"]


def test_a_lost_skill_message_is_written_with_the_text_the_model_reads(real_agent_chat, monkeypatch):  # noqa: F811
    """The admission input holds the expanded text only."""
    from openprogram.interfaces.server.websocket_actions.chat import turn

    h = real_agent_chat

    def expand(req):
        req.skill_name, req.skill_activation = "notes", "Skill body. "

    monkeypatch.setattr(turn, "_expand_skill_command", expand)
    h.provider.add_response(ScriptedText("done"))
    execution_id = _stop_before_the_message(
        h, monkeypatch, lambda: asyncio.run(_handle(h, "/skill notes tidy up", "req-1")))
    _restart(h, execution_id)
    assert (_user_texts(h), h.provider.call_count) == (["Skill body. tidy up"], 1)


def test_a_lost_message_of_a_deleted_conversation_is_not_written(real_agent_chat, monkeypatch):  # noqa: F811
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation import turn_runtime

    h = real_agent_chat
    req = TurnRequest(h.session_id, "do it", "main", "web", user_msg_id="u1", user_already_persisted=True)
    assert turn_runtime._user_message_lost(h.sessions, req, "u1")
    h.sessions.delete_session(h.session_id)
    assert not turn_runtime._user_message_lost(h.sessions, req, "u1")


def _refusal_or_result(route, h, **body) -> dict:
    response = asyncio.run(route({"session_id": h.session_id, "client_request_id": "req-1", **body}))
    return {"http_status": response.status_code, **json.loads(response.body)}


@pytest.mark.parametrize("content", [None, "edited"])
def test_a_repeated_retry_or_edit_starts_nothing(real_agent_chat, monkeypatch, content):  # noqa: F811
    from openprogram.interfaces.server.routes import chat_branches

    h = real_agent_chat
    h.provider.add_response(ScriptedText("one"))
    _send(h, "do it", "req-0")
    (original,) = [m for m in h.sessions.get_messages(h.session_id) if m["role"] == "user"]
    monkeypatch.setitem(h.server._sessions, h.session_id, {"id": h.session_id, "messages": []})
    monkeypatch.setattr(h.server, "_save_session", lambda *_a, **_k: None)
    monkeypatch.setattr(h.server, "_append_msg", _write(h))
    h.provider.add_response(ScriptedText("two"))
    h.provider.block_calls.add(1)
    route, body = ((chat_branches.post_chat_retry, {}) if content is None
                   else (chat_branches.post_chat_edit, {"content": content}))
    first = _refusal_or_result(route, h, msg_id=original["id"], **body)
    assert first["http_status"] == 200
    assert h.provider.entered.wait(30)
    while_running = _refusal_or_result(route, h, msg_id=original["id"], **body)
    h.provider.release.set()
    _wait(lambda: not h.server._is_run_active(h.session_id))
    after = _refusal_or_result(route, h, msg_id=original["id"], **body)
    for repeat in (while_running, after):
        assert (repeat["http_status"], repeat["code"], repeat["execution_id"]) == (
            409, "request_admitted", first["execution_id"])
        assert repeat["original_msg_id"] == first["msg_id"] and repeat["status_version"] > 0
    for conflict in (
        _refusal_or_result(route, h, msg_id="different-pivot", **body),
        _refusal_or_result(chat_branches.post_chat_edit, h, msg_id=original["id"], content="new edit"),
        _refusal_or_result(chat_branches.post_chat_edit, h, msg_id=original["id"],
                           content=content or "do it", attachments=[{"name": "new", "type": "document", "data": "QQ=="}]),
    ):
        assert (conflict["http_status"], conflict["code"], conflict["execution_id"]) == (
            409, "request_conflict", first["execution_id"])
        assert "admitted_branch_id" not in conflict and "client_request_fingerprint" not in conflict
    assert (_user_texts(h), h.provider.call_count) == (["do it", content or "do it"], 2)


def _write(h):
    def append(_conv, message, **_kwargs):
        h.sessions.append_message(h.session_id, dict(message))
        h.sessions.set_head(h.session_id, message["id"])
    return append


def test_a_function_cannot_reuse_a_chat_send_id(real_agent_chat, monkeypatch):  # noqa: F811
    """Same ID, different operation: reject before opening the conversation."""
    from openprogram.interfaces.server.routes import chat
    from openprogram.programs._host import runtime

    h = real_agent_chat
    h.provider.add_response(ScriptedText("one"))
    execution_id = _send(h, "do it", "req-1")["data"]["execution_id"]
    monkeypatch.setattr(runtime, "get", lambda _name: type("Tool", (), {"_is_agent_method": True})())
    monkeypatch.setattr(h.server.runtime_management, "_enabled_model_keys", lambda: ["a/b"])
    # Nothing past the look for the id runs.
    monkeypatch.setattr(h.server, "_get_or_create_session", lambda *_a: pytest.fail("the call went on"))
    repeat = chat.run_agent_method_call("any", {}, h.session_id, client_request_id="req-1")
    assert (repeat["code"], repeat["execution_id"], repeat["status_code"]) == (
        "request_conflict", execution_id, 409)
    assert "admitted_branch_id" not in repeat and "client_request_fingerprint" not in repeat


@pytest.mark.parametrize("admitted_meanwhile", [False, True])
def test_a_function_run_repeated_over_http_is_that_run(real_agent_chat, monkeypatch, admitted_meanwhile):  # noqa: F811
    from fastapi import FastAPI
    from openprogram.interfaces.server.routes import chat
    from openprogram.interfaces.server.websocket_actions.chat import turn_repeat
    from openprogram.programs._host import runtime
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
    from tests.support.owner_client import owner_client

    h = real_agent_chat
    started = []

    async def activate(_self, admission, **_kwargs):
        started.append(admission.execution_id)
        return admission, {"ok": True}

    monkeypatch.setattr(CanonicalAgentAdapter, "activate", activate)
    monkeypatch.setattr(runtime, "get", lambda _name: type("Tool", (), {"_is_agent_method": True})())
    monkeypatch.setattr(h.server.runtime_management, "_enabled_model_keys", lambda: ["a/b"])
    monkeypatch.setattr(h.server.runtime_management, "_resolve_session_provider_model", lambda _conv: ("a", "b"))
    app = FastAPI()
    chat.register(app)

    def run():
        answer = owner_client(app).post("/api/function/demo", json={
            "session_id": h.session_id, "kwargs": {}, "client_request_id": "req-1"})
        _wait(lambda: not h.server._is_run_active(h.session_id))
        return answer.status_code, answer.json()

    status, first = run()
    assert status == 200, first
    if admitted_meanwhile:
        look, looks = turn_repeat.repeated_send, []
        monkeypatch.setattr(turn_repeat, "repeated_send",
                            lambda *args: looks.append(1) or ({} if len(looks) == 1 else look(*args)))
    status, repeat = run()
    assert (status, repeat["code"], repeat["execution_id"]) == (409, "request_admitted", first["execution_id"])
    assert started == [first["execution_id"]]
    # The refused repeat left no card of its own.
    assert len([row for row in h.sessions.get_nodes(h.session_id) if row.name == "demo"]) == 1


def test_a_lost_message_whose_turn_is_stopped_is_sent_again(real_agent_chat, monkeypatch):  # noqa: F811
    """Its execution can no longer run and the message is nowhere else."""
    h = real_agent_chat
    execution_id = _stop_before_the_message(
        h, monkeypatch, lambda: asyncio.run(_handle(h, "do it", "req-1")))
    h.control.recover_startup()
    asyncio.run(h.control.request_cancel(
        command_id="stop-1", execution_id=execution_id, actor={"surface": "web"},
        reason_code="cancel.user"))
    assert h.store.get_execution(execution_id).status is ExecutionStatus.CANCELLED
    refusal = _send(h, "do it", "req-1")["data"]
    assert refusal["code"] == "send_not_saved" and refusal["execution_id"] == execution_id
    assert refusal["status"] == "cancelled" and refusal["status_version"] > 0
    assert "retry_query" not in refusal
    h.provider.add_response(ScriptedText("done"))
    assert _send(h, "do it", "req-2")["type"] == "chat_ack"
    assert (_user_texts(h), h.provider.call_count) == (["do it"], 1)


def _refused_as_deleted(h, frame: dict) -> None:
    assert (frame["data"]["code"], frame["data"]["session_id"]) == ("session_deleted", h.session_id)
    assert "retry_query" not in frame["data"]
    assert h.provider.call_count == 0
    assert h.store.list_nonterminal(session_id=h.session_id) == []
    assert h.session_id not in h.server._running_tasks


def test_deletion_wins_over_an_existing_receipt(real_agent_chat):  # noqa: F811
    h = real_agent_chat
    h.provider.add_response(ScriptedText("done"))
    assert _send(h, "do it", "req-1")["type"] == "chat_ack"
    h.sessions.delete_session(h.session_id)
    refusal = _send(h, "do it", "req-1")["data"]
    assert refusal["code"] == "session_deleted" and "execution_id" not in refusal
    assert h.provider.call_count == 1 and h.sessions.get_session(h.session_id) is None


def test_a_deleted_conversation_starts_no_turn(real_agent_chat, monkeypatch):  # noqa: F811
    h = real_agent_chat
    opened = []
    monkeypatch.setattr(h.server, "_get_or_create_session", lambda *a, **k: opened.append(a))
    h.sessions.delete_session(h.session_id)
    _refused_as_deleted(h, _send(h, "queued", "req-1"))
    assert opened == []
    assert h.server._session_deleted(h.session_id)
    assert h.sessions.get_session(h.session_id) is None
    assert not h.sessions._session_dir(h.session_id).exists()

    from openprogram.interfaces.server.routes.chat import run_agent_method_call
    from openprogram.programs._host import runtime
    tool = type("Tool", (), {"_is_agent_method": True})()
    monkeypatch.setattr(runtime, "get", lambda _name: tool)
    monkeypatch.setattr(h.server.runtime_management, "_enabled_model_keys", lambda: ["a/b"])
    assert run_agent_method_call("any", {}, h.session_id)["code"] == "session_deleted"
    assert opened == []


@pytest.mark.parametrize("name,phase", [("example", "reserved"), ("goal", "reserved"), ("goal", "created")])
def test_a_deletion_during_a_function_reservation_starts_no_work(real_agent_chat, monkeypatch, name, phase):  # noqa: F811
    from openprogram.interfaces.server.routes.chat import run_agent_method_call
    from openprogram.programs._host import runtime
    from openprogram.programs.tools.planning.goal import chat as goals

    h = real_agent_chat
    monkeypatch.setattr(runtime, "get", lambda _: SimpleNamespace(_is_agent_method=True))
    monkeypatch.setattr(h.server.runtime_management, "_enabled_model_keys", lambda: ["a/b"])
    reserve = h.server.reserve_operation

    with contextlib.ExitStack() as deleting:
        def claim(*args, **kwargs):
            assert reserve(*args, **kwargs) is None
            if phase == "reserved":
                deleting.enter_context(h.server._deleting_sessions(h.session_id))

        def create(*args, **kwargs):
            assert phase == "created"
            deleting.enter_context(h.server._deleting_sessions(h.session_id))
            return {}

        monkeypatch.setattr(h.server, "reserve_operation", claim)
        monkeypatch.setattr(goals, "create", create)
        monkeypatch.setattr(goals, "start_from_controls", lambda *a, **kw: pytest.fail("started a deleted goal"))
        result = run_agent_method_call(name, {"prompt": "test"}, h.session_id, client_request_id="req-1")
        assert result["status_code"] == 410 and result["code"] == "session_deleted"
        assert h.session_id not in h.server._running_tasks
        assert not h.store.execution_for_request(h.session_id, "req-1") and not h.provider.call_count


@pytest.mark.parametrize("phase", ["before", "after"])
def test_a_deletion_while_the_attachments_are_stored_leaves_no_files(real_agent_chat, monkeypatch, phase):  # noqa: F811
    from openprogram.interfaces.server.websocket_actions.chat import turn

    h = real_agent_chat
    original = turn._persist_turn_attachments

    async def persist(*args):
        if phase == "before":
            h.sessions.delete_session(h.session_id)
        await original(*args)
        if phase == "after":
            h.sessions.delete_session(h.session_id)

    monkeypatch.setattr(turn, "_persist_turn_attachments", persist)
    monkeypatch.setattr(turn, "_admit_turn", lambda *_a: pytest.fail("admitted in a deleted conversation"))
    _refused_as_deleted(h, _send(h, "queued", "req-1", attachments=_PICTURE))
    assert not h.sessions._session_dir(h.session_id).exists()


@pytest.mark.parametrize("phase", ["reserve_operation", "_persist_attachments"])
def test_an_edit_of_a_conversation_deleted_meanwhile_starts_nothing(real_agent_chat, monkeypatch, phase):  # noqa: F811
    from openprogram.interfaces.server.routes import chat_branches
    from openprogram.interfaces.server.websocket_actions import chat

    h = real_agent_chat
    h.provider.add_response(ScriptedText("one"))
    _send(h, "do it", "req-0")
    (original,) = [m for m in h.sessions.get_messages(h.session_id) if m["role"] == "user"]
    monkeypatch.setitem(h.server._sessions, h.session_id, {"id": h.session_id, "messages": []})
    owner = h.server if phase == "reserve_operation" else chat
    step = getattr(owner, phase)

    def then_delete(*args, **kwargs):
        h.sessions.delete_session(h.session_id)
        return step(*args, **kwargs)

    monkeypatch.setattr(owner, phase, then_delete)
    answer = _refusal_or_result(chat_branches.post_chat_edit, h, msg_id=original["id"], content="edited",
                                attachments=_PICTURE)
    assert (answer["http_status"], answer.get("code")) == (410, "session_deleted")
    assert h.provider.call_count == 1
    assert not h.server._is_run_active(h.session_id)
    assert h.store.list_nonterminal(session_id=h.session_id) == []
    assert not h.sessions._session_dir(h.session_id).exists()


@pytest.mark.parametrize("phase", ["_reserve_run", "_admit_turn"])
def test_a_deletion_during_the_send_starts_no_turn(real_agent_chat, monkeypatch, phase):  # noqa: F811
    from openprogram.interfaces.server.websocket_actions.chat import turn

    h = real_agent_chat
    original = getattr(turn, phase)

    if phase == "_reserve_run":
        async def then_delete(*args):
            result = await original(*args)
            h.sessions.delete_session(h.session_id)
            return result
    else:
        def then_delete(*args):
            result = original(*args)
            # The deletion has listed the work to stop and has not reached the disk.
            marked.__enter__()
            return result
    marked = h.server._deleting_sessions(h.session_id)
    monkeypatch.setattr(turn, phase, then_delete)
    try:
        _refused_as_deleted(h, _send(h, "queued", "req-1"))
    finally:
        if phase == "_admit_turn":
            marked.__exit__(None, None, None)
            assert not h.server._session_deleted(h.session_id)
        else:
            assert h.sessions.get_session(h.session_id) is None
            assert not h.sessions._session_dir(h.session_id).exists()


def test_the_clear_a_deletion_sends_finds_the_conversation_closed_to_sends(real_agent_chat, monkeypatch):  # noqa: F811
    """Another window sends its next queued message on that clear."""
    from openprogram.interfaces.server.websocket_actions.session import lifecycle

    h = real_agent_chat
    seen = []
    monkeypatch.setattr(h.server, "_stop_session_work",
                        lambda sid, **_k: seen.append(h.server._session_deleted(sid)))
    asyncio.run(lifecycle.delete_session_now(h.session_id))
    assert seen == [True]
    assert h.session_id not in h.server._sessions


def test_the_worker_announces_that_it_recognises_a_repeat():
    from openprogram.interfaces.sdk.connection import _READY_FRAME, Connection
    from openprogram.interfaces.server import handshake

    identity = handshake.server_identity()
    assert "repeat_send" in identity["capabilities"]
    # A client of another release keeps the names it does not know and acts
    # on none of them.
    connection = Connection.__new__(Connection)
    connection._note_server({"type": _READY_FRAME, "data": {"cancel_by_request": True},
                             "server": {**identity, "capabilities": [*identity["capabilities"], "from_a_later_release"]}})
    assert {"cancel_by_request", "structured_output"} <= connection.capabilities
