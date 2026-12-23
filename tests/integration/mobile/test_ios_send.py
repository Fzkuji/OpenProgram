"""The iOS client keeps a sent message until the Worker answers for it.

Builds the app's own ``TelegramWorld.swift`` and ``ComputerConnection.swift``
for macOS, with stand-ins for the files that need Telegram's source
(``ios_client/``), and runs them against a loopback Worker that loses
connections and answers on purpose, or with no socket at all (``offline``).
The app itself is not built here.
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from openprogram.interfaces.send_refusal import SEND_REFUSALS
from tests.component.agent.execution.test_agent_continuation_real import (  # noqa: F401
    _WebSocket,
    real_agent_chat,
)
from tests.component.providers.scripted_provider import ScriptedText
from tests.support.refusal_frames import CASES, REPEAT_CASES, frames_of
from tests.support.repository import ROOT
from tests.support.waiting import wait_until
from tests.support.wire_frames import check_frame

pytestmark = [
    pytest.mark.macos,
    pytest.mark.skipif(sys.platform != "darwin" or shutil.which("swiftc") is None,
                       reason="needs macOS and the Swift compiler"),
]

HERE = Path(__file__).resolve().parent / "ios_client"
BACKEND = ROOT / "apps/mobile/ios/OpenProgram/Backend"
CLOSE = object()


@pytest.fixture(scope="session")
def client_binary(tmp_path_factory) -> Path:
    """The client, built once for all processes of a run: the compiler takes ten seconds and every core."""
    run = tmp_path_factory.getbasetemp()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        run = run.parent
    out = run / "ios-client"
    with open(run / "ios-client.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not (out / "client").exists():
            shutil.rmtree(out, ignore_errors=True)
            out.mkdir()
            _build_client(out)
    return out / "client"


def _build_client(out: Path) -> None:
    # The reader of the Worker's attachment markers, without the rest of a
    # file that builds Telegram's media objects.
    media = (BACKEND / "TelegramMedia.swift").read_text(encoding="utf-8")
    start = media.index("struct TelegramFile:")
    end = media.index("\n}\n", media.index("enum TelegramMarkers {")) + 3
    (out / "TelegramMarkers.swift").write_text("import Foundation\n" + media[start:end], encoding="utf-8")
    # What a wait holds, without how Telegram draws it.
    waits = (BACKEND / "TelegramWaits.swift").read_text(encoding="utf-8")
    held = waits[waits.index("final class TelegramWaitItem {"):waits.index("    private static func scopeTitle(")]
    (out / "TelegramWaitItem.swift").write_text("import Foundation\n" + held + "}\n", encoding="utf-8")
    # An extension in the same file reaches the decoder and the frames that
    # wait for a socket, which the app keeps private.
    connection = (BACKEND / "ComputerConnection.swift").read_text(encoding="utf-8")
    (out / "ComputerConnection.swift").write_text(connection + '''
extension ComputerConnection {
    func inject(_ frame: [String: Any]) {
        self.deliver(try! JSONSerialization.data(withJSONObject: frame))
    }
    var outgoingChats: [[String: Any]] { return self.pending.filter { $0["action"] as? String == "chat" } }
}
''', encoding="utf-8")
    compiler = ["swiftc", "-Onone", "-swift-version", "5", "-module-cache-path", str(out / "modules")]
    for command in (
        [*compiler, "-parse-as-library", "-emit-module", "-emit-library", "-static",
         "-module-name", "TelegramApi", str(HERE / "TelegramApi.swift"), "-o", "libTelegramApi.a"],
        [*compiler, "-I", ".", "-L", ".", "-lTelegramApi", str(HERE / "main.swift"), str(HERE / "StandIns.swift"),
         "TelegramMarkers.swift", "TelegramWaitItem.swift", "ComputerConnection.swift",
         *(str(BACKEND / f"{name}.swift") for name in (
             "TelegramWorld", "TelegramToolResults", "TelegramIdentity", "Wire.generated")), "-o", "client.new"],
    ):
        built = subprocess.run(command, cwd=out, capture_output=True, text=True, timeout=110)
        assert built.returncode == 0, built.stderr
    (out / "client.new").rename(out / "client")


UNDECIDED = {"run_active": False, "restart_undecided": True}


class Worker:
    """A loopback Worker. ``answer`` gets each chat frame and its place among
    them, and returns the frames to send, or a coroutine that does; ``CLOSE``
    among them ends the connection there."""

    def __init__(self, answer, capabilities=("repeat_send",), branch=None, turns=()) -> None:
        self.answer = answer
        self.capabilities = capabilities
        self.chats: list[dict] = []
        self.commands: list[dict] = []
        self.turns: list[dict] = list(turns)
        self.unlisted: set[str] = set()
        self.branch: str | None = branch
        # The run state of ``c``; None leaves a question about it unanswered.
        self.run: dict | None = {"run_active": False}
        self.asked = 0
        self.outputs: list[dict] = []
        self.output: dict = {}
        self._late: set[asyncio.Task] = set()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=lambda: asyncio.run(self._serve()), daemon=True)
        self._thread.start()
        assert self._ready.wait(10)

    async def _serve(self) -> None:
        from websockets.asyncio.server import serve

        self._loop, self._stop = asyncio.get_running_loop(), asyncio.Event()
        async with serve(self._handle, "127.0.0.1", 0, max_size=None) as server:
            self._server = server
            self.origin = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            self._ready.set()
            await self._stop.wait()

    def close(self) -> None:
        if not self._thread.is_alive():
            return
        self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(10)
        assert not self._thread.is_alive()

    def drop(self) -> None:
        """End every connection, as a lost network does."""
        self._loop.call_soon_threadsafe(lambda: [ws.transport.abort() for ws in self._server.connections])

    def push(self, frame: dict) -> None:
        """Send a frame nobody asked for to every connection."""
        text = json.dumps(frame)
        asyncio.run_coroutine_threadsafe(self._push(text), self._loop).result(10)

    async def _push(self, text: str) -> None:
        for ws in list(self._server.connections):
            await ws.send(text)

    def reading(self, go_on: bool) -> None:
        """Take nothing more from the connections, not even a heartbeat, or go on."""
        self._loop.call_soon_threadsafe(lambda: [
            ws.transport.resume_reading() if go_on else ws.transport.pause_reading()
            for ws in self._server.connections])

    async def _handle(self, ws) -> None:
        if self.capabilities is not None:
            await ws.send(json.dumps({"type": "worker_capabilities", "data": {},
                                      "server": {"capabilities": list(self.capabilities)}}))
        async for text in ws:
            if text == "ping":
                await ws.send(json.dumps({"type": "pong"}))
                continue
            answer = self._reply(json.loads(text))
            if asyncio.iscoroutine(answer):
                # The heartbeat is answered meanwhile, as the Worker does.
                late = asyncio.create_task(self._send(ws, answer))
                self._late.add(late)
                late.add_done_callback(self._late.discard)
            else:
                await self._send(ws, answer)

    async def _send(self, ws, answer) -> None:
        for frame in await answer if asyncio.iscoroutine(answer) else answer:
            if frame is CLOSE:
                ws.transport.abort()
                return
            await ws.send(json.dumps(frame, default=str))

    def _reply(self, cmd: dict):
        action = cmd.get("action")
        if action == "list_projects":
            return [{"type": "projects_list", "data": {"projects": [
                {"id": "p", "name": "Project", "is_default": True, "session_ids": ["c", "far"]}]}}]
        if action == "list_sessions":
            row = {"title": "Chat", "created_at": 1.0, "updated_at": 2.0}
            begun = dict.fromkeys(chat["session_id"] for chat in self.chats)
            return [{"type": "sessions_list", "local_only": True, "request_id": cmd.get("request_id"), "data": [
                {"id": "c", **row}, {"id": "far", "machine_id": "m2", **row},
                *({"id": id_, **row} for id_ in begun if id_ not in ("c", "far", *self.unlisted))]}]
        if action == "load_session":
            return [{"type": "session_loaded", "data": {
                "id": cmd["session_id"], "action": "load_session", "request_id": cmd.get("request_id"),
                "active_branch_id": self.branch,
                **(UNDECIDED if self.run is None else self.run), "turns": self.turns, "window": {"start": 0, "total": len(self.turns)}}}]
        if action == "get_full_tool_output":
            self.outputs.append(cmd)
            names = {name: cmd[name] for name in ("session_id", "message_id", "node_id", "request_id")}
            return [{"type": "full_tool_output", "data": {**names, **self.output}}]
        if action == "get_run_state":
            self.asked += 1
            return [self.run_state()] if self.run is not None else []
        if action == "chat":
            self.chats.append(cmd)
            return self.answer(cmd, len(self.chats))
        if cmd.get("type") == "execution.command":
            self.commands.append(cmd)
            return self.command_result(cmd)
        return []

    def run_state(self) -> dict:
        return {"type": "run_state", "data": {"session_id": "c", "run_task": None, **(self.run or {})}}

    def command_result(self, cmd: dict) -> list[dict]:
        command = {"command_id": cmd["command_id"], "execution_id": cmd["execution_id"], "status": "applied",
                   "result_version": cmd["expected_version"] + 1, "rejection_code": None}
        return [{"type": "execution.command.updated", "command": command, "data": {"command": command}}]


class Phone:
    def __init__(self, binary: Path, origin: str | list[str], home: Path, heartbeat: float | None = None,
                 restart_hold: str | None = None, speed: float | None = None) -> None:
        self.events: list[dict] = []
        self._lines: queue.Queue = queue.Queue()
        self._process = subprocess.Popen(
            [str(binary), *([origin] if isinstance(origin, str) else origin)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, env={
                **os.environ, "CFFIXED_USER_HOME": str(home), "NO_PROXY": "*",
                **({"HEARTBEAT_SECONDS": str(heartbeat)} if heartbeat else {}),
                **({"RESTART_HOLD_SECONDS": restart_hold} if restart_hold else {}),
                **({"CLOCK_SPEED": str(speed)} if speed else {})})
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        for line in self._process.stdout:
            self._lines.put(json.loads(line))

    def do(self, command: str, **fields) -> None:
        self._process.stdin.write(json.dumps({"do": command, **fields}) + "\n")
        self._process.stdin.flush()

    def until(self, event: str, timeout: float = 20, **fields) -> dict:
        """The next event of this kind; every event passed is in ``events``."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                found = self._lines.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                pytest.fail(f"no {event} {fields}; got {self.events}")
            self.events.append(found)
            if found["event"] == event and all(found.get(name) == value for name, value in fields.items()):
                return found

    def shown(self, chat: str = "c") -> dict:
        self.do("show", chat=chat)
        return self.until("chat")

    def alerts(self) -> list[str]:
        self.shown()
        return [event["text"] for event in self.events if event["event"] == "alert"]

    def close(self) -> None:
        self._process.stdin.close()
        try:
            self._process.wait(10)
        finally:
            self._process.kill()
            self._process.wait()
        self._reader.join(10)


