"""Send, stop and reconnect through both public SDKs and the actual socket reader."""
from __future__ import annotations

import asyncio
import json

import pytest
from websockets.exceptions import ConnectionClosed

from openprogram.interfaces.sdk import (
    ApprovalRequest,
    AsyncOpenProgram,
    CommandRejected,
    ConnectionLost,
    OpenProgram,
    Question,
    RequestError,
    SDKMiddleware,
    TurnFailed,
    TurnRefused,
    TurnStarted,
)
from openprogram.interfaces.sdk.connection import Connection
from openprogram.interfaces.send_refusal import SEND_REFUSALS
from tests.support.refusal_frames import CASES, REPEAT_CASES, frames_of

_ENDPOINT = {"url": "https://worker.invalid", "token": "test", "start": False}


class _Socket:
    """Inject only at the wire. Send callbacks run on the client's loop, including for OpenProgram."""

    def __init__(self, on_send=None):
        self.on_send = on_send
        self.sent = []
        self.inbox = asyncio.Queue()
        self.feed({"type": "worker_capabilities", "data": {"cancel_by_request": True}})

    def feed(self, *frames):
        for frame in frames:
            self.inbox.put_nowait(None if frame is None else json.dumps(frame))

    def __aiter__(self):
        return self

    async def __anext__(self):
        raw = await self.inbox.get()
        if raw is None:
            raise StopAsyncIteration
        return raw

    async def send(self, raw):
        self.sent.append(raw)
        if self.on_send:
            self.on_send(self, json.loads(raw))

    async def close(self):
        self.feed(None)


def _sockets(monkeypatch, *sockets):
    peers = iter(sockets)

    async def open_socket(_connection):
        return next(peers)

    monkeypatch.setattr(Connection, "_open_ws", open_socket)
    monkeypatch.setattr("openprogram.interfaces.sdk.client._END_GRACE_S", 0.01)


def _ack(request_id, msg="m", execution="e"):
    return {"type": "chat_ack", "data": {
        "session_id": "s", "client_request_id": request_id, "msg_id": msg,
        "execution_id": execution, "status_version": 1,
    }}


def _reply(what="result", **fields):
    return {"type": "chat_response", "data": {"type": what, "session_id": "s", **fields}}


def _receipt(request_id, code, **fields):
    return _reply("error", code=code, client_request_id=request_id, msg_id="envelope", **fields)


def _status(status, version, execution="e"):
    return {"type": "execution.updated", "execution": {
        "execution_id": execution, "session_id": "s", "status_version": version, "status": status,
    }}


def _run(coro):
    async def bounded():
        async with asyncio.timeout(3):
            return await coro

    return asyncio.run(bounded())


def test_overlapping_turns_reject_foreign_acks_errors_and_terminals(monkeypatch):
    peer = _Socket()
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            session = api.session("s")
            first, second = await asyncio.gather(session.send("one"), session.send("two"))
            peer.feed(
                {"type": "action_error", "data": {"action": "chat", "client_request_id": "other"}},
                {"type": "operation_error", "data": {"action": "chat", "session_id": "s"}},
                _ack(second.request_id, "m2", "e2"),
                _ack(first.request_id, "m1", "e1"),
                _ack(second.request_id, "old", "old"),
                _status("cancelled", 2, "old"),
                _reply(content="missing owner"),
                _reply(msg_id="m2", execution_id="e1", content="inconsistent"),
                _reply(msg_id="m2", client_request_id=first.request_id, content="wrong request"),
                _reply(msg_id="m1", content="first"),
                _reply("cancelled", msg_id="m1"),
                _reply(msg_id="m2", content="second"),
            )
            results = await asyncio.gather(first.result(), second.result())
            assert [(r.execution_id, r.text) for r in results] == [("e1", "first"), ("e2", "second")]
            assert not api._connection._listeners

    _run(scenario())


