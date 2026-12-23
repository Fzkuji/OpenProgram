"""Exercise the public print path with an in-memory Worker transport."""

from __future__ import annotations

import asyncio
import json
from collections import deque

import pytest
from websockets.exceptions import ConnectionClosedError

from openprogram.interfaces.cli import chat
from openprogram.interfaces.cli.print_mode import worker_turn as worker
from tests.component.agent.execution.test_agent_continuation_real import (  # noqa: F401
    _WebSocket,
    _wait,
    real_agent_chat,
)
from openprogram.interfaces.send_refusal import SEND_REFUSALS
from tests.support.refusal_frames import CASES, REPEAT_CASES, frames_of
from tests.component.cli.test_print_turn import MODEL, provider  # noqa: F401
from tests.component.webui.chat.test_send_after_result import slots  # noqa: F401
from tests.component.providers.scripted_provider import ScriptedText


class Socket:
    """One connection. Its script decides which frames reach the client."""

    def __init__(self, script, *, noisy=False):
        self.script = script
        self.noisy = noisy
        self.frames = deque()
        self.sent = []
        self.clock = 0.0
        self.closed = False

    def send(self, raw):
        assert not self.closed
        self.sent.append(raw)
        self.script(self, json.loads(raw))

    def recv(self, timeout):
        if self.frames:
            frame = self.frames.popleft()
            if isinstance(frame, BaseException):
                raise frame
            return json.dumps(frame)
        self.clock += timeout
        assert self.clock < 30, "the CLI never stopped waiting for admission"
        if self.noisy:
            return json.dumps({"type": "provider_info"})
        raise TimeoutError

    def close(self):
        self.closed = True

    def monotonic(self):
        return self.clock

    def sleep(self, delay):
        self.clock += delay

    def bind(self, monkeypatch):
        from openprogram.interfaces.cli.print_mode import print_stop

        monkeypatch.setattr(print_stop, "time", self)
        monkeypatch.setattr(worker, "_open", lambda _, *, open_timeout=None: self)
        monkeypatch.setattr(worker, "resolve_worker", lambda: object())
        monkeypatch.setattr(worker, "time", self)
        monkeypatch.setattr(chat, "_print_oneshot_in_process", lambda *a, **kw: pytest.fail(
            "a Worker send must never fall back to a standalone turn"))

    @property
    def command(self):
        return json.loads(self.sent[0])

    def response(self, what, **extra):
        self.frames.append({"type": "chat_response", "data": {
            "session_id": self.command["session_id"], "type": what, **extra}})

    def ack(self, **extra):
        self.frames.append({"type": "chat_ack", "data": {
            "session_id": self.command["session_id"],
            "client_request_id": self.command["client_request_id"],
            "msg_id": "u1", "execution_id": "e1", "status_version": 2, **extra}})

    def refusal(self, code, **extra):
        self.response("error", code=code, msg_id="refusal", content=code, **{
            "client_request_id": self.command["client_request_id"], **extra})

    def replay(self, status, **extra):
        self.frames.append({"type": "execution.replay", "execution_id": "e1", "snapshot": {
            "execution_id": "e1", "status": status, "status_version": 3, **extra}})


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")


def _run(capsys, *, fmt="json", failure=False, **options):
    def run():
        chat.run_cli_chat(oneshot="test", tui=False, output_format=fmt, no_project_binding=True, **options)

    if failure:
        with pytest.raises(SystemExit) as exit_info:
            run()
        assert exit_info.value.code == 1
    else:
        run()
    output = capsys.readouterr()
    row = json.loads(output.out.strip().splitlines()[-1])
    return (row["data"] if fmt == "stream-json" else row), output.err


def _same_message_twice(sent):
    """The same content under the same key; only the transmission differs."""
    first, repeat = map(json.loads, sent)
    assert first.pop("request_id") != repeat.pop("request_id")
    assert first == repeat