@pytest.fixture
def connect(client_binary, tmp_path):
    """Starts a Worker and a phone that has read chat ``c``."""
    open_things: list = []

    def start(answer, chat: str = "c", heartbeat: float | None = None,
              restart_hold: str | None = None, speed: float | None = None, **worker) -> tuple[Phone, Worker]:
        server = Worker(answer, **worker)
        open_things.append(server)
        phone = Phone(client_binary, server.origin, tmp_path, heartbeat, restart_hold, speed)
        open_things.insert(0, phone)
        phone.until("ready")
        phone.do("read", chat=chat)
        phone.until("read", found=True)
        return phone, server

    yield start
    for thing in open_things:
        thing.close()


def ack(cmd: dict, **fields) -> dict:
    return {"type": "chat_ack", "data": {
        "session_id": cmd["session_id"], "client_request_id": cmd["client_request_id"], "text": cmd["text"], **fields}}


def refusal(cmd: dict, code: str, content: str = "") -> dict:
    return {"type": "chat_response", "data": {
        "type": "error", "session_id": cmd["session_id"], "client_request_id": cmd["client_request_id"],
        "code": code, "content": content}}


def forbidden(cmd: dict, **fields) -> dict:
    return {"type": "error", "error": "forbidden", "action": "chat", "session_id": cmd["session_id"],
            "request_id": cmd["request_id"], "detail": "missing scope", **fields}