@pytest.mark.parametrize("kind", ["action_error", "operation_error"])
def test_gateway_rejection_names_the_send_on_its_current_transport(monkeypatch, kind):
    peer = _Socket()
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            session = api.session("s")
            first = await session.send("once", client_request_id="same")
            transport = json.loads(peer.sent[0])["request_id"]
            refused = {"action": "chat", "code": "worker_stopping", "session_id": "s", "request_id": transport}
            for invalid in ({"session_id": "other"}, {"action": "other"}, {"request_id": None},
                            {"client_request_id": "other"}):
                peer.feed({"type": kind, "data": {**refused, **invalid, "code": "foreign"}})
            peer.feed({"type": kind, "data": refused})
            with pytest.raises(TurnRefused) as caught:
                await first.result()
            assert caught.value.code == "worker_stopping"
            second = await session.send("once", client_request_id="same")
            assert json.loads(peer.sent[1])["request_id"] != transport
            peer.feed({"type": kind, "data": refused}, _ack("same"), _reply(msg_id="m", content="done"))
            assert (await second.result()).text == "done"
            assert len(peer.sent) == 2 and not api._connection._listeners

    _run(scenario())


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_an_answer_that_is_no_acknowledgement_settles_only_its_own_send(monkeypatch, case):
    peer = _Socket()
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.session("s").send("hello", client_request_id="logical")
            wire = json.loads(peer.sent[0])["request_id"]
            assert wire != "logical"
            if case.get("after_ack"):
                peer.feed(_ack("logical"))
            peer.feed(*frames_of(case, session="s", logical="logical", transport=wire))
            if case["expect"] == "ignored":
                peer.feed(_ack("logical"), _reply(msg_id="m", content="mine"), _status("completed", 2))
                assert (await turn.result()).text == "mine"
            else:
                with pytest.raises(TurnRefused if case["expect"] == "refused" else RequestError) as caught:
                    await turn.result()
                if case["expect"] == "refused":
                    assert caught.value.code == case["code"]
                    assert str(caught.value) == SEND_REFUSALS[case["code"]]["message"]
                else:
                    assert caught.value.code == "admission_unknown"
                    assert caught.value.payload == {"session_id": "s", "client_request_id": "logical"}
            assert len(peer.sent) == 1 and not api._connection._listeners

    _run(scenario())


@pytest.mark.parametrize("case", REPEAT_CASES, ids=lambda case: case["name"])
def test_a_refusal_of_a_repeat_does_not_say_that_nothing_ran(monkeypatch, case):
    """``request_pending`` means that another attempt of the send is under way."""
    def respond(peer, command):
        if len(peer.sent) == 1:
            peer.feed(_receipt("logical", "request_pending", retry_after_ms=1))
            return
        old = json.loads(peer.sent[0])["request_id"]
        peer.feed(*frames_of(case, session="s", logical="logical", transport=command["request_id"], earlier=old))
        if case["expect"] == "ignored":
            peer.feed(_ack("logical"), _reply(msg_id="m", content="mine"), _status("completed", 2))

    peer = _Socket(respond)
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.session("s").send("hello", client_request_id="logical")
            if case["expect"] == "ignored":
                assert (await turn.result()).text == "mine"
            else:
                with pytest.raises(RequestError) as caught:
                    await turn.result()
                assert not isinstance(caught.value, TurnRefused) and caught.value.code == "admission_unknown"
                assert caught.value.payload == {"session_id": "s", "client_request_id": "logical"}
            assert len(peer.sent) == 2

    _run(scenario())


def test_a_request_the_access_does_not_cover_fails_at_once(monkeypatch):
    """``ask`` waited its whole time for an answer that had arrived."""
    peer = _Socket(lambda peer, command: peer.feed(
        {"type": "error", "error": "forbidden", "action": "other", "detail": "missing scope x"},
        {"type": "error", "error": "forbidden", "action": command["action"], "detail": "missing scope x"}))
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            connection = await api._connected()
            with pytest.raises(RequestError) as caught:
                await connection.ask({"action": "list_sessions"}, lambda frame: False, timeout=2)
            assert caught.value.code == "forbidden" and "missing scope" not in str(caught.value)
            assert not connection._listeners

    _run(scenario())