@pytest.mark.parametrize("fmt", ["json", "stream-json"])
def test_pending_repeats_the_same_message_once_then_follows_the_original_execution(monkeypatch, capsys, fmt):
    def script(ws, command):
        if len(ws.sent) == 1:
            ws.refusal("request_pending", retry_after_ms=125)
            ws.refusal("request_pending", retry_after_ms=125)
        elif command["action"] == "chat":
            _same_message_twice(ws.sent)
            assert ws.clock == pytest.approx(0.125)
            ws.refusal("request_admitted", execution_id="e1", original_msg_id="u1",
                       status="completed", status_version=2)
        elif command["action"] == "execution.replay":
            assert command["execution_id"] == "e1"
            ws.replay("completed")
        else:
            assert command == {"action": "load_session", "session_id": ws.command["session_id"]}
            ws.frames.append({"type": "session_loaded", "data": {
                "id": command["session_id"], "messages": [
                    {"id": "refusal_reply", "role": "assistant", "content": "wrong"},
                    {"id": "u1_reply", "role": "assistant", "content": "mine"}]}})

    socket = Socket(script)
    socket.bind(monkeypatch)
    row, _ = _run(capsys, fmt=fmt)
    assert [json.loads(raw)["action"] for raw in socket.sent] == [
        "chat", "chat", "execution.replay", "load_session"]
    assert (row["ended"], row["phase"], row["reply"], row["execution_id"]) == (
        "completed", "in_turn", "mine", "e1")
    assert row["client_request_id"] == socket.command["client_request_id"]


@pytest.mark.parametrize("failure", ["quiet", "busy", "send", "closed", "pending", "bad_receipt"])
def test_unconfirmed_admission_never_suggests_it_did_not_start(monkeypatch, capsys, failure):
    def script(ws, command):
        if failure == "send":
            raise OSError("socket write interrupted")
        if failure == "closed":
            ws.frames.append(ConnectionClosedError(None, None))
        if failure == "pending":
            ws.refusal("request_pending", retry_after_ms=100)
        if failure == "bad_receipt":
            ws.refusal("request_admitted", execution_id="e1")

    socket = Socket(script, noisy=failure == "busy")
    socket.bind(monkeypatch)
    row, err = _run(capsys, failure=True)
    assert row["phase"] == row["error_kind"] == "admission_unknown"
    assert row["ended"] == "failed" and row["error_retryable"] is False
    assert not row.get("execution_id")
    assert row["client_request_id"] == socket.command["client_request_id"]
    assert row["session_id"] in err and row["client_request_id"] in err
    assert "may have started" in err
    if failure == "pending":
        _same_message_twice(socket.sent)
    else:
        assert len(socket.sent) == 1
    if failure in ("quiet", "busy", "pending"):
        assert socket.clock == pytest.approx(20)


def test_request_conflict_cannot_claim_the_original_execution(monkeypatch, capsys):
    socket = Socket(lambda ws, _: ws.refusal(
        "request_conflict", execution_id="other", original_msg_id="elsewhere"))
    socket.bind(monkeypatch)
    row, _ = _run(capsys, failure=True)
    assert not row.get("execution_id")
    assert row["error_kind"] == "request_conflict"
    assert row["error_retryable"] is False and row["phase"] == "not_started"
    assert len(socket.sent) == 1


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_an_answer_that_is_no_acknowledgement_settles_only_its_own_send(monkeypatch, capsys, case):
    def script(ws, command):
        assert command["request_id"] != command["client_request_id"]
        if case.get("after_ack"):
            ws.ack()
        ws.frames.extend(frames_of(case, session=command["session_id"], logical=command["client_request_id"],
                                   transport=command["request_id"]))
        if case["expect"] == "ignored":
            ws.ack()
            ws.response("result", msg_id="u1", content="mine")

    socket = Socket(script)
    socket.bind(monkeypatch)
    if case["expect"] == "ignored":
        assert worker.run_turn_via_worker(object(), "s", "test").reply == "mine"
    else:
        row, stderr = _run(capsys, failure=True)
        assert not row.get("execution_id") and "missing scope" not in str(row) + stderr
        if case["expect"] == "refused":
            refusal = SEND_REFUSALS[case["code"]]
            assert (row["phase"], row["error_kind"]) == ("not_started", case["code"])
            assert row["error_retryable"] is refusal["retryable"] and refusal["message"] in str(row) + stderr
        else:
            assert (row["phase"], row["error_retryable"]) == ("admission_unknown", False)
    # Told at once: no wait passed and nothing was sent again.
    assert socket.clock == 0 and len(socket.sent) == 1