def failed(cmd: dict, code: str, type_: str = "operation_error") -> dict:
    return {"type": type_, "data": {
        "action": "chat", "code": code, "session_id": cmd["session_id"], "request_id": cmd["request_id"],
        "client_request_id": cmd["client_request_id"], "message": "internal wording", "retryable": False}}


def repeats(again: dict, first: dict) -> bool:
    """The same message under its ``client_request_id``, as a transmission of its own."""
    return ({**again, "request_id": ""} == {**first, "request_id": ""}
            and len({again["request_id"], first["request_id"], first["client_request_id"]}) == 3)


def turn(number: int, text: str) -> dict:
    return {"id": f"t{number}", "rows": [{"id": f"u{number}", "role": "user", "content": text, "timestamp": 5.0}]}


def ids(server: Worker) -> list[str]:
    return [cmd["client_request_id"] for cmd in server.chats]


def texts(chat: dict) -> list[str]:
    assert "gone" not in chat, "the phone does not have this chat"
    return [row["text"] for turn in chat["turns"] for row in turn]


def test_a_lost_ack_repeats_the_send_and_shows_one_message(connect):
    def answer(cmd, number):
        if number == 1:
            server.turns.append(turn(1, cmd["text"]))
            return [CLOSE]
        return [refusal(cmd, "request_admitted")]

    phone, server = connect(answer)
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.until("sent", taken=True)
    assert len(server.chats) == 2 and repeats(server.chats[1], server.chats[0])
    assert texts(phone.shown()) == ["hello"]
    assert phone.alerts() == []


def test_a_message_waits_through_a_disconnect_for_its_ack(connect):
    """Its first copy never arrived: the repeat is the send that counts."""
    phone, server = connect(lambda cmd, number: [CLOSE] if number == 1 else [ack(cmd)])
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.do("send", chat="c", text="next", **{"as": "n"})
    phone.until("sent", **{"as": "m"}, taken=True)
    phone.until("sent", **{"as": "n"}, taken=True)
    first, again, following = ids(server)
    assert first == again != following
    assert [cmd["text"] for cmd in server.chats] == ["hello", "hello", "next"]


@pytest.mark.parametrize("capabilities", [None, (), ("no_web",)])
def test_a_worker_without_repeat_send_gets_nothing_twice(connect, capabilities):
    phone, server = connect(lambda cmd, number: [CLOSE] if number == 1 else [ack(cmd)], capabilities=capabilities)
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.until("sent", taken=False)
    phone.until("alert", popup=True)
    assert len(server.chats) == 1
    assert texts(phone.shown()) == []

    # The person sends it again: this Worker does not know a repeated id.
    phone.do("send", chat="c", text="hello", **{"as": "again"})
    phone.until("sent", **{"as": "again"}, taken=True)
    assert len(set(ids(server))) == 2


def test_a_chat_of_another_machine_is_not_repeated(connect):
    """The connected Worker speaks for itself, not for the one it forwards to."""
    phone, server = connect(lambda cmd, number: [CLOSE], chat="far")
    phone.do("send", chat="far", text="hello", **{"as": "m"})
    phone.until("sent", taken=False)
    assert len(server.chats) == 1


def test_a_message_no_connection_lasts_for_is_marked_as_not_sent(connect):
    """And sent again by hand it keeps its id, edited it does not."""
    phone, server = connect(lambda cmd, number: [CLOSE] if number <= 3 else [ack(cmd)])
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.until("sent", timeout=30, taken=False)
    assert phone.until("alert")["text"].startswith(("Message not sent", "消息未发送"))
    assert len(server.chats) == 3 and len(set(ids(server))) == 1

    phone.do("send", chat="c", text="hello, edited", **{"as": "edited"})
    phone.until("sent", timeout=30, **{"as": "edited"}, taken=True)
    assert ids(server)[3] != ids(server)[0]


def test_an_unedited_resend_repeats_the_id_until_it_is_taken(connect):
    phone, server = connect(lambda cmd, number: [refusal(cmd, "locked", "Busy elsewhere.")] if number == 1 else [
        ack(cmd), {"type": "running_task_clear", "data": {"session_id": "c"}}])
    file = [{"name": "a.txt", "content": "bytes"}]
    for name, taken in (("m", False), ("again", True), ("new", True)):
        phone.do("send", chat="c", text="hello", files=file, **{"as": name})
        phone.until("sent", **{"as": name}, taken=taken)
    first, again, new = ids(server)
    assert first == again != new
    assert any("Busy elsewhere." in text for text in phone.alerts())


def test_the_same_words_on_another_branch_are_another_message(connect):
    def answer(cmd, number):
        if number == 1:
            return [refusal(cmd, "locked")]
        if number == 2:
            server.branch = "b2"
            return [ack(cmd), {"type": "running_task_clear", "data": {"session_id": "c"}}]
        return [ack(cmd)]

    phone, server = connect(answer, branch="b1")
    for text, name, taken in (("hello", "m", False), ("other", "n", True), ("hello", "again", True)):
        phone.do("send", chat="c", text=text, **{"as": name})
        phone.until("sent", **{"as": name}, taken=taken)
    assert len(set(ids(server))) == 3


def test_a_message_sent_again_after_the_app_was_ended_keeps_its_id(connect, client_binary, tmp_path):
    """Telegram sends what it has no answer for again, under its own number."""
    phone, server = connect(lambda cmd, number: [] if number == 1 else [refusal(cmd, "request_admitted")])
    phone.do("send", chat="c", text="hello", random=-7, **{"as": "m"})
    assert wait_until(lambda: server.chats)
    phone.close()
    server.turns.append(turn(1, "hello"))

    phone = Phone(client_binary, server.origin, tmp_path)
    try:
        phone.until("ready")
        phone.do("read", chat="c")
        phone.until("read", found=True)
        phone.do("send", chat="c", text="hello", random=-7, **{"as": "m"})
        phone.until("sent", taken=True)
        assert len(set(ids(server))) == 1
        assert wait_until(lambda: texts(phone.shown()) == ["hello"])
    finally:
        phone.close()