@pytest.mark.parametrize("bound", [False, True])
def test_unsaved_send_is_never_automatically_replayed(monkeypatch, bound):
    peer = _Socket()
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.session("s").send("once", client_request_id="k")
            if bound:
                peer.feed(_receipt("k", "request_admitted", original_msg_id="m", execution_id="e",
                                   status="queued", status_version=1))
                peer.feed(_receipt("k", "send_not_saved", original_msg_id="m", execution_id="other",
                                   status="failed", status_version=3, content="foreign"))
            peer.feed(_receipt("k", "send_not_saved", original_msg_id="m", execution_id="e",
                               status="cancelled", status_version=2, content="not written"))
            with pytest.raises(TurnFailed if bound else TurnRefused) as caught:
                await turn.result()
            assert caught.value.code == "send_not_saved" and str(caught.value) == "not written"
            assert len(peer.sent) == 1 and not api._connection._listeners

    _run(scenario())


def test_pending_repeats_the_original_message_once_then_follows_admitted_receipt(monkeypatch):
    class Trace(SDKMiddleware):
        starts = 0

        def on_turn_start(self, session_id, command):
            self.starts += 1
            return {**command, "middleware": self.starts}

    trace = Trace()

    def respond(peer, command):
        key = command["client_request_id"]
        if len(peer.sent) == 1:
            peer.feed(_receipt(key, "request_pending", retry_after_ms=5))
        else:
            peer.feed(
                _receipt(key, "request_admitted", original_msg_id="m", execution_id="e",
                         status="running", status_version=2),
                _ack(key, "late", "wrong"),
                _status("failed", 1),
                _reply(msg_id="envelope", content="wrong"),
                _reply(msg_id="m", content="stored"),
            )

    peer = _Socket(respond)
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT, middlewares=[trace]) as api:
            attachments = [{"name": "A"}]
            turn = await api.session("s").send("你好", attachments=attachments, idempotency_key="key")
            attachments[0]["name"] = "changed"
            result = await turn.result()
            started = [e async for e in turn if isinstance(e, TurnStarted)]
            assert [(e.msg_id, e.execution_id) for e in started] == [("m", "e")]
            assert (result.text, turn.request_id) == ("stored", "key")
            assert json.loads(peer.sent[0])["client_request_id"] == "key"
            first, repeat = map(json.loads, peer.sent)
            # The same message under the same key; the transmission is another one.
            assert first.pop("request_id") != repeat.pop("request_id")
            assert first == repeat
            assert trace.starts == 1

    _run(scenario())


def test_same_key_has_one_active_owner_and_conflicts_never_follow_the_original(monkeypatch):
    peer = _Socket()
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            session = api.session("s")
            first = await session.send("original", client_request_id="k")
            with pytest.raises(RequestError) as pending:
                await session.send("original", client_request_id="k")
            assert pending.value.code == "request_pending"
            with pytest.raises(TurnRefused) as conflict:
                await session.send("changed", client_request_id="k")
            assert conflict.value.code == "request_conflict"
            assert len(peer.sent) == 1
            peer.feed(_ack("k"), _reply(msg_id="m", content="ok"))
            assert (await first.result()).text == "ok"
            repeat = await session.send("changed", client_request_id="k")
            peer.feed(_receipt("k", "request_conflict", execution_id="e", original_msg_id="m"),
                      _reply(msg_id="m", content="not yours"))
            with pytest.raises(TurnRefused) as rejected:
                await repeat.result()
            assert rejected.value.code == "request_conflict"
            assert repeat.execution_id is None and len(peer.sent) == 2

    _run(scenario())


@pytest.mark.parametrize("status,error", [("completed", RequestError), ("failed", TurnFailed), ("cancelled", None)])
def test_admitted_status_is_never_an_invented_success(monkeypatch, status, error):
    peer = _Socket()
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.session("s").send("again")
            peer.feed(_receipt(turn.request_id, "request_admitted", execution_id="e", original_msg_id="m",
                               status=status, status_version=3))
            if error:
                with pytest.raises(error) as caught:
                    await turn.result()
                if status == "completed":
                    assert caught.value.code == "result_unavailable"
                    assert caught.value.payload["execution_id"] == "e"
            else:
                assert (await turn.result()).status == "cancelled"
            assert turn.execution_id == "e" and turn.msg_id == "m"
            assert not api._connection._listeners and len(peer.sent) == 1

    _run(scenario())