@pytest.mark.parametrize("case", REPEAT_CASES, ids=lambda case: case["name"])
def test_a_refusal_of_a_repeat_does_not_say_that_nothing_ran(monkeypatch, capsys, case):
    """``request_pending`` means that another attempt of the send is under way."""
    def script(ws, command):
        if len(ws.sent) == 1:
            ws.refusal("request_pending", retry_after_ms=125)
            return
        ws.frames.extend(frames_of(case, session=command["session_id"], logical=command["client_request_id"],
                                   transport=command["request_id"], earlier=json.loads(ws.sent[0])["request_id"]))
        if case["expect"] == "ignored":
            ws.ack()
            ws.response("result", msg_id="u1", content="mine")

    socket = Socket(script)
    socket.bind(monkeypatch)
    row, _ = _run(capsys, failure=case["expect"] == "unknown")
    if case["expect"] == "ignored":
        assert row["reply"] == "mine"
    else:
        assert (row["phase"], row["error_retryable"]) == ("admission_unknown", False)
        assert row["client_request_id"] == socket.command["client_request_id"]
    assert len(socket.sent) == 2


@pytest.mark.parametrize("case", [case for case in CASES if case["expect"] != "ignored"], ids=lambda case: case["name"])
def test_a_stop_of_a_send_without_acknowledgement_says_whether_it_ran(monkeypatch, case):
    def script(ws, command):
        if command["action"] == "chat":
            raise KeyboardInterrupt
        chat = ws.command
        ws.frames.extend(frames_of(case, session=chat["session_id"], logical=chat["client_request_id"],
                                   transport=chat["request_id"]))

    socket = Socket(script)
    socket.frames.append({"type": "worker_capabilities", "data": {"cancel_by_request": True}})
    socket.bind(monkeypatch)
    with pytest.raises(worker.WorkerTurnStopped) as stopped:
        worker.run_turn_via_worker(object(), "s", "test")
    assert stopped.value.confirmed is (case["expect"] == "refused")
    assert socket.clock == 0


def test_only_matching_ack_can_bind_and_only_matching_terminal_can_finish(monkeypatch):
    def script(ws, command):
        ws.ack(session_id="other")
        ws.ack(client_request_id=None)
        ws.ack(execution_id="")
        ws.refusal("request_pending", client_request_id="unrelated")
        ws.frames.append({"type": "operation_error", "data": {
            "session_id": "s", "client_request_id": "other"}})
        ws.ack()
        ws.ack(msg_id="u2", execution_id="e2")
        ws.response("result", content="foreign", msg_id="u2")
        ws.response("cancelled", msg_id="u1", execution_id="e2")
        ws.response("result", msg_id="u1", client_request_id="unrelated")
        ws.response("result", content="ambiguous")
        ws.response("result", msg_id="u1", content="mine")

    socket = Socket(script)
    socket.bind(monkeypatch)
    bound = []
    result = worker.run_turn_via_worker(object(), "s", "test", on_execution=bound.append)
    assert result.reply == "mine" and bound == ["e1"]
    assert len(socket.sent) == 1


def test_ack_during_pending_delay_cancels_resend(monkeypatch):
    def script(ws, command):
        ws.refusal("request_pending", retry_after_ms=1000)
        ws.ack()
        ws.response("result", msg_id="u1", content="mine")

    socket = Socket(script)
    socket.bind(monkeypatch)
    assert worker.run_turn_via_worker(object(), "s", "test").reply == "mine"
    assert len(socket.sent) == 1


def test_standalone_does_not_resolve_or_contact_worker(provider, monkeypatch, capsys):
    engine = provider(0)
    monkeypatch.setattr(worker, "resolve_worker", lambda: pytest.fail("resolved Worker in standalone mode"))
    monkeypatch.setattr(worker, "_open", lambda *_: pytest.fail("opened Worker in standalone mode"))
    row, _ = _run(capsys, standalone=True, model=MODEL, permission_mode="bypass")
    assert (row["transport"], row["ended"], engine.calls) == ("in_process", "completed", 1)