def test_messages_end_when_their_world_is_let_go(connect):
    """The combined list drops a world it stops: its sends are told all the same."""
    phone, server = connect(lambda cmd, number: [])
    for name in ("m", "queued"):
        phone.do("send", chat="c", text=name, **{"as": name})
    assert wait_until(lambda: server.chats)
    phone.do("let go")
    for name in ("m", "queued"):
        phone.until("sent", **{"as": name}, taken=False)


def test_a_send_that_was_not_saved_goes_again_under_a_new_id(connect):
    phone, server = connect(lambda cmd, number: [refusal(cmd, "send_not_saved")] if number == 1 else [ack(cmd)])
    for name, taken in (("m", False), ("again", True)):
        phone.do("send", chat="c", text="hello", **{"as": name})
        phone.until("sent", **{"as": name}, taken=taken)
    assert len(set(ids(server))) == 2


def test_files_of_a_message_taken_earlier_are_known_by_their_place(connect):
    marker = 'see this\n[attachment: a.txt (txt, 0.0 KB) @json "/kept/a.txt"]'

    def answer(cmd, number):
        if number == 1:
            server.turns.append(turn(1, marker))
            return [CLOSE]
        return [refusal(cmd, "request_admitted")]

    phone, server = connect(answer)
    phone.do("send", chat="c", text="see this", files=[{"name": "a.txt", "content": "bytes"}], **{"as": "m"})
    phone.until("sent", taken=True)
    shown = phone.shown()
    assert shown["known"] == ["/kept/a.txt"]
    assert [row["files"] for turn in shown["turns"] for row in turn] == [["/kept/a.txt"]]
    assert server.chats[0]["attachments"] == server.chats[1]["attachments"]


def test_a_new_chat_is_begun_once(connect):
    phone, server = connect(lambda cmd, number: [CLOSE] if number == 1 else [refusal(cmd, "request_admitted")])
    phone.do("create")
    chat = phone.until("created")["chat"]
    server.turns.append(turn(1, "hello"))
    phone.do("send", chat=chat, text="hello", **{"as": "m"})
    phone.until("sent", taken=True)
    assert [cmd["session_id"] for cmd in server.chats] == [chat, chat]
    assert phone.shown(chat)["local"] is False


def test_a_new_chat_stays_when_the_projects_are_listed_before_the_chats(connect):
    """The projects are asked for as the chat is taken; the list of chats the
    phone holds then is one from before it."""
    def answer(cmd, number):
        server.turns.append(turn(1, "as the Worker keeps it"))
        return [ack(cmd)]

    phone, server = connect(answer)
    phone.do("create")
    chat = phone.until("created")["chat"]
    phone.do("send", chat=chat, text="hello", **{"as": "m"})
    phone.until("sent", taken=True)
    # Its turns are asked for after the projects, on the same connection.
    server.push({"type": "running_task_clear", "data": {"session_id": chat}})
    assert wait_until(lambda: texts(phone.shown(chat)) == ["as the Worker keeps it"])

    # Deleted on the computer it goes: the next list does not have it.
    server.unlisted.add(chat)
    server.push({"type": "session_deleted", "session_id": chat})
    assert wait_until(lambda: phone.shown(chat).get("gone"))


@pytest.mark.parametrize("disconnected", [True, False])
def test_a_new_chat_deleted_before_the_answer_is_not_begun_again(connect, disconnected):
    phone, server = connect(lambda cmd, number: [CLOSE] if disconnected else [])
    phone.do("create")
    chat = phone.until("created")["chat"]
    phone.do("send", chat=chat, text="hello", **{"as": "m"})
    if disconnected:
        phone.until("reachable", open=False)
    else:
        assert wait_until(lambda: server.chats)
    phone.do("delete", chat=chat)
    phone.until("sent", taken=False)
    if not disconnected:
        server.drop()
        phone.until("reachable", open=False)
    phone.until("reachable", open=True)
    phone.shown()
    assert len(server.chats) == 1 and phone.alerts() == []


def test_another_turns_end_does_not_answer_for_a_message(connect):
    """The Worker names the message it refuses, so an error without its id is
    another turn's, and the message keeps its place in the chat."""
    def answer(cmd, number):
        if number == 1:
            return [CLOSE]
        end = {"type": "chat_response", "data": {"type": "error", "session_id": "c", "content": "other turn"}}
        return [end, {"type": "running_task_clear", "data": {"session_id": "c"}}, ack(cmd)]

    phone, server = connect(answer)
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.until("sent", taken=True)
    assert phone.alerts() == []


def test_a_command_the_worker_runs_itself_is_taken(connect):
    def answer(cmd, number):
        failed = cmd["text"].startswith("/nothing")
        return [{"type": "chat_response", "data": {
            "type": "local_command", "session_id": "c", "client_request_id": cmd["client_request_id"],
            "content": "No such skill." if failed else "Renamed.", **({"error": True} if failed else {})}}]

    phone, _server = connect(answer)
    phone.do("send", chat="c", text="/rename x", **{"as": "m"})
    phone.until("sent", **{"as": "m"}, taken=True)
    assert texts(phone.shown()) == ["/rename x", "Renamed."]
    phone.do("send", chat="c", text="/nothing", **{"as": "n"})
    phone.until("sent", **{"as": "n"}, taken=False)
    assert any("No such skill." in text for text in phone.alerts())


@pytest.mark.parametrize("answered", [ack, lambda cmd: refusal(cmd, "run_active")])
def test_a_command_that_starts_a_turn_waits_for_the_turns_answer(connect, answered):
    """``/goal resume`` answers first; its turn is then taken, or has to wait."""
    def answer(cmd, number):
        if number > 1:
            return [ack(cmd)]
        return [{"type": "chat_response", "data": {
            "type": "local_command", "session_id": "c", "client_request_id": cmd["client_request_id"],
            "content": "Resuming."}}, answered(cmd)]

    phone, server = connect(answer)
    phone.do("send", chat="c", text="/goal resume", **{"as": "m"})
    phone.until("sent", taken=True)
    assert len(server.chats) == (1 if answered is ack else 2)
    assert texts(phone.shown()) == ["/goal resume"]