@pytest.mark.parametrize("pending", [False, True])
def test_run_times_out_while_iterating_and_does_not_resend_unknown_writes(monkeypatch, pending):
    def respond(peer, command):
        if pending:
            peer.feed(_receipt(command["client_request_id"], "request_pending", retry_after_ms=1))

    peer = _Socket(respond)
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            with pytest.raises(RequestError) as expired:
                await api.session("s").run("x", timeout=0.08)
            assert expired.value.code == "timeout"
            assert len(peer.sent) == (2 if pending else 1)
            assert not api._connection._listeners

    _run(scenario())


def test_stop_before_ack_names_only_that_request_and_suppresses_pending_repeat(monkeypatch):
    def respond(peer, command):
        key = command["client_request_id"]
        if command["action"] == "chat":
            peer.feed(_receipt(key, "request_pending", retry_after_ms=5))
        else:
            peer.feed({"type": "execution.command.updated", "command": {
                "command_id": command["command_id"], "client_request_id": key, "session_id": "s",
                "execution_id": "", "status": "marked",
            }})

    peer = _Socket(respond)
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.session("s").send("pending")
            await asyncio.gather(turn.cancel(), turn.cancel())
            peer.feed(_ack(turn.request_id), _status("cancelled", 2))
            assert (await turn.result()).status == "cancelled"
            start, stop = map(json.loads, peer.sent)
            assert stop["action"] == "execution.cancel" and "execution_id" not in stop
            assert stop["client_request_id"] == start["client_request_id"]
            assert not api._connection._listeners

    _run(scenario())


def test_rejected_stop_and_unrelated_command_error_do_not_end_another_turn(monkeypatch):
    def respond(peer, command):
        if command["action"] == "execution.cancel":
            peer.feed(
                {"type": "action_error", "data": {"command_id": "unrelated"}},
                {"type": "execution.command.updated", "command": {
                    "command_id": command["command_id"], "status": "rejected", "rejection_code": "denied",
                }},
            )

    peer = _Socket(respond)
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.session("s").send("wait")
            with pytest.raises(CommandRejected) as refused:
                await turn.cancel()
            assert refused.value.code == "denied"
            peer.feed(_ack(turn.request_id), _reply(msg_id="m", content="still running"))
            assert (await turn.result()).text == "still running"

    _run(scenario())


@pytest.mark.parametrize("lost_while_sending", [True, False])
def test_reconnect_never_replays_an_uncertain_mutation(monkeypatch, lost_while_sending):
    def drop(peer, command):
        if lost_while_sending:
            raise ConnectionClosed(None, None)
        peer.feed(_receipt(command["client_request_id"], "request_pending", retry_after_ms=2), None)

    first, second = _Socket(drop), _Socket()
    _sockets(monkeypatch, first, second)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT, auto_reconnect=True, reconnect_base_delay_s=0) as api:
            with pytest.raises(ConnectionLost):
                await api.session("s").run("once", timeout=0.1)
            assert len(first.sent) == 1 and second.sent == []
            assert not api._connection._listeners

    _run(scenario())


def test_sync_turns_support_overlapping_stop_and_new_send_with_late_frames(monkeypatch):
    def respond(peer, command):
        if command["action"] == "chat" and command["text"] == "one":
            peer.feed(_ack(command["client_request_id"]))
        elif command["action"] == "execution.cancel":
            peer.feed({"type": "execution.command.updated", "command": {
                "command_id": command["command_id"], "execution_id": "e", "status": "applied",
            }}, _status("cancelled", 2))
        else:
            peer.feed(_ack(command["client_request_id"], "new", "e2"), _status("cancelled", 3),
                      _reply("cancelled", execution_id="e"), _reply(msg_id="new", content="new result"))

    peer = _Socket(respond)
    _sockets(monkeypatch, peer)
    with OpenProgram(**_ENDPOINT) as api:
        session = api.session("s")
        first = session.send("one", timeout=1)
        assert isinstance(next(iter(first)), TurnStarted)
        first.cancel()
        second = session.send("two", timeout=1)
        assert first.result().status == "cancelled"
        assert second.result().text == "new result"
        assert json.loads(peer.sent[1])["execution_id"] == "e"