def test_print_reconciles_the_worker_receipt_across_real_handlers(
    real_agent_chat, slots, monkeypatch, capsys,
):
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat
    from openprogram.interfaces.server.websocket_actions.runtime import handle_execution_replay
    from openprogram.interfaces.server.websocket_actions.session.load import handle_load_session

    harness = real_agent_chat
    sid = harness.session_id
    harness.provider.add_response(ScriptedText("the only reply"))
    admitted = []

    def dispatch(handler, command):
        server = _WebSocket()
        asyncio.run(handler(server, command))
        return server.frames

    def script(ws, command):
        if len(ws.sent) == 1:
            # A second sender has reserved the request but has not yet
            # published a durable execution. The first connection's ACK
            # is not visible on this one.
            key = "send:" + command["client_request_id"]
            assert harness.server._try_reserve_run(sid, "first", key=key)
            try:
                frames = dispatch(handle_chat, command)
            finally:
                harness.server._release_run_reservation(sid, "first")
            assert frames[-1]["data"]["code"] == "request_pending"
            ws.frames.extend(frames)
            original = dispatch(handle_chat, command)
            admitted.append(next(row["data"] for row in original if row["type"] == "chat_ack"))
            _wait(lambda: harness.provider.call_count == 1 and not harness.server._is_run_active(sid))
        elif command["action"] == "chat":
            _same_message_twice(ws.sent)
            frames = dispatch(handle_chat, command)
            assert frames[-1]["data"]["code"] == "request_admitted"
            ws.frames.extend(frames)
        elif command["action"] == "execution.replay":
            assert command["execution_id"] == admitted[0]["execution_id"]
            ws.frames.extend(dispatch(handle_execution_replay, command))
        else:
            assert command["action"] == "load_session"
            ws.frames.extend(dispatch(handle_load_session, command))

    socket = Socket(script)
    socket.bind(monkeypatch)
    row, _ = _run(capsys, resume=sid, permission_mode="bypass")
    assert row["reply"] == "the only reply" and row["execution_id"] == admitted[0]["execution_id"]
    assert harness.provider.call_count == 1 and len(socket.sent) == 4
    assert [r["content"] for r in harness.sessions.get_branch(sid) if r["role"] == "user"] == ["test"]


def test_after_ack_reconnect_only_follows_bound_execution_and_current_version(monkeypatch):
    def first_send(ws, command):
        ws.ack()
        ws.frames.append(ConnectionClosedError(None, None))

    def reconnect(ws, command):
        if command["action"] == "execution.replay":
            assert command["execution_id"] == "e1"
            ws.replay("failed", execution_id="foreign")
            ws.replay("cancelled", session_id="foreign")
            ws.replay("cancelled", status_version=1)
            ws.replay("completed")
        else:
            assert command["action"] == "load_session"
            ws.frames.append({"type": "session_loaded", "data": {"id": "s", "messages": [
                {"id": "u1_reply", "role": "assistant", "content": "recovered"}]}})

    a, b = Socket(first_send), Socket(reconnect)
    a.bind(monkeypatch)
    sockets = iter([a, b])
    monkeypatch.setattr(worker, "_open", lambda _: next(sockets))
    reply = worker.run_turn_via_worker(object(), "s", "test", reconnect=lambda: object())
    assert reply.reply == "recovered"
    assert len(a.sent) == 1 and len(b.sent) == 2


def test_stop_while_pending_never_resends_chat_or_confirms_another_request(monkeypatch):
    def script(ws, command):
        if command["action"] == "chat":
            ws.frames.append(KeyboardInterrupt())
            ws.refusal("run_active", client_request_id="other")
            ws.refusal("request_pending")
            ws.refusal("request_admitted", execution_id="e1", original_msg_id="u1", status_version=3)
        else:
            assert command["action"] == "execution.cancel"
            assert command["execution_id"] == "e1"
            for execution in ("foreign", "e1"):
                ws.frames.append({"type": "execution.updated", "execution": {
                    "execution_id": execution, "status_version": 4, "status": "cancelled"}})

    socket = Socket(script)
    socket.bind(monkeypatch)
    with pytest.raises(worker.WorkerTurnStopped) as stopped:
        worker.run_turn_via_worker(object(), "s", "test")
    assert (stopped.value.confirmed, stopped.value.status) == (True, "cancelled")
    assert [json.loads(raw)["action"] for raw in socket.sent] == ["chat", "execution.cancel"]