def test_a_command_answered_before_the_connection_was_lost_is_not_repeated(connect):
    phone, server = connect(lambda cmd, number: [{"type": "chat_response", "data": {
        "type": "local_command", "session_id": "c", "client_request_id": cmd["client_request_id"],
        "content": "Renamed."}}])
    phone.do("send", chat="c", text="/rename x", **{"as": "m"})
    assert wait_until(lambda: server.chats)
    time.sleep(0.5)
    server.drop()
    phone.until("sent", taken=True)
    phone.until("reachable", open=True)
    phone.shown()
    assert len(server.chats) == 1


def test_a_phone_without_the_right_to_send_is_told(connect):
    phone, _server = connect(lambda cmd, number: [forbidden(cmd)])
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.until("sent", taken=False)
    assert "missing scope" not in phone.until("alert")["text"]


@pytest.mark.parametrize("reached", [True, False])
def test_messages_end_when_the_phone_moves_to_another_computer(connect, reached):
    phone, server = connect(lambda cmd, number: [] if reached else [CLOSE])
    other = SimpleNamespace(origin="http://127.0.0.1:9")
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    if not reached:
        phone.until("reachable", open=False)
    else:
        assert wait_until(lambda: server.chats)
    phone.do("computer", origin=other.origin, id="two")
    phone.until("sent", taken=False)
    phone.until("alert")


def test_an_answer_may_take_longer_than_thirty_seconds(connect):
    """33 seconds by the clock of the app, whose timers and limits run ten times as fast here."""
    async def late(cmd):
        await asyncio.sleep(3.3)
        return [ack(cmd)]

    phone, server = connect(lambda cmd, number: late(cmd), speed=10)
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.until("sent", timeout=100, taken=True)
    assert len(set(ids(server))) == 1


def test_a_long_upload_is_not_taken_for_a_dead_connection(connect):
    """The heartbeat waits behind the file, and so does its answer."""
    phone, server = connect(lambda cmd, number: [ack(cmd)], heartbeat=0.5)
    server.reading(False)
    phone.do("send", chat="c", text="see this", files=[{"name": "a.bin", "bytes": 8 << 20}], **{"as": "m"})
    time.sleep(3)
    server.reading(True)
    phone.until("sent", timeout=60, taken=True)
    assert len(server.chats) == 1
    assert not [event for event in phone.events if event["event"] == "reachable" and not event["open"]]


def test_a_dead_connection_is_found_by_its_heartbeat(connect):
    phone, server = connect(lambda cmd, number: [], heartbeat=0.5)
    server.reading(False)
    phone.until("reachable", timeout=20, open=False)
    phone.until("reachable", open=True)
    server.reading(True)


@pytest.mark.parametrize("silent", [True, False])
def test_an_address_found_while_the_old_socket_is_open_is_used_next(connect, silent):
    """Out of the house the local address may stay open and say nothing: the
    remote one that answered meanwhile is where the phone goes on."""
    phone, home = connect(lambda cmd, number: [ack(cmd)])
    away = Worker(lambda cmd, number: [ack(cmd)])
    try:
        phone.do("computer", origin=away.origin.replace("127.0.0.1", "localhost"), id="one")
        # The open socket is kept as long as it answers.
        phone.do("send", chat="c", text="at home", **{"as": "m"})
        phone.until("sent", **{"as": "m"}, taken=True)
        phone.shown()
        home.push({"type": "running_task_clear", "data": {"session_id": "c"}})
        if silent:
            home.reading(False)
            phone.do("computer", origin=away.origin.replace("127.0.0.1", "localhost"), id="one")
            # What was on its way already does not answer the phone's question.
            home.push({"type": "running_task_clear", "data": {"session_id": "c"}})
        else:
            home.close()
        phone.until("reachable", open=False)
        phone.until("reachable", open=True)
        phone.do("send", chat="c", text="away", **{"as": "n"})
        phone.until("sent", **{"as": "n"}, taken=True)
        assert [cmd["text"] for cmd in home.chats] == ["at home"]
        assert [cmd["text"] for cmd in away.chats] == ["away"]
    finally:
        if silent:
            home.reading(True)
        away.close()


def test_a_file_on_its_way_does_not_hold_the_socket_of_a_network_left_behind(connect):
    """The time a slow upload may take is for a connection that still works."""
    phone, home = connect(lambda cmd, number: [ack(cmd)], speed=5)
    away = Worker(lambda cmd, number: [ack(cmd)])
    try:
        home.reading(False)
        phone.do("send", chat="c", text="see this", files=[{"name": "a.bin", "bytes": 4 << 20}], **{"as": "m"})
        phone.do("computer", origin=away.origin.replace("127.0.0.1", "localhost"), id="one")
        phone.until("reachable", timeout=30, open=False)
        phone.until("sent", timeout=30, taken=True)
        assert [cmd["text"] for cmd in away.chats] == ["see this"]
        # What was cut off is no whole message, so the home address has none.
        home.reading(True)
        assert home.chats == []
    finally:
        away.close()


def result_shown(phone: Phone) -> tuple[int, int, bool]:
    phone.do("result", chat="c")
    found = phone.until("result")
    return found["length"], found["shown"], found["partial"]


def test_the_rest_of_a_shortened_tool_result_is_read_from_the_computer(connect):
    """An older result of a long turn comes as its first 256 bytes."""
    phone, server = connect(lambda cmd, number: [], turns=[{"id": "t1", "rows": [{
        "id": "a1", "role": "assistant", "content": "", "timestamp": 5.0, "blocks": [{
            "type": "tool", "tool": "bash", "tool_call_id": "call", "result": "x" * 256, "truncated": True,
            "total_bytes": 40002, "message_id": "a1", "node_id": "node"}]}]}])
    assert result_shown(phone) == (256, 1500, True)

    server.output = {"error": "tool output not found"}
    phone.do("show more", chat="c")
    assert phone.until("more")["refusal"]
    assert result_shown(phone) == (256, 1500, True)

    server.output = {"result": "x" * 40000}
    phone.do("show more", chat="c")
    assert phone.until("more")["refusal"] == ""
    assert result_shown(phone) == (40000, 16000, False)
    asked = {name: server.outputs[-1][name] for name in ("session_id", "message_id", "node_id")}
    assert asked == {"session_id": "c", "message_id": "a1", "node_id": "node"}

    # The next part is here already, and the chat read again keeps it.
    phone.do("show more", chat="c")
    phone.until("more", refusal="")
    assert len(server.outputs) == 2
    server.turns.append(turn(2, "later"))
    server.push({"type": "running_task_clear", "data": {"session_id": "c"}})
    assert wait_until(lambda: len(phone.shown()["turns"]) == 2)
    assert result_shown(phone) == (40000, 32000, False)