def test_attach_observes_matching_reply_arriving_during_snapshot_fetch(monkeypatch):
    peer = _Socket()
    _sockets(monkeypatch, peer)

    async def replay(_connection, execution_id, **_kwargs):
        peer.feed(_reply(content="unowned"), _reply(msg_id="m", content="during HTTP"))
        await asyncio.sleep(0)
        return {"execution_id": execution_id, "snapshot": {
            "execution_id": execution_id, "session_id": "s", "display": {"user_message_id": "m"},
            "status": "running", "status_version": 2,
        }}

    monkeypatch.setattr(Connection, "replay_execution", replay)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.attach_turn("s", "e")
            assert (await turn.result()).text == "during HTTP"

    _run(scenario())


def test_already_buffered_ack_prevents_an_immediate_repeat(monkeypatch):
    def respond(peer, command):
        key = command["client_request_id"]
        peer.feed(_receipt(key, "request_pending", retry_after_ms=0), _ack(key),
                  _reply(msg_id="m", content="first"))

    peer = _Socket(respond)
    _sockets(monkeypatch, peer)
    with OpenProgram(**_ENDPOINT) as api:
        result = api.session("s").run("once", client_request_id="one", timeout=1)
        assert result.text == "first" and len(peer.sent) == 1


def test_same_request_id_in_two_sessions_needs_a_matching_session(monkeypatch):
    peer = _Socket()
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            a = await api.session("s").send("one", client_request_id="k", timeout=0.2)
            b = await api.session("b").send("two", client_request_id="k", timeout=0.2)
            bare_ack, other_ack = _ack("k", "wrong", "wrong"), _ack("k", "b-msg", "b-exec")
            del bare_ack["data"]["session_id"]
            other_ack["data"]["session_id"] = "b"
            peer.feed(bare_ack, other_ack, _ack("k"), _reply(msg_id="m", content="one"),
                      _reply(session_id="b", msg_id="b-msg", content="two"))
            answers = await asyncio.gather(a.result(), b.result())
            assert [r.text for r in answers] == ["one", "two"]

    _run(scenario())


def test_older_version_cannot_end_a_resumed_execution(monkeypatch):
    peer = _Socket()
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.session("s").send("resume")
            peer.feed(_ack(turn.request_id), _status("running", 8), _status("failed", 7),
                      _reply("cancelled", execution_id="e", msg_id="m", status_version=7),
                      _reply(msg_id="m", content="resumed"))
            assert (await turn.result()).text == "resumed"

    _run(scenario())


def test_pending_stop_without_terminal_ack_has_an_unknown_outcome(monkeypatch):
    def respond(peer, command):
        key = command["client_request_id"]
        if command["action"] == "chat":
            peer.feed(_receipt(key, "request_pending", retry_after_ms=2))
        else:
            peer.feed({"type": "execution.command.updated", "command": {
                "command_id": command["command_id"], "client_request_id": key, "status": "marked",
            }})

    peer = _Socket(respond)
    _sockets(monkeypatch, peer)
    monkeypatch.setattr("openprogram.interfaces.sdk.turn_admission._ACK_TIMEOUT_S", 0.05)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.session("s").send("waiting")
            await turn.cancel()
            with pytest.raises(RequestError) as expired:
                await turn.result()
            assert expired.value.code == "timeout"
            assert [json.loads(raw)["action"] for raw in peer.sent] == ["chat", "execution.cancel"]

    _run(scenario())