@pytest.mark.parametrize("status", ["disconnected", "running", "completed"])
def test_reconnect_cannot_renew_deadline_by_dropping_before_reply(monkeypatch, capsys, status):
    def script(ws, command):
        if command["action"] == "chat":
            ws.ack()
        elif command["action"] == "execution.replay":
            if status == "completed":
                ws.replay("completed")
                return
            if status == "running":
                ws.replay("running")
        ws.frames.append(ConnectionClosedError(None, None))

    first = Socket(script)
    first.bind(monkeypatch)
    monkeypatch.setattr(worker, "_REATTACH_WINDOW_S", 5)
    sockets = [first]

    def connect(_endpoint):
        assert len(sockets) < 6, "repeated disconnects renewed the reattach window"
        sockets.append(Socket(script))
        return sockets[-2]

    monkeypatch.setattr(worker, "_open", connect)
    row, err = _run(capsys, failure=True)
    assert row["phase"] == "in_turn" and row["execution_id"] == "e1"
    assert row["error_kind"] == "execution_unconfirmed" and row["error_retryable"] is False
    assert row["session_id"] in err and "e1" in err
    assert first.clock == pytest.approx(5)
    assert sum(json.loads(raw)["action"] == "chat" for ws in sockets for raw in ws.sent) == 1


def test_duplicate_completion_cannot_remove_reply_deadline(monkeypatch, capsys):
    def script(ws, command):
        if command["action"] == "chat":
            ws.refusal("request_admitted", execution_id="e1", original_msg_id="u1")
        elif command["action"] == "execution.replay":
            ws.replay("completed")
            ws.replay("completed")

    socket = Socket(script, noisy=True)
    socket.bind(monkeypatch)
    row, _ = _run(capsys, failure=True)
    assert socket.clock == pytest.approx(20)
    assert row["error_kind"] == "execution_unconfirmed"
    assert len(socket.sent) == 3


def test_stop_ignores_malformed_foreign_and_inconsistent_status(monkeypatch):
    def script(ws, command):
        if command["action"] == "chat":
            ws.ack()
            ws.frames.append(KeyboardInterrupt())
            return
        assert command["action"] == "execution.cancel"
        for status, version in [("unknown", 99), ("running", 4), ("failed", 4)]:
            ws.frames.append({"type": "execution.updated", "execution": {
                "execution_id": "e1", "status": status, "status_version": version}})
        ws.replay("failed", status_version=None)
        ws.frames.append({"type": "execution.replay", "execution_id": "e1",
                          "data": {"execution_id": "foreign"}, "snapshot": {
                              "execution_id": "e1", "status_version": 9, "status": "completed"}})
        ws.replay("cancelled", status_version=5)

    socket = Socket(script)
    socket.bind(monkeypatch)
    with pytest.raises(worker.WorkerTurnStopped) as stopped:
        worker.run_turn_via_worker(object(), "s", "test")
    assert stopped.value.confirmed and stopped.value.status == "cancelled"


def test_disconnect_while_cancelling_by_request_is_an_unconfirmed_stop(monkeypatch):
    def script(ws, command):
        if command["action"] == "chat":
            ws.frames.extend([{"type": "worker_capabilities", "data": {"cancel_by_request": True}},
                              KeyboardInterrupt()])
        else:
            assert command["client_request_id"] == ws.command["client_request_id"]
            raise OSError("connection lost")

    socket = Socket(script)
    socket.bind(monkeypatch)
    with pytest.raises(worker.WorkerTurnStopped) as stopped:
        worker.run_turn_via_worker(object(), "s", "test")
    assert not stopped.value.confirmed and len(socket.sent) == 2


def _print_arguments(monkeypatch, tmp_path, *options):
    import io
    import sys

    from openprogram.interfaces.cli import application

    schema = tmp_path / "out.json"
    schema.write_text(json.dumps({"type": "object", "properties": {"value": {"type": "integer"}},
                                  "required": ["value"], "additionalProperties": False}))
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(sys, "argv", ["openprogram", "-p", "test", "--no-project-binding",
                                    "--json-schema", str(schema), *options])
    parser, args = application._parse_arguments()
    application._run_print_prompt(args, parser, True)


