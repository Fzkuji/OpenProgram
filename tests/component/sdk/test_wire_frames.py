"""What a Worker and its client send each other follows the wire definition."""
from __future__ import annotations

import asyncio
import json

import pytest

from openprogram.interfaces.sdk import ApprovalRequest, AsyncOpenProgram, AsyncTurn, CommandRejected, Question, TurnFailed, TurnRefused
from openprogram.interfaces.sdk.connection import Connection
from tests.support.live_worker import Call, Hold, Say
from tests.support.wire_frames import check_frame, definitions_of


class _Recorded:
    """The defined frames of one connection, as they were on the wire."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.received: list[dict] = []

    def names(self) -> set[str]:
        return {check_frame(frame).__name__ for frame in self.sent + self.received}


@pytest.fixture
def recorded(monkeypatch) -> _Recorded:
    frames = _Recorded()
    send, http, track = Connection.send, Connection.http, Connection._track_seq

    async def sent(self, command):
        if definitions_of(command):
            frames.sent.append(json.loads(json.dumps(command)))
        return await send(self, command)

    async def posted(self, method, path, body=None):
        if body and definitions_of(body):
            frames.sent.append(json.loads(json.dumps(body)))
        return await http(self, method, path, body)

    def received(self, frame):
        if definitions_of(frame):
            frames.received.append(json.loads(json.dumps(frame)))
        track(self, frame)

    monkeypatch.setattr(Connection, "send", sent)
    monkeypatch.setattr(Connection, "http", posted)
    monkeypatch.setattr(Connection, "_track_seq", received)
    return frames


def _run(worker, scenario):
    async def go():
        async with AsyncOpenProgram(url=worker.url, token=worker.token) as op:
            return await asyncio.wait_for(scenario(op), 40)

    return asyncio.run(go())


async def _held(worker) -> None:
    while not worker.model.held.is_set():
        await asyncio.sleep(0.02)


def test_an_approved_turn(worker, recorded):
    worker.model.reply(Say("Deploying."), Call("deploy", {"target": "prod"}))
    worker.model.reply(Say("Done."))

    async def scenario(op):
        turn = await op.session().send("deploy it", permission_mode="ask")
        async for event in turn:
            if isinstance(event, ApprovalRequest):
                await event.approve()
        await turn.result()

    _run(worker, scenario)
    assert recorded.names() >= {
        "ChatCommand", "ChatAckFrame", "QuestionAskedFrame", "WaitAnswerCommand",
        "ExecutionCommandUpdatedFrame", "TurnResultFrame",
    }


def test_a_denied_call(worker, recorded):
    worker.model.reply(Call("deploy", {"target": "prod"}))
    worker.model.reply(Say("Not done."))

    async def scenario(op):
        turn = await op.session().send("deploy it", permission_mode="ask")
        async for event in turn:
            if isinstance(event, ApprovalRequest):
                await event.deny("not today")
        await turn.result()

    _run(worker, scenario)
    assert "WaitDeclineCommand" in recorded.names()


def test_a_running_turn_is_steered_paused_and_stopped(worker, recorded):
    worker.model.reply(Say("Thinking"), Hold())
    worker.model.reply(Hold())  # The steer cuts the first call and starts another.

    async def scenario(op):
        turn = await op.session().send("take your time", attachments=[
            {"type": "file", "filename": "a.txt", "media_type": "text/plain", "data": "YQ=="}])
        await _held(worker)
        await turn.steer("shorter")
        for command in (turn.pause, turn.continue_turn, turn.retry,
                        lambda: turn.fork(manifest_id="m", checkpoint_id="c", proof_hash="p")):
            try:
                await command()
            except CommandRejected:
                pass  # A refusal is also a frame of the definition.
        await turn.cancel()
        await turn.result()

    _run(worker, scenario)
    assert recorded.names() >= {
        "ChatCommand", "SteerCommand", "PauseCommand", "ContinueCommand", "RetryCommand", "ForkCommand",
        "CancelCommand", "ExecutionCommandUpdatedFrame",
    }


def test_a_repeated_send_returns_the_original_receipt_and_a_stop_names_its_send(worker, recorded, monkeypatch):
    worker.model.reply(Say("Thinking"), Hold())

    async def scenario(op):
        # Delay the turn's reader, not the socket. The Worker has accepted
        # the send, but cancel() still has only the client request ID.
        ready = asyncio.Event()
        pump = AsyncTurn._pump

        async def delayed(self):
            await ready.wait()
            await pump(self)

        monkeypatch.setattr(AsyncTurn, "_pump", delayed)
        turn = await op.session().send("once")
        try:
            await _held(worker)
            await turn._connection.send({**recorded.sent[0], "request_id": "retry"})
            while not any(frame["type"] == "chat_response" and frame["data"]["type"] == "error"
                          for frame in recorded.received):
                await asyncio.sleep(0.02)
            assert turn.execution_id is None
            await turn.cancel()
        finally:
            ready.set()
        result = await turn.result()
        assert result.status == "cancelled"
        receipt = next(f["data"] for f in recorded.received if f["type"] == "chat_response"
                       and f["data"].get("code") == "request_admitted")
        assert receipt["client_request_id"] == recorded.sent[0]["client_request_id"] == recorded.sent[-1]["client_request_id"]
        assert receipt["original_msg_id"] == result.msg_id
        assert receipt["execution_id"] == result.execution_id

    _run(worker, scenario)
    assert recorded.names() >= {"ChatAckFrame", "ChatRefusalFrame", "CancelRequestCommand", "ExecutionCommandUpdatedFrame"}


def test_a_failed_turn(worker, recorded):
    async def scenario(op):
        turn = await op.session().send("no reply is scripted")
        with pytest.raises(TurnFailed):
            await turn.result()

    _run(worker, scenario)
    assert "TurnErrorFrame" in recorded.names()


def test_a_programs_question(worker, recorded):
    worker.install_program("wire_ask", (
        'def wire_ask(runtime=None):\n    """Ask."""\n'
        '    return runtime.ask("Which one?", options=["a", "b"], timeout=30.0)\n'))

    async def scenario(op):
        session = op.session()
        await session.set_model("live-worker/scripted-model")
        run = await session.run_program("wire_ask")
        async for event in run:
            if isinstance(event, Question):
                await event.answer("b")
        return await run.result()

    assert _run(worker, scenario).output == "b"
    assert recorded.names() >= {"QuestionAskedFrame", "WaitAnswerCommand"}


def test_a_message_with_every_option(worker, recorded):
    worker.model.reply(Say("{}"))

    async def scenario(op):
        turn = await op.session().send(
            "all of them", model="live-worker/scripted-model", effort="low", permission_mode="ask",
            interactive=False, response_format={"type": "object", "properties": {}}, no_web=True,
            attachments=[{"data": "YQ=="}], max_iterations=3, idempotency_key="key")
        try:
            await turn.result()
        except (TurnFailed, TurnRefused):
            pass  # Only the frames matter here.

    _run(worker, scenario)
    assert "ChatCommand" in recorded.names()
    assert recorded.sent[0].keys() >= {
        "turn_model", "turn_effort", "turn_permission_mode", "interaction", "response_format",
        "turn_no_web", "attachments", "max_iterations", "client_request_id", "request_id"}
    # idempotency_key is a public alias, never a second, conflicting wire key.
    assert recorded.sent[0]["client_request_id"] == "key"
    assert recorded.sent[0]["request_id"] and recorded.sent[0]["request_id"] != "key"
    assert "idempotency_key" not in recorded.sent[0]


def test_a_stop_over_http(worker, recorded):
    worker.model.reply(Say("Thinking"), Hold())

    async def scenario(op):
        turn = await op.session().send("wait")
        await _held(worker)
        await op.executions.cancel(turn.execution_id, expected_version=turn._version)
        await turn.result()

    _run(worker, scenario)
    assert "CancelCommand" in recorded.names()