def restarted_with_a_queue(connect, run: dict | None, **options):
    """A turn runs and a message waits behind it as the Worker restarts."""
    phone, server = connect(lambda cmd, number: [ack(cmd)], **options)
    phone.do("send", chat="c", text="long work", **{"as": "m"})
    phone.until("sent", **{"as": "m"}, taken=True)
    phone.do("send", chat="c", text="then this", **{"as": "n"})
    assert phone.shown()["waiting"] == 1
    server.run = run
    server.drop()
    assert wait_until(lambda: server.asked)
    return phone, server


def test_a_queued_message_does_not_replace_a_turn_the_restart_continues(connect):
    phone, server = restarted_with_a_queue(connect, UNDECIDED, speed=5)
    time.sleep(0.5)  # 2.5 seconds for the app
    assert phone.shown()["waiting"] == 1

    server.run = {"run_active": True, "run_task": {"execution_id": "e1", "status_version": 1}}
    server.push(server.run_state())
    time.sleep(0.5)
    assert phone.shown()["waiting"] == 1 and len(server.chats) == 1

    server.run = {"run_active": False}
    server.push({"type": "running_task_clear", "data": {"session_id": "c"}})
    phone.until("sent", **{"as": "n"}, taken=True)
    assert [cmd["text"] for cmd in server.chats] == ["long work", "then this"]


def test_a_queued_message_goes_once_the_turn_is_given_up(connect):
    phone, server = restarted_with_a_queue(connect, UNDECIDED)
    server.run = {"run_active": False}
    server.push(server.run_state())
    phone.until("sent", **{"as": "n"}, taken=True)


def test_a_decision_that_is_not_heard_is_asked_for(connect):
    phone, server = restarted_with_a_queue(connect, UNDECIDED, restart_hold="1.5,60")
    server.run = {"run_active": False}
    phone.until("sent", **{"as": "n"}, taken=True)
    assert server.asked == 2


def test_a_queue_does_not_wait_for_good_for_a_decision(connect):
    phone, server = restarted_with_a_queue(connect, None, restart_hold="1,3")
    phone.until("sent", **{"as": "n"}, taken=True)


def test_a_lost_ack_starts_one_turn_in_the_real_admission(connect, real_agent_chat):  # noqa: F811
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    h = real_agent_chat
    h.provider.add_response(ScriptedText("first"))
    h.provider.add_response(ScriptedText("second"))

    async def answer(cmd, number):
        ws = _WebSocket()
        await handle_chat(ws, {**cmd, "session_id": h.session_id, "permission_mode": "bypass"})
        frame = next(f for f in ws.frames if f["type"] == "chat_ack" or f["data"].get("type") == "error")
        frame["data"]["session_id"] = cmd["session_id"]
        if number == 1:
            assert frame["type"] == "chat_ack"
            server.turns.append(turn(1, cmd["text"]))
            return [CLOSE]
        return [frame]

    phone, server = connect(answer)
    phone.do("send", chat="c", text="do it", **{"as": "m"})
    phone.until("sent", timeout=60, taken=True)
    assert wait_until(lambda: not h.server._is_run_active(h.session_id))
    assert len(server.chats) == 2
    users = [m["content"] for m in h.sessions.get_messages(h.session_id) if m["role"] == "user"]
    assert (users, h.provider.call_count) == (["do it"], 1)
    assert texts(phone.shown()) == ["do it"]


def test_the_phones_frames_follow_the_wire_definition(connect):
    """A message with a file in a new chat, a stop, and the answers to two waits."""
    def asked(wait_id: str) -> dict:
        frame = {"type": "question.asked", "data": {
            "id": wait_id, "session_id": "c", "kind": "approval", "execution_id": "e1", "wait_generation": 2,
            "expected_version": 5, "prompt": "Allow?", "options": [], "multi": False, "allow_custom": False,
            "detail": "", "schema": {}, "questions": [], "allowed_scopes": ["once"], "created_at": 5.0,
            "expires_at": 0}}
        assert check_frame(frame)
        return frame

    def answer(cmd, _number):
        return [ack(cmd, execution_id="e1", status_version=4), asked("w1"), asked("w2")]

    phone, server = connect(answer)

    def waits() -> list[str]:
        phone.do("waits", chat="c")
        return [wait["summary"] for wait in phone.until("waits")["waits"]]

    phone.do("send", chat="c", text="see this", files=[{"name": "notes.txt", "content": "text"}], **{"as": "m"})
    phone.until("sent", taken=True)
    assert wait_until(lambda: waits() == ["", ""])
    phone.do("stop", chat="c")
    phone.do("answer", chat="c", wait="w1", answer={"answer": "approve", "scope": "once"})
    phone.do("decline", chat="c", wait="w2")
    assert wait_until(lambda: len(server.commands) == 3)

    assert [check_frame(frame).__name__ for frame in (*server.chats, *server.commands)] == [
        "ChatCommand", "CancelCommand", "WaitAnswerCommand", "WaitDeclineCommand"]
    chat, stop, answered, declined = server.chats[0], *server.commands
    assert chat == {
        "action": "chat", "text": "see this", "session_id": "c", "client_request_id": chat["client_request_id"],
        "request_id": chat["request_id"], "permission_mode": "inherit", "attachments": [{
            "type": "document", "data": "dGV4dA==", "media_type": "text/plain", "filename": "notes.txt"}]}
    named = {"type": "execution.command", "execution_id": "e1"}
    assert stop == {**named, "action": "execution.cancel", "command_id": stop["command_id"],
                    "expected_version": 4, "payload": {}}
    assert answered == {**named, "action": "execution.wait.answer", "command_id": answered["command_id"],
                        "expected_version": 5, "payload": {
                            "wait_id": "w1", "generation": 2, "answer": {"answer": "approve", "scope": "once"}}}
    assert declined == {**named, "action": "execution.wait.decline", "command_id": declined["command_id"],
                        "expected_version": 5, "payload": {
                            "wait_id": "w2", "generation": 2, "reason": "declined"}}

    assert wait_until(lambda: waits() == ["Approved", "Declined"])