def test_dispatch_failure_is_correlated_and_reported_in_every_output(monkeypatch, tmp_path, capsys):
    from openprogram.interfaces.server.ws_errors import operation_error_frame

    def script(ws, command):
        ws.frames.append(operation_error_frame(command, code="handler_error"))

    socket = Socket(script)
    socket.bind(monkeypatch)
    usage, transcript = tmp_path / "usage.json", tmp_path / "log.jsonl"
    with pytest.raises(SystemExit) as error:
        _print_arguments(monkeypatch, tmp_path, "--output-format", "stream-json",
                         "--usage-file", str(usage), "--transcript-file", str(transcript))
    assert error.value.code == 1
    request = socket.command["client_request_id"]
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[0]["type"] == "init" and events[-1]["type"] == "result"
    result, receipt = events[-1]["data"], json.loads(transcript.read_text().splitlines()[0])
    assert socket.clock == 0 and len(socket.sent) == 1
    assert events[0]["data"]["client_request_id"] == request
    for record in (result, receipt, json.loads(usage.read_text())):
        assert record["phase"] == "admission_unknown" and record["client_request_id"] == request
        assert record["error_retryable"] is False


@pytest.mark.parametrize("answer", ['{"value":42}', '{"value":"not a number"}'])
def test_schema_output_from_recovered_reply_is_validated(monkeypatch, tmp_path, capsys, answer):
    def script(ws, command):
        if command["action"] == "chat":
            ws.frames.append({"type": "worker_capabilities", "data": {"structured_output": True}})
            ws.refusal("request_admitted", execution_id="e1", original_msg_id="u1")
        elif command["action"] == "execution.replay":
            ws.replay("completed")
        else:
            ws.frames.append({"type": "session_loaded", "data": {
                "id": command["session_id"],
                "messages": [{"id": "u1_reply", "role": "assistant", "content": answer}]}})

    socket = Socket(script)
    socket.bind(monkeypatch)
    if "42" in answer:
        _print_arguments(monkeypatch, tmp_path)
        assert json.loads(capsys.readouterr().out) == {"value": 42}
    else:
        with pytest.raises(SystemExit) as error:
            _print_arguments(monkeypatch, tmp_path)
        assert error.value.code == 4
        assert "validation_failed" in capsys.readouterr().err
    assert len(socket.sent) == 3


@pytest.mark.parametrize("acknowledged", [False, True])
def test_unconfirmed_stop_preserves_signal_and_correlation(monkeypatch, capsys, acknowledged):
    import threading

    from openprogram.interfaces.cli.print_mode import print_turn

    def script(ws, command):
        if command["action"] == "chat":
            if acknowledged:
                ws.ack()
            ws.frames.append(KeyboardInterrupt())
            if not acknowledged:
                ws.frames.append(ConnectionClosedError(None, None))
        else:
            assert command["action"] == "execution.cancel"
            ws.frames.append({"type": "execution.command.updated", "command": {
                "execution_id": "e1", "command_id": command["command_id"], "status": "rejected"}})

    socket = Socket(script)
    socket.bind(monkeypatch)
    run = print_turn.PrintRun(session_id="local_example")
    monkeypatch.setattr(print_turn, "hold_signals", threading.Event)
    monkeypatch.setattr(print_turn, "stop_signal", lambda: "SIGTERM")
    with pytest.raises(SystemExit) as stopped:
        chat._print_oneshot_via_worker(object(), run.session_id, "test", run=run)
    assert stopped.value.code == 143
    row = print_turn.run_outcome(run)
    assert row["error_kind"] == ("execution_unconfirmed" if acknowledged else "admission_unknown")
    assert row["phase"] == ("in_turn" if acknowledged else "admission_unknown")
    assert row["error_retryable"] is False
    err = capsys.readouterr().err
    assert run.session_id in err and run.client_request_id in err


def test_after_receipt_the_original_reply_id_must_match(monkeypatch):
    def script(ws, command):
        if command["action"] == "chat":
            ws.refusal("request_admitted", execution_id="e1", original_msg_id="u1")
        else:
            ws.replay("running")
            ws.response("result", msg_id="u1", assistant_msg_id="wrong_reply", content="foreign")
            ws.response("result", msg_id="u1", assistant_msg_id="u1_reply", content="mine")

    socket = Socket(script)
    socket.bind(monkeypatch)
    assert worker.run_turn_via_worker(object(), "s", "test").reply == "mine"


