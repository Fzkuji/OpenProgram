"""Exercise real Worker admission and execution control with an in-process socket."""
from __future__ import annotations

import asyncio
import json
import threading
from functools import partial

import pytest

from openprogram.interfaces.sdk import AsyncOpenProgram, RequestError, TextDelta, TurnRefused, TurnStarted
from openprogram.interfaces.sdk.connection import Connection
from openprogram.interfaces.server.websocket_actions import runtime
from openprogram.interfaces.server.websocket_actions.chat import handle_chat
from openprogram.models.providers.streams import event_stream, stream_idle
from tests.component.agent.execution import test_agent_continuation_real as chat
from tests.component.providers.scripted_provider import ScriptedProvider, ScriptedText

real_agent_chat = chat.real_agent_chat
_ENDPOINT = {"url": "https://worker.invalid", "token": "test", "start": False}


class _Peer(chat._WebSocket):
    """One in-memory owner socket for the SDK and the Worker's actual command handlers."""

    def __init__(self):
        super().__init__()
        self.inbox = asyncio.Queue()
        self.inbox.put_nowait(json.dumps({"type": "worker_capabilities", "data": {"cancel_by_request": True}}))

    def __aiter__(self):
        return self

    async def __anext__(self):
        raw = await self.inbox.get()
        if raw is None:
            raise StopAsyncIteration
        return raw

    async def close(self):
        self.inbox.put_nowait(None)

    async def send_text(self, raw):
        await super().send_text(raw)
        self.inbox.put_nowait(raw)

    async def send(self, raw):
        command = json.loads(raw)
        if command["action"] == "chat":
            await handle_chat(self, command)
        else:
            await runtime.ACTIONS[command["action"]](self, command)


def _connect(monkeypatch, h):
    loop = asyncio.get_running_loop()
    peers = []

    async def open_socket(_connection):
        peer = _Peer()
        peers.append(peer)
        return peer

    def broadcast(raw, *_args, **_kwargs):
        for peer in peers:
            loop.call_soon_threadsafe(peer.inbox.put_nowait, raw if isinstance(raw, str) else json.dumps(raw))

    monkeypatch.setattr(Connection, "_open_ws", open_socket)
    monkeypatch.setattr(h.server, "_broadcast", broadcast)
    return peers


def test_read_only_gateway_refuses_before_dispatch_and_sdk_returns_immediately(monkeypatch):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.server_runtime.websocket_dispatch import _run_command

    sent = []

    class ReadOnlyPeer(_Peer):
        async def send(self, raw):
            sent.append(json.loads(raw))
            await _run_command(self, sent[-1])

    async def scenario():
        peer = ReadOnlyPeer()
        peer.scope = {"state": {"authority": {"speaker_kind": "api_key", "scopes": ["chat:read"]}}}

        async def connect(_):
            return peer

        monkeypatch.setattr(Connection, "_open_ws", connect)
        monkeypatch.setattr(server, "_handle_ws_command", lambda *_: pytest.fail("a denied send reached the handler"))
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            with pytest.raises(TurnRefused) as denied:
                await api.session("s").run("private text", client_request_id="logical", timeout=0.5)
            assert denied.value.code == "forbidden" and len(sent) == 1
            [frame] = peer.frames
            assert frame["type"] == "error" and frame["error"] == "forbidden" and frame["action"] == "chat"
            assert frame["request_id"] == sent[0]["request_id"] != "logical"
            assert frame["session_id"] == "s" and "private text" not in str(frame)
            assert "chat:write" not in str(denied.value)
            assert not api._connection._listeners

    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_two_clients_follow_one_durable_request_and_reject_changed_input(real_agent_chat, monkeypatch):
    h = real_agent_chat
    h.provider.block_calls.add(0)
    h.provider.add_response(ScriptedText("one stored result"))

    async def scenario():
        peers = _connect(monkeypatch, h)
        async with AsyncOpenProgram(**_ENDPOINT) as a, AsyncOpenProgram(**_ENDPOINT) as b:
            first = await a.session(h.session_id).send("first", idempotency_key="stable")
            await asyncio.to_thread(chat._wait, h.provider.entered.is_set)
            second = await b.session(h.session_id).send("first", client_request_id="stable")
            try:
                started = await anext(aiter(second))
                assert isinstance(started, TurnStarted)
                assert started.raw["code"] == "request_admitted"
                assert started.msg_id == first.msg_id != started.raw["msg_id"]
                assert started.execution_id == first.execution_id
            finally:
                h.provider.release.set()
            answers = await asyncio.gather(first.result(), second.result())
            assert [answer.text for answer in answers] == ["one stored result"] * 2
            await asyncio.to_thread(chat._wait, lambda: bool(h.outcomes))
            conflict = await b.session(h.session_id).send("different", client_request_id="stable")
            with pytest.raises(TurnRefused) as rejected:
                await conflict.result()
            assert rejected.value.code == "request_conflict"
            again = await b.session(h.session_id).send("first", idempotency_key="stable")
            with pytest.raises(RequestError) as missing:
                await again.result()
            assert missing.value.code == "result_unavailable"
            assert len(peers) == 2 and h.provider.call_count == 1 and len(h.outcomes) == 1

    asyncio.run(asyncio.wait_for(scenario(), 15))