# -- An error answers the transmission it names, and nothing else ---------


@pytest.fixture
def offline(client_binary, tmp_path):
    """A phone with chats ``c`` and ``d`` and no socket: it has read a frame
    before the next command, and no timer runs."""
    phones: list[Phone] = []

    def start(*capabilities: str, language: str = "en") -> Phone:
        phones.append(Phone(client_binary, ["--offline", *capabilities, "-AppleLanguages", f"({language})"], tmp_path))
        return phones[0]

    yield start
    for phone in phones:
        phone.close()


def outgoing(phone: Phone) -> list[dict]:
    """The chat frames written so far."""
    phone.do("outgoing")
    return phone.until("outgoing")["chats"]


def outcomes(phone: Phone) -> dict[str, bool]:
    phone.shown()
    told = [(event["as"], event["taken"]) for event in phone.events if event["event"] == "sent"]
    assert len(dict(told)) == len(told), f"a message was answered twice: {told}"
    return dict(told)


FILE = [{"name": "a.txt", "content": "bytes"}]


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_offline_refusal_frames(offline, case):
    phone = offline("repeat_send")
    phone.do("send", chat="c", text="first", files=FILE, **{"as": "first"})
    phone.do("send", chat="d", text="other", files=FILE, **{"as": "other"})
    first, other = outgoing(phone)
    assert check_frame(first).__name__ == "ChatCommand"
    if case.get("after_ack"):
        phone.do("frame", frame=ack(first))
    for frame in frames_of(case, session="c", logical=first["client_request_id"], transport=first["request_id"]):
        phone.do("frame", frame=frame)

    # Nothing is written again by itself, whatever the frame said.
    assert outgoing(phone) == [first, other]
    if case["expect"] == "refused":
        assert outcomes(phone) == {"first": False}
        [told] = phone.alerts()
        assert "scope" not in told and "Reconnect" not in told
        assert texts(phone.shown("c")) == []
    else:
        assert phone.alerts() == []
        assert outcomes(phone) == ({"first": True} if case.get("after_ack") else {})
        assert len(texts(phone.shown("c"))) == 1
        phone.do("frame", frame=ack(first))
        assert outcomes(phone) == {"first": True}
    assert texts(phone.shown("d")) == [""]
    phone.do("frame", frame=ack(other))
    assert outcomes(phone)["other"] is True


@pytest.mark.parametrize("code", sorted(SEND_REFUSALS))
def test_offline_every_refusal_is_told_in_the_persons_language(offline, code):
    phone = offline("repeat_send", language="zh-Hans")
    phone.do("send", chat="c", text="first", **{"as": "first"})
    [first] = outgoing(phone)
    phone.do("frame", frame=forbidden(first) if code == "forbidden" else failed(first, code))
    [told] = phone.alerts()
    assert told.startswith("消息未发送：") and told.endswith("。") and code not in told


def test_offline_a_refusal_leaves_the_other_conversation_as_it_is(offline):
    phone = offline("repeat_send")
    for chat, name in [("c", "first"), ("d", "other"), ("d", "queued")]:
        phone.do("send", chat=chat, text=name, files=FILE if name == "queued" else [], **{"as": name})
    first, other = outgoing(phone)
    phone.do("frame", frame=ack(other, execution_id="e1", status_version=1))
    phone.do("frame", frame={"type": "chat_response", "data": {
        "session_id": "d", "type": "stream_event", "event": {"type": "text", "text": "half an ans"}}})
    phone.do("frame", frame=forbidden(first))
    phone.do("frame", frame=forbidden(other))

    shown = phone.shown("d")
    assert (shown["draft"], shown["waiting"], texts(shown)) == ("half an ans", 1, ["other"])
    assert outcomes(phone) == {"other": True, "first": False}
    phone.do("frame", frame={"type": "chat_response", "data": {
        "session_id": "d", "type": "stream_event", "event": {"type": "text", "text": "wer"}}})
    assert phone.shown("d")["draft"] == "half an answer"


def test_offline_the_same_logical_id_in_two_conversations(offline):
    """Telegram numbers a message within its own chat only."""
    phone = offline("repeat_send")
    for chat in ("c", "d"):
        phone.do("send", chat=chat, text=chat, random=7, **{"as": chat})
    first, other = outgoing(phone)
    assert first["client_request_id"] == other["client_request_id"]
    phone.do("frame", frame=forbidden(first, client_request_id=first["client_request_id"]))
    assert outcomes(phone) == {"c": False}
    phone.do("frame", frame=ack(other))
    assert outcomes(phone) == {"c": False, "d": True}


@pytest.mark.parametrize("capabilities", [("repeat_send",), ()])
@pytest.mark.parametrize("about", ["no message", "another message", "the message in another conversation"])
def test_offline_an_error_of_another_turn_is_not_this_messages_refusal(offline, capabilities, about):
    phone = offline(*capabilities)
    phone.do("send", chat="c", text="first", **{"as": "first"})
    [first] = outgoing(phone)
    named = {"no message": {}, "another message": {"client_request_id": "gone"},
             "the message in another conversation": {
                 "session_id": "d", "client_request_id": first["client_request_id"]}}[about]
    phone.do("frame", frame={"type": "chat_response", "data": {
        "type": "error", "session_id": "c", "code": "locked", "content": "late", **named}})
    assert (outcomes(phone), phone.alerts(), texts(phone.shown("c"))) == ({}, [], ["first"])
    assert texts(phone.shown("d")) == []
    phone.do("frame", frame=ack(first))
    assert outcomes(phone) == {"first": True}