@pytest.mark.parametrize("missing", ["silent", "not_found", "wrong_reply"])
def test_known_execution_without_terminal_result_stays_identifiable(monkeypatch, tmp_path, capsys, missing):
    def script(ws, command):
        if command["action"] == "chat":
            ws.ack()
        elif command["action"] == "execution.replay":
            assert command["execution_id"] == "e1"
            if missing == "not_found":
                ws.frames.append({"type": "execution.replay", "execution_id": "e1", "error": "not_found"})
            elif missing == "wrong_reply":
                ws.replay("completed")
        else:
            assert command["action"] == "load_session"
            ws.frames.append({"type": "session_loaded", "data": {"id": command["session_id"], "messages": [
                {"id": "u1_reply", "role": "assistant", "content": "foreign", "execution_id": "other"}]}})

    socket = Socket(script, noisy=True)
    socket.bind(monkeypatch)
    monkeypatch.setattr(worker, "_SNAPSHOT_INTERVAL_S", 1)
    with pytest.raises(SystemExit) as error:
        _print_arguments(monkeypatch, tmp_path, "--output-format", "json")
    assert error.value.code == 1
    output = capsys.readouterr()
    row = json.loads(output.out)
    assert (row["phase"], row["execution_id"], row["error_kind"]) == (
        "in_turn", "e1", "execution_unconfirmed")
    assert row["error_retryable"] is False and row["session_id"] in output.err and "e1" in output.err
    assert not row.get("reply")
    assert sum(json.loads(raw)["action"] == "chat" for raw in socket.sent) == 1


@pytest.mark.parametrize(("failure", "code"), [
    ("connect", 1), ("request_conflict", 1), ("permission_mode_forbidden", 1),
    ("runtime_failure", 1), ("invalid_schema", 2), ("unsupported", 3), ("validation_failed", 4),
])
def test_json_schema_does_not_reclassify_transport_or_admission_failure(
    monkeypatch, tmp_path, capsys, failure, code,
):
    def script(ws, command):
        if failure == "runtime_failure":
            ws.ack()
            ws.response("error", msg_id="u1", kind="auth", content="runtime error")
        else:
            ws.refusal(failure)

    socket = Socket(script)
    socket.bind(monkeypatch)
    if failure == "connect":
        def unavailable(_endpoint):
            raise worker.WorkerTurnError("connection refused")

        monkeypatch.setattr(worker, "_open", unavailable)
    with pytest.raises(SystemExit) as error:
        _print_arguments(monkeypatch, tmp_path, "--output-format", "json")
    assert error.value.code == code
    row = json.loads(capsys.readouterr().out)
    assert row["phase"] == ("in_turn" if failure == "runtime_failure" else "not_started")
    assert len(socket.sent) == int(failure != "connect")


def _run_sigterm(monkeypatch, capsys, script):
    import threading

    from openprogram.interfaces.cli.print_mode import print_stop, print_turn

    socket = Socket(script)
    socket.bind(monkeypatch)
    monkeypatch.setattr(worker, "resolve_worker", lambda: None if socket.sent else object())
    monkeypatch.setattr(print_stop, "time", socket)
    monkeypatch.setattr(print_stop, "CANCEL_GRACE_S", 0.05)
    monkeypatch.setattr(print_turn, "hold_signals", threading.Event)
    monkeypatch.setattr(print_turn, "stop_signal", lambda: "SIGTERM")
    monkeypatch.setattr(print_turn, "leave_stopped", lambda run, code: None)
    with pytest.raises(SystemExit) as stopped:
        chat.run_cli_chat(oneshot="test", output_format="json", tui=False, no_project_binding=True)
    assert stopped.value.code == 143
    return socket, capsys.readouterr()