def test_invalid_or_replaced_ids_cannot_reach_the_socket(monkeypatch):
    class ReplaceKey(SDKMiddleware):
        def on_turn_start(self, session_id, command):
            return {**command, "client_request_id": "changed"}

    peer = _Socket()
    _sockets(monkeypatch, peer)
    with OpenProgram(**_ENDPOINT, middlewares=[ReplaceKey()]) as api:
        session = api.session("s")
        for key in ("", "k" * 129, 42):
            with pytest.raises(ValueError):
                session.send("test", client_request_id=key)
        with pytest.raises(ValueError):
            session.send("test", client_request_id="a", idempotency_key="b")
        with pytest.raises(ValueError):
            session.send("test", client_request_id="a")
        assert not peer.sent


@pytest.mark.parametrize("status", ["cancelled", "completed"])
def test_early_result_or_stop_waits_for_the_matching_ack(monkeypatch, status):
    peer = _Socket()
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.session("s").send("wait", timeout=0.2)
            peer.feed(_status("cancelled", 10, "another"), _reply(msg_id="other", content="wrong"))
            if status == "cancelled":
                peer.feed(_status("cancelled", 2))
            else:
                peer.feed(_reply(msg_id="m", content="early"))
            peer.feed(_ack(turn.request_id))
            result = await turn.result()
            assert result.status == status
            assert result.text == ("early" if status == "completed" else "")

    _run(scenario())


@pytest.mark.parametrize("with_output", [True, False])
def test_program_run_needs_its_own_terminal_node_to_report_output(monkeypatch, with_output):
    peer = _Socket()
    _sockets(monkeypatch, peer)

    async def http(_connection, method, path, body=None):
        assert (method, path) == ("POST", "/api/function/echo")
        peer.feed(_status("completed", 2),
                  _reply("tree_update", msg_id="another", tree={"status": "completed", "output": "wrong"}))
        if with_output:
            peer.feed(_reply("tree_update", msg_id="node", tree={"status": "completed", "output": None}))
        return {"node_id": "node", "execution_id": "e"}

    monkeypatch.setattr(Connection, "http", http)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            run = await api.session("s").run_program("echo")
            if with_output:
                assert (await run.result()).output is None
            else:
                with pytest.raises(RequestError) as missing:
                    await run.result()
                assert missing.value.code == "result_unavailable"
            assert not api._connection._listeners

    _run(scenario())


def test_deprecated_run_clients_forward_http_receipts_without_a_chat_retry(monkeypatch):
    from openprogram.interfaces.sdk.run_client import AsyncRunClient, RunClient

    requests = []

    async def http(_connection, method, path, body=None):
        requests.append((method, path, body))
        raise RequestError("already admitted", status=409, code="request_admitted",
                           payload={"execution_id": "e"})

    _sockets(monkeypatch)
    monkeypatch.setattr(Connection, "http", http)

    async def scenario():
        with pytest.warns(DeprecationWarning):
            async with AsyncRunClient(**_ENDPOINT) as client:
                with pytest.raises(RequestError) as receipt:
                    await client.start_function_run("echo", session_id="s", client_request_id="k")
                assert receipt.value.payload["execution_id"] == "e"

    _run(scenario())
    with pytest.warns(DeprecationWarning):
        with RunClient(**_ENDPOINT) as client:
            with pytest.raises(RequestError) as receipt:
                client.start_function_run("echo", session_id="s", client_request_id="k")
            assert receipt.value.code == "request_admitted"
    assert requests == [("POST", "/api/function/echo", {"kwargs": {}, "session_id": "s", "client_request_id": "k"})] * 2


def test_a_blocked_stop_write_expires_without_a_second_attempt(monkeypatch):
    class BlockedStop(_Socket):
        async def send(self, raw):
            command = json.loads(raw)
            self.sent.append(raw)
            if command["action"] == "chat":
                self.feed(_ack(command["client_request_id"]))
            else:
                await asyncio.Event().wait()

    peer = BlockedStop()
    _sockets(monkeypatch, peer)
    monkeypatch.setattr("openprogram.interfaces.sdk.client._COMMAND_TIMEOUT_S", 0.03)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.session("s").send("wait")
            assert isinstance(await anext(aiter(turn)), TurnStarted)
            with pytest.raises(RequestError) as expired:
                await asyncio.wait_for(turn.cancel(), timeout=0.5)
            assert expired.value.code == "timeout"
            peer.feed(_status("cancelled", 3))
            assert (await turn.result()).status == "cancelled"
            assert len(peer.sent) == 2 and not api._connection._listeners

    _run(scenario())