def test_offline_an_acknowledged_message_is_not_rolled_back(offline):
    phone = offline("repeat_send")
    phone.do("send", chat="c", text="first", **{"as": "first"})
    [first] = outgoing(phone)
    phone.do("frame", frame=refusal(first, "request_admitted"))
    for frame in (refusal(first, "locked", "late"), forbidden(first), failed(first, "worker_stopping", "action_error"),
                  failed(first, "handler_error")):
        phone.do("frame", frame=frame)
    assert (outcomes(phone), phone.alerts(), texts(phone.shown())) == ({"first": True}, [], ["first"])


def test_offline_the_queue_waits_while_the_worker_stops(offline):
    """Each message behind the refused one would only be refused as well."""
    phone = offline("repeat_send")
    for name in ("first", "queued"):
        phone.do("send", chat="c", text=name, **{"as": name})
    [first] = outgoing(phone)
    phone.do("frame", frame=failed(first, "worker_stopping", "action_error"))
    assert outcomes(phone) == {"first": False}
    assert phone.shown()["waiting"] == 1 and outgoing(phone) == [first]


def test_the_queue_of_a_new_chat_goes_on_with_the_next_worker(connect):
    """The restarted Worker has no run state of a chat it never had."""
    phone, server = connect(lambda cmd, number: [] if number == 1 else [ack(cmd)])
    phone.do("create")
    chat = phone.until("created")["chat"]
    for name in ("first", "queued"):
        phone.do("send", chat=chat, text=name, **{"as": name})
    assert wait_until(lambda: server.chats)
    server.run = None
    server.push(failed(server.chats[0], "worker_stopping", "action_error"))
    phone.until("sent", **{"as": "first"}, taken=False)
    assert phone.shown(chat)["waiting"] == 1
    server.drop()
    phone.until("sent", **{"as": "queued"}, taken=True)
    assert [cmd["text"] for cmd in server.chats] == ["first", "queued"]


def test_an_error_of_the_lost_connection_does_not_end_the_repeated_message(connect):
    phone, server = connect(lambda cmd, number: [CLOSE] if number == 1 else [
        forbidden(server.chats[0]), failed(server.chats[0], "worker_stopping", "action_error"), ack(cmd)])
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.until("sent", taken=True)
    assert repeats(server.chats[1], server.chats[0]) and phone.alerts() == []


def test_a_send_still_being_admitted_is_asked_about_again(connect):
    def answer(cmd, number):
        if number > 5:
            return [ack(cmd)]
        pending = refusal(cmd, "request_pending")
        pending["data"]["retry_after_ms"] = 20
        return [pending]

    phone, server = connect(answer)
    phone.do("send", chat="c", text="hello", files=FILE, **{"as": "m"})
    phone.until("sent", taken=True)
    assert len(server.chats) == 6 and len({cmd["request_id"] for cmd in server.chats}) == 6
    assert repeats(server.chats[5], server.chats[0]) and phone.alerts() == []


def test_a_send_with_an_unknown_end_is_repeated_under_its_id(connect):
    phone, server = connect(lambda cmd, number: [failed(cmd, "handler_error")] if number == 1 else [ack(cmd)])
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.until("sent", taken=True)
    assert repeats(server.chats[1], server.chats[0]) and phone.alerts() == []


@pytest.mark.parametrize("earlier", ["request_pending", "a lost connection"])
@pytest.mark.parametrize("case", REPEAT_CASES, ids=[case["name"] for case in REPEAT_CASES])
def test_a_refused_repeat_leaves_the_message_open(connect, case, earlier):
    """The transmission before it may have been taken, so the message is asked about."""
    def answer(cmd, number):
        frames = []
        if number == 1:
            pending = refusal(cmd, "request_pending")
            pending["data"]["retry_after_ms"] = 20
            return [CLOSE] if earlier == "a lost connection" else [pending]
        if number == 2:
            frames = frames_of(case, session="c", logical=cmd["client_request_id"], transport=cmd["request_id"],
                               earlier=server.chats[0]["request_id"])
            if case["expect"] != "ignored":
                return frames
        server.turns.append(turn(1, "hello"))
        return [*frames, ack(cmd)]

    phone, server = connect(answer)
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.until("sent", taken=True)
    assert len(server.chats) == (2 if case["expect"] == "ignored" else 3) and phone.alerts() == []
    assert len(set(ids(server))) == 1 and texts(phone.shown()) == ["hello"]


def test_a_message_that_may_have_run_keeps_its_id_through_refusals(connect):
    """Refused for good after an unknown end, it is not a new message either."""
    phone, server = connect(lambda cmd, number: [failed(cmd, "handler_error")] if number <= 3 else (
        [forbidden(cmd)] if number <= 6 else [ack(cmd)]))
    for name, taken in (("m", False), ("again", False), ("last", True)):
        phone.do("send", chat="c", text="hello", **{"as": name})
        phone.until("sent", **{"as": name}, taken=taken)
    assert len(server.chats) == 7 and len(set(ids(server))) == 1
    assert len(phone.alerts()) == 2
    assert all("may have received" in told or "可能已经收到" in told for told in phone.alerts())


@pytest.mark.parametrize("capabilities,sent", [(("repeat_send",), 3), ((), 1)])
def test_a_send_whose_end_stays_unknown_is_said_to_be_that(connect, capabilities, sent):
    phone, server = connect(lambda cmd, number: [failed(cmd, "handler_error")] if number <= sent else [ack(cmd)],
                            capabilities=capabilities)
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.until("sent", taken=False)
    assert len(server.chats) == sent
    [told] = phone.alerts()
    assert "may have received" in told or "可能已经收到" in told
    assert "internal wording" not in told
    phone.do("send", chat="c", text="hello", **{"as": "again"})
    phone.until("sent", **{"as": "again"}, taken=True)
    # Under its own id it does not run twice, where the Worker knows a repeated id.
    assert len(set(ids(server))) == (1 if capabilities else 2)


@pytest.mark.parametrize("code", ["send_not_saved", "request_conflict"])
def test_an_id_the_computer_ended_is_not_used_again(connect, code):
    phone, server = connect(lambda cmd, number: [refusal(cmd, code)] if number == 1 else [ack(cmd)])
    for name, taken in (("m", False), ("again", True)):
        phone.do("send", chat="c", text="hello", random=7, **{"as": name})
        phone.until("sent", **{"as": name}, taken=taken)
    assert len(set(ids(server))) == 2