@pytest.mark.parametrize("late_first", [False, True], ids=["cooperative", "late-output"])
def test_sdk_cancel_targets_the_admitted_execution_and_next_send_completes(real_agent_chat, monkeypatch, late_first):
    from openprogram.runtime.execution.model import ExecutionStatus
    from openprogram.runtime.execution.run_control import get_current_execution_id

    h = real_agent_chat
    calls = []
    late_output = threading.Event()
    first_closed = threading.Event()

    async def provider(model, context, options):
        # A stopped reader can still be closing when the next request starts.
        # Assign each response at entry, before any read can be interrupted.
        owner = get_current_execution_id()
        calls.append(owner)
        is_first = owner == h.store.execution_for_request(h.session_id, "first")
        if not is_first:
            assert owner == h.store.execution_for_request(h.session_id, "second")
            h.provider.release.set()
        scripted = ScriptedProvider()
        scripted.add_response(ScriptedText("late first reply" if is_first else "second reply"))
        try:
            async for event in scripted.stream_simple(model, context, options):
                if is_first and event.type == "text_delta":
                    h.provider.entered.set()
                    await options.signal.wait()
                    if not late_first:
                        return
                    # A stopped reply gets a short grace and is then cut. How far the
                    # second message is by then is the machine's matter; that this one
                    # still speaks when it is cut is what is tested.
                    try:
                        await asyncio.to_thread(h.provider.release.wait)
                    except asyncio.CancelledError:
                        pass
                    late_output.set()
                yield event
        finally:
            if is_first:
                first_closed.set()

    monkeypatch.setattr(h.provider, "stream_simple", provider)
    if late_first:
        # The stopped read answers once the second request has reached the
        # provider. Its time to end by itself has to last until then, on a
        # slow computer too.
        monkeypatch.setattr(stream_idle, "_STOP_GRACE_S", 10.0)
        monkeypatch.setattr(stream_idle, "_UNWIND_S", 10.0)
        monkeypatch.setattr(event_stream, "settle_unwinding", partial(event_stream.settle_unwinding, grace=10.0))

    async def scenario():
        peers = _connect(monkeypatch, h)
        async with AsyncOpenProgram(**_ENDPOINT) as api:
            session = api.session(h.session_id)
            first = await session.send("wait", client_request_id="first")
            started = await anext(aiter(first))
            assert isinstance(started, TurnStarted) and started.execution_id
            await asyncio.to_thread(chat._wait, h.provider.entered.is_set)
            assert calls == [started.execution_id]
            await first.cancel()
            # No wait for the old result, the provider close or an idle slot.
            deltas = []
            second = await session.run("next", client_request_id="second", on_text=deltas.append)
            cancelled = await first.result()
            assert cancelled.status == "cancelled" and cancelled.text == ""
            assert cancelled.execution_id == started.execution_id
            assert [ev.text async for ev in first if isinstance(ev, TextDelta)] == []
            assert second.execution_id != first.execution_id
            assert second.text == "second reply" and second.status == "completed"
            assert "".join(deltas) == second.text
            await asyncio.to_thread(chat._wait, first_closed.is_set)
            assert late_output.is_set() is late_first
            await asyncio.to_thread(
                chat._wait, lambda: len(h.outcomes) == 2 and not h.server._is_run_active(h.session_id),
            )
            assert calls == [first.execution_id, second.execution_id]
            commands = [frame["command"] for frame in peers[0].frames if frame["type"] == "execution.command.updated"]
            assert [(command["kind"], command["execution_id"]) for command in commands] == [
                ("execution.cancel", first.execution_id),
            ]
            assert h.store.get_execution(first.execution_id).status is ExecutionStatus.CANCELLED
            assert h.store.get_execution(second.execution_id).status is ExecutionStatus.COMPLETED
            history = h.sessions.get_branch(h.session_id)
            assert [(row["id"], row["role"], row.get("content")) for row in history] == [
                (first.msg_id, "user", "wait"),
                (cancelled.reply_id, "assistant", ""),
                (second.msg_id, "user", "next"),
                (second.reply_id, "assistant", "second reply"),
            ]
            assert history[1]["status"] == "cancelled"
            assert history[3]["status"] == "completed"
            assert h.sessions.get_session(h.session_id)["status"] == "done"
            assert not h.server._is_run_active(h.session_id)

    asyncio.run(asyncio.wait_for(scenario(), 15))


def test_pending_reservation_retries_once_and_enters_the_worker_once(real_agent_chat, monkeypatch):
    h = real_agent_chat
    h.provider.add_response(ScriptedText("after reservation"))

    async def scenario():
        peers = _connect(monkeypatch, h)
        assert h.server._try_reserve_run(h.session_id, "pending-send", key="send:pending")
        try:
            async with AsyncOpenProgram(**_ENDPOINT) as api:
                turn = await api.session(h.session_id).send("once", client_request_id="pending")
                assert peers[0].frames[-1]["data"]["code"] == "request_pending"
                h.server._release_run_reservation(h.session_id, "pending-send")
                assert (await turn.result()).text == "after reservation"
                assert [frame["type"] for frame in peers[0].frames] == ["chat_response", "chat_ack"]
                assert h.provider.call_count == 1
        finally:
            h.server._release_run_reservation(h.session_id, "pending-send")

    asyncio.run(asyncio.wait_for(scenario(), 15))