def test_program_ignores_a_foreign_execution_even_with_the_same_node_id(monkeypatch):
    peer = _Socket()
    _sockets(monkeypatch, peer)

    async def http(_connection, method, path, body=None):
        for execution in ("other", "e"):
            peer.feed(_reply("tree_update", msg_id="node", execution_id=execution,
                             tree={"status": "completed", "output": execution}))
        return {"node_id": "node", "execution_id": "e"}

    monkeypatch.setattr(Connection, "http", http)
    with OpenProgram(**_ENDPOINT) as api:
        assert api.session("s").run_program("echo").result().output == "e"


@pytest.mark.parametrize("before_ack", [False, True])
def test_reply_id_in_ack_rejects_a_foreign_assistant_message(monkeypatch, before_ack):
    peer = _Socket()
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.session("s").send("one", client_request_id="key")
            ack = _ack("key")
            ack["data"]["reply_id"] = "m_reply"
            foreign = _reply(msg_id="m", assistant_msg_id="another_reply", content="foreign")
            peer.feed(*((foreign, ack) if before_ack else (ack, foreign)))
            peer.feed(_reply(msg_id="m", assistant_msg_id="m_reply", content="owned"))
            result = await turn.result()
            assert (result.reply_id, result.text) == ("m_reply", "owned")

    _run(scenario())


@pytest.mark.parametrize("status", ["cancelled", "failed", "completed"])
def test_admitted_receipt_after_ack_updates_the_original_execution(monkeypatch, status):
    def respond(peer, command):
        key = command["client_request_id"]
        if len(peer.sent) == 1:
            peer.feed(_receipt(key, "request_pending", retry_after_ms=1))
            return
        peer.feed(_ack(key), _receipt(key, "request_admitted", original_msg_id="m", execution_id="e",
                                      status=status, status_version=4))
        if status != "completed":
            peer.feed(_reply(msg_id="m", content="partial"))

    peer = _Socket(respond)
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.session("s").send("once", timeout=0.25)
            if status == "cancelled":
                assert (await turn.result()).status == "cancelled"
            elif status == "failed":
                with pytest.raises(TurnFailed):
                    await turn.result()
            else:
                with pytest.raises(RequestError) as missing:
                    await turn.result()
                assert missing.value.code == "result_unavailable"
            first, repeat = map(json.loads, peer.sent)
            assert first.pop("request_id") != repeat.pop("request_id")
            assert first == repeat
            assert sum([isinstance(event, TurnStarted) async for event in turn]) == 1

    _run(scenario())


@pytest.mark.parametrize("status", ["cancelled", "failed", "interrupted"])
def test_buffered_terminal_status_precedes_an_earlier_partial_result(monkeypatch, status):
    peer = _Socket()
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.session("s").send("hi", timeout=0.25)
            peer.feed(_reply(msg_id="m", content="partial"), _status(status, 3), _ack(turn.request_id))
            if status == "cancelled":
                assert (await turn.result()).status == "cancelled"
            else:
                with pytest.raises(TurnFailed) as failed:
                    await turn.result()
                assert failed.value.code == status

    _run(scenario())


def test_foreign_or_stale_status_cannot_override_the_bound_reply(monkeypatch):
    peer = _Socket()
    _sockets(monkeypatch, peer)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.session("s").send("hi", client_request_id="k", timeout=0.25)
            peer.feed(_status("cancelled", 50, "other"), _status("failed", 2), _status("running", 4),
                      _ack("k"))
            for key, msg_id, execution, version in (
                ("other", "m", "e", 10), ("k", "other", "e", 10), ("k", "m", "other", 10), ("k", "m", "e", 3),
            ):
                peer.feed(_receipt(key, "request_admitted", original_msg_id=msg_id, execution_id=execution,
                                   status="failed", status_version=version))
            peer.feed(_reply(msg_id="m", content="owned"))
            assert (await turn.result()).text == "owned"

    _run(scenario())


