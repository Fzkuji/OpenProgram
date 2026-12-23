"""Replay one isolated Worker's conversation through Web, the REPL and Python print.

Only the transport is replayed. No running app, build output or model account is
needed. The interactive clients use their installed npm workspace dependencies.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from collections import deque
from contextlib import closing
from pathlib import Path

import pytest
from websockets.exceptions import ConnectionClosedError

from tests.component.providers.scripted_provider import ScriptedText, ScriptedToolCall
from tests.support.transcript.live_server import RecordingSocket, live_chat, wait_until


def _request(handler, command, *, history=0):
    frames = []
    socket = RecordingSocket(frames.append)
    socket._history_protocol = history
    asyncio.run(handler(socket, command))
    return frames


def _run_state(sid):
    """The REPL correlates state reads. Web can also ask without a probe ID."""
    from openprogram.interfaces.server.websocket_actions.session.run_state import handle_get_run_state

    command = {"action": "get_run_state", "session_id": sid}
    return {
        "plain": _request(handle_get_run_state, command)[-1],
        "tagged": _request(handle_get_run_state, {**command, "request_id": "state-probe"})[-1],
    }


def _record(chat, name, text, answer, *, stop=None):
    from openprogram.interfaces.server import ws_delivery
    from openprogram.interfaces.server.websocket_actions import runtime
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    request_id = "send-" + name
    sid = chat.session_id
    command = {"action": "chat", "text": text, "session_id": sid,
               "permission_mode": "bypass", "client_request_id": request_id}
    record = {"text": text, "id": request_id, "answer": answer}
    if name == "normal":
        assert chat.server._try_reserve_run(sid, "other-socket", key="send:" + request_id)
        try:
            record["pending"] = _request(handle_chat, command)[-1]
        finally:
            chat.server._release_run_reservation(sid, "other-socket")
        assert record["pending"]["data"]["code"] == "request_pending"

    start = len(chat.timeline)
    if stop == "before":
        record["stop"] = _request(runtime.ACTIONS["execution.cancel"], {
            "type": "execution.command", "action": "execution.cancel", "session_id": sid,
            "command_id": "stop-before", "client_request_id": request_id, "payload": {},
        })
    elif stop == "during":
        chat.tools.held.add("lookup")
        chat.model.add(ScriptedText(answer), ScriptedToolCall("lookup", {}, "lookup-1"))
    else:
        chat.model.add(ScriptedText(answer))
    asyncio.run(handle_chat(chat.socket, command))
    ack = next(step["frame"] for step in chat.timeline[start:] if step["frame"]["type"] == "chat_ack")
    execution_id = chat.execution_id = ack["data"]["execution_id"]
    assert ack["data"]["client_request_id"] == request_id
    if stop == "during":
        chat.wait_tool("lookup")
        record["running"] = _request(handle_chat, command)[-1]
        receipt = record["running"]["data"]
        assert (receipt["code"], receipt["status"], receipt["execution_id"]) == (
            "request_admitted", "running", execution_id,
        )
        record["run"] = _run_state(sid)
        assert record["run"]["plain"]["data"]["run_task"]["execution_id"] == execution_id
        record["stop_at"] = len(chat.timeline) - start
        chat.cancel("stop-during")
    chat.wait_finished()
    # A stopped turn is over before its last frames are sent.
    wait_until(lambda: any(step.get("frame", {}).get("type") == "running_task_clear" for step in chat.timeline[start:]),
               what="the last frame of the turn")
    chat.wait_published()
    frames = [step["frame"] for step in chat.timeline[start:]]
    record["frames"] = frames
    record["skip"] = [i for i, frame in enumerate(frames)
                      if ws_delivery.frame_is_for_older_clients(chat.socket, json.dumps(frame))]
    if name == "normal":
        record["late_frames"] = [ack] + [
            f for f in frames if f["type"] == "running_task_clear"
            or (f["type"] == "chat_response" and f["data"]["type"] == "result")
        ]
        assert {f["type"] for f in record["late_frames"]} == {"chat_ack", "chat_response", "running_task_clear"}
    record["ack"] = ack
    record["execution"] = execution_id
    status = chat.store.get_execution(execution_id).status.value
    assert status == ("cancelled" if stop else "completed")
    assert chat.store.execution_for_request(sid, request_id) == execution_id
    _capture_recovery(record, command, status, include_reconnect=name == "normal")
    return record


def _capture_recovery(record, command, status, *, include_reconnect):
    """Probe the same durable execution after the original socket lost its reply."""
    from openprogram.interfaces.server.websocket_actions import runtime
    from openprogram.interfaces.server.websocket_actions.branch import handle_list_branches
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat
    from openprogram.interfaces.server.websocket_actions.session.load import handle_load_session

    sid, request_id, execution_id = command["session_id"], record["id"], record["execution"]
    record["admitted"] = _request(handle_chat, command)[-1]
    record["conflict"] = _request(handle_chat, {**command, "text": "changed"})[-1]
    for key, code in (("admitted", "request_admitted"), ("conflict", "request_conflict")):
        receipt = record[key]["data"]
        assert (receipt["code"], receipt["client_request_id"], receipt["execution_id"]) == (code, request_id, execution_id)
    if include_reconnect:
        # The client can press stop after the Worker finished but before the
        # final response arrived. Its original ACK still has the old version.
        record["late_stop"] = _request(runtime.ACTIONS["execution.cancel"], {
            "type": "execution.command", "action": "execution.cancel", "execution_id": execution_id,
            "command_id": "stop-after", "expected_version": record["ack"]["data"]["status_version"], "payload": {},
        })
        command_status = next(f["command"]["status"] for f in record["late_stop"]
                              if f["type"] == "execution.command.updated")
        assert command_status == "already_terminal"
    record["replay"] = _request(runtime.handle_execution_replay, {
        "action": "execution.replay", "execution_id": execution_id, "after_sequence": 0, "snapshot_only": True,
    })[-1]
    assert record["replay"]["snapshot"]["status"] == status
    load = {"action": "load_session", "session_id": sid}
    record["loaded"] = _request(handle_load_session, load)
    if include_reconnect:
        record["run"] = _run_state(sid)
        record["branches"] = _request(handle_list_branches, {"session_id": sid, "include_graph": False}, history=3)
        record["turns_loaded"] = _request(handle_load_session, {**load, "history_version": 3}, history=3)


@pytest.fixture(scope="module")
def trace(tmp_path_factory):
    from openprogram.runtime.execution.control.submission import CONTROL_CAPABILITIES

    root = tmp_path_factory.mktemp("client-parity")
    with pytest.MonkeyPatch.context() as env:
        env.setenv("OPENPROGRAM_DATA_DIR", str(root / "state"))
        return _record_conversation(root, CONTROL_CAPABILITIES)


def _record_conversation(root, capabilities):
    with live_chat(root) as chat, closing(chat.sessions):
        chat.client_read("open")
        # Capture the union of row and stream frames from this single execution.
        # The Web and the terminal take transcript updates, the print client stream events.
        chat._read_socket._history_protocol = 0
        result = {
            "sid": chat.session_id,
            "turns_open": chat.timeline[0]["read"]["frames"],
        }
        result["normal"] = _record(chat, "normal", "welcome", "parity-welcome")
        result["early"] = _record(chat, "early", "cancel first", "", stop="before")
        result["during"] = _record(chat, "during", "look up", "parity-partial", stop="during")
        result["next"] = _record(chat, "next", "new question", "parity-followup")
        assert chat.model.calls == 3
        turns = [result[key] for key in ("normal", "early", "during", "next")]
        inputs = chat.store.list_inputs_for_session(chat.session_id)
        assert len(inputs) == len(turns) == 4
        assert {item.execution_id: item.user_message_id for item in inputs} == {
            turn["execution"]: turn["ack"]["data"]["msg_id"] for turn in turns
        }
        result["handshake"] = {
            "type": "worker_capabilities",
            "data": {name: True for name in capabilities},
            "server": result["normal"]["ack"]["data"]["server"],
        }
        assert [r["content"] for r in chat.sessions.get_branch(chat.session_id) if r.get("role") == "user"] == [
            turn["text"] for turn in turns
        ]
        return result


class _PrintSocket:
    """Replay recorded frames through the print transport with a bounded retry clock."""

    def __init__(self, trace, case):
        self.trace = trace
        self.case = case
        self.turn = trace[case if case in trace else "normal"]
        self.frames = deque()
        self.sent = []
        self.keys = {}
        self.clock = 0.0
        self.connections = 0
        self.connected = False

    def open(self, _endpoint):
        assert not self.connected
        self.connected = True
        self.connections += 1
        assert self.connections <= 2
        return self

    def send(self, raw):
        assert self.connected
        frame = json.loads(raw)
        action = frame["action"]
        self.sent.append(frame)
        turn = self.turn
        if action == "chat":
            assert frame["text"] == ("changed" if self.case == "conflict" else turn["text"])
            assert frame["session_id"] == self.trace["sid"]
            self.keys[turn["id"]] = frame["client_request_id"]
            if self.case == "pending":
                assert len(self.sent) <= 2
                self.frames.append(turn["pending" if len(self.sent) == 1 else "admitted"])
            elif self.case == "conflict":
                self.frames.append(turn["conflict"])
            elif self.case == "reconnect":
                self.frames.extend([turn["ack"], ConnectionClosedError(None, None)])
            elif self.case in ("early", "after"):
                initial = self.trace["handshake"] if self.case == "early" else turn["ack"]
                self.frames.extend([initial, KeyboardInterrupt()])
            elif self.case == "during":
                self.frames.extend(turn["frames"][:turn["stop_at"]])
                self.frames.extend(self.trace["normal"]["late_stop"])
                self.frames.extend([self.trace["normal"]["ack"], KeyboardInterrupt()])
            else:
                if self.case == "next":
                    previous = self.trace["normal"]
                    self.frames.append(previous["conflict"])
                    self.frames.extend(previous["late_frames"])
                self.frames.extend(turn["frames"])
        elif action == "execution.cancel":
            if self.case == "early":
                assert frame["client_request_id"] == self.keys[turn["id"]]
                self.keys["stop-before"] = frame["command_id"]
                self.frames.extend(turn["stop"] + turn["frames"])
            else:
                assert frame["execution_id"] == turn["execution"]
                self.keys["stop-" + self.case] = frame["command_id"]
                self.frames.extend(turn["late_stop"] if self.case == "after" else turn["frames"][turn["stop_at"]:])
        elif action == "execution.replay":
            assert frame["execution_id"] == turn["execution"]
            self.frames.append(turn["replay"])
        else:
            assert action == "load_session" and frame["session_id"] == self.trace["sid"]
            self.frames.extend(turn["loaded"])

    def recv(self, timeout):
        assert self.connected
        while self.frames:
            item = self.frames.popleft()
            if isinstance(item, BaseException):
                raise item
            if item["type"] != "transcript_update":
                return json.dumps(self._bind(item))
        self.clock += timeout
        assert self.clock < 35, "still waiting after a terminal frame"
        raise TimeoutError

    def _bind(self, frame):
        # The print client owns the request and cancel IDs, the Worker owns all other IDs.
        def bind(obj):
            for key in ("client_request_id", "clientRequestId", "command_id"):
                if key in obj:
                    obj[key] = self.keys.get(obj[key], obj[key])
            return obj
        return json.loads(json.dumps(frame), object_hook=bind)

    def close(self):
        self.connected = False
        self.frames.clear()

    def monotonic(self):
        return self.clock

    def sleep(self, delay):
        self.clock += delay


@pytest.mark.parametrize("case", ["normal", "early", "during", "after", "next", "pending", "conflict", "reconnect"])
def test_print(trace, case, tmp_path, capsys, monkeypatch, request):
    from openprogram.interfaces.cli import chat
    from openprogram.interfaces.cli.print_mode import worker_turn
    from openprogram.state.store.session.session_store import SessionStore

    transport = _PrintSocket(trace, case)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    sessions = SessionStore(tmp_path / "sessions")
    request.addfinalizer(sessions.close)
    sessions.create_session(trace["sid"], "main")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: sessions)
    monkeypatch.setattr(worker_turn, "resolve_worker", lambda: object())
    monkeypatch.setattr(worker_turn, "_open", transport.open)
    monkeypatch.setattr(worker_turn, "time", transport)
    monkeypatch.setattr(chat, "_print_oneshot_in_process", lambda *a, **kw: pytest.fail("unexpected standalone turn"))
    exit_code = 0
    try:
        chat.run_cli_chat(oneshot="changed" if case == "conflict" else transport.turn["text"],
                          resume=trace["sid"], tui=False, output_format="json", no_project_binding=True)
    except SystemExit as exc:
        exit_code = exc.code

    output = capsys.readouterr()
    row = json.loads(output.out.strip().splitlines()[-1])
    assert not transport.connected
    assert transport.connections == (2 if case == "reconnect" else 1)
    commands = [f for f in transport.sent if f["action"] == "chat"]
    # Each transmission has its own request_id; the message and its key stay the same.
    transmissions = [f.pop("request_id") for f in commands]
    assert len(set(transmissions)) == len(commands) == (2 if case == "pending" else 1)
    assert commands == [commands[0]] * len(commands)
    assert row["client_request_id"] == commands[0]["client_request_id"]
    assert row["session_id"] == trace["sid"]
    if case in ("pending", "reconnect"):
        assert [f["action"] for f in transport.sent[len(commands):]] == ["execution.replay", "load_session"]
    if case == "conflict":
        assert exit_code == 1 and row["error_kind"] == "request_conflict" and not row.get("execution_id")
        return
    assert row["execution_id"] == transport.turn["execution"]
    if case in ("early", "during", "after"):
        assert exit_code == 130 and row["ended"] == "cancelled" and not row.get("error_kind")
        assert [f["action"] for f in transport.sent].count("execution.cancel") == 1
        if case == "after":
            assert "already finished" in output.err
    else:
        assert exit_code == 0 and row["ended"] == "completed" and row["reply"] == transport.turn["answer"]


def _missing_client(reason):
    if os.environ.get("OPENPROGRAM_REQUIRE_CLIENT_PARITY") == "1":
        pytest.fail(reason)
    pytest.skip(reason)


@pytest.mark.slow
@pytest.mark.parametrize("app", ("web", "cli"))
@pytest.mark.parametrize("scenario", ("lifecycle", "recover"))
def test_interactive_client(trace, app, scenario, tmp_path, pytestconfig):
    """Use OPENPROGRAM_REQUIRE_CLIENT_PARITY=1 to require both npm clients in Dev verification."""
    node = shutil.which("node")
    if not node:
        _missing_client(f"Node.js is required to run the {app} parity test")
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "SystemDrive", "COMSPEC", "PATHEXT") if k in os.environ}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), OPENPROGRAM_STATE_DIR=str(tmp_path / "state"))
    adapter = Path(__file__).with_name("chat_client_parity.mjs")
    result = subprocess.run(
        [node, adapter, app, scenario, tmp_path],
        input=json.dumps(trace),
        text=True,
        capture_output=True,
        cwd=pytestconfig.rootpath,
        env=env,
        timeout=180,
    )
    if result.returncode == 77:
        _missing_client(result.stderr.strip())
    assert result.returncode == 0, (result.stderr + result.stdout)[-5000:]
    # A terminal client exiting gracefully on Escape must not skip the remaining checks.
    assert f"parity passed {app} {scenario}" in result.stdout.splitlines()