@pytest.mark.parametrize("signal_first", [True, False], ids=["signal-first", "receipt-first"])
@pytest.mark.parametrize(("change", "ack", "expected"), [
    ({}, False, None),
    ({"status": "completed"}, False, None),
    ({"status": "running"}, False, "execution_unconfirmed"),
    ({"status": "cancelling"}, False, "execution_unconfirmed"),
    ({"status_version": None}, False, "execution_unconfirmed"),
    ({"session_id": "foreign"}, False, "admission_unknown"),
    ({"client_request_id": "foreign"}, False, "admission_unknown"),
    ({}, True, None),
    ({"status": "completed"}, True, None),
    ({"status_version": 1}, True, "execution_unconfirmed"),
    ({"execution_id": "foreign"}, True, "execution_unconfirmed"),
    ({"original_msg_id": "foreign"}, True, "execution_unconfirmed"),
])
def test_stop_at_repeat_uses_only_matching_terminal_receipt(
    monkeypatch, capsys, change, ack, expected, signal_first,
):
    from openprogram.interfaces.server.websocket_actions.chat.turn_request import (
        _chat_error_data,
        _client_request_id,
        request_receipt_fields,
    )

    def script(ws, command):
        if command["action"] == "execution.cancel":
            if signal_first or expected == "admission_unknown":
                assert command["client_request_id"] == ws.command["client_request_id"]
            else:
                assert command["execution_id"] == "e1"
            return
        if command["action"] == "execution.replay":
            assert command["execution_id"] == "e1"
            return
        assert command["action"] == "chat"

        def error(code, **fields):
            token = _client_request_id.set(command["client_request_id"])
            try:
                data = _chat_error_data(command["session_id"], code, code, **request_receipt_fields(fields))
            finally:
                _client_request_id.reset(token)
            ws.frames.append({"type": "chat_response", "data": data})
            return data

        if len(ws.sent) == 1:
            ws.frames.append({"type": "worker_capabilities", "data": {"cancel_by_request": True}})
            error("request_pending", retry_after_ms=10)
        else:
            _same_message_twice(ws.sent)
            if signal_first:
                ws.frames.append(KeyboardInterrupt())
            if ack:
                ws.ack()
            data = error("request_admitted", execution_id="e1", original_msg_id="u1",
                         status="cancelled", status_version=5)
            data.update(change)
            if not signal_first:
                ws.frames.append(KeyboardInterrupt())
            ws.frames.append(OSError("connection closed"))

    socket, output = _run_sigterm(monkeypatch, capsys, script)
    result = json.loads(output.out)
    assert (result["ended"], result["stopped_by"]) == ("cancelled", "SIGTERM")
    assert result["execution_id"] == (None if expected == "admission_unknown" else "e1")
    assert result["error_kind"] == expected
    assert ("may still be running" in output.err) == (expected is not None)
    actions = [json.loads(raw)["action"] for raw in socket.sent]
    assert actions.count("chat") == 2
    if signal_first:
        assert actions == ["chat", "chat", "execution.cancel"]
    elif expected is None or change.get("status") == "cancelling":
        assert "execution.cancel" not in actions
    else:
        assert actions.count("execution.cancel") == 1


def test_disconnect_on_stale_cancel_retry_preserves_signal_exit(monkeypatch, capsys):
    def script(ws, command):
        if command["action"] == "chat":
            ws.ack()
            ws.frames.append(KeyboardInterrupt())
            return
        assert command["action"] == "execution.cancel" and command["execution_id"] == "e1"
        if len(ws.sent) == 2:
            assert command["expected_version"] == 2
            ws.frames.append({"type": "execution.command.updated", "command": {
                "execution_id": "e1", "command_id": command["command_id"], "status": "rejected",
                "rejection_code": "stale_version",
                "latest_snapshot": {"execution_id": "e1", "status": "running", "status_version": 3}}})
            return
        assert command["command_id"] == json.loads(ws.sent[1])["command_id"]
        assert command["expected_version"] == 3
        raise OSError("cancel send failed")

    socket, output = _run_sigterm(monkeypatch, capsys, script)
    result = json.loads(output.out)
    assert (result["ended"], result["stopped_by"], result["execution_id"]) == ("cancelled", "SIGTERM", "e1")
    assert result["error_kind"] == "execution_unconfirmed" and result["error_retryable"] is False
    assert [json.loads(raw)["action"] for raw in socket.sent] == ["chat", "execution.cancel", "execution.cancel"]
    assert socket.clock == pytest.approx(0.05)


def test_plain_print_does_not_inherit_the_session_send_wait_limit(monkeypatch, capsys):
    class SlowReply(Socket):
        def recv(self, timeout):
            if self.frames[0]["type"] == "chat_response":
                self.clock += 301
            return super().recv(timeout)

    def script(ws, _):
        ws.ack()
        ws.response("result", msg_id="u1", content="still waiting for this reply")

    socket = SlowReply(script)
    socket.bind(monkeypatch)
    result, _ = _run(capsys, fmt="stream-json")
    assert result["ended"] == "completed" and result["reply"] == "still waiting for this reply"
    assert socket.clock == 301 and len(socket.sent) == 1