def test_wait_replay_distinguishes_branches_versions_and_reviewed_content(monkeypatch):
    peer = _Socket()
    _sockets(monkeypatch, peer)
    data = {"session_id": "s", "execution_id": "e", "kind": "approval", "id": "w",
            "wait_generation": 0, "expected_version": 3, "branch_id": "a",
            "prompt": "Deploy?", "tool": "deploy", "args": {"target": "prod", "count": 1}}
    missing = {k: v for k, v in data.items() if k != "branch_id"}
    changes = [
        {"branch_id": "b"}, {"id": "x"}, {"wait_generation": 1}, {"expected_version": 4},
        {"allowed_scopes": ["once", "session"]}, {"tool": "remove"}, {"risk_level": "high"},
        {"args": {"target": "prod", "count": True}}, {"prompt": "Changed?"}, {"options": ["a", "b"]},
    ]

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.session("s").send("review")
            variants = [data, *(data | fields for fields in changes)]
            peer.feed(_ack(turn.request_id))
            for item in [data | {"execution_id": "other"}, data | {"session_id": "other"}, data, missing,
                         *variants, missing, data, data | {"branch_id": "b"}]:
                peer.feed({"type": "question.asked", "data": item})
            peer.feed(_reply(msg_id="m", content="done"))
            assert [ev.raw async for ev in turn if isinstance(ev, ApprovalRequest)] == variants
            assert len(peer.sent) == 1  # No decision without the caller.

    _run(scenario())


@pytest.mark.parametrize("code", ["wait_generation", "wait_expired", "forbidden"])
def test_a_refused_answer_is_visible_and_the_wait_can_be_shown_again(monkeypatch, code):
    def respond(peer, command):
        if command["action"] == "execution.wait.answer":
            peer.feed({"type": "execution.command.updated", "command": {
                "command_id": command["command_id"], "status": "rejected", "rejection_code": code,
            }})

    peer = _Socket(respond)
    _sockets(monkeypatch, peer)
    question = {"type": "question.asked", "data": {
        "session_id": "s", "execution_id": "e", "id": "w", "kind": "ask",
        "wait_generation": 1, "expected_version": 2, "prompt": "Which?",
    }}

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            turn = await api.session("s").send("ask")
            a = {"type": "question.asked", "data": question["data"] | {"branch_id": "a"}}
            b = {"type": "question.asked", "data": question["data"] | {"branch_id": "b"}}
            peer.feed(_ack(turn.request_id), question, a, b)
            seen = []
            async for event in turn:
                if isinstance(event, Question):
                    seen.append(event.raw.get("branch_id"))
                    if len(seen) == 1:
                        with pytest.raises(CommandRejected) as refused:
                            await event.answer("b")
                        assert refused.value.code == code
                        peer.feed(a, b, a, _reply(msg_id="m", content="done"))
            assert seen == [None, "b", "a"]
            assert len(peer.sent) == 2

    _run(scenario())


def test_a_replayed_wait_can_arrive_first_and_each_attachment_sees_it(monkeypatch):
    peer = _Socket()
    _sockets(monkeypatch, peer)
    base = {"session_id": "s", "execution_id": "e", "id": "w", "kind": "ask",
            "wait_generation": 0, "expected_version": 3, "prompt": "Which?"}

    async def replay(_connection, execution_id, **_kwargs):
        return {"execution_id": execution_id, "snapshot": {
            "session_id": "s", "display": {"user_message_id": "m"}, "status": "running", "status_version": 3,
        }}

    monkeypatch.setattr(Connection, "replay_execution", replay)

    async def scenario():
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            first = await api.attach_turn("s", "e")
            second = await api.attach_turn("s", "e")
            for data in (base, base | {"branch_id": "a"}, base, base | {"branch_id": "b"}, base):
                peer.feed({"type": "question.asked", "data": data})
            peer.feed(_reply(msg_id="m", content="done"))
            for turn in (first, second):
                assert [ev.raw async for ev in turn if isinstance(ev, Question)] == [base, base | {"branch_id": "b"}]

    _run(scenario())
