"""The iOS client keeps a sent message until the Worker answers for it.

Builds the app's own state of the computers (``TelegramCatalogue.swift``,
``TelegramWorld.swift``, ``TelegramKept.swift``) and ``ComputerConnection.swift``
for macOS, with stand-ins for the files that need Telegram's source
(``ios_client/``), and runs them against a loopback Worker that loses
connections and answers on purpose, or with no socket at all (``offline``).
The app itself is not built here.
"""
from __future__ import annotations

import asyncio
import ast
import base64
from collections import Counter
import contextlib
import fcntl
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
import os
from pathlib import Path
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
from urllib.parse import parse_qs, urlsplit

import pytest

from openprogram.interfaces.send_refusal import SEND_REFUSALS
from openprogram.state.messages.failure_text import UNSAID
from openprogram.state.settings import get_settings
from tests.component.agent.execution.test_agent_continuation_real import (  # noqa: F401
    _WebSocket,
    real_agent_chat,
)
from tests.component.providers.scripted_provider import ScriptedText
from tests.component.webui.chat.test_branch_run_slots import two_branches  # noqa: F401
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


_CLIENT_STANDIN_SOURCES = ("main", "StandIns", "TelegramApi")
_CLIENT_BACKEND_SOURCES = (
    "AppLanguage", "PairingLink", "TelegramCatalogue", "TelegramComputerNames", "TelegramProjectComputers",
    "TelegramGlance", "TelegramLoadFailure", "TelegramObjects", "TelegramReplyMark", "TelegramWritten",
    "TelegramTurnChoices", "TelegramPermissionModes", "TelegramWorktrees", "TelegramSubAgents", "TelegramLive", "TelegramWaiting", "TelegramArrangement", "TelegramSearch", "TelegramDemo",
    "Computers", "ComputerReach", "MyDevices", "TelegramWorld", "TelegramTranscript", "TelegramKept",
    "TelegramToolResults", "TelegramSettings", "TelegramToolWords", "TelegramApproval", "TelegramWaitItem",
    "TelegramWaits", "TelegramPassage", "TelegramQuotes", "TelegramEdits", "TelegramProjects", "TelegramFileLinks",
    "TelegramIdentity", "Wire.generated",
)
_CLIENT_EXTRACTED_SOURCES = (
    BACKEND / "TelegramMedia.swift",
    BACKEND / "TelegramRequest.swift",
    BACKEND / "TelegramThinkingTranslation.swift",
    BACKEND.parent / "ComputerStore.swift",
    BACKEND / "ComputerConnection.swift",
)


def _ios_client_cache_paths() -> tuple[Path, Path, Path]:
    """Content-hashed cache dir, lock file, and compiler-keyed Swift module cache.

    ``tests/conftest.py`` redirects ``HOME`` to a per-run temp directory, which
    previously defeated ``Path.home() / ".cache"`` caching across runs. Reuse a
    matching binary already built under the real user's cache directory (read-only),
    and write new builds under ``tempfile.gettempdir()`` (writable under host_guard
    and shared across pytest runs on this machine).
    """
    import pwd
    import tempfile

    override = os.environ.get("OPENPROGRAM_IOS_CLIENT_CACHE")
    if override:
        cache_root = Path(override)
    else:
        cache_root = Path(tempfile.gettempdir()) / "openprogram-ios-client"
    version = subprocess.run(["swiftc", "--version"], capture_output=True, text=True, check=True).stdout
    compiler_key = hashlib.sha256(version.encode("utf-8")).hexdigest()[:16]
    digest = hashlib.sha256()
    digest.update(version.encode("utf-8"))
    digest.update(b"\0")
    digest.update(inspect.getsource(_build_client).encode("utf-8"))
    sources = (
        *(HERE / f"{name}.swift" for name in _CLIENT_STANDIN_SOURCES),
        *_CLIENT_EXTRACTED_SOURCES,
        *(BACKEND / f"{name}.swift" for name in _CLIENT_BACKEND_SOURCES),
    )
    for path in sources:
        digest.update(b"\0")
        digest.update(str(path.relative_to(ROOT)).encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
    hex_digest = digest.hexdigest()
    # Read-only reuse if already built in the real user's cache dir.
    if not override:
        try:
            real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
            real_out = real_home / ".cache" / "openprogram-ios-client" / hex_digest
            real_client = real_out / "client"
            if real_client.is_file() and os.access(real_client, os.X_OK):
                return real_out, cache_root / "build.lock", cache_root / f"modules-{compiler_key}"
        except (KeyError, OSError):
            pass
    return cache_root / hex_digest, cache_root / "build.lock", cache_root / f"modules-{compiler_key}"


@pytest.fixture(scope="session")
def client_binary() -> Path:
    """The client, built once per Swift source + compiler hash across runs and xdist workers."""
    out, lock_path, modules = _ios_client_cache_paths()
    client = out / "client"
    if client.is_file() and os.access(client, os.X_OK):
        return client
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not (client.is_file() and os.access(client, os.X_OK)):
            shutil.rmtree(out, ignore_errors=True)
            out.mkdir(parents=True, exist_ok=True)
            modules.mkdir(parents=True, exist_ok=True)
            _build_client(out, modules)
    return client


def _build_client(out: Path, modules: Path | None = None) -> None:
    # The Worker's attachment markers and what is known of a file, without the
    # rest of a file that builds Telegram's media objects.
    media = (BACKEND / "TelegramMedia.swift").read_text(encoding="utf-8")
    end = media.index("    // MARK: What Telegram is told of a file")
    (out / "TelegramMedia.swift").write_text(media[:end].replace("import TelegramApi\n", "") + '''
    var known: [String] { return self.facts.keys.filter { $0.hasPrefix("/") }.sorted() }

    func media(_ file: TelegramFile, session: String, date: Int32) -> (media: Api.MessageMedia, kind: TelegramFileFacts.Kind)? {
        return self.facts[file.path].map { (.messageMediaEmpty, $0.kind(named: file.name)) }
    }
}
''', encoding="utf-8")
    # What is kept of a file being uploaded, without what Telegram names it by.
    uploads = media[media.index("final class TelegramUploads {"):media.index("    private func take(")]
    (out / "TelegramUploads.swift").write_text("import Foundation\n" + uploads + "}\n", encoding="utf-8")
    # What a call holds, without how it is read from Telegram's bytes.
    request = (BACKEND / "TelegramRequest.swift").read_text(encoding="utf-8")
    (out / "TelegramRequest.swift").write_text(
        "import Foundation\n" + request[request.index("/// One call of Telegram's API"):request.index("private let vectorConstructor")], encoding="utf-8")
    # Which thoughts are translated, without the call that does it.
    thinking = (BACKEND / "TelegramThinkingTranslation.swift").read_text(encoding="utf-8")
    (out / "TelegramThinkingTranslation.swift").write_text(thinking[:thinking.index("extension TelegramServer {")], encoding="utf-8")
    # Who the phone says it is, without the store of its computers and the system's Keychain.
    store = (BACKEND.parent / "ComputerStore.swift").read_text(encoding="utf-8")
    (out / "ThisPhone.swift").write_text(
        "import Foundation\n" + store[store.index("/// This phone, as it says"):store.index("/// Device credentials, one Keychain item")], encoding="utf-8")
    # An extension in the same file reaches the decoder and the frames that
    # wait for a socket, which the app keeps private.
    connection = (BACKEND / "ComputerConnection.swift").read_text(encoding="utf-8")
    (out / "ComputerConnection.swift").write_text(connection + '''
extension ComputerConnection {
    func inject(_ frame: [String: Any]) {
        self.deliver(try! JSONSerialization.data(withJSONObject: frame))
    }
    var loadId: String? { self.pending.last { $0["action"] as? String == "load_session" }?["request_id"] as? String }
    var waitFrames: [[String: Any]] { self.pending.filter { ($0["action"] as? String)?.hasPrefix("execution.wait.") == true } }
    var outgoingPermissions: [[String: Any]] { return self.pending.filter { $0["action"] as? String == "set_permission" } }
    var outgoingChats: [[String: Any]] { return self.pending.filter { $0["action"] as? String == "chat" } }
}
''', encoding="utf-8")
    module_cache = modules if modules is not None else out / "modules"
    compiler = ["swiftc", "-Onone", "-swift-version", "5", "-module-cache-path", str(module_cache)]
    # The app imports the module; what it uses of it is built with the client.
    (out / "module.swift").write_text("")
    for command in (
        [*compiler, "-parse-as-library", "-emit-module", "-module-name", "TelegramApi", "module.swift"],
        [*compiler, "-I", ".", *(str(HERE / f"{name}.swift") for name in _CLIENT_STANDIN_SOURCES),
         "TelegramMedia.swift", "TelegramUploads.swift", "ThisPhone.swift", "ComputerConnection.swift", "TelegramRequest.swift", "TelegramThinkingTranslation.swift",
         *(str(BACKEND / f"{name}.swift") for name in _CLIENT_BACKEND_SOURCES), "-o", "client.new"],
    ):
        built = subprocess.run(command, cwd=out, capture_output=True, text=True, timeout=110)
        assert built.returncode == 0, built.stderr
    (out / "client.new").rename(out / "client")


UNDECIDED = {"run_active": False, "restart_undecided": True}


def proof(credential: str, path: str, state: str) -> dict:
    """What the Worker that gave ``credential`` answers to the challenge in ``path``."""
    asked = {name: values[0] for name, values in parse_qs(urlsplit(path).query).items()}
    _, device, secret = credential.split(".")
    assert asked["device"] == device
    message = (b"openprogram-device-challenge-v1\0" + base64.urlsafe_b64decode(asked["nonce"] + "=")
               + b"\0" + state.encode() + (b"\0" + asked["at"].encode() if "at" in asked else b""))
    code = hmac.digest(hashlib.sha256(secret.encode()).digest(), message, "sha256")
    return {"device": state, "proof": base64.urlsafe_b64encode(code).decode().rstrip("=")}


class Worker:
    """A loopback Worker. ``answer`` gets each chat frame and its place among
    them, and returns the frames to send, or a coroutine that does; ``CLOSE``
    among them ends the connection there."""

    def __init__(self, answer, capabilities=("repeat_send",), branch=None, turns=(), host=None, revision=None) -> None:
        self.answer = answer
        self.capabilities = capabilities
        self.announced = threading.Event()
        self.chats: list[dict] = []
        self.commands: list[dict] = []
        self.turns: list[dict] = list(turns)
        # The number of the last change of ``c``; without one the phone is not told of changes, and reads again.
        self.revision: int | None = revision
        # How many of the newest turns a read gives; the others are read as pages. None: all of them.
        self.newest: int | None = None
        self.unlisted: set[str] = set()
        # Fields of the rows of single conversations, by id.
        self.rows: dict[str, dict] = {}
        self.marked: list[dict] = []
        # The renames, flags and deletions it was sent, and the request ids of those it made. It refuses
        # them with this code, or makes them and ends the connection before it answers. ``current``: it
        # answers each by its id and makes none twice; a Worker from before does neither.
        self.changes: list[dict] = []
        self.made: list[str] = []
        self.refuses: str | None = None
        self.leaves = False
        self.current = True
        self.deleted: set[str] = set()
        # The code a chat is refused with when it is read; "" leaves the question unanswered.
        self.unread: str | None = None
        self.branch: str | None = branch
        # The run state of ``c``; None leaves a question about it unanswered.
        self.run: dict | None = {"run_active": False}
        self.asked = 0
        # What the phone read, by the action that asks for it.
        self.reads: Counter[str] = Counter()
        # What its HTTP paths and sockets were asked for, and what it says to
        # the phone's credential: 401 for one it does not accept.
        self.requests: Counter[str] = Counter()
        self.session = 204
        # The credential it gave the phone, which it can prove without being sent it, and what it proves. A
        # number: it answers with that status, 400 as a Worker from before that does not know the question.
        self.credential: str | None = None
        self.proves: str | int = 400
        # The requests that carried a credential, and sockets that are not opened until this is set again.
        self.told: list[str] = []
        self.opens = True
        # Until this is set, a question whether it accepts the phone is not answered.
        self.answers = threading.Event()
        self.answers.set()
        # Its permanent id and name; a Worker from before has none.
        self.host: dict | None = host
        # The linked computers it leads to, by the path of their passage.
        self.linked: dict[str, Worker] = {}
        self.same_as: str | None = None
        # What each question for its agent programs named; None: all of them.
        self.harnesses: list[str | None] = []
        # Its agents; None: they are not found.
        self.agents: list[dict] | None = None
        # The settings it lists, and what it says to a change: nothing at first.
        self.settings: list[dict] = []
        self.changed: list[dict] = []
        self.outputs: list[dict] = []
        # What the phone said of itself.
        self.introduced: list[dict] = []
        # The models enabled on it, as it lists them.
        self.models: list[dict] = []
        # The worktrees of every chat, and the repository their folder is in.
        self.worktrees: list[dict] = []
        self.source_repo: str | None = None
        # The turns of each sub-agent, by its job, and which were read and closed.
        self.agent_turns: dict[str, list[dict]] = {}
        self.agent_views: list[tuple[str, str]] = []
        self.output: dict = {}
        self._late: set[asyncio.Task] = set()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=lambda: asyncio.run(self._serve()), daemon=True)
        self._thread.start()
        assert self._ready.wait(10)

    async def _serve(self) -> None:
        from websockets.asyncio.server import serve

        self._loop, self._stop = asyncio.get_running_loop(), asyncio.Event()
        # The phone's HTTP calls find nothing but ``agents`` and ``models``.
        async def other_paths(ws, request):
            asked = request.path.partition("?")[0]
            self.requests[asked] += 1
            if "Authorization" in request.headers:
                self.told.append(asked)
            if asked == "/api/auth/challenge":
                return self._challenge(ws, request.path)
            path = next((asked.removeprefix(passage) for passage in self.linked if asked.startswith(passage)), asked)
            if path == "/ws":
                while not self.opens:
                    await asyncio.sleep(0.01)
                return ws.respond(self.session, "") if self.session != 204 else None
            if path == "/api/agents" and self.agents is not None:
                return ws.respond(200, json.dumps({"agents": self.agents}))
            if path == "/api/models/enabled":
                return ws.respond(200, json.dumps({"models": self.models, "providers": {}}))
            if path == "/api/auth/session":
                session = self.session
                while not self.answers.is_set():
                    await asyncio.sleep(0.01)
                return ws.respond(session, "")
            return ws.respond(404, json.dumps({"error": "not_found"}) if path.startswith("/api/execution/command/") else "")

        # A client that left the network may never acknowledge a close frame.
        # Finish that handshake timeout before close() checks that the thread exited.
        async with serve(self._handle, "127.0.0.1", 0, max_size=None, close_timeout=2,
                         process_request=other_paths) as server:
            self._server = server
            self.origin = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            self._ready.set()
            await self._stop.wait()

    def _challenge(self, ws, path: str):
        """``DeviceRegistry.prove`` as a phone sees it."""
        if isinstance(self.proves, int):
            return ws.respond(self.proves, "")
        return ws.respond(200, json.dumps(proof(self.credential, path, self.proves)))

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
        for passage, linked in self.linked.items():
            if ws.request.path.startswith(passage):
                await linked._serve_socket(ws)
                return
        await self._serve_socket(ws)

    async def _serve_socket(self, ws) -> None:
        if self.capabilities is not None:
            await ws.send(json.dumps({"type": "worker_capabilities", "data": {},
                                      "server": {"capabilities": list(self.capabilities),
                                                 **({"host": self.host} if self.host else {})}}))
            self.announced.set()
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
        if action in ("list_projects", "list_sessions", "load_session"):
            self.reads[action] += 1
        if action == "list_projects":
            return [{"type": "projects_list", "data": {"projects": [
                {"id": "p", "name": "Project", "is_default": True, "session_ids": ["c", "far"],
                 **({"same_as": self.same_as} if self.same_as is not None else {})}]}}]
        if action == "list_machines":
            return [{"type": "machines", "data": {"items": [
                {"id": passage.rsplit("/", 1)[1], "name": linked.host["name"], "host_id": linked.host["id"],
                 "enabled": True, "connection": {"kind": "openprogram"}} for passage, linked in self.linked.items()]}}]
        if action == "list_sessions":
            row = {"title": "Chat", "created_at": 1.0, "updated_at": 2.0}
            begun = dict.fromkeys([*(chat["session_id"] for chat in self.chats), *self.rows])
            return [{"type": "sessions_list", "request_id": cmd.get("request_id"), "data": [item for item in (
                {"id": "c", **row, **self.rows.get("c", {})},
                {"id": "far", "machine_id": "m2", **row, **self.rows.get("far", {})},
                *({"id": id_, **row, **self.rows.get(id_, {})} for id_ in begun if id_ not in ("c", "far", *self.unlisted))) if item["id"] not in self.deleted]}]
        if action == "load_session" and self.unread is None and "history_before" in cmd:
            end = [turn["id"] for turn in self.turns].index(cmd["history_before"])
            start = max(0, end - self.newest)
            return [{"type": "session_history_page", "data": {
                "id": cmd["session_id"], "action": "load_session", "request_id": cmd["request_id"],
                "turns": self.turns[start:end], "window": {**self.window(), "start": start}}}]
        if action == "load_session" and self.unread is not None:
            about = {name: cmd[name] for name in ("action", "request_id", "session_id")}
            if self.unread == "forbidden":
                return [{"type": "error", "error": "forbidden", "detail": "missing scope", **about}]
            return [{"type": "operation_error", "data": {**about, "code": self.unread, "message": "internal wording"}}] if self.unread else []
        if action == "load_session":
            return [{"type": "session_loaded", "data": {
                "id": cmd["session_id"], "action": "load_session", "request_id": cmd.get("request_id"),
                "active_branch_id": self.branch,
                **(UNDECIDED if self.run is None else self.run), "turns": self.turns[self.window()["start"]:], "window": self.window()}}]
        if action == "get_full_tool_output":
            self.outputs.append(cmd)
            names = {name: cmd[name] for name in ("session_id", "message_id", "node_id", "request_id")}
            return [{"type": "full_tool_output", "data": {**names, **self.output}}]
        if action == "my_devices":
            self.introduced.append(cmd)
            return [{"type": "my_devices", "data": {"me": self.host or {}}}]
        if action == "get_settings":
            return [{"type": "settings", "data": self.settings}]
        if action == "set_setting":
            self.changed.append(cmd)
            return []
        if action in ("mark_session_read", "mark_sessions_read"):
            self.marked.append(cmd)
        if action in ("rename_session", "update_session_flags", "delete_session"):
            self.changes.append(cmd)
            return self._change(cmd)
        if action == "load_sub_agent_transcript":
            turns = self.agent_turns.get(cmd["job_id"], [])
            self.agent_views.append(("read", cmd["job_id"]))
            return [{"type": "sub_agent_transcript", "data": {
                **{name: cmd[name] for name in ("action", "request_id", "session_id", "job_id", "head_id")}, "view": f"{cmd['session_id']}#sub-agent:{cmd['job_id']}",
                "turns": turns, "window": {"start": 0, "total": len(turns), "revision": 1} if turns else None}}]
        if action == "close_view" and cmd["view"] != cmd["session_id"]:
            self.agent_views.append(("closed", cmd["view"].partition("#sub-agent:")[2]))
        if action == "session_worktrees":
            return [{"type": "session_worktrees", "data": {"session_id": cmd["session_id"], "source_repo": self.source_repo, "worktrees": self.worktrees}}]
        if action == "list_harnesses":
            self.harnesses.append(cmd.get("harness"))
            rows = [{"id": name, "label": name, "installed": True, "provider": name, "models": [{"id": "m"}]} for name in ("codex", "claude-code", "cursor")]
            return [{"type": "harnesses_list", "data": {"action": action, "request_id": cmd["request_id"], "harnesses": [row for row in rows if cmd.get("harness") in (None, row["id"])]}}]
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

    def _change(self, cmd: dict) -> list:
        """As ``websocket_actions/session/lifecycle.py`` answers."""
        chat = cmd["session_id"]
        about = {name: cmd.get(name) for name in ("action", "request_id", "session_id")}
        named = {"rename_session": "session_rename_result", "delete_session": "session_delete_result",
                 "update_session_flags": "session_flags_result"}[cmd["action"]]
        if self.refuses == "forbidden":
            return [{"type": "error", "error": "forbidden", "detail": "missing scope", **about}]
        if self.refuses:
            return [{"type": named, "data": {**about, "status": "failed", "code": self.refuses}}]
        news = []
        if not self.current or about["request_id"] not in self.made:
            self.made.append(about["request_id"])
            if cmd["action"] == "delete_session":
                self.deleted.add(chat)
                news = [{"type": "session_deleted", "session_id": chat}]
            else:
                new = {name: cmd[name] for name in ("title", "pinned", "archived") if name in cmd}
                self.rows.setdefault(chat, {}).update(new)
                news = [{"type": "session_updated", "data": {"id": chat, **new}}]
        if self.leaves:
            self.leaves = False
            return [CLOSE]
        if not self.current:
            return news
        now = self.rows.get(chat, {})
        held = {"title": now.get("title"), "flags": {"pinned": now.get("pinned", False)}}
        return [*news, {"type": named, "data": {**about, **held, "status": "ok"}}]

    def window(self) -> dict:
        numbered = {} if self.revision is None else {"revision": self.revision}
        start = 0 if self.newest is None else max(0, len(self.turns) - self.newest)
        return {"start": start, "total": len(self.turns), **numbered}

    def write(self, new: dict) -> None:
        """A turn comes to ``c``, or the last one is another, and every phone that has it open is told."""
        if self.turns and self.turns[-1]["id"] == new["id"]:
            self.turns.pop()
        after = self.turns[-1]["id"] if self.turns else None
        self.turns.append(new)
        self.revision += 1
        self.push({"type": "transcript_update", "data": {
            "session_id": "c", "view": "c", "previous": self.revision - 1, "revision": self.revision,
            "changes": [{"kind": "turn_upsert", "turn": new, "afterTurnId": after}]}})

    def run_state(self) -> dict:
        return {"type": "run_state", "data": {"session_id": "c", "run_task": None, **(self.run or {})}}

    def command_result(self, cmd: dict) -> list[dict]:
        command = {"command_id": cmd["command_id"], "execution_id": cmd["execution_id"], "status": "applied",
                   "result_version": cmd["expected_version"] + 1, "rejection_code": None}
        return [{"type": "execution.command.updated", "command": command, "data": {"command": command}}]


class Phone:
    def __init__(self, binary: Path, origin: str | list[str], home: Path, heartbeat: float | None = None,
                 speed: float | None = None, retry: str | None = None,
                 wait_limit: float | None = None, credential: str | None = None,
                 join: str | None = None) -> None:
        self.events: list[dict] = []
        self.credential = credential
        self._lines: queue.Queue = queue.Queue()
        self._process = subprocess.Popen(
            [str(binary), *([origin] if isinstance(origin, str) else origin)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, env={
                **os.environ, "CFFIXED_USER_HOME": str(home), "NO_PROXY": "*",
                **({"HEARTBEAT_SECONDS": str(heartbeat)} if heartbeat else {}),
                **({"CLOCK_SPEED": str(speed)} if speed else {}),
                **({"RETRY_SECONDS": retry} if retry else {}),
                **({"WAIT_LIMIT_SECONDS": str(wait_limit)} if wait_limit else {}),
                **({"JOIN_SECONDS": join} if join else {}),
                **({"CREDENTIAL": credential} if credential else {})})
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
              speed: float | None = None, language: str = "en", **worker) -> tuple[Phone, Worker]:
        server = Worker(answer, **worker)
        open_things.append(server)
        phone = Phone(client_binary, [server.origin, "-AppleLanguages", f"({language})"], tmp_path, heartbeat, speed)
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


def turn(number: int, text: str, request: str | None = None) -> dict:
    """``request``: the ``client_request_id`` it was sent under, which the Worker keeps with it."""
    named = {"clientRequestId": request} if request else {}
    return {"id": f"t{number}", "rows": [{"id": f"u{number}", "role": "user", "content": text, "timestamp": 5.0, **named}]}


def ids(server: Worker) -> list[str]:
    return [cmd["client_request_id"] for cmd in server.chats]


def texts(chat: dict) -> list[str]:
    assert "gone" not in chat, "the phone does not have this chat"
    return [row["text"] for turn in chat["turns"] for row in turn]


def test_a_lost_ack_repeats_the_send_and_shows_one_message(connect):
    def answer(cmd, number):
        if number == 1:
            server.turns.append(turn(1, cmd["text"], cmd["client_request_id"]))
            return [CLOSE]
        return [refusal(cmd, "request_admitted")]

    phone, server = connect(answer)
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.until("sent", taken=True)
    assert len(server.chats) == 2 and repeats(server.chats[1], server.chats[0])
    assert texts(phone.shown()) == ["hello"]
    assert phone.alerts() == []


def test_the_lists_are_read_once_and_then_follow_the_computer(connect):
    """A Worker answers each reading of the lists with every conversation it has."""
    phone, server = connect(lambda cmd, number: [])
    for number in range(20):
        server.push({"type": "session_updated", "data": {
            "id": f"n{number}", "title": "Imported", "created_at": 3.0, "updated_at": 4.0 + number}})
    assert wait_until(lambda: "gone" not in phone.shown("n19"))
    phone.do("read", chat="n19")
    phone.until("read", found=True)
    assert server.reads == {"list_projects": 1, "list_sessions": 1, "load_session": 2}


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
    assert phone.until("alert")["text"] == (
        "The connection was lost before confirmation. The computer may have received the message. "
        "Check the conversation before resending.")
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
        if name == "again":
            # The previous acknowledgement arrives before the new branch's page.
            assert wait_until(lambda: phone.shown()["branch"] == "b2")
        phone.do("send", chat="c", text=text, **{"as": name})
        phone.until("sent", **{"as": name}, taken=taken)
    assert len(set(ids(server))) == 3
    assert [cmd["expected_branch_id"] for cmd in server.chats] == ["b1", "b1", "b2"]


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
            server.turns.append(turn(1, marker, cmd["client_request_id"]))
            return [CLOSE]
        return [refusal(cmd, "request_admitted")]

    phone, server = connect(answer)
    phone.do("send", chat="c", text="see this", files=[{"name": "a.txt", "content": "bytes"}], **{"as": "m"})
    phone.until("sent", taken=True)
    shown = phone.shown()
    assert shown["known"] == ["/kept/a.txt"]
    assert [row["files"] for turn in shown["turns"] for row in turn] == [["/kept/a.txt"]]
    assert server.chats[0]["attachments"] == server.chats[1]["attachments"]
    # Telegram keeps their bytes until the computer is removed.
    phone.do("forget", id="one")
    photo, document = sorted(phone.until("forgotten")["files"], reverse=True)
    assert photo.startswith("telegram-cloud-photo-size-2-") and photo.endswith("-y")
    assert document == photo.replace("photo-size", "document").removesuffix("-y")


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

    phone, _server = connect(answer, speed=10)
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

    phone, server = connect(answer, speed=10)
    phone.do("send", chat="c", text="/goal resume", **{"as": "m"})
    phone.until("sent", taken=True)
    assert len(server.chats) == (1 if answered is ack else 2)
    assert texts(phone.shown()) == ["/goal resume"]


def test_a_command_answered_before_the_connection_was_lost_is_not_repeated(connect):
    phone, server = connect(lambda cmd, number: [{"type": "chat_response", "data": {
        "type": "local_command", "session_id": "c", "client_request_id": cmd["client_request_id"],
        "content": "Renamed."}}], speed=10)
    phone.do("send", chat="c", text="/rename x", **{"as": "m"})
    phone.until("sent", taken=True)
    server.drop()
    phone.until("reachable", open=True)
    phone.shown()
    assert len(server.chats) == 1


def test_a_phone_without_the_right_to_send_is_told(connect):
    phone, _server = connect(lambda cmd, number: [forbidden(cmd)])
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.until("sent", taken=False)
    assert "missing scope" not in phone.until("alert")["text"]


def test_messages_go_on_when_another_computer_is_paired(connect):
    phone, server = connect(lambda cmd, number: [CLOSE] if number == 1 else [ack(cmd)])
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.do("computer", origin=NOWHERE, id="two")
    phone.until("sent", taken=True)
    assert repeats(server.chats[1], server.chats[0])


@pytest.mark.parametrize("reached", [True, False])
def test_messages_end_when_the_computer_is_removed(connect, reached):
    phone, server = connect(lambda cmd, number: [] if reached else [CLOSE])
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    if not reached:
        phone.until("reachable", open=False)
    else:
        assert wait_until(lambda: server.chats)
    phone.do("forget", id="one")
    phone.until("sent", taken=False)
    phone.until("alert")


def test_an_answer_may_take_longer_than_thirty_seconds(connect):
    """33 seconds by the clock of the app, whose timers and limits run thirty times as fast here."""
    async def late(cmd):
        await asyncio.sleep(1.1)
        return [ack(cmd)]

    phone, server = connect(lambda cmd, number: late(cmd), speed=30)
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.until("sent", timeout=100, taken=True)
    assert len(set(ids(server))) == 1


def test_a_long_upload_is_not_taken_for_a_dead_connection(connect):
    """The heartbeat waits behind the file, and so does its answer."""
    phone, server = connect(lambda cmd, number: [ack(cmd)], heartbeat=0.2)
    server.reading(False)
    phone.do("send", chat="c", text="see this", files=[{"name": "a.bin", "bytes": 8 << 20}], **{"as": "m"})
    time.sleep(0.8)
    server.reading(True)
    phone.until("sent", timeout=60, taken=True)
    assert len(server.chats) == 1
    assert not [event for event in phone.events if event["event"] == "reachable" and not event["open"]]


def test_a_dead_connection_is_found_by_its_heartbeat(connect):
    phone, server = connect(lambda cmd, number: [], heartbeat=0.25)
    server.reading(False)
    phone.until("reachable", timeout=20, open=False)
    phone.until("reachable", open=True)
    server.reading(True)


@pytest.mark.parametrize("silent", [True, False])
def test_an_address_found_while_the_old_socket_is_open_is_used_next(connect, silent):
    """Out of the house the local address may stay open and say nothing: the
    remote one that answered meanwhile is where the phone goes on."""
    phone, home = connect(lambda cmd, number: [ack(cmd)], speed=10)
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
    phone, home = connect(lambda cmd, number: [ack(cmd)], speed=15)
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
            "total_bytes": 40002, "message_id": "a1", "node_id": "node"}]}]}], revision=1)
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

    # The next part is here already, and a change of the chat keeps it.
    phone.do("show more", chat="c")
    phone.until("more", refusal="")
    assert len(server.outputs) == 2
    server.write(turn(2, "later"))
    assert wait_until(lambda: len(phone.shown()["turns"]) == 2)
    assert result_shown(phone) == (40000, 32000, False)


def test_the_rest_of_a_long_tool_input_is_shown_in_steps(connect):
    phone, server = connect(lambda cmd, number: [], turns=[{"id": "t1", "rows": [{
        "id": "a1", "role": "assistant", "content": "", "timestamp": 5.0, "blocks": [{
            "type": "tool", "tool": "write", "tool_call_id": "call", "input": {"text": "x" * 20000}, "result": "ok"}]}]}])

    def shown() -> tuple[int, int]:
        phone.do("result", chat="c")
        found = phone.until("result")
        return found["input"], found["shown"]

    assert shown() == (1500, 1500)
    for length in (16000, 32000):
        phone.do("show more", chat="c", part="input")
        phone.until("more", refusal="")
        assert shown() == (length, 1500)
    assert not server.outputs


def agent_call(row: str, job: str, block: str | None = "b0") -> dict:
    """A reply that began the sub-agent of ``job``, by a call or without one."""
    return {"id": row, "role": "assistant", "rowKind": "assistant", "content": "", "status": "done", "timestamp": 6.0,
            "blocks": [{"id": "b0", "type": "tool", "tool": "agent", "tool_call_id": f"call-{job}", "input": {"prompt": "Look"}, "result": "ok"}],
            "attachCards": [
                {"id": f"{job}-card", "rowKind": "sub_agent_step", "blockId": block, "attach": {"job_id": job, "head_id": f"{job}-head", "prompt": "Look"}},
                {"id": "other", "rowKind": "external_reference", "blockId": None, "attach": {"session_id": "d", "head_id": "x"}}]}


def agent_turn(*rows: dict) -> list[dict]:
    return [{"id": "s1", "rows": [{"id": "s-u", "role": "user", "rowKind": "spawned_root", "timestamp": 5.0,
                                   "content": "[task from main] reply when done\n\nLook around"}, *rows]}]


def test_the_conversation_of_a_sub_agent_opens_under_its_call_and_goes_on(connect):
    def shown() -> dict:
        phone.do("agents", chat="c")
        return phone.until("agents")

    def press(agent: str) -> str:
        phone.do("agent", chat="c", agent=agent)
        return phone.until("pressed")["message"]

    def step(agent: str, said) -> dict:
        return {"tool": "agent", "agent": agent, "said": said}

    phone, server = connect(lambda cmd, number: [], turns=[{"id": "t1", "rows": [agent_call("a1", "j")]}], revision=1)
    closed = shown()
    assert closed["steps"] == [step("j", "closed")]
    assert "not written anything" in press("j")

    # It is at a passage of its own and began an agent itself.
    writing = {"id": "s-a", "role": "assistant", "content": "So far", "status": "running", "timestamp": 7.0,
               "blocks": [{"id": "s-b", "type": "text", "text": "So far"}]}
    server.agent_turns = {"j": agent_turn(agent_call("s-c", "k"), writing), "k": agent_turn()}
    assert press("j") == ""
    opened = shown()
    assert opened["steps"] == [step("j", [["Look around", []], ["", [step("k", "closed")]], ["So far", []]])]
    assert opened["mark"] != closed["mark"]

    # What it writes comes to its own rows, and the chat's are as they were.
    server.push({"type": "chat_response", "data": {"session_id": "c", "type": "stream_event", "event": {"type": "text", "text": ", so good"},
                                                   "row_id": "s-a", "item_id": "s-b", "item_index": 0, "offset": 6}})
    assert wait_until(lambda: shown()["steps"][0]["said"][-1] == ["So far, so good", []])
    server.push({"type": "transcript_update", "data": {"session_id": "c", "view": "c#sub-agent:j", "previous": 1, "revision": 2, "changes": [
        {"kind": "row_upsert", "turnId": "s1", "row": {**writing, "content": "Done.", "status": "done", "blocks": [{"id": "s-b", "type": "text", "text": "Done."}]}}]}})
    assert wait_until(lambda: shown()["steps"][0]["said"][-1] == ["Done.", []])

    assert press("k") == ""
    assert shown()["steps"][0]["said"][1] == ["", [step("k", [["Look around", []]])]]

    # A change of it that was missed is read again.
    server.push({"type": "transcript_update", "data": {"session_id": "c", "view": "c#sub-agent:k", "previous": 7, "revision": 8, "changes": []}})
    assert wait_until(lambda: server.agent_views.count(("read", "k")) == 2)
    assert press("j") == ""
    assert shown()["steps"] == [step("j", "closed")]
    assert ("closed", "j") in server.agent_views


def test_a_sub_agent_without_a_call_has_a_step_of_its_own(connect):
    phone, _ = connect(lambda cmd, number: [], turns=[{"id": "t1", "rows": [agent_call("a1", "j", None)]}], revision=1)
    phone.do("agents", chat="c")
    assert [item["agent"] for item in phone.until("agents")["steps"]] == ["", "j"]


def test_an_opened_sub_agent_is_read_again_after_a_lost_connection(connect):
    phone, server = connect(lambda cmd, number: [], turns=[{"id": "t1", "rows": [agent_call("a1", "j")]}], revision=1)
    server.agent_turns = {"j": agent_turn()}
    phone.do("open", chat="c")
    phone.do("agent", chat="c", agent="j")
    assert phone.until("pressed")["message"] == ""
    server.agent_turns = {"j": agent_turn({"id": "s-a", "role": "assistant", "content": "Done.", "status": "done", "timestamp": 7.0, "blocks": []})}
    server.drop()

    def said() -> list:
        phone.do("agents", chat="c")
        return phone.until("agents")["steps"][0]["said"]

    assert wait_until(lambda: said() == [["Look around", []], ["Done.", []]], timeout=30)


def setting_result(key: str, **fields) -> dict:
    return {"type": "setting_result", "data": {"key": key, **fields}}


def test_a_setting_is_kept_or_refused_as_the_computer_says(connect):
    phone, server = connect(lambda cmd, number: [])
    server.settings = json.loads(json.dumps(get_settings(), default=str))
    phone.do("computer settings")
    rows = {row["key"]: row for row in phone.until("computer settings")["rows"]}
    assert rows.keys() == {row["key"] for row in server.settings}
    kinds = {row["key"]: row["widget"] for row in server.settings}
    assert {key: row["kind"] for key, row in rows.items()} == {
        key: {"enum": "choice"}.get(kind, kind) for key, kind in kinds.items()}
    assert rows["sessions.auto_archive_after_days"]["shown"] == "Off"
    assert "Takes effect on next start" in rows["ui.web_port"]["explanation"]
    assert [key for key, row in rows.items() if row["question"]] == ["ui.web_port", "web.host", "web.anywhere"]
    assert rows["execution.auto_resume_window_seconds"]["negative"] and not rows["ui.web_port"]["negative"]

    def change(value, *answers):
        phone.do("change setting", key="memory.writer.idle_minutes", value=value)
        wait_until(lambda: server.changed)
        assert server.changed.pop() == {"action": "set_setting", "key": "memory.writer.idle_minutes", "value": value}
        for answer in answers:
            server.push(answer)
        return phone.until("setting")

    # Another setting's answer is not taken for this one's.
    kept = change("90", setting_result("memory.writer.enabled", applied="live", value=False),
                  setting_result("memory.writer.idle_minutes", applied="live", value=90, note="noted"))
    assert (kept["result"], kept["kept"], kept["note"]) == ("saved", "90", "noted")
    refused = change("x", setting_result("memory.writer.idle_minutes", error="must be a whole number"))
    assert (refused["result"], refused["reason"]) == ("refused", "must be a whole number")

    # A connection that ends before the answer says nothing about it, and nothing is sent later.
    phone.do("change setting", key="memory.writer.idle_minutes", value="60")
    wait_until(lambda: server.changed)
    server.drop()
    assert phone.until("setting", timeout=10)["result"] == "unanswered"
    wait_until(lambda: server.reads["list_projects"] == 2)
    assert len(server.changed) == 1


def test_an_older_worker_gets_the_next_message_once_its_turn_is_over(connect):
    """A Worker without ``waiting_messages`` would let it replace the turn, also one that a restart may continue."""
    def answer(cmd, number):
        server.run = {"run_active": True, "run_task": {"execution_id": "e1", "status_version": 1}}
        return [ack(cmd)]

    phone, server = connect(answer)
    phone.do("send", chat="c", text="long work", **{"as": "m"})
    phone.until("sent", **{"as": "m"}, taken=True)
    phone.do("send", chat="c", text="then this", **{"as": "n"})
    assert phone.shown()["waiting"] == 1
    phone.do("archive", chat="c")
    assert [text.startswith("Messages of this chat have not been sent yet.") for text in phone.alerts()] == [True]
    server.run = UNDECIDED
    server.drop()
    assert wait_until(lambda: server.reads["load_session"] == 2)
    for run in (server.run, {"run_active": True, "run_task": {"execution_id": "e1", "status_version": 1}}):
        server.run = run
        server.push(server.run_state())
        time.sleep(0.2)
        assert phone.shown()["waiting"] == 1 and len(server.chats) == 1

    server.run = {"run_active": False}
    server.push({"type": "running_task_clear", "data": {"session_id": "c"}})
    phone.until("sent", **{"as": "n"}, taken=True)
    assert [cmd["text"] for cmd in server.chats] == ["long work", "then this"]


class Keeping:
    """The Worker's list of waiting messages of ``c``, where a turn runs (``websocket_actions/chat/waiting.py``)."""

    def __init__(self, connect, answer=None) -> None:
        self.list: list[dict] = []
        self.revision = 0
        self.asked: list[dict] = []
        self.phone, self.server = connect(answer or self.keep, revision=1, capabilities=("repeat_send", "waiting_messages"))
        reply, self.server._reply = self.server._reply, lambda cmd: (
            self.changed(cmd) if cmd.get("action") == "waiting_message" else self.with_list(reply(cmd)))
        self.server.write(turn(1, "long work"))
        self.server.run = {"run_active": True, "run_task": {"execution_id": "e1", "status_version": 3}}
        self.server.push({"type": "running_task", "data": {"session_id": "c", "execution_id": "e1", "status_version": 3}})
        assert wait_until(lambda: self.phone.shown()["running"])

    def with_list(self, frames):
        for frame in frames if isinstance(frames, list) else []:
            if frame is not CLOSE and frame["type"] == "session_loaded":
                frame["data"]["waiting_messages"] = self.told()["data"]
        return frames

    def told(self, **fields) -> dict:
        self.revision += 1
        frame = {"type": "waiting_messages", "data": {
            "session_id": "c", "revision": self.revision, "messages": [dict(entry) for entry in self.list], **fields}}
        assert check_frame(frame)
        return frame

    def add(self, request: str, text: str, **fields) -> dict:
        entry = {"id": request, "branch_id": "b", "text": text, "files": [], "queued_at": 10.0 + len(self.list), "state": "waiting", "waits_for": "turn"}
        self.list.append({**entry, **fields})
        return self.list[-1]

    def keep(self, cmd: dict, _number: int) -> list:
        """As ``chat`` is answered: every client has the list first."""
        entry = next((entry for entry in self.list if entry["id"] == cmd["client_request_id"]), None)
        news = [] if entry else [self.told()]
        entry = entry or self.add(cmd["client_request_id"], cmd["text"])
        if news:
            news = [self.told()]
        return [*news, {"type": "chat_waiting", "data": {
            "session_id": "c", "client_request_id": entry["id"], "message": entry}}]

    def changed(self, cmd: dict) -> list:
        assert check_frame(cmd).__name__ == "WaitingMessageCommand"
        self.asked.append(cmd)
        entry = next((entry for entry in self.list if entry["id"] == cmd["id"]), None)
        if entry is None:
            return [self.told(request_id=cmd["request_id"], code="waiting_message_gone", error="This message no longer waits.")]
        if cmd["do"] == "withdraw":
            self.list.remove(entry)
        elif cmd["do"] == "edit":
            entry["text"] = cmd["text"]
        elif cmd["do"] == "start":
            entry.update(state="waiting")
            del entry["code"], entry["note"]
        return [self.told(request_id=cmd["request_id"])]

    def start(self, request: str) -> None:
        """Its turn begins: it leaves the list, and its row comes to the chat."""
        entry = next(entry for entry in self.list if entry["id"] == request)
        self.list.remove(entry)
        self.server.push(self.told())
        self.server.write(turn(len(self.server.turns) + 1, entry["text"], request))

    def texts(self) -> list[str]:
        """What Telegram's screen of the chat's scheduled messages shows."""
        self.phone.do("waiting", chat="c")
        return self.phone.until("waiting")["texts"]


@pytest.mark.parametrize("lost", [False, True])
def test_a_message_to_a_busy_conversation_waits_at_the_computer(connect, lost):
    """``lost``: the connection ends before the phone has the answer, and the message goes out again."""
    def answer(cmd, number):
        frames = keeping.keep(cmd, number)
        return [CLOSE] if lost and number == 1 else frames

    keeping = Keeping(connect, answer)
    phone, server = keeping.phone, keeping.server
    phone.do("send", chat="c", text="and this", random=7, **{"as": "m"})
    assert wait_until(lambda: len(server.chats) == 1 + lost and keeping.texts() == ["and this"])
    assert {cmd["wait"] and cmd["now"] for cmd in server.chats} == {True} and len(set(ids(server))) == 1
    assert (check_frame(server.chats[0]).__name__, outcomes(phone), phone.shown()["waiting"]) == ("ChatCommand", {}, 0)

    # Another device changes it, and writes one of its own.
    keeping.list[0]["text"] = "and that"
    keeping.add("other", "from the desktop")
    server.push(keeping.told())
    assert wait_until(lambda: keeping.texts() == ["and that", "from the desktop"])
    assert outcomes(phone) == {}
    keeping.start(server.chats[0]["client_request_id"])
    phone.until("sent", **{"as": "m"}, taken=True)
    assert texts(phone.shown()) == ["long work", "and that"]
    assert keeping.texts() == ["from the desktop"] and len(server.chats) == 1 + lost and phone.alerts() == []


def test_a_started_message_whose_row_is_not_seen_is_asked_about(connect):
    """It left the list: the answer to a repeat says that it was withdrawn on another device, or that it began."""
    keeping = Keeping(connect)
    phone, server = keeping.phone, keeping.server
    for name in ("withdrawn", "begun"):
        phone.do("send", chat="c", text=name, **{"as": name})
    assert wait_until(lambda: len(keeping.list) == 2)
    server.answer = lambda cmd, _number: [refusal(cmd, "request_withdrawn" if cmd["text"] == "withdrawn" else "request_admitted")]
    keeping.list.clear()
    server.push(keeping.told())
    # The first is no message of the chat.
    assert phone.until("sent", **{"as": "withdrawn"})["messages"] == 0
    assert phone.until("sent", **{"as": "begun"})["messages"] == 1
    assert texts(phone.shown()) == ["long work", "begun"] and phone.alerts() == []


def test_a_held_message_is_marked_as_not_sent_and_sending_it_again_starts_it(connect):
    keeping = Keeping(connect)
    phone, server = keeping.phone, keeping.server
    phone.do("send", chat="c", text="and this", random=7, **{"as": "m"})
    assert wait_until(lambda: keeping.list)
    keeping.list[0].update(state="held", code="not_sent", note="The model of this conversation is not there any more.")
    server.push(keeping.told())
    phone.until("sent", **{"as": "m"}, taken=False)
    assert phone.alerts() == ["Message not sent. The model of this conversation is not there any more."]
    assert keeping.texts() == ["and this\n\nThe model of this conversation is not there any more."]
    phone.do("send", chat="c", text="and this", random=8, **{"as": "again"})
    assert wait_until(lambda: [cmd["do"] for cmd in keeping.asked] == ["start"])
    keeping.start(server.chats[0]["client_request_id"])
    phone.until("sent", **{"as": "again"}, taken=True)
    assert len(server.chats) == 1 and texts(phone.shown()) == ["long work", "and this"]


def test_a_waiting_message_is_changed_where_telegram_changes_scheduled_ones(connect):
    keeping = Keeping(connect)
    phone, server = keeping.phone, keeping.server
    phone.do("send", chat="c", text="mine", random=7, **{"as": "m"})
    assert wait_until(lambda: keeping.list)
    keeping.add("other", "from the desktop [attachment: a.txt (text/plain, 1 KB) @json \"/x/a.txt\"]", files=[{"name": "a.txt", "path": "/x/a.txt"}])
    server.push(keeping.told())
    other = "from the desktop\n\na.txt"
    assert wait_until(lambda: keeping.texts() == ["mine", other])

    def call(name: str, of: str, **fields) -> dict:
        phone.do("waiting", chat="c", call=f"messages.{name}", of=of, **fields)
        phone.until("waiting changed")
        assert wait_until(lambda: len(keeping.asked) == len(asked) + 1)
        asked.append({name: value for name, value in keeping.asked[-1].items() if name in ("id", "do", "text")})
        return asked[-1]

    asked: list[dict] = []
    edited = other.replace("desktop", "phone")
    assert call("editMessage", other, text=edited) == {"id": "other", "do": "edit", "text": "from the phone"}
    assert wait_until(lambda: keeping.texts() == ["mine", edited])
    assert call("sendScheduledMessages", edited) == {"id": "other", "do": "now"}
    assert call("deleteScheduledMessages", edited) == {"id": "other", "do": "withdraw"}
    # A message that is deleted in the chat while it waits.
    phone.do("withdraw", random=7)
    assert wait_until(lambda: keeping.asked[-1]["do"] == "withdraw" and keeping.texts() == [])
    assert phone.alerts() == []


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
            server.turns.append(turn(1, cmd["text"], cmd["client_request_id"]))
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
        server.run = {"run_active": True, "run_task": {"execution_id": "e1", "status_version": 4}}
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
        "request_id": chat["request_id"], "client": {"name": "ios"}, "permission_mode": "inherit", "attachments": [{
            "type": "document", "data": "dGV4dA==", "media_type": "text/plain", "filename": "notes.txt"}]}
    named = {"type": "execution.command", "execution_id": "e1"}
    assert stop == {**named, "action": "execution.cancel", "command_id": stop["command_id"],
                    "expected_version": 4, "payload": {}}
    assert answered == {**named, "action": "execution.wait.answer", "command_id": answered["command_id"],
                        "expected_version": 5, "payload": {
                            "wait_id": "w1", "generation": 2, "answer": {"answer": "approve", "scope": "once"}}}
    assert declined == {**named, "action": "execution.wait.decline", "command_id": declined["command_id"],
                        "expected_version": 5, "payload": {
                            "wait_id": "w2", "generation": 2}}

    assert wait_until(lambda: waits() == ["Approved", "Declined"])


# -- An error answers the transmission it names, and nothing else ---------


@pytest.fixture
def offline(client_binary, tmp_path):
    """A phone with chats ``c`` and ``d`` and no socket: it has read a frame
    before the next command, and no timer runs."""
    phones: list[Phone] = []

    def start(*capabilities: str, language: str = "en", **options) -> Phone:
        phones.append(Phone(client_binary, ["--offline", *capabilities, "-AppleLanguages", f"({language})"], tmp_path, **options))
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
        assert len(texts(phone.shown("c"))) == (1 if case.get("after_ack") else 0)
        phone.do("frame", frame=ack(first))
        assert outcomes(phone) == {"first": True}
    assert texts(phone.shown("d")) == []
    phone.do("frame", frame=ack(other))
    assert outcomes(phone)["other"] is True


@pytest.mark.parametrize("code", sorted(SEND_REFUSALS))
def test_offline_every_refusal_is_told_in_the_persons_language(offline, code):
    phone = offline("repeat_send", language="zh-Hans")
    phone.do("send", chat="c", text="first", **{"as": "first"})
    [first] = outgoing(phone)
    phone.do("frame", frame=forbidden(first) if code == "forbidden" else failed(first, code))
    [told] = phone.alerts()
    assert told == SEND_REFUSALS[code]["message_zh"]


def test_offline_a_refusal_leaves_the_other_conversation_as_it_is(offline):
    phone = offline("repeat_send")
    phone.do("read", chat="d")
    for chat, name in [("c", "first"), ("d", "other"), ("d", "queued")]:
        phone.do("send", chat=chat, text=name, files=FILE if name == "queued" else [], **{"as": name})
    first, other = outgoing(phone)

    def written(text: str, offset: int) -> dict:
        return {"type": "chat_response", "data": {
            "session_id": "d", "type": "stream_event", "event": {"type": "text", "text": text},
            "row_id": "a1", "item_id": "b0", "item_index": 0, "offset": offset}}

    begun = turn(1, "other", other["client_request_id"])
    begun["rows"].append({"id": "a1", "role": "assistant", "content": "", "blocks": [], "status": "running", "timestamp": 6.0})
    phone.do("frame", frame=ack(other, execution_id="e1", status_version=1, first_read={
        "turns": [begun], "window": {"start": 0, "total": 1, "revision": 1}}))
    phone.do("frame", frame=written("half an ans", 0))
    phone.do("frame", frame=forbidden(first))
    phone.do("frame", frame=forbidden(other))

    shown = phone.shown("d")
    assert (shown["writing"], shown["waiting"], texts(shown)) == ("half an ans", 1, ["other", ""])
    assert outcomes(phone) == {"other": True, "first": False}
    phone.do("frame", frame=written("answer", 8))
    assert phone.shown("d")["writing"] == "half an answer"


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
    assert (outcomes(phone), phone.alerts(), texts(phone.shown("c"))) == ({}, [], [])
    phone.do("frame", frame=ack(first))
    assert (outcomes(phone), texts(phone.shown("c"))) == ({"first": True}, ["first"])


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
        [forbidden(cmd)] if number <= 6 else [ack(cmd)]), speed=10)
    for name, taken in (("m", False), ("again", False), ("last", True)):
        phone.do("send", chat="c", text="hello", **{"as": name})
        phone.until("sent", **{"as": name}, taken=taken)
    assert len(server.chats) == 7 and len(set(ids(server))) == 1
    assert len(phone.alerts()) == 2
    assert all("may have received" in told or "可能已经收到" in told for told in phone.alerts())


@pytest.mark.parametrize("capabilities,sent", [(("repeat_send",), 3), ((), 1)])
def test_a_send_whose_end_stays_unknown_is_said_to_be_that(connect, capabilities, sent):
    phone, server = connect(lambda cmd, number: [failed(cmd, "handler_error")] if number <= sent else [ack(cmd)],
                            capabilities=capabilities, speed=10)
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.until("sent", taken=False)
    assert len(server.chats) == sent
    [told] = phone.alerts()
    assert "may have received" in told or "可能已经收到" in told
    assert "internal wording" not in told
    assert "Message not sent" not in told and "消息未发送" not in told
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


# -- What the phone keeps of a computer, and several computers together ---


NOWHERE = "http://127.0.0.1:9"


def support(home: Path) -> Path:
    folder = home / "Library/Application Support"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def rows(phone: Phone) -> list[dict]:
    """The rows of the project list, each with its conversations."""
    phone.do("rows")
    return phone.until("rows")["rows"]


def told(phone: Phone) -> dict[str, int]:
    phone.do("told")
    return phone.until("told")["times"]


@pytest.fixture
def again(client_binary, tmp_path):
    """The app opened once more, with what it kept."""
    phones: list[Phone] = []

    def start(origin: str | list[str], **options) -> Phone:
        phones.append(Phone(client_binary, origin, tmp_path, **options))
        phones[-1].until("ready")
        return phones[-1]

    yield start
    for phone in phones:
        phone.close()


def kept(home: Path, name: str, computer: str = "one") -> dict:
    path = support(home) / "computers" / computer / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def test_what_telegram_keeps_goes_with_its_numbers(connect, tmp_path):
    """The numbers are gone, as after the app was removed while its shared folder stayed."""
    database = tmp_path / "telegram-data"
    database.mkdir()
    phone, _server = connect(lambda cmd, number: [])
    rows(phone)
    assert not database.exists()


def test_a_store_of_the_app_before_keeps_every_number(connect, tmp_path):
    """Its conversations were named by their id alone, one computer a forum."""
    folder = support(tmp_path)
    forum = {"c": {"opening": 40, "line": [2, 55], "top": "1.0", "rows": {"0.0": 50, "1.0": 55}},
             "far": {"opening": 41, "rows": {}}}
    agent = {"one/c": {"opening": 60, "rows": {"0.0": 61}}, "one/far": {"opening": 62, "rows": {}}}
    (folder / "telegram-identity.json").write_text(json.dumps({
        "counting": 2, "channels": {"one/p": 1007, "two/p": 1009}, "users": {"one/main": 1001},
        "numbers": {"1007": forum, "0": agent, "1009": {"c": {"opening": 70, "rows": {}}}}}), encoding="utf-8")
    facts = {"/kept/a.txt": {"size": 5, "type": "text/plain", "width": 0, "height": 0}}
    (folder / "telegram-files.json").write_text(json.dumps(facts), encoding="utf-8")
    database = tmp_path / "telegram-data"
    database.mkdir()

    phone, _server = connect(lambda cmd, number: [])
    [row] = rows(phone)
    assert row["channel"] == 1007
    assert {chat["id"]: (chat["topic"], chat["direct"]) for chat in row["chats"]} == {"c": (40, 60), "far": (41, 62)}
    for turn_, number in ((0, 50), (1, 55)):
        phone.do("stamp", chat="c", turn=turn_)
        assert phone.until("stamp")["forum"] == number
    assert phone.shown()["known"] == ["/kept/a.txt"]
    assert database.exists()

    def stored() -> dict:
        return json.loads((folder / "telegram-identity.json").read_text(encoding="utf-8"))

    assert wait_until(lambda: stored().get("naming") == 1)
    assert stored()["numbers"]["1007"]["one/c"] == forum["c"]
    assert set(stored()["numbers"]["1009"]) == {"two/c"}
    # Telegram has the files under numbers made of their paths alone.
    assert kept(tmp_path, "files.json") == {"byPath": True, "facts": facts}
    assert not (folder / "telegram-files.json").exists()


def test_the_numbers_of_messages_are_kept_by_a_line_each(connect, again, tmp_path):
    phone, server = connect(lambda cmd, number: [], turns=[turn(number, f"question {number}") for number in range(20)], revision=1)
    whole, journal = support(tmp_path) / "telegram-identity.json", support(tmp_path) / "telegram-identity.log"

    def stamps(phone: Phone) -> list[tuple[int, int]]:
        given = []
        for number in range(21):
            phone.do("stamp", chat="c", turn=number)
            stamp = phone.until("stamp")
            given.append((stamp["forum"], stamp["agent"]))
        return given

    assert wait_until(whole.exists)
    written, lines = whole.read_bytes(), journal.stat().st_size
    server.write(turn(20, "question 20"))
    assert wait_until(lambda: len(phone.shown()["turns"]) == 21)
    before = stamps(phone)
    assert len({number for given in before for number in given[:1]}) == 21
    assert wait_until(lambda: journal.stat().st_size > lines and kept(tmp_path, "lists.json"))
    assert whole.read_bytes() == written
    phone.close()

    phone = again(NOWHERE)
    assert stamps(phone) == before
    phone.close()
    # The app was ended while it wrote a line: the others count, and both files are put together.
    with journal.open("ab") as file:
        file.write(b'["row",1001,"one/c","20')
    phone = again(NOWHERE)
    assert stamps(phone) == before
    assert wait_until(lambda: journal.stat().st_size == 0 and whole.read_bytes() != written)
    phone.close()
    assert stamps(again(NOWHERE)) == before


def test_the_app_opens_with_the_computer_off(connect, again, tmp_path):
    phone, server = connect(lambda cmd, number: [], turns=[turn(1, "hello"), turn(2, "again")])
    before = rows(phone)
    assert wait_until(lambda: kept(tmp_path, "lists.json"))
    phone.close()
    server.close()

    phone = again(NOWHERE)
    assert rows(phone) == before
    phone.do("read", chat="c")
    # The computer would be waited for 20 seconds.
    phone.until("read", timeout=5, found=True)
    assert texts(phone.shown()) == ["hello", "again"]
    # What the phone kept is what Telegram is given first, and no news.
    assert told(phone).get("one", 0) <= 1


def test_a_kept_page_gives_way_to_the_computers_own(connect, again, tmp_path):
    phone, server = connect(lambda cmd, number: [ack(cmd)], turns=[turn(1, "hello")])
    assert wait_until(lambda: kept(tmp_path, "lists.json"))
    phone.close()
    server.close()

    phone = again(NOWHERE)
    phone.do("read", chat="c")
    phone.until("read", found=True)
    later = Worker(lambda cmd, number: [ack(cmd)], turns=[turn(1, "hello"), turn(2, "written meanwhile")], revision=1)
    try:
        phone.do("computer", origin=later.origin, id="one")
        phone.do("send", chat="c", text="next", **{"as": "m"})
        phone.until("sent", taken=True)
        # The message comes after what the phone had not seen.
        assert texts(phone.shown()) == ["hello", "written meanwhile", "next"]
        assert later.reads["load_session"] == 1
    finally:
        later.close()


def told_of(phone: Phone) -> dict:
    phone.do("pushed")
    return phone.until("pushed")


def test_a_message_another_came_before_is_numbered_after_it(connect):
    """Telegram takes messages by their numbers: what came first stands first there too, also from a computer
    whose clock is ahead."""
    now = time.time()
    phone, server = connect(lambda cmd, number: [], turns=[answered(1, "hello", "read", now - 60)], revision=1)
    phone.do("open", chat="c")
    phone.do("send", chat="c", text="next", **{"as": "m"})
    assert wait_until(lambda: server.chats)
    server.write(answered(2, "asked elsewhere", "answered meanwhile", now + 60))
    assert wait_until(lambda: "answered meanwhile" in texts(phone.shown()))
    server.push(ack(server.chats[0]))
    phone.until("sent", taken=True)
    phone.do("messages", chat="c")
    found = phone.until("messages")["messages"]
    assert [message["text"] for message in found] == ["hello", "read", "asked elsewhere", "answered meanwhile", "next"]


def answered(number: int, asked: str, reply: str, at: float) -> dict:
    return {"id": f"t{number}", "rows": [
        {"id": f"u{number}", "role": "user", "content": asked, "timestamp": at},
        {"id": f"a{number}", "role": "assistant", "content": reply, "timestamp": at + 1}]}


def test_what_the_person_wrote_is_read_once_its_chat_is(connect):
    """Telegram has a chat from the list first, whose line says nothing of what the person wrote."""
    phone, server = connect(lambda cmd, number: [ack(cmd)], turns=[answered(1, "hello", "done", time.time() - 60)], revision=1, speed=10)
    ticks: list[dict] = []
    assert wait_until(lambda: ticks.extend(told_of(phone)["ticks"]) or ticks)
    phone.do("messages", chat="c")
    asked = next(message["id"] for message in phone.until("messages")["messages"] if message["text"] == "hello")
    assert {tick["upTo"] for tick in ticks} == {asked}
    # It is said once, and again for the next message.
    phone.do("write", chat="c", text="more")
    phone.until("written", error="")
    [tick] = told_of(phone)["ticks"]
    assert tick["upTo"] > asked


def test_a_request_shown_in_an_earlier_run_is_given_as_this_one_shows_it(connect, again, tmp_path):
    asked = {"type": "question.asked", "data": {
        "id": "w", "session_id": "c", "kind": "approval", "execution_id": "e", "wait_generation": 1, "expected_version": 1,
        "tool": "edit_file", "args": {"path": "a.py"}, "detail": "", "allowed_scopes": ["once"], "created_at": time.time(), "expires_at": 0}}
    phone, server = connect(lambda cmd, number: [], turns=[answered(1, "hello", "done", time.time() - 60)])
    server.push(asked)
    assert wait_until(lambda: messages(phone)[-1][1])
    phone.do("messages", chat="c")
    number = phone.until("messages")["messages"][-1]["id"]
    assert wait_until(lambda: kept(tmp_path, "lists.json"))
    pages = support(tmp_path) / "computers" / "one" / "pages"
    assert wait_until(lambda: pages.is_dir() and any("hello" in p.read_text(encoding="utf-8", errors="ignore") for p in pages.iterdir()))
    phone.close()

    phone = again(server.origin)
    assert wait_until(lambda: phone.shown()["title"])
    seen: list[dict] = []

    def renewed() -> list[dict]:
        seen.extend(told_of(phone)["messages"])
        return [message for message in seen if message["kind"] == "edit" and message["id"] == number]

    assert wait_until(lambda: server.push(asked) or renewed())
    server.push(asked)
    phone.shown()
    assert len(renewed()) == 1, "once"


@pytest.mark.parametrize("language", ["en", "zh-Hans"])
def test_offline_the_demo_is_in_one_language_and_each_file_is_what_its_name_says(offline, language):
    phone = offline("repeat_send", language=language)
    phone.do("demo")
    demo = phone.until("demo")
    said = json.dumps([demo["chats"], demo["files"]["README.md"]], ensure_ascii=False)
    chinese = [letter for letter in said if "\u4e00" <= letter <= "\u9fff"]
    assert bool(chinese) is (language == "zh-Hans")
    if chinese:
        assert "Lines 1" not in said and "sliding-window" not in said and "Atomic" not in said
    files = demo["files"]
    assert files["README.md"].startswith("# OpenProgram")
    assert tomllib.loads(files["pyproject.toml"])["project"]["name"] == "openprogram"
    for path, content in files.items():
        if path.endswith(".py"):
            ast.parse(content)
    assert demo["sizes"] == {path: len(content.encode()) for path, content in files.items()}


def test_a_conversation_begun_with_the_computer_off_is_sent_by_the_next_run(connect, again, tmp_path):
    phone, server = connect(lambda cmd, number: [])
    assert wait_until(lambda: kept(tmp_path, "lists.json"))
    phone.close()
    server.close()

    phone = again(NOWHERE)
    phone.do("create")
    unused = phone.until("created")["chat"]
    phone.do("create", random=7)
    chat = phone.until("created")["chat"]
    phone.do("send", chat=chat, text="hello", random=7, **{"as": "m"})
    assert phone.shown(chat)["waiting"] == 1
    number = next(found["topic"] for found in rows(phone)[0]["chats"] if found["id"] == chat)
    # Numbers are written a moment after they are given.
    assert wait_until(lambda: any(chat in path.read_text(encoding="utf-8") for path in support(tmp_path).glob("telegram-identity.*")))
    phone.close()

    worker = Worker(lambda cmd, number: [ack(cmd)])
    phone = again(worker.origin)
    try:
        [found] = [found for found in rows(phone)[0]["chats"] if found["id"] == chat]
        assert found["topic"] == number and phone.shown(chat)["title"] == "New"
        assert phone.shown(unused).get("gone"), "nothing was written in it"
        # Telegram sends the message again: it has no answer for it.
        phone.do("send", chat=chat, text="hello", random=7, **{"as": "m"})
        phone.until("sent", taken=True)
        assert [(cmd["session_id"], cmd["text"], cmd["project_id"]) for cmd in worker.chats] == [(chat, "hello", "p")]
        assert kept(tmp_path, "own.json")["begun"] == {}
    finally:
        worker.close()


def test_what_was_read_with_the_computer_off_is_told_once_it_is_back(connect, again, tmp_path):
    """A reply written after it stays unread, and the mark puts no
    conversation on the screen of the phone."""
    phone, server = connect(lambda cmd, number: [])
    for chat in ("c", "far"):
        server.push({"type": "session_updated", "data": {"id": chat, "unread": True}})
    assert wait_until(lambda: phone.shown("far")["unread"])
    assert wait_until(lambda: sum(bool(row.get("unread")) for row in kept(tmp_path, "lists.json").get("sessions", [])) == 2)
    phone.close()
    server.close()

    phone = again(NOWHERE)
    for chat in ("c", "far"):
        phone.do("mark read", chat=chat)
    assert not phone.shown("c")["unread"]
    phone.close()

    worker = Worker(lambda cmd, number: [])
    worker.rows = {"c": {"unread": True}, "far": {"unread": True, "updated_at": 9.0}}
    phone = again(worker.origin)
    try:
        assert wait_until(lambda: worker.marked)
        assert worker.marked == [{"action": "mark_sessions_read", "session_ids": ["c"]}]
        assert not phone.shown("c")["unread"] and phone.shown("far")["unread"]
        worker.push({"type": "session_updated", "data": {"id": "c", "unread": False}})
        assert wait_until(lambda: kept(tmp_path, "own.json")["reads"] == {})
    finally:
        worker.close()


def test_one_changed_row_is_one_changed_conversation(connect):
    phone, server = connect(lambda cmd, number: [])
    for number in range(50):
        server.push({"type": "session_updated", "data": {
            "id": f"n{number}", "title": "Imported", "created_at": 3.0, "updated_at": 4.0 + number}})
    assert wait_until(lambda: "gone" not in phone.shown("n49"))
    before = told(phone)["one"]
    server.push({"type": "session_updated", "data": {"id": "n7", "preview": "new", "updated_at": 90.0}})
    server.push({"type": "session_updated", "data": {"id": "n8", "preview": "new", "updated_at": 91.0}})
    assert wait_until(lambda: told(phone)["one"] - before >= 2)
    phone.shown()
    assert told(phone)["one"] - before == 2


def test_the_pages_kept_have_a_limit_and_go_with_the_computer(connect, tmp_path):
    phone, server = connect(lambda cmd, number: [], turns=[turn(1, "hello")])
    for number in range(35):
        server.push({"type": "session_updated", "data": {
            "id": f"n{number}", "title": "Imported", "created_at": 3.0, "updated_at": 4.0}})
    assert wait_until(lambda: "gone" not in phone.shown("n34"))
    for number in range(35):
        phone.do("read", chat=f"n{number}")
        phone.until("read", found=True)
    folder = support(tmp_path) / "computers/one"
    assert wait_until(lambda: (folder / "pages/n34").exists() and len(list((folder / "pages").iterdir())) == 30)
    assert not (folder / "pages/n0").exists()
    # Deleted on the computer, its page goes as well.
    server.push({"type": "session_deleted", "session_id": "n34"})
    assert wait_until(lambda: phone.shown("n34").get("gone") and not (folder / "pages/n34").exists())

    phone.do("forget", id="one")
    assert wait_until(lambda: not folder.exists())


def lists(home: Path, computer: str, same_as: str | None, *chats: str) -> None:
    """What the phone kept of a computer with one project."""
    folder = support(home) / "computers" / computer
    folder.mkdir(parents=True)
    (folder / "lists.json").write_text(json.dumps({
        "projects": [{"id": "p", "name": "Project", "is_default": True, "session_ids": list(chats), "same_as": same_as}],
        "sessions": [{"id": chat, "title": f"{chat} on {computer}", "created_at": 1577836900.0 + place,
                      "updated_at": 1577836900.0 + place} for place, chat in enumerate(chats)],
        "agents": [{"id": "main", "name": "Agent"}]}), encoding="utf-8")


def projects_of(phone: Phone, computer: str, same_as: str | None, *chats: str) -> None:
    phone.do("frame", on=computer, frame={"type": "projects_list", "data": {"projects": [
        {"id": "p", "name": "Project", "is_default": True, "session_ids": list(chats), "same_as": same_as}]}})


def test_offline_a_project_of_two_computers_is_one_row(offline, tmp_path):
    lists(tmp_path, "one", "git:host/a/b", "c", "d")
    lists(tmp_path, "two", "git:host/a/b", "c", "e")
    phone = offline("repeat_send")
    [alone] = rows(phone)
    phone.do("add", id="two")
    [row] = rows(phone)
    assert (row["channel"], row["computers"]) == (alone["channel"], ["one", "two"])
    # One id on two computers is two conversations, each with its own numbers.
    assert sorted((chat["id"], chat["computer"]) for chat in row["chats"]) == [
        ("c", "one"), ("c", "two"), ("d", "one"), ("e", "two")]
    assert len({chat["topic"] for chat in row["chats"]}) == len({chat["direct"] for chat in row["chats"]}) == 4
    first = [chat for chat in row["chats"] if chat["computer"] == "one"]
    assert first == alone["chats"]

    # What one computer sends changes nothing of the other.
    before = told(phone)
    phone.do("frame", on="two", frame={"type": "session_updated", "data": {"id": "c", "preview": "new"}})
    assert told(phone) == {**before, "two": before.get("two", 0) + 1}
    assert [chat for chat in rows(phone)[0]["chats"] if chat["computer"] == "one"] == first

    # The person shows it separately: the first keeps the number of the row.
    projects_of(phone, "two", None, "c", "e")
    one, two = rows(phone)
    # Two rows of one name each say where they are.
    assert one == {**alone, "name": "Project · one"} and two["computers"] == ["two"] and two["channel"] > one["channel"]
    assert {chat["id"] for chat in two["chats"]} == {"c", "e"}


def test_offline_two_rows_become_one_under_the_older_number(offline, tmp_path):
    """Their name says nothing: the computers have to say it is one project."""
    lists(tmp_path, "one", None, "c")
    lists(tmp_path, "two", None, "c")
    phone = offline("repeat_send")
    phone.do("add", id="two")
    one, two = rows(phone)
    assert (one["computers"], two["computers"]) == (["one"], ["two"])
    assert (one["name"], two["name"]) == ("Project · one", "Project · two")
    phone.do("stamp", on="two", chat="c", turn=0)
    message = phone.until("stamp")["forum"]

    for computer in ("one", "two"):
        projects_of(phone, computer, "git:host/a/b", "c")
    [row] = rows(phone)
    assert (row["channel"], row["computers"], row["name"]) == (one["channel"], ["one", "two"], "Project")
    assert [chat for chat in row["chats"] if chat["computer"] == "one"] == one["chats"]
    [moved] = [chat for chat in row["chats"] if chat["computer"] == "two"]
    # Both conversations began in the same second, so the second one moves on.
    assert (moved["direct"], moved["topic"]) == (two["chats"][0]["direct"], one["chats"][0]["topic"] + 1)
    phone.do("stamp", on="two", chat="c", turn=0)
    assert phone.until("stamp")["forum"] == max(message, moved["topic"] + 1)


# -- Several computers at once ---------------------------------------------


class Silent:
    """A computer that is asleep: its address takes connections and says nothing."""

    def __init__(self) -> None:
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.origin = f"http://127.0.0.1:{self._socket.getsockname()[1]}"
        self.taken: list[tuple[float, socket.socket]] = []
        threading.Thread(target=self._take, daemon=True).start()

    def _take(self) -> None:
        while True:
            try:
                self.taken.append((time.monotonic(), self._socket.accept()[0]))
            except OSError:
                return

    def close(self) -> None:
        # Closing alone does not end an ``accept`` that waits.
        with contextlib.suppress(OSError):
            self._socket.shutdown(socket.SHUT_RDWR)
        self._socket.close()
        for _, taken in self.taken:
            taken.close()


FIVE = ("one", "two", "three", "four", "five")
CREDENTIAL = f"opd1.0123456789abcdef.{'s' * 43}"
OTHER_CREDENTIAL = f"opd1.0123456789abcdef.{'t' * 43}"


@pytest.fixture
def five(again, tmp_path):
    """A phone with five computers it has lists of; three of them are asleep."""
    awake = [Worker(lambda cmd, number: [ack(cmd)]) for _ in range(2)]
    asleep = [Silent() for _ in range(3)]
    for computer in FIVE:
        lists(tmp_path, computer, "git:host/a/b", "c")
    for worker in awake:
        worker.same_as = "git:host/a/b"
    # The app's pauses, a hundred times as fast.
    phone = again([thing.origin for thing in (*awake, *asleep)], retry="0.05,0.1,0.2,0.4,0.6", credential=CREDENTIAL)
    yield phone, awake, asleep
    for thing in (*awake, *asleep):
        thing.close()


def on(phone: Phone, computer: str) -> set[str]:
    return {chat["id"] for row in rows(phone) for chat in row["chats"] if chat["computer"] == computer}


def test_five_computers_of_which_three_are_silent(five):
    phone, awake, asleep = five
    # The first answer is made of what the phone kept: three of them say nothing.
    [row] = rows(phone)
    assert row["computers"] == list(FIVE)
    assert all("c" in on(phone, computer) for computer in FIVE)
    assert wait_until(lambda: all(worker.reads["list_sessions"] for worker in awake))
    assert wait_until(lambda: on(phone, "two") == {"c", "far"})

    # One conversation of one computer changed: nothing else is looked at.
    before = told(phone)
    awake[0].push({"type": "session_updated", "data": {"id": "c", "preview": "new", "updated_at": 1577837000.0}})
    assert wait_until(lambda: told(phone)["one"] == before["one"] + 1)
    assert {**told(phone), "one": 0} == {**before, "one": 0}

    # It proves who it is and says it does not accept the phone any more: only its rows go.
    awake[1].credential, awake[1].proves = CREDENTIAL, "revoked"
    awake[1].drop()
    assert "two" in phone.until("alert")["text"]
    assert wait_until(lambda: rows(phone)[0]["computers"] == ["one", "three", "four", "five"])
    assert on(phone, "two") == set()
    assert all("c" in on(phone, computer) for computer in FIVE if computer != "two")
    assert awake[0].requests["/ws"] == 1
    assert awake[0].reads == {"list_projects": 1, "list_sessions": 1}


def test_an_absent_computer_is_tried_less_and_less_often(again, tmp_path):
    """Refused at once, as by a computer whose Worker is stopped: the pauses
    alone decide how often it is asked."""
    worker = Worker(lambda cmd, number: [])
    worker.session = 503
    lists(tmp_path, "one", "", "c")
    try:
        phone = again(worker.origin, retry="0.02,0.04,0.08,0.16,0.24")
        phone.do("pauses")
        said = phone.until("pauses")
        assert (said["seconds"], said["wait"]) == ([5, 10, 20, 40, 60], 24 * 3600)
        assert wait_until(lambda: worker.requests["/api/auth/session"] >= 5)
        # Past the fourth attempt there is one in 0.24 seconds, in the app one a minute.
        before = worker.requests["/api/auth/session"]
        time.sleep(0.6)
        assert 2 <= worker.requests["/api/auth/session"] - before <= 3
        # What the person does with it is not held up by the pause.
        before = worker.requests["/api/auth/session"]
        worker.session = 204
        phone.do("wake")
        phone.until("reachable", timeout=1, open=True)
        assert worker.requests["/api/auth/session"] == before + 1
        assert on(phone, "one") >= {"c"}
    finally:
        worker.close()


def test_a_linked_computer_is_reached_through_the_paired_one(again):
    """And directly once the phone is paired with it itself: one entry, one
    connection, and its conversations keep their numbers."""
    omen = Worker(lambda cmd, number: [ack(cmd)], host={"id": "h2", "name": "Omen"})
    studio = Worker(lambda cmd, number: [ack(cmd)], capabilities=("repeat_send", "machine_passage"),
                    host={"id": "h1", "name": "Mac Studio"})
    studio.linked["/via/omen-pc"] = omen
    omen.same_as = studio.same_as = "git:host/a/b"
    try:
        phone = again(studio.origin)
        assert wait_until(lambda: [row["computers"] for row in rows(phone)] == [["one", "via-h2"]])
        # Each lists its own: a row another computer has is not shown twice.
        assert wait_until(lambda: on(phone, "one") == {"c"} and "c" in on(phone, "via-h2"))
        phone.do("computers")
        assert [(item["name"], item["linked"]) for item in phone.until("computers")["computers"]] == [
            ("Mac Studio", False), ("Omen", True)]
        phone.do("send", on="via-h2", chat="c", text="hello", **{"as": "m"})
        phone.until("sent", taken=True)
        assert (len(omen.chats), len(studio.chats)) == (1, 0)
        assert studio.requests["/via/omen-pc/ws"] == 1 and omen.requests["/ws"] == 0
        before = [chat for chat in rows(phone)[0]["chats"] if chat["computer"] == "via-h2"]

        phone.do("computer", id="via-h2", origin=omen.origin)
        assert wait_until(lambda: omen.requests["/ws"] == 1), {
            "direct_websockets": omen.requests["/ws"],
            "direct_sign_ins": omen.requests["/api/auth/session"],
            "forwarded_websockets": studio.requests["/via/omen-pc/ws"],
        }
        # The request count precedes the socket upgrade. Check the actual
        # connection as well, so the passage cannot satisfy this send.
        def direct():
            phone.do("reached", on="via-h2")
            reached = phone.until("reached")
            return reached["open"] and reached["base"] == omen.origin

        assert wait_until(direct)
        phone.do("send", on="via-h2", chat="c", text="directly", **{"as": "n"})
        phone.until("sent", **{"as": "n"}, taken=True)
        phone.do("reached", on="via-h2")
        assert phone.until("reached")["base"] == omen.origin
        assert omen.requests["/ws"] == 1 and len(omen.chats) == 2
        after = [chat for chat in rows(phone)[0]["chats"] if chat["computer"] == "via-h2"]
        assert {(chat["id"], chat["topic"]) for chat in after} == {(chat["id"], chat["topic"]) for chat in before}
    finally:
        studio.close()
        omen.close()


# -- Finding a computer again ----------------------------------------------


@pytest.fixture
def slow(again):
    """A phone and its Worker, with the app's own waits four times as fast."""
    worker = Worker(lambda cmd, number: [ack(cmd)])
    phone = again(worker.origin, speed=4)
    assert wait_until(lambda: on(phone, "one") >= {"c"})
    yield phone, worker
    worker.reading(True)
    worker.close()


@pytest.fixture
def fast(again):
    """A phone and its Worker, with the app's own waits twenty times as fast."""
    worker = Worker(lambda cmd, number: [ack(cmd)])
    phone = again(worker.origin, speed=20)
    assert wait_until(lambda: on(phone, "one") >= {"c"})
    yield phone, worker
    worker.reading(True)
    worker.close()


@pytest.mark.parametrize("reason", ["wake", "open"])
def test_a_silent_socket_is_found_as_the_person_looks(slow, reason):
    """Coming back to the app, a new network, or opening a chat: three seconds for a sign of life, where
    the heartbeat alone takes ten to twenty-five."""
    phone, worker = slow
    before = worker.requests["/ws"]
    worker.reading(False)
    begun = time.monotonic()
    phone.do(reason, chat="c")
    phone.until("reachable", open=False)
    assert 0.7 < time.monotonic() - begun < 1.5
    phone.until("reachable", timeout=2, open=True)
    assert worker.requests["/ws"] == before + 1
    phone.do("read", chat="c")
    phone.until("read", timeout=1, found=True)


def test_opening_a_chat_ends_the_pause(slow):
    phone, worker = slow
    worker.session = 503
    worker.drop()
    phone.until("reachable", open=False)
    asked = worker.requests["/api/auth/session"]
    # One attempt after half a second; the next would come five after that.
    assert wait_until(lambda: worker.requests["/api/auth/session"] == asked + 1)
    worker.session = 204
    phone.do("open", chat="c")
    phone.until("reachable", timeout=0.5, open=True)


def test_opening_a_chat_during_an_attempt_ends_the_pause_after_it(slow):
    phone, worker = slow
    worker.session = 503
    worker.answers.clear()
    asked = worker.requests["/api/auth/session"]
    worker.drop()
    assert wait_until(lambda: worker.requests["/api/auth/session"] == asked + 1)
    phone.do("open", chat="c")
    phone.shown()
    worker.session = 204
    worker.answers.set()
    # The attempt under way fails; without the chat opened the next would come after a pause.
    phone.until("reachable", timeout=0.5, open=True)


def test_a_socket_being_opened_on_a_network_that_is_gone_is_given_up(slow):
    phone, worker = slow
    before = worker.requests["/ws"]
    worker.opens = False
    worker.drop()
    assert wait_until(lambda: worker.requests["/ws"] == before + 1)
    phone.do("wake")
    # The first is waited for five seconds.
    assert wait_until(lambda: worker.requests["/ws"] == before + 2, timeout=0.8)
    worker.opens = True
    phone.until("reachable", timeout=1, open=True)


@pytest.fixture
def paired(again, tmp_path):
    """A phone and the computer that gave it its credential."""
    worker = Worker(lambda cmd, number: [ack(cmd)])
    worker.credential, worker.proves = CREDENTIAL, "paired"

    def start(**state) -> tuple[Phone, Worker]:
        for name, value in state.items():
            setattr(worker, name, value)
        lists(tmp_path, "one", "", "c")
        return again(worker.origin, retry="0.05", credential=CREDENTIAL), worker

    yield start
    worker.close()


def standing(phone: Phone) -> tuple[list[str], str]:
    """The computers the phone has, and what it says of the first."""
    phone.do("computers")
    return [item["id"] for item in phone.until("computers")["computers"]], phone.events[-1]["states"][0]


def test_a_computer_proves_itself_before_it_is_sent_the_credential(paired):
    phone, worker = paired()
    phone.until("reachable", open=True)
    assert next(iter(worker.requests)) == "/api/auth/challenge"
    assert wait_until(lambda: "/api/agents" in worker.told)
    assert set(worker.told) == {"/ws", "/api/agents"}
    asked = worker.requests["/api/auth/challenge"]
    worker.drop()
    phone.until("reachable", open=False)
    phone.until("reachable", open=True)
    assert worker.requests["/api/auth/challenge"] == asked + 1


@pytest.mark.parametrize("answer", ["another computer's proof", 401, 400, 404])
def test_another_device_at_the_address_gets_nothing_and_ends_nothing(paired, answer):
    """It may accept or refuse any credential, or say it is an older Worker."""
    # Agents that are not answered would be asked for all along, also as the device changes.
    phone, worker = paired(agents=[])
    phone.until("reachable", open=True)
    assert wait_until(lambda: "/api/agents" in worker.told)
    # From here on it is another device that answers there.
    worker.told.clear()
    if isinstance(answer, int):
        worker.proves, worker.session = answer, 401 if answer == 401 else 204
    else:
        worker.credential, worker.proves = OTHER_CREDENTIAL, "revoked"
    asked = worker.requests["/api/auth/challenge"]
    worker.drop()
    phone.until("reachable", open=False)
    assert wait_until(lambda: worker.requests["/api/auth/challenge"] >= asked + 3)
    phone.do("open", chat="c")
    assert worker.told == []
    computers, state = standing(phone)
    assert computers == ["one"] and on(phone, "one") >= {"c"}
    assert state.startswith("Not connected" if answer == 404 else "Its address does not accept this phone")
    assert phone.alerts() == []

    # Its own computer is there again.
    worker.credential, worker.proves, worker.session = CREDENTIAL, "paired", 204
    phone.until("reachable", open=True)
    assert standing(phone)[1] == "Connected"


def test_the_computer_itself_ends_the_pairing(paired):
    phone, worker = paired(proves="revoked")
    assert "no longer accepts this phone" in phone.until("alert")["text"]
    phone.do("computers")
    phone.until("no computer")
    assert worker.told == []


def test_an_older_computer_is_asked_with_the_credential(paired):
    """Its Worker cannot prove itself: it works as before, and its refusal, which anyone at the address
    could give, no longer ends the pairing."""
    # Count one directory read per connection, without retries for a missing directory.
    phone, worker = paired(proves=400, agents=[])
    phone.until("reachable", open=True)
    assert worker.requests["/api/auth/challenge"] == worker.requests["/api/auth/session"] == 1
    assert wait_until(lambda: worker.requests["/api/agents"] == 1)
    worker.session = 401
    worker.drop()
    phone.until("reachable", open=False)
    assert wait_until(lambda: standing(phone) == (["one"], "Its address does not accept this phone · pair again"))
    worker.session = 204
    phone.until("reachable", open=True)
    assert wait_until(lambda: worker.requests["/api/agents"] == 2)

    # Updated, it proves itself, and nothing at its address passes for the older one from then on.
    worker.proves = "paired"
    worker.drop()
    phone.until("reachable", open=False)
    phone.until("reachable", open=True)
    assert wait_until(lambda: worker.requests["/api/agents"] == 3)
    worker.told.clear()
    worker.proves = 400
    worker.drop()
    assert wait_until(lambda: standing(phone)[1].startswith("Its address does not accept"))
    assert worker.told == []


def test_a_passage_must_answer_for_the_listed_host(again):
    studio = Worker(lambda *_: [], capabilities=("machine_passage",), host={"id": "h1", "name": "Studio"})
    old = Worker(lambda cmd, _: [ack(cmd)], host={"id": "h2", "name": "Old"})
    new = Worker(lambda *_: [], host={"id": "h3", "name": "New"})
    studio.linked["/via/pc"] = old
    try:
        phone = again(studio.origin, retry="0.05")
        assert wait_until(lambda: "c" in on(phone, "via-h2"))
        # The phone still has Studio's old list. Queue a message while its
        # passage is closed, then let a different computer answer there.
        studio.opens = False
        studio.drop()
        assert wait_until(lambda: studio.requests["/via/pc/ws"] >= 2)
        phone.do("send", on="via-h2", chat="c", text="for Old", **{"as": "waiting"})
        phone.do("show", on="via-h2", chat="c")
        assert phone.until("chat")["waiting"] == 1
        closed = threading.Event()

        async def wrong_host(ws):
            try:
                await new._serve_socket(ws)
            finally:
                closed.set()

        old._serve_socket = wrong_host
        studio.opens = True
        assert new.announced.wait(10)
        assert wait_until(lambda: new.reads["list_sessions"] or closed.is_set())
        assert closed.is_set() and not new.reads and not new.chats
        phone.do("computers")
        assert [(item["id"], item["host"]) for item in phone.until("computers")["computers"]] == [
            ("one", "h1"), ("via-h2", "h2")]
        del old._serve_socket
        phone.until("sent", **{"as": "waiting"}, taken=True)
        assert [chat["text"] for chat in old.chats] == ["for Old"] and not new.chats
    finally:
        studio.opens = True
        studio.close()
        old.close()
        new.close()


@pytest.mark.parametrize("proof", ["revoked", 401])
def test_a_passage_survives_the_direct_computers_refusal(again, proof):
    studio = Worker(lambda *_: [], capabilities=("machine_passage",), host={"id": "h1", "name": "Studio"})
    pc = Worker(lambda cmd, _: [ack(cmd)], host={"id": "h2", "name": "PC"})
    studio.linked["/via/pc"] = pc
    pc.credential, pc.proves = CREDENTIAL, proof
    pc.session = 401
    try:
        phone = again(studio.origin, credential=CREDENTIAL)
        assert wait_until(lambda: "c" in on(phone, "via-h2"))
        phone.do("computer", id="via-h2", origin=pc.origin)
        assert wait_until(lambda: pc.requests["/api/auth/challenge"] > 0)
        if proof == "revoked":
            assert "still available through" in phone.until("alert")["text"]
        phone.do("send", on="via-h2", chat="c", text="still here", **{"as": "m"})
        phone.until("sent", taken=True)
        phone.do("computers")
        _, entry = phone.until("computers")["computers"]
        assert entry["linked"] is (proof == "revoked")
        assert entry["addresses"] == ([] if proof == "revoked" else [pc.origin])
        assert len(pc.chats) == 1 and not pc.requests["/ws"]
    finally:
        studio.close()
        pc.close()


def test_a_linked_computer_is_reached_once_the_paired_one_proved_itself(again):
    omen = Worker(lambda cmd, number: [], host={"id": "h2", "name": "Omen"})
    studio = Worker(lambda cmd, number: [], capabilities=("machine_passage",), host={"id": "h1", "name": "Mac Studio"})
    studio.credential, studio.proves = CREDENTIAL, "paired"
    studio.linked["/via/omen-pc"] = omen
    # Agents that are not answered would be asked for all along, also as the connections end.
    studio.agents = []
    try:
        phone = again(studio.origin, retry="0.05", credential=CREDENTIAL)
        assert wait_until(lambda: studio.requests["/api/agents"] == studio.requests["/via/omen-pc/api/agents"] == 1)
        studio.credential = OTHER_CREDENTIAL
        studio.told.clear()
        asked = studio.requests["/api/auth/challenge"]
        studio.drop()
        assert wait_until(lambda: studio.requests["/api/auth/challenge"] >= asked + 6)
        assert studio.told == []
        phone.do("computers")
        assert len(phone.until("computers")["computers"]) == 2
    finally:
        studio.close()
        omen.close()


# -- Who the phone is ------------------------------------------------------


def test_the_phone_names_itself_by_one_permanent_id(again, tmp_path):
    """Once per connection and the same for every computer and run; a Worker that does not ask is told nothing."""
    new, other = (Worker(lambda cmd, number: [ack(cmd)], capabilities=("repeat_send", "my_devices"), host={"id": name, "name": name})
                  for name in ("h1", "h2"))
    old = Worker(lambda cmd, number: [ack(cmd)], host={"id": "h3", "name": "h3"})
    try:
        phone = again([new.origin, other.origin, old.origin], retry="0.05")
        assert wait_until(lambda: new.introduced and other.introduced)
        [said] = new.introduced
        assert said["me"] == {"id": said["me"]["id"], "kind": "phone", "name": "iPhone 15", "system": "ios", "machine": "", "profile": ""}
        assert re.fullmatch("[0-9a-f]{32}", said["me"]["id"]) and other.introduced == [said]
        new.drop()
        assert wait_until(lambda: len(new.introduced) == 2)
        # Sent after anything the phone says on its own once it is connected.
        phone.do("send", on="three", chat="c", text="hello", **{"as": "m"})
        phone.until("sent", taken=True)
        phone.close()
        again(new.origin)
        assert wait_until(lambda: len(new.introduced) == 3)
        assert new.introduced == [said] * 3 and old.introduced == []
        # Another phone is another.
        kept = tmp_path / "keychain" / "this-phone"
        assert kept.read_text() == said["me"]["id"]
        kept.unlink()
        new.drop()
        assert wait_until(lambda: len(new.introduced) == 4)
        assert new.introduced[3]["me"]["id"] == kept.read_text() != said["me"]["id"]
    finally:
        for worker in (new, other, old):
            worker.close()


@pytest.mark.parametrize("state", ["locked", "full"])
def test_a_phone_whose_keychain_is_closed_makes_no_id_it_would_not_keep(again, tmp_path, state):
    keychain = tmp_path / "keychain"
    keychain.mkdir()
    (keychain / state).touch()
    if state == "locked":
        (keychain / "this-phone").write_text("a" * 32)
    worker = Worker(lambda cmd, number: [ack(cmd)], capabilities=("repeat_send", "my_devices"))
    try:
        phone = again(worker.origin, retry="0.05")
        assert wait_until(lambda: on(phone, "one") >= {"c"})
        phone.do("send", on="one", chat="c", text="hello", **{"as": "m"})
        phone.until("sent", taken=True)
        assert worker.introduced == []
        (keychain / state).unlink()
        worker.drop()
        assert wait_until(lambda: worker.introduced)
        assert worker.introduced[0]["me"]["id"] == (keychain / "this-phone").read_text()
        assert state == "full" or worker.introduced[0]["me"]["id"] == "a" * 32
    finally:
        worker.close()


def test_the_phone_does_not_name_itself_through_another_computer(again):
    """There it is signed in as the computer in between: the id would be written on that one's entry."""
    omen = Worker(lambda cmd, number: [ack(cmd)], capabilities=("repeat_send", "my_devices"), host={"id": "h2", "name": "Omen"})
    studio = Worker(lambda cmd, number: [], capabilities=("machine_passage", "my_devices"), host={"id": "h1", "name": "Mac Studio"})
    studio.linked["/via/omen-pc"] = omen
    try:
        phone = again(studio.origin)
        assert wait_until(lambda: "c" in on(phone, "via-h2"))
        phone.do("send", on="via-h2", chat="c", text="hello", **{"as": "m"})
        phone.until("sent", taken=True)
        assert (len(studio.introduced), omen.introduced) == (1, [])
        phone.do("computer", id="via-h2", origin=omen.origin)
        assert wait_until(lambda: omen.introduced == studio.introduced)
    finally:
        studio.close()
        omen.close()


def test_offline_telegram_is_never_given_a_point_it_has_passed(client_binary, tmp_path):
    """It skips what comes at one, so the account's updates go on past the last run's however many those were."""
    def sequence(phone: Phone, **fields) -> tuple[int, int]:
        phone.do("sequence", **fields)
        said = phone.until("sequence")
        return said["at"], said["missed"]

    first = Phone(client_binary, "offline", tmp_path)
    reached, _ = sequence(first, steps=5000)
    first.close()
    second = Phone(client_binary, "offline", tmp_path)
    try:
        begun, missed = sequence(second, after=reached)
        assert begun > reached and missed == -1
        # What this run gave is asked for as usual; a Telegram that stands further, as when the kept
        # points are lost, reads everything again and is gone past.
        assert sequence(second, after=begun) == (begun, 0)
        assert sequence(second, after=begun + 9000) == (begun + 9001, -1)
    finally:
        second.close()


def changed(phone: Phone, change: str, id: str, **fields) -> dict:
    phone.do("list", change=change, id=id, **fields)
    return phone.until("list")


def test_offline_a_computer_is_one_entry_however_it_is_paired(offline):
    phone = offline()
    changed(phone, "pair", "d1", name="Mac Studio", addresses=["http://10.0.0.5:1"], host="h1")
    # Paired again: known by its permanent id, under its first entry.
    [entry] = changed(phone, "pair", "d2", name="Studio", addresses=["https://studio.example"], host="h1")["computers"]
    assert entry == {"id": "d1", "name": "Studio", "routes": [["https://studio.example", "d1"]]}

    # An entry from before the permanent id says who it is only when it connects.
    changed(phone, "pair", "d3", name="Omen", addresses=["http://10.0.0.6:1"])
    changed(phone, "pair", "d4", name="Omen", addresses=["https://omen.example"], host="h2")
    said = changed(phone, "learn", "d3", host="h2")
    assert said["gone"] == ["d4"] and [item["id"] for item in said["computers"]] == ["d1", "d3"]
    assert [base for base, _ in said["computers"][1]["routes"]] == ["http://10.0.0.6:1", "https://omen.example"]


def test_offline_the_newer_credential_goes_to_the_older_entry(offline):
    phone = offline()
    changed(phone, "pair", "d1", addresses=["http://10.0.0.5:1"])
    changed(phone, "learn", "d1", host="h1")
    changed(phone, "pair", "d2", addresses=["http://10.0.0.9:1"])
    said = changed(phone, "learn", "d2", host="h1")
    assert (said["gone"], said["moved"]) == (["d2"], ["d2", "d1"])
    assert [item["id"] for item in said["computers"]] == ["d1"]


def test_offline_the_key_a_computer_proved_decides_which_one_it_is(offline):
    phone = offline()
    for id_, host in (("d1", "h1"), ("d2", "h2"), ("d3", "h3")):
        changed(phone, "pair", id_, addresses=[f"https://{id_}.example"], host=host)
    changed(phone, "learn", "d1", key="A")
    # The same key under another permanent id, as after a repair of the data folder.
    said = changed(phone, "learn", "d2", key="A")
    assert (said["gone"], said["moved"]) == (["d2"], ["d2", "d1"])
    # A copy of its data folder says its id, and has a key of its own.
    changed(phone, "learn", "d3", key="B")
    said = changed(phone, "learn", "d3", host="h2")
    assert said["gone"] == [] and [item["id"] for item in said["computers"]] == ["d1", "d3"]


def test_offline_linked_computers_come_and_go_with_the_one_they_are_linked_to(offline):
    phone = offline()
    machines = [{"id": "omen", "name": "Omen", "host": "h2"}, {"id": "lab", "name": "Lab", "host": "h3"}]
    changed(phone, "pair", "d1", addresses=["https://one.example"], host="h1")
    said = changed(phone, "link", "d1", machines=machines)
    assert [(item["id"], item["routes"]) for item in said["computers"][1:]] == [
        ("via-h2", [["https://one.example/via/omen", "d1"]]), ("via-h3", [["https://one.example/via/lab", "d1"]])]

    # A direct way comes before the passage, and ends without it being lost.
    said = changed(phone, "pair", "d2", addresses=["https://omen.example"], host="h2")
    assert said["computers"][1]["routes"] == [["https://omen.example", "via-h2"], ["https://one.example/via/omen", "d1"]]
    said = changed(phone, "refuse", "via-h2")
    assert said["gone"] == [] and said["computers"][1]["routes"] == [["https://one.example/via/omen", "d1"]]

    # One the person removed stays away; the others follow the list.
    assert changed(phone, "remove", "via-h3")["gone"] == ["via-h3"]
    assert [item["id"] for item in changed(phone, "link", "d1", machines=machines)["computers"]] == ["d1", "via-h2"]
    assert changed(phone, "link", "d1", machines=[])["gone"] == ["via-h2"]
    # Linked again after its own list no longer had it, it is new.
    said = changed(phone, "link", "d1", machines=machines)
    assert [item["id"] for item in said["computers"]] == ["d1", "via-h2", "via-h3"]
    phone.do("gone with", id="d1")
    assert sorted(phone.until("gone with")["ids"]) == ["via-h2", "via-h3"]
    assert sorted(changed(phone, "refuse", "d1")["gone"]) == ["d1", "via-h2", "via-h3"]


@pytest.mark.parametrize("keep_old", [False, True])
@pytest.mark.parametrize("pair_first", [False, True])
def test_offline_a_passage_reassigned_to_another_host(offline, keep_old, pair_first):
    phone = offline()
    changed(phone, "pair", "studio", addresses=["https://studio.example"], host="h1")
    changed(phone, "link", "studio", machines=[{"id": "pc", "host": "h2", "name": "Old"}])
    if keep_old:
        changed(phone, "pair", "old", addresses=["https://old.example"], host="h2")
    if pair_first:
        changed(phone, "pair", "new", addresses=["https://new.example"], host="h3")

    # The phone missed the list between unlinking the old PC and naming its replacement.
    result = changed(phone, "link", "studio", machines=[{"id": "pc", "host": "h3", "name": "New"}])
    assert result["gone"] == ([] if keep_old else ["via-h2"])
    if not pair_first:
        result = changed(phone, "pair", "new", addresses=["https://new.example"], host="h3")
    computers = {item["id"]: item["routes"] for item in result["computers"]}
    new = "new" if pair_first else "via-h3"
    assert computers == {
        "studio": [["https://studio.example", "studio"]],
        **({"via-h2": [["https://old.example", "via-h2"]]} if keep_old else {}),
        new: [["https://new.example", new], ["https://studio.example/via/pc", "studio"]],
    }


def test_offline_a_passage_never_reuses_a_computers_local_id(offline):
    phone = offline()
    changed(phone, "pair", "studio", addresses=["https://studio.example"], host="h1")
    machines = [{"id": "pc", "host": "h2", "name": "PC"}]
    changed(phone, "link", "studio", machines=machines)
    changed(phone, "pair", "d2", addresses=["https://old.example"], host="h2")
    changed(phone, "learn", "via-h2", key="K")
    changed(phone, "learn", "via-h2", host="h3")
    # The old computer keeps its local id even though its permanent id changed.
    result = changed(phone, "link", "studio", machines=machines)
    _, old, new = result["computers"]
    assert old["id"] == "via-h2" and new["id"] != old["id"]
    assert old["routes"] == [["https://old.example", "via-h2"]]
    assert new["routes"] == [["https://studio.example/via/pc", "studio"]]
    assert changed(phone, "link", "studio", machines=machines) == result


@pytest.mark.parametrize("order", [("d1", "d3"), ("d3", "d1")])
def test_offline_a_passage_does_not_identify_two_different_keys_with_the_same_host(offline, order):
    phone = offline()
    changed(phone, "pair", "studio", addresses=["https://studio.example"], host="h0")
    for id_ in order:
        changed(phone, "pair", id_, addresses=[f"https://{id_}.example"], host="h" + id_[1])
        changed(phone, "learn", id_, key=id_)
    changed(phone, "link", "studio", machines=[{"id": "pc", "host": "h3", "name": "PC"}])

    # The same host id is now reported by two proven, distinct devices.
    conflict = changed(phone, "learn", "d3", host="h1")
    refreshed = changed(phone, "link", "studio", machines=[{"id": "pc", "host": "h1", "name": "PC"}])
    for result in (conflict, refreshed):
        assert {item["id"]: item["routes"] for item in result["computers"][1:]} == {
            id_: [[f"https://{id_}.example", id_]] for id_ in order}
    revoked = changed(phone, "refuse", "d3")
    assert revoked["gone"] == []
    assert {item["id"]: item["routes"] for item in revoked["computers"][1:]} == {
        "d1": [["https://d1.example", "d1"]], "d3": []}


@pytest.mark.parametrize("host_in_link", [True, False])
@pytest.mark.parametrize("proved", ["A", "B", "C"])
@pytest.mark.parametrize("order", [("d1", "d3"), ("d3", "d1")])
def test_offline_repairing_a_shared_host_waits_for_the_device_key(offline, host_in_link, proved, order):
    phone = offline()
    changed(phone, "pair", "studio", addresses=["https://studio.example"], host="h0")
    for id_ in order:
        key = {"d1": "A", "d3": "B"}[id_]
        changed(phone, "pair", id_, addresses=[f"https://{id_}.example"], host=id_)
        changed(phone, "learn", id_, key=key)
    changed(phone, "link", "studio", machines=[{"id": "pc", "host": "d3", "name": "PC"}])
    changed(phone, "learn", "d3", host="d1")

    def routes(result):
        assert all(token == item["id"] for item in result["computers"] for _, token in item["routes"])
        return {item["id"]: [base for base, _ in item["routes"]] for item in result["computers"][1:]}

    expected = {id_: [f"https://{id_}.example"] for id_ in ("d1", "d3", "scan")}
    paired = changed(phone, "pair", "scan", addresses=expected["scan"], host="d1" if host_in_link else None)
    assert routes(paired) == expected
    # Either side may announce its host first. This alone cannot replace a credential.
    for id_ in ("scan", "d1", "d3"):
        hello = changed(phone, "learn", id_, host="d1")
        assert not hello["gone"] and not hello["moved"] and routes(hello) == expected
    confirmed = changed(phone, "learn", "scan", key=proved)
    if proved == "C":
        assert not confirmed["gone"] and not confirmed["moved"]
    else:
        owner = {"A": "d1", "B": "d3"}[proved]
        assert confirmed["gone"] == ["scan"] and confirmed["moved"] == ["scan", owner]
        expected[owner] += expected.pop("scan")
    assert routes(confirmed) == expected
    refreshed = changed(phone, "link", "studio", machines=[{"id": "pc", "host": "d1", "name": "PC"}])
    assert routes(refreshed) == expected
    refused = changed(phone, "refuse", "d3")
    assert not refused["gone"] and routes(refused) == {**expected, "d3": []}


def test_offline_a_removed_computer_stays_away_from_every_list_that_has_it(offline):
    """Two paired computers list it, and one of the lists arrives without it."""
    phone = offline()
    lab = [{"id": "lab", "name": "Lab", "host": "h3"}]
    for id_, host in (("d1", "h1"), ("d2", "h2")):
        changed(phone, "pair", id_, addresses=[f"https://{id_}.example"], host=host)
        changed(phone, "link", id_, machines=lab)
    # Reached through the other one, it does not leave with one of them.
    phone.do("gone with", id="d1")
    assert phone.until("gone with")["ids"] == []
    changed(phone, "remove", "via-h3")

    def after(id_: str, machines: list) -> list[str]:
        return [item["id"] for item in changed(phone, "link", id_, machines=machines)["computers"]]

    assert after("d1", []) == ["d1", "d2"]
    assert after("d2", lab) == ["d1", "d2"]
    assert after("d1", lab) == ["d1", "d2", "via-h3"]
    # Paired itself it is wanted again.
    changed(phone, "remove", "via-h3")
    changed(phone, "pair", "d3", addresses=["https://lab.example"], host="h3")
    assert after("d2", lab) == ["d1", "d2", "d3"]


@pytest.mark.parametrize("text, addresses", [
    ("http://10.0.0.5:18100/#pair=abc&via=https%3A%2F%2Fmac.example", ["http://10.0.0.5:18100", "https://mac.example"]),
    ("https://mac.example#pair=abc", ["https://mac.example"]),
    ("https://openprogram.io/pair.html#link=http%3A%2F%2F10.0.0.5%3A18100%2F%23pair%3Dabc", ["http://10.0.0.5:18100"]),
    ("https://blog.example/post#pair=abc", None),
    ("https://blog.example/?a=1#pair=abc", None),
    ("https://openprogram.io/#pair=abc", None),
    ("https://openprogram.io/pair.html#link=https%3A%2F%2Fopenprogram.io%2F%23pair%3Dabc", None),
    ("https://user@mac.example/#pair=abc", None),
    ("tg://login?token=abc", None),
])
def test_offline_only_a_computers_own_address_is_a_pairing_link(offline, text, addresses):
    phone = offline()
    phone.do("pairing link", text=text)
    said = phone.until("pairing link")
    if addresses is None:
        assert "not an OpenProgram pairing code" in said["refusal"]
    else:
        assert (said["addresses"], said["code"]) == (addresses, "abc")


@pytest.mark.parametrize("language, again, local", [("en", "pairs with Mac again", "Local Network"), ("zh-Hans", "与 Mac 重新配对", "本地网络")])
def test_offline_a_pairing_link_says_where_it_leads_before_it_is_used(offline, language, again, local):
    phone = offline(language=language)
    changed(phone, "pair", "d1", name="Mac", addresses=["http://10.0.0.5:18100"])
    phone.do("pairing link", text="http://10.0.0.5:18100/#pair=abc")
    said = phone.until("pairing link")
    assert "http://10.0.0.5:18100" in said["question"] and again in said["question"]
    assert "10.0.0.5:18100" in said["unreachable"] and local in said["unreachable"]
    phone.do("pairing link", text="https://other.example/#pair=abc")
    said = phone.until("pairing link")
    assert said["question"] == "https://other.example" and local not in said["unreachable"]


@pytest.mark.parametrize("state, done, asked", [
    ("paired", True, ["/api/auth/devices/old", "/api/auth/devices/gone"]), ("revoked", True, []), (None, False, [])])
def test_offline_a_credential_no_longer_used_is_ended_at_its_computer(offline, state, done, asked):
    """Only at the computer that proves it gave the credential; None: another device is at its address."""
    deleted: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            own = CREDENTIAL if state else OTHER_CREDENTIAL
            self._answer(200, json.dumps(proof(own, self.path, state or "paired")).encode())

        def do_DELETE(self):
            deleted.append((self.path, self.headers["Authorization"]))
            self._answer(404 if self.path.endswith("gone") else 204)

        def _answer(self, status: int, body: bytes = b""):
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        phone = offline(credential=CREDENTIAL)
        phone.do("revoke", at=f"http://127.0.0.1:{server.server_port}", devices=["old", "gone"])
        assert phone.until("revoked")["done"] is done
        assert deleted == [(path, f"Bearer {CREDENTIAL}") for path in asked]
    finally:
        server.shutdown()
        server.server_close()


def marks(phone: Phone) -> dict[str, dict]:
    phone.do("marks")
    return {mark["row"]: mark for mark in phone.until("marks")["marks"]}


@pytest.mark.parametrize("shared", [False, True])
def test_offline_agent_rows_distinguish_a_shared_agent_from_namesakes(offline, tmp_path, shared):
    for computer, chat in (("one", "c"), ("two", "d")):
        lists(tmp_path, computer, None, chat)
        if shared:
            path = support(tmp_path) / "computers" / computer / "lists.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            data["agents"][0]["builtin"] = True
            path.write_text(json.dumps(data), encoding="utf-8")
    phone = offline("repeat_send")
    assert marks(phone) == {}
    phone.do("add", id="two")
    agents = [mark for key, mark in marks(phone).items() if key.startswith("a")]
    assert sorted(mark["name"] for mark in agents) == (["one, two"] if shared else ["one", "two"])
    assert sorted(mark["source"] for mark in agents) == ([""] if shared else ["one", "two"])


def test_offline_a_mixed_list_names_the_computer_of_each_conversation(offline, tmp_path):
    lists(tmp_path, "one", "git:host/a/b", "c", "d")
    lists(tmp_path, "two", "git:host/a/b", "e")
    phone = offline("repeat_send")
    # With one computer nothing is named.
    assert marks(phone) == {}
    phone.do("add", id="two")
    [row] = rows(phone)
    mark = marks(phone)[f"p{row['channel']}"]
    assert mark["name"] == "one, two"
    assert mark["source"] == ""
    assert mark["names"] == {str(chat["topic"]): chat["computer"] for chat in row["chats"]}
    # Neither has opened a connection.
    assert all(mark["subtitles"][str(chat["topic"])].startswith(f"{chat['computer']} is not connected") for chat in row["chats"])
    assert mark["choices"] == ["one", "two"]
    # One line of the panel under the other: "Runs on", "two · not connected".
    assert (mark["title"], mark["new"]) in {("Runs on", f"{name} · not connected") for name in ("one", "two")}

    # Apart again, both have one name: the title says which computer it is of.
    projects_of(phone, "two", "", "e")
    apart = rows(phone)
    assert [found["name"] for found in apart] == ["Project · one", "Project · two"]
    for found in apart:
        mark = marks(phone)[f"p{found['channel']}"]
        assert mark["name"] == ", ".join(found["computers"])
        assert mark["source"] == mark["name"]
        assert set(mark["names"].values()) == set(found["computers"])
        assert mark["choices"] == [] and mark["new"].startswith(f"{mark['name']} · not connected")


def tabs(phone: Phone) -> dict:
    phone.do("tabs")
    return phone.until("tabs")


def test_offline_each_computer_is_a_tab_over_the_projects(offline, tmp_path):
    lists(tmp_path, "one", "git:host/a/b", "c")
    lists(tmp_path, "two", "git:host/a/b", "e")
    phone = offline("repeat_send")
    assert tabs(phone)["tabs"] == []
    phone.do("add", id="two")
    [row] = rows(phone)
    both = tabs(phone)
    # The project of two computers is one row, in the tab of each.
    assert [(tab["title"], tab["channels"]) for tab in both["tabs"]] == [
        ("one", [row["channel"]]), ("two", [row["channel"]])]
    assert len({tab["id"] for tab in both["tabs"]}) == 2 and min(tab["id"] for tab in both["tabs"]) > 1

    projects_of(phone, "two", "", "e")
    [first, second] = rows(phone)
    apart = tabs(phone)
    assert [tab["channels"] for tab in apart["tabs"]] == [[first["channel"]], [second["channel"]]]
    # A tab keeps its number, and Telegram is told that its content is another.
    assert [tab["id"] for tab in apart["tabs"]] == [tab["id"] for tab in both["tabs"]]
    assert apart["again"] > both["again"]


def test_offline_a_tab_counts_the_unread_chats_of_its_own_computer(offline, tmp_path):
    lists(tmp_path, "one", "git:host/a/b", "c")
    lists(tmp_path, "two", "git:host/a/b", "e")
    held = support(tmp_path) / "computers" / "two" / "lists.json"
    content = json.loads(held.read_text(encoding="utf-8"))
    content["sessions"][0]["unread"] = True
    held.write_text(json.dumps(content), encoding="utf-8")
    phone = offline("repeat_send")
    phone.do("add", id="two")
    [row] = rows(phone)
    ids = {tab["title"]: tab["id"] for tab in tabs(phone)["tabs"]}
    # The row has one number; only the tab of the chat's computer counts it.
    assert marks(phone)[f"p{row['channel']}"]["unread"] == [ids["two"]]


def test_offline_a_chat_keeps_the_colour_of_its_icon_on_another_phone(client_binary, tmp_path):
    def colours() -> list[int]:
        phone = Phone(client_binary, ["--offline", "repeat_send"], tmp_path)
        try:
            phone.do("colour", chat="c")
            return phone.until("colour")["colours"]
        finally:
            phone.close()

    lists(tmp_path, "one", None, "x", "c")
    before = colours()
    assert before[0] == before[1]
    # The phone forgets the numbers it gave, and the computer gives another beginning.
    for file in support(tmp_path).glob("telegram-*"):
        file.unlink()
    held = support(tmp_path) / "computers" / "one" / "lists.json"
    content = json.loads(held.read_text(encoding="utf-8"))
    for place, row in enumerate(content["sessions"]):
        row["created_at"] += 7 + place
    held.write_text(json.dumps(content), encoding="utf-8")
    assert colours() == before


@pytest.mark.parametrize(("language", "thought", "into"), [
    ("en", "Inspecting the lock in auth.py", ""),
    ("en", "检查 auth.py 中的限流中间件", "en"),
    ("en", "Je vais regarder le fichier et corriger la fonction qui compte les demandes.", "en"),
    ("zh-Hans", "检查 openprogram/interfaces/server/auth.py 中的限流中间件与存储锁逻辑", ""),
    ("zh-Hans", "Inspecting the lock in auth.py", "zh"),
])
def test_offline_only_a_thought_in_another_language_is_offered_translated(offline, language, thought, into):
    phone = offline("repeat_send", language=language)
    phone.do("thought", text=thought)
    assert phone.until("thought")["into"] == into


def test_a_computer_without_lists_has_its_tab_and_takes_it_along(again, tmp_path):
    lists(tmp_path, "one", None, "c")
    phone = again(NOWHERE)
    phone.do("computer", id="two", origin=NOWHERE)
    assert wait_until(lambda: len(tabs(phone)["tabs"]) == 2)
    both = tabs(phone)
    assert [(tab["title"], len(tab["channels"])) for tab in both["tabs"]] == [("one", 1), ("two", 0)]
    assert both["again"] == 1
    phone.do("forget", id="two")
    assert wait_until(lambda: tabs(phone)["tabs"] == [])
    assert tabs(phone)["again"] == 2


def test_a_new_conversation_runs_where_the_person_wrote_last(again, tmp_path):
    """The choice does not change by itself, not even as its computer goes away."""
    workers = [Worker(lambda cmd, number: [ack(cmd)]) for _ in range(2)]
    for worker, updated in zip(workers, (5.0, 9.0), strict=True):
        worker.same_as = "git:host/a/b"
        worker.rows = {"c": {"updated_at": updated}}

    def home() -> str:
        phone.do("home", channel=rows(phone)[0]["channel"])
        return phone.until("home")["computer"]

    try:
        phone = again([worker.origin for worker in workers])
        assert wait_until(lambda: len(rows(phone)) == 1 and home() == "two"), "the newest conversation"
        phone.do("choose", on="one", channel=rows(phone)[0]["channel"])
        assert home() == "one"
        workers[1].push({"type": "session_updated", "data": {"id": "c", "updated_at": 90.0}})
        workers[0].close()
        assert wait_until(lambda: marks(phone)[f"p{rows(phone)[0]['channel']}"]["new"].startswith("one · not connected"))
        assert home() == "one"
        assert wait_until(lambda: all(kept(tmp_path, "lists.json", computer) for computer in ("one", "two")))
        phone.close()
        # The next run knows it, before any computer has answered.
        phone = again([NOWHERE, NOWHERE])
        assert home() == "one"
    finally:
        for worker in workers:
            worker.close()


def test_a_message_waits_for_an_absent_computer_as_long_as_it_may(connect, again, tmp_path):
    phone, server = connect(lambda cmd, number: [])
    assert wait_until(lambda: kept(tmp_path, "lists.json"))
    phone.close()
    server.close()

    phone = again(NOWHERE, wait_limit=2.0)
    begun = time.monotonic()
    phone.do("send", chat="c", text="hello", random=7, **{"as": "m"})
    phone.do("send", chat="c", text="deleted", random=8, **{"as": "n"})
    assert phone.shown()["waiting"] == 2
    phone.do("withdraw", random=8)
    assert phone.shown()["waiting"] == 1
    phone.until("sent", **{"as": "m"}, taken=False)
    # The second it began to wait counts whole.
    assert time.monotonic() - begun >= 1.0
    assert "24" in phone.until("alert")["text"]
    assert phone.shown()["waiting"] == 0
    phone.close()

    # Neither goes out when the computer is back.
    worker = Worker(lambda cmd, number: [ack(cmd)])
    try:
        phone = again(worker.origin)
        phone.do("read", chat="c")
        phone.until("read", found=True)
        assert worker.chats == []
    finally:
        worker.close()


def test_a_read_mark_says_what_the_phone_had_seen(connect):
    phone, server = connect(lambda cmd, number: [], capabilities=("read_up_to",))
    server.push({"type": "session_updated", "data": {"id": "c", "unread": True, "unread_at": 12.5}})
    assert wait_until(lambda: phone.shown()["unread"])
    phone.do("mark read", chat="c")
    assert wait_until(lambda: server.marked)
    assert server.marked == [{"action": "mark_session_read", "session_id": "c", "read_up_to": 12.5}]


# What a change costs: the phone shows many chats, and one of them changes.


def reply(number: int, text: str) -> dict:
    asked = turn(number, f"question {number}")
    asked["rows"].append({"id": f"a{number}", "role": "assistant", "content": text, "timestamp": 6.0, "status": "completed",
                          "blocks": [{"type": "text", "text": text}]})
    return asked


def pushed(phone: Phone) -> dict:
    phone.do("pushed")
    return phone.until("pushed")


@pytest.mark.parametrize(("language", "said", "unsaid"), [
    ("en", "Rate limited. Try again shortly.", UNSAID[0]), ("zh-Hans", "\u8bf7\u6c42\u8fc7\u4e8e\u9891\u7e41\u3002", UNSAID[1])])
def test_a_failed_reply_says_why(connect, language, said, unsaid):
    """The computer's sentence in the person's language, or that the reply failed; the raw error is its details."""
    raw = "[error] ValueError: no such model"
    turns = [reply(0, ""), reply(1, "Half of it")]
    for turn_of in turns:
        turn_of["rows"][-1].update(status="error", errorDetail=raw)
    turns[0]["rows"][-1]["blocks"] = []
    turns[1]["rows"][-1].update(errorHeadline="Rate limited. Try again shortly.", errorHeadlineZh="\u8bf7\u6c42\u8fc7\u4e8e\u9891\u7e41\u3002")
    phone, _server = connect(lambda cmd, number: [], turns=turns, revision=1, language=language)
    phone.do("read", chat="c")
    phone.until("read", found=True)
    mark = "\N{WARNING SIGN}\N{VARIATION SELECTOR-16} "
    shown = phone.shown("c")
    assert texts(shown) == ["question 0", mark + unsaid, "question 1", f"Half of it\n\n{mark}{said}"]
    assert [row["details"] for turn_of in shown["turns"] for row in turn_of] == [[], [raw], [], [raw]]


def test_a_change_of_one_chat_costs_work_for_that_one(connect):
    phone, server = connect(lambda cmd, number: [], turns=[reply(number, f"answer {number}") for number in range(30)], revision=1)
    for number in range(40):
        server.push({"type": "session_updated", "data": {
            "id": f"n{number}", "title": "Imported", "created_at": 3.0, "updated_at": 4.0 + number}})
    assert wait_until(lambda: "gone" not in phone.shown("n39"))
    phone.do("told")
    phone.until("told")
    pushed(phone)

    server.push({"type": "session_updated", "data": {"id": "n7", "title": "Imported", "preview": "later", "updated_at": 90.0}})
    seen: list[dict] = []
    assert wait_until(lambda: seen.append(pushed(phone)) or seen[-1]["messages"])
    assert [message["text"] for message in seen[-1]["messages"]] == ["later"]
    assert seen[-1]["cost"] == {"formats": 0, "touched": ["n7"]}

    # The 31st answer of a chat is formatted; the 30 before it were, and stay as they are.
    server.write(reply(30, "answer 30"))
    assert wait_until(lambda: seen.append(pushed(phone)) or seen[-1]["messages"])
    assert [message["text"] for message in seen[-1]["messages"]] == ["question 30", "answer 30"]
    assert seen[-1]["cost"] == {"formats": 1, "touched": ["c"]}


HELD = 10  # `TelegramWorld.held`


def numbers(phone: Phone, chat: str) -> dict[str, int]:
    phone.do("messages", chat=chat)
    return {message["text"]: message["id"] for message in phone.until("messages")["messages"]}


def visited(phone: Phone, *chats: str) -> None:
    """The person looks at each of these conversations."""
    for chat in chats:
        phone.do("read", chat=chat)
        phone.until("read", found=True)
        phone.do("open", chat=chat)
        phone.do("close", chat=chat)


@pytest.fixture
def released(connect):
    """A phone that let the turns of ``n0`` go, whose six turns Telegram has. The computer gives them two at a time."""
    phone, server = connect(lambda cmd, number: [], turns=[reply(number, f"answer {number}") for number in range(6)], revision=1)
    for number in range(HELD + 1):
        server.push({"type": "session_updated", "data": {
            "id": f"n{number}", "title": "Imported", "created_at": 3.0, "updated_at": 7.0}})
    assert wait_until(lambda: "gone" not in phone.shown(f"n{HELD}"))
    visited(phone, "n0")
    before = numbers(phone, "n0")
    assert len(before) == 12
    visited(phone, *(f"n{number}" for number in range(1, HELD + 1)))
    assert phone.shown("n0")["turns"] == []
    pushed(phone)
    server.newest = 2
    return phone, server, before


def test_a_chat_let_go_keeps_its_messages_and_has_the_new_ones_when_it_is_opened(released):
    phone, server, before = released
    server.turns = [*server.turns[:1], reply(1, "written anew"), *server.turns[2:], reply(6, "answer 6")]
    server.push({"type": "session_updated", "data": {"id": "n0", "preview": "question 6", "updated_at": 90.0}})
    seen: list[dict] = []
    assert wait_until(lambda: seen.append(pushed(phone)) or seen[-1]["messages"])
    # The list's line comes after what Telegram has, and nothing was read for it.
    assert [message["text"] for message in seen[-1]["messages"]] == ["question 6"]
    assert seen[-1]["gone"] == []
    reads = server.reads["load_session"]
    phone.do("open", chat="n0")
    assert wait_until(lambda: seen.append(pushed(phone)) or phone.shown("n0")["turns"] and len(phone.shown("n0")["turns"]) >= 6)
    seen.append(pushed(phone))
    came = [(message["kind"], message["text"]) for part in seen for message in part["messages"]]
    # What is new, and the turn before the newest ones that is another now.
    assert ("new", "question 6") in came and ("edit", "written anew") in came
    assert not [gone for part in seen for gone in part["gone"] if gone in before.values()]
    now = numbers(phone, "n0")
    assert {text: number for text, number in now.items() if text in before} == {
        text: number for text, number in before.items() if text in now}
    assert server.reads["load_session"] > reads


def test_a_chat_let_go_is_as_telegram_has_it_with_the_computer_off(released):
    phone, server, before = released
    server.close()
    phone.until("reachable", open=False)
    phone.do("open", chat="n0")
    phone.do("send", chat="n0", text="later", **{"as": "m"})
    assert wait_until(lambda: phone.shown("n0")["waiting"] == 1)
    assert pushed(phone)["gone"] == []


@pytest.mark.parametrize("last", ["a later reply", "**answer** 0"])
def test_a_reply_of_the_same_second_is_another_message_after_the_app_was_closed(connect, again, last):
    """The list counts in seconds. Its line is the message Telegram has only where the words are that message's."""
    told = {"title": "Read", "preview": "question 0", "created_at": 3.0, "updated_at": 7.0}
    phone, server = connect(lambda cmd, number: [], turns=[reply(0, "**answer** 0")], revision=1)
    server.rows["c"] = {**told, "last": {"role": "assistant", "text": "answer 0"}}
    server.push({"type": "session_updated", "data": {"id": "c", **server.rows["c"]}})
    assert wait_until(lambda: phone.shown("c")["title"] == "Read")
    visited(phone, "c")
    before = numbers(phone, "c")
    phone.close()

    server.rows["c"] = {**told, "last": {"role": "assistant", "text": last.replace("*", "")}}
    phone = again(server.origin)
    now: list[dict[str, int]] = []
    assert wait_until(lambda: now.append(numbers(phone, "c")) or list(now[-1]) == [last.replace("*", "")]), now
    assert (now[-1].popitem()[1] == before["**answer** 0"]) == (last == "**answer** 0")
    assert not [number for number in pushed(phone)["gone"] if number in before.values()]


def test_a_later_reply_comes_after_those_written_faster_than_one_a_second(connect, again):
    """Messages are numbered by the second. Faster ones have numbers ahead of the clock, and the
    list's line left some free before them when it moved, which an app started again may give."""
    begun = 1577836900.0

    def told(after: int, text: str) -> None:
        server.rows["n0"] = {"title": "Read", "created_at": begun, "updated_at": begun + after, "last": {"role": "assistant", "text": text}}
        server.push({"type": "session_updated", "data": {"id": "n0", **server.rows["n0"]}})

    phone, server = connect(lambda cmd, number: [], turns=[reply(number, f"answer {number}") for number in range(3)], revision=1)
    for after in range(4):
        told(after, f"line {after}")
        assert wait_until(lambda: "gone" not in phone.shown("n0") and list(numbers(phone, "n0")) == [f"line {after}"])
    told(3, "answer 2")
    visited(phone, "n0")
    before = numbers(phone, "n0")
    assert len(before) == 6
    phone.close()

    told(4, "later")
    phone = again(server.origin)
    assert wait_until(lambda: "gone" not in phone.shown("n0") and list(numbers(phone, "n0")) == ["later"])
    assert numbers(phone, "n0")["later"] > max(before.values())


def test_a_result_of_the_same_length_is_another_one(connect):
    def used(result: str) -> dict:
        turn = reply(0, "answer")
        turn["rows"][1]["blocks"].append({"type": "tool", "tool": "bash", "tool_call_id": "call", "input": "{}", "result": result})
        return turn

    phone, server = connect(lambda cmd, number: [], turns=[used("one")], revision=1)
    visited(phone, "c")
    phone.do("open", chat="c")
    pushed(phone)
    server.write(used("two"))
    seen: list[dict] = []
    assert wait_until(lambda: seen.extend(pushed(phone)["messages"]) or seen)
    assert [(message["kind"], message["text"]) for message in seen] == [("edit", "answer")]


def test_of_a_reply_that_goes_on_only_the_last_edit_is_kept(connect):
    phone, server = connect(lambda cmd, number: [], turns=[reply(0, "begun")], revision=1)
    visited(phone, "c")
    phone.do("open", chat="c")
    phone.do("missed")
    before = phone.until("missed")["pts"]
    for number in range(5):
        server.write(reply(0, f"written {number}"))
        assert wait_until(lambda: texts(phone.shown("c"))[-1] == f"written {number}")
        assert wait_until(lambda: pushed(phone)["messages"])
    phone.do("missed", after=before)
    missed = phone.until("missed")
    # Of the five edits four went; what is no edit stays.
    assert missed["count"] >= 1 and missed["pts"] - before - missed["count"] == 4
    phone.do("free")
    phone.do("missed", after=before)
    assert phone.until("missed")["count"] is None


def test_a_warning_of_little_memory_lets_go_what_is_not_on_the_screen(connect):
    phone, server = connect(lambda cmd, number: [], turns=[reply(0, "answer")], revision=1)
    server.push({"type": "session_updated", "data": {"id": "n0", "title": "Imported", "created_at": 3.0, "updated_at": 7.0}})
    assert wait_until(lambda: "gone" not in phone.shown("n0"))
    visited(phone, "n0")
    phone.do("open", chat="c")
    phone.do("free")
    assert phone.shown("n0")["turns"] == []
    assert texts(phone.shown("c")) == ["question 0", "answer"]


def test_a_screen_does_not_wait_for_the_queue_that_answers_telegram(connect):
    phone, _ = connect(lambda cmd, number: [])

    def known() -> bool:
        phone.do("keep busy", chat="c", seconds=0)
        return phone.until("glance")["project"]

    assert wait_until(known)
    phone.do("keep busy", chat="c", seconds=1)
    glance = phone.until("glance")
    assert glance["waited"] < 0.1
    assert glance["project"] is True and glance["computers"] == ["one"]


# -- What the person changes stands until the computer answers -------------


def unanswered(home: Path) -> dict:
    """The changes the phone keeps for the computer."""
    return kept(home, "own.json").get("changes") or {}


def as_shown(phone: Phone, chat: str) -> tuple | None:
    found = phone.shown(chat)
    return None if found.get("gone") else (found["title"], found["pinned"])


CHANGES = [("rename", {"title": "Mine"}, ("Mine", False)), ("pin", {"pinned": True}, ("Chat", True)), ("delete", {}, None),
           ("archive", {}, None)]


@pytest.mark.parametrize(("change", "fields", "after"), CHANGES)
def test_a_change_made_on_a_silent_socket_is_made_once(slow, tmp_path, change, fields, after):
    phone, worker = slow
    worker.reading(False)
    phone.do(change, chat="c", **fields)
    assert as_shown(phone, "c") == after
    assert wait_until(lambda: unanswered(tmp_path))
    phone.do("wake")
    phone.until("reachable", open=False)
    phone.until("reachable", open=True)
    assert wait_until(lambda: worker.made)
    assert wait_until(lambda: not unanswered(tmp_path))
    assert as_shown(phone, "c") == after
    # What the dead socket still held comes as well, and another connection asks for nothing again.
    worker.reading(True)
    worker.drop()
    phone.until("reachable", open=False)
    phone.until("reachable", open=True)
    phone.do("read", chat="far")
    phone.until("read", found=True)
    assert len(worker.made) == 1 and len({cmd["request_id"] for cmd in worker.changes}) == 1
    assert as_shown(phone, "c") == after


def test_a_read_mark_made_on_a_silent_socket_arrives(slow):
    phone, worker = slow
    worker.rows["c"] = {"unread": True}
    worker.push({"type": "session_updated", "data": {"id": "c", "unread": True}})
    assert wait_until(lambda: phone.shown()["unread"])
    worker.reading(False)
    phone.do("mark read", chat="c")
    phone.do("wake")
    phone.until("reachable", open=False)
    assert wait_until(lambda: worker.marked)
    assert worker.marked == [{"action": "mark_sessions_read", "session_ids": ["c"]}]
    assert not phone.shown()["unread"]


def test_changes_made_with_the_computer_off_are_made_by_a_later_run(connect, again, tmp_path):
    phone, server = connect(lambda cmd, number: [])
    assert wait_until(lambda: kept(tmp_path, "lists.json"))
    phone.close()
    server.close()

    phone = again(NOWHERE)
    phone.do("rename", chat="c", title="First")
    phone.do("rename", chat="c", title=" Mine ")
    phone.do("pin", chat="c", pinned=True)
    phone.do("delete", chat="far")
    assert wait_until(lambda: set(unanswered(tmp_path)) == {"c", "far"} and set(unanswered(tmp_path)["c"]) == {"title", "pinned"})
    assert phone.alerts() == []
    phone.close()

    phone = again(NOWHERE)
    assert as_shown(phone, "c") == ("Mine", True) and as_shown(phone, "far") is None
    phone.close()

    worker = Worker(lambda cmd, number: [])
    phone = again(worker.origin)
    try:
        assert wait_until(lambda: len(worker.made) == 3)
        assert [(cmd["action"], cmd["session_id"], cmd.get("title"), cmd.get("pinned")) for cmd in worker.changes] == [
            ("update_session_flags", "c", None, True), ("rename_session", "c", "Mine", None), ("delete_session", "far", None, None)]
        assert wait_until(lambda: not unanswered(tmp_path))
        assert as_shown(phone, "c") == ("Mine", True) and as_shown(phone, "far") is None
    finally:
        worker.close()


@pytest.mark.parametrize("meanwhile", [None, "Theirs"])
def test_a_change_whose_answer_was_lost_does_not_undo_a_later_one(connect, tmp_path, meanwhile):
    """The list tells that it was made. Where somebody else has changed it since, the computer does."""
    phone, server = connect(lambda cmd, number: [])
    server.leaves = True
    phone.do("rename", chat="c", title="Mine")
    phone.until("reachable", open=False)
    if meanwhile:
        server.rows["c"]["title"] = meanwhile
    phone.until("reachable", open=True)
    assert wait_until(lambda: not unanswered(tmp_path))
    assert phone.shown()["title"] == server.rows["c"]["title"] == (meanwhile or "Mine")
    assert len(server.made) == 1 and len(server.changes) == (2 if meanwhile else 1)
    assert phone.alerts() == []


@pytest.mark.parametrize(("code", "reason"), [
    ("forbidden", "one does not allow this phone to do that."), ("not_saved", "one could not save it.")])
@pytest.mark.parametrize(("change", "fields", "said"), [
    ("rename", {"title": "Mine"}, "The chat was not renamed to “Mine”"), ("pin", {"pinned": True}, "“Chat” was not pinned"),
    ("delete", {}, "“Chat” was not deleted"), ("archive", {}, "“Chat” was not archived")])
def test_a_refused_change_is_undone_and_says_why(connect, tmp_path, change, fields, said, code, reason):
    phone, server = connect(lambda cmd, number: [])
    server.refuses = code
    phone.do(change, chat="c", **fields)
    assert phone.until("alert")["text"] == f"{said}: {reason}"
    assert as_shown(phone, "c") == ("Chat", False)
    assert wait_until(lambda: not unanswered(tmp_path))
    assert len(server.changes) == 1


@pytest.mark.parametrize(("change", "fields", "after"), CHANGES)
def test_an_older_computer_that_does_not_answer_a_change_makes_it(connect, tmp_path, change, fields, after):
    """The row it sends to everyone is its answer."""
    phone, server = connect(lambda cmd, number: [])
    server.current = False
    phone.do(change, chat="c", **fields)
    assert wait_until(lambda: server.made)
    assert wait_until(lambda: kept(tmp_path, "own.json") and not unanswered(tmp_path))
    assert as_shown(phone, "c") == after
    server.drop()
    phone.until("reachable", open=False)
    phone.until("reachable", open=True)
    phone.do("read", chat="far")
    phone.until("read", found=True)
    assert len(server.changes) == 1 and as_shown(phone, "c") == after


# -- A chat that cannot be read --------------------------------------------


def messages(phone: Phone, chat: str = "c") -> list[tuple[str, list[str]]]:
    """What Telegram is given of a chat, below its first message."""
    phone.do("messages", chat=chat)
    return [(message["text"], message["buttons"]) for message in phone.until("messages")["messages"]]


def failure(reason: str) -> tuple[str, list[str]]:
    return f"This chat could not be loaded. {reason}", ["Try Again"]


@pytest.mark.parametrize(("code", "reason"), [
    ("session_not_found", "one does not have this chat any more."), ("forbidden", "one does not allow this phone to read it."),
    ("history_unavailable", "one could not read it (history_unavailable)."), ("", "one did not answer.")])
def test_a_chat_that_cannot_be_read_says_why_and_is_read_again(fast, code, reason):
    phone, worker = fast
    worker.unread = code
    phone.do("read", chat="c")
    phone.until("read", found=False)
    assert messages(phone)[-1] == failure(reason)
    phone.do("read again", chat="c")
    assert phone.until("read again")["failure"] == failure(reason)[0]

    worker.unread, worker.turns = None, [turn(1, "hello"), turn(2, "again")]
    phone.do("read again", chat="c")
    assert phone.until("read again")["failure"] == ""
    assert messages(phone) == [("hello", []), ("again", [])]


def test_telegram_is_told_every_turn_of_a_chat_it_was_answered_for_with_a_failure(slow):
    """It does not ask for them: not for the newest, nor for those before."""
    phone, worker = slow
    worker.unread = "history_unavailable"
    phone.do("read", chat="c")
    phone.until("read", found=False)
    pushed(phone)
    worker.unread, worker.newest, worker.turns = None, 2, [turn(number, f"question {number}") for number in range(1, 8)]
    for number, asked in enumerate(worker.turns):
        asked["rows"][0]["timestamp"] = 1_600_000_000.0 + number
    phone.do("read again", chat="c")
    assert phone.until("read again")["failure"] == ""
    told = sorted(pushed(phone)["messages"], key=lambda message: message["id"])
    assert [message["text"] for message in told] == [f"question {number}" for number in range(1, 8)]
    # Told once: from here on they are Telegram's.
    phone.do("read again", chat="c")
    phone.until("read again")
    assert pushed(phone)["messages"] == []


def test_a_chat_without_a_connection_says_so_and_comes_with_the_connection(again, tmp_path):
    worker = Worker(lambda cmd, number: [], turns=[turn(1, "hello")])
    worker.session = 503
    lists(tmp_path, "one", "", "c")
    try:
        phone = again(worker.origin, retry="0.2")
        phone.do("read", chat="c")
        phone.until("read", timeout=2, found=False)
        assert messages(phone)[-1] == failure("one is not connected.")
        worker.session = 204
        assert wait_until(lambda: messages(phone) == [("hello", [])])
    finally:
        worker.close()


def test_a_chat_being_read_when_the_connection_ends_is_read_on_the_next(slow):
    phone, worker = slow
    worker.unread, worker.turns = "", [turn(1, "hello")]
    asked = worker.reads["load_session"]
    phone.do("read", chat="c")
    assert wait_until(lambda: worker.reads["load_session"] == asked + 1)
    worker.unread = None
    worker.drop()
    phone.until("read", timeout=2, found=True)
    assert messages(phone) == [("hello", [])]


# -- The start -------------------------------------------------------------


def test_the_first_answer_is_not_held_up_by_a_computer_that_is_away(client_binary, tmp_path):
    """Neither with lists kept nor, as after pairing with it, without any."""
    for lists_kept in (False, True):
        if lists_kept:
            lists(tmp_path, "one", "", "c")
        phone = Phone(client_binary, NOWHERE, tmp_path)
        try:
            phone.until("ready", timeout=2)
            assert bool(rows(phone)) == lists_kept
        finally:
            phone.close()


def test_the_lists_of_a_computer_that_was_away_at_the_start_come_later(client_binary, tmp_path):
    worker = Worker(lambda cmd, number: [])
    worker.session = 503
    phone = Phone(client_binary, worker.origin, tmp_path, retry="0.1")
    try:
        phone.until("ready", timeout=2)
        assert rows(phone) == []
        worker.session = 204
        assert wait_until(lambda: [chat["id"] for row in rows(phone) for chat in row["chats"]])
    finally:
        phone.close()
        worker.close()


def test_agents_that_could_not_be_read_are_asked_for_again(again):
    worker = Worker(lambda cmd, number: [])
    try:
        again(worker.origin, retry="0.05")
        assert wait_until(lambda: worker.requests["/api/agents"] >= 3)
        assert worker.requests["/ws"] == 1
    finally:
        worker.close()


def test_no_file_is_decoded_twice_at_the_start(connect, again, tmp_path):
    phone, server = connect(lambda cmd, number: [], turns=[turn(1, "hello")])
    phone.do("pin", chat="c", pinned=True)
    assert wait_until(lambda: kept(tmp_path, "lists.json") and kept(tmp_path, "own.json"))
    numbers = support(tmp_path) / "telegram-identity.json"
    assert wait_until(numbers.exists)
    phone.close()
    server.close()

    phone = again(NOWHERE)
    phone.do("decoded")
    decoded = [(item["type"], item["bytes"]) for item in phone.until("decoded")["all"]]
    assert len(decoded) == len(set(decoded))
    assert [size for name, size in decoded if "TelegramIdentity" in name] == [numbers.stat().st_size]


# -- What is read of a text -----------------------------------------------


@pytest.mark.parametrize(("text", "finished"), [
    ("One line", ""),
    ("One.\n\n", ""),
    ("One.\n\nTwo", "One.\n\n"),
    ("One.\n\nTwo.\n\nThr", "One.\n\nTwo.\n\n"),
    ("One.\n\n```\na\n\nb", "One.\n\n"),
    ("```\na\n\nb\n```\n\nTwo", "```\na\n\nb\n```\n\n"),
    ("````\n```\n\nb\n```\n\nc", ""),
    ("- a\n\n- b\n\n  more\n\nEnd", "- a\n\n- b\n\n  more\n\n"),
    ("1. a\n\n2", ""),
    ("Ü 👩‍👩‍👧\n\nß", "Ü 👩‍👩‍👧\n\n"),
])
def test_offline_the_beginning_of_a_text_that_does_not_change_any_more(offline, text, finished):
    phone = offline()
    phone.do("finished", text=text)
    assert phone.until("finished")["text"] == finished


@pytest.mark.parametrize(("markdown", "text", "quotes"), [
    ("a > b", "a > b", []),
    ("> one\n> two\n\nYes", "one\ntwo\nYes", ["one\ntwo"]),
    ("Before\n\n> 👍 one\n>\n> two\n\nAfter", "Before\n\n👍 one\n\ntwo\nAfter", ["👍 one\n\ntwo"]),
    ("> one\n\nA\n\n> two", "one\nA\n\ntwo", ["one", "two"]),
])
def test_offline_quotes_are_read_and_written_as_markdown(offline, markdown, text, quotes):
    phone = offline()
    phone.do("quotes", text=markdown)
    found = phone.until("quotes")
    assert (found["text"], found["quotes"], found["again"]) == (text, quotes, markdown)


# What the message box holds, and what the computer gets of it.

PASTED = """# Plan

- one
- two `code`

| a | b |
| - | - |
| 1 | **2** |

```py
x = 1  # not_a_heading
```
> quoted https://example.com
"""


@pytest.mark.parametrize("text", [PASTED, "x = a*b*c; y = `z`", "word " * 2000 + "end", "  spaces and\ttabs kept"])
def test_what_is_typed_or_pasted_arrives_character_for_character(connect, text):
    phone, server = connect(lambda cmd, number: [ack(cmd)])
    # Telegram marks an address and a command by itself.
    phone.do("write", chat="c", text=text, entities=[["url", 0, 5], ["command", 2, 6]], **{"as": "m"})
    phone.until("written", error="")
    assert [cmd["text"] for cmd in server.chats] == [text]


@pytest.mark.parametrize(("text", "entities", "sent"), [
    ("one two three", [["bold", 4, 3]], "one **two** three"),
    ("one two three", [["italic", 0, 13], ["bold", 4, 3]], "*one **two** three*"),
    ("one two", [["bold", 3, 4]], "one **two**"),
    ("one\ntwo", [["bold", 0, 7]], "**one**\n**two**"),
    ("a b c", [["strike", 0, 1], ["code", 2, 1], ["link", 4, 1, "https://e.com/x"]], "~~a~~ `b` [c](https://e.com/x)"),
    ("a", [["link", 0, 1, "https://e.com/x (1)"]], "[a](<https://e.com/x (1)>)"),
    ("a`b", [["code", 0, 3]], "``a`b``"),
    ("x", [["code", 0, 1], ["bold", 0, 1]], "**`x`**"),
    ("see x = 1\ny = 2 there", [["pre", 4, 11, "py"]], "see \n```py\nx = 1\ny = 2\n```\n there"),
    ("run\nls\n", [["pre", 4, 3, ""], ["bold", 4, 2]], "run\n```\nls\n```\n"),
    ("they said\nno\nand I", [["quote", 0, 12]], "> they said\n> no\n\nand I"),
    ("said\nx", [["quote", 0, 6], ["pre", 5, 1, "c"]], "> said\n> ```c\n> x\n> ```"),
    # Telegram counts in UTF-16 units.
    ("\U0001f600 \u7c97\u4f53 x", [["bold", 3, 2], ["code", 6, 1]], "\U0001f600 **\u7c97\u4f53** `x`"),
    ("abcdef", [["bold", 0, 4], ["italic", 2, 4]], "**ab*cd***ef"),
])
def test_a_format_that_was_chosen_arrives_as_markdown(connect, text, entities, sent):
    phone, server = connect(lambda cmd, number: [ack(cmd)])
    phone.do("write", chat="c", text=text, entities=entities, **{"as": "m"})
    phone.until("written", error="")
    assert [cmd["text"] for cmd in server.chats] == [sent]


def test_the_caption_of_a_file_arrives_as_markdown(connect):
    phone, server = connect(lambda cmd, number: [ack(cmd)])
    phone.do("write", chat="c", text="run ls", entities=[["code", 4, 2]], files=[{"name": "a.txt", "content": "a"}], **{"as": "m"})
    assert wait_until(lambda: server.chats)
    assert server.chats[0]["text"] == "run `ls`" and len(server.chats[0]["attachments"]) == 1


@pytest.mark.parametrize(("call", "reason"), [
    ({"text": "later", "at": 2_000_000_000}, "at a set time"),
    ({"text": "later", "at": 2_000_000_000, "files": [{"name": "a", "content": "a"}]}, "at a set time"),
    ({"text": "", "rich": "a table"}, "text and files only"),
    ({"text": "", "files": [{"name": f"{n}", "bytes": 25 << 20} for n in range(3)]}, "64 MB together"),
])
def test_what_cannot_be_sent_is_refused_with_a_reason(connect, call, reason):
    phone, server = connect(lambda cmd, number: [ack(cmd)])
    phone.do("write", chat="c", **call, **{"as": "m"})
    phone.until("written", error="MESSAGE_NOT_TAKEN")
    assert reason in phone.until("alert", popup=True)["text"]
    assert server.chats == [] and texts(phone.shown()) == []


def test_a_file_above_the_limit_is_said_once(connect):
    phone, _ = connect(lambda cmd, number: [])
    phone.do("upload", parts=[16 << 20, 16 << 20, 1, 1])
    assert phone.until("uploaded")["kept"] == [True, True, False, False]
    assert phone.alerts() == ["exceeded"]


def test_an_answer_to_a_message_quotes_it(connect):
    server_turn = {"id": "t1", "rows": [
        {"id": "u1", "role": "user", "content": "first", "timestamp": 5.0},
        {"id": "a1", "role": "assistant", "content": "One.\nTwo.", "timestamp": 6.0}]}
    phone, server = connect(lambda cmd, number: [ack(cmd)], turns=[server_turn])
    phone.do("shown messages", chat="c")
    reply = next(item for item in phone.until("shown messages")["messages"] if item["text"].startswith("One."))
    phone.do("write", chat="c", text="why?", answers=reply["id"], **{"as": "m"})
    phone.until("written", error="")
    assert server.chats[0]["text"] == "> One.\n> Two.\n\nwhy?"


@pytest.mark.parametrize(("quote", "sent"), [("Two.", "> Two.\n\nwhy?"), ("x" * 1100, "> " + "x" * 1024 + "\u2026\n\nwhy?")])
def test_an_answer_to_a_part_of_a_message_quotes_that_part(connect, quote, sent):
    phone, server = connect(lambda cmd, number: [ack(cmd)], turns=[turn(1, "first")])
    phone.do("shown messages", chat="c")
    number = phone.until("shown messages")["messages"][-1]["id"]
    phone.do("write", chat="c", text="why?", answers=number, quote=quote, **{"as": "m"})
    phone.until("written", error="")
    assert server.chats[0]["text"] == sent


def test_an_answer_in_another_chat_quotes_the_message(connect):
    """Telegram's Reply in Another Chat. A project it is answered from is named with it."""
    phone, server = connect(lambda cmd, number: [ack(cmd)], turns=[turn(1, "first")])
    server.push({"type": "session_updated", "data": {"id": "n", "title": "Other", "created_at": 3.0, "updated_at": 4.0}})
    assert wait_until(lambda: "gone" not in phone.shown("n"))
    phone.do("shown messages", chat="c")
    number = phone.until("shown messages")["messages"][-1]["id"]
    phone.do("write", chat="n", text="why?", answers=number, quote="Two.", **{"as": "m"})
    phone.until("written", **{"as": "m"}, error="")
    phone.do("write", chat="n", text="and?", answers=number, quote="Two.", **{"from": 1001, "as": "n"})
    phone.until("written", **{"as": "n"}, error="")
    assert [(sent["session_id"], sent["text"]) for sent in server.chats] == [("n", "> Two.\n\nwhy?"), ("n", "> Two.\n\nand?")]


def test_a_command_opens_its_screen_and_does_not_name_the_chat_it_begins(connect):
    phone, server = connect(lambda cmd, number: [ack(cmd)])
    phone.do("write", text="/settings", **{"as": "m"})
    opened = phone.until("opened", screen="settings")
    assert opened["title"] == "New chat"
    phone.do("write", chat=opened["chat"], text="Hello", **{"as": "n"})
    phone.until("written", **{"as": "n"}, error="")
    assert [cmd["text"] for cmd in server.chats] == ["Hello"]
    phone.do("begin topic", title="/files@agent_bot")
    assert "New chat" in phone.until("topic")["titles"]


def test_a_choice_without_an_answer_goes_back_and_is_not_sent_later(connect):
    """This Worker never answers it."""
    phone, _ = connect(lambda cmd, number: [], speed=10)
    phone.do("set", chat="c", kind="permission", value="plan")
    assert phone.until("settings", pending=True)["permission"] == "plan"
    # Chosen again before the answer, the last choice is what is sent next.
    phone.do("set", chat="c", kind="unattended", value=True)
    assert phone.until("settings", after="permission", pending=True)["permission"] == ""
    assert phone.until("settings", after="unattended", pending=False)["unattended"] is False
    assert len([text for text in phone.alerts() if "did not confirm" in text]) == 2


def model(provider: str, name: str, *levels: str) -> dict:
    return {"provider": provider, "provider_label": provider.title(), "id": name, "name": name.upper(), "thinking_levels": list(levels)}


def test_the_models_are_auto_and_the_enabled_ones(connect):
    phone, server = connect(lambda cmd, number: [], speed=10)
    server.models = [model("used", "a", "off", "high", "low"), model("other", "b")]
    phone.do("models", chat="c")
    found = phone.until("models", complete=True)
    assert found["models"] == ["auto:auto", "used:a", "other:b"]
    assert found["efforts"] == {"auto:auto": ["low", "medium", "high"], "used:a": ["low", "high"], "other:b": []}
    assert not any(path.startswith("/api/providers") for path in server.requests)


def test_no_model_is_offered_while_none_is_enabled(connect):
    phone, _ = connect(lambda cmd, number: [], speed=10)
    phone.do("models", chat="c")
    assert phone.until("models", complete=True)["models"] == []


@pytest.mark.parametrize(("harness", "models"), [
    ("codex", ["codex:m", "codex:openprogram:used/a"]),
    ("cursor", ["cursor:m"]),
])
def test_the_models_of_a_chat_in_an_outside_agent_come_from_that_agent_alone(connect, harness, models):
    """Codex runs the enabled ones itself, through the gateway."""
    phone, server = connect(lambda cmd, number: [], speed=10)
    server.models = [model("used", "a")]
    server.push({"type": "session_updated", "data": {"id": "c", "harness": harness, "title": "Outside"}})
    assert wait_until(lambda: phone.shown("c")["title"] == "Outside")
    phone.do("models", chat="c")
    assert phone.until("models", complete=True)["models"] == models
    assert server.harnesses == [harness]


@pytest.mark.parametrize(("harness", "current", "shown", "names"), [
    ("", "", "", ["Bypass permissions", "Auto", "Manual", "Plan"]),
    ("", "ask", "Manual", ["Bypass permissions", "Auto", "Manual", "Plan"]),
    ("", "acceptEdits", "Accept edits", ["Bypass permissions", "Auto", "Manual", "Plan", "Accept edits"]),
    ("codex", "plan", "Read only", ["Full access", "Auto", "Ask for approval", "Read only"]),
    ("claude-code", "ask", "Ask", ["Bypass permissions", "Auto", "Accept edits", "Ask", "Plan"]),
    ("grok", "auto", "Ask", ["Full access", "Ask"]),
    ("antigravity", "ask", "As set in Antigravity", ["As set in Antigravity", "Plan"]),
])
def test_the_permission_modes_are_those_of_the_web_composer(connect, harness, current, shown, names):
    phone, _ = connect(lambda cmd, number: [])
    phone.do("permission modes", harness=harness, current=current)
    said = phone.until("permission modes")
    assert (said["shown"], said["names"]) == (shown, names)


def test_the_composer_says_which_worktree_the_branch_runs_in(connect):
    def worktree(name: str, branch: str | None, **more) -> dict:
        return {"id": name, "worktree_path": f"/w/{name}", "branch_name": f"op/{name}", "source_repo": "/repo", "status": "active",
                "parent_session": "c", "parent_branch": branch, "parent_job": None, "created_at": 1.0, **more}

    def shown() -> list[str]:
        phone.do("worktree", chat="c")
        return phone.until("worktree")["worktree"]

    phone, server = connect(lambda cmd, number: [], branch="A")
    phone.do("open", chat="c")
    assert shown() == []  # its folder is in no repository

    server.source_repo = "/repo"
    changed = {"type": "worktree_status", "data": {"worktree_id": "x", "status": "active", "parent_session": "c"}}
    server.push(changed)
    assert wait_until(lambda: shown() == ["", "", "", "/repo"])

    server.worktrees = [worktree("old", "A", status="merged", created_at=9.0), worktree("other", "B"),
                        worktree("agent", "A", parent_job="j", created_at=8.0), worktree("mine", "A"), worktree("whole", None)]
    server.push(changed)
    assert wait_until(lambda: shown() == ["mine", "/w/mine", "op/mine", "/repo"])


@pytest.mark.parametrize("answer_to_retry", ["request_admitted", "branch_config_conflict"])
@pytest.mark.parametrize("interruption", ["disconnect", "request_pending", "run_active"])
def test_ios_send_branch_guard_on_first_attempt_and_replay(connect, answer_to_retry, interruption):
    def answer(cmd, number):
        if number == 1:
            worker.branch = "B"
            if interruption == "disconnect":
                return [CLOSE]
            if interruption == "run_active":
                return [refusal(cmd, interruption), {"type": "running_task_clear", "data": {"session_id": "c"}}]
            pending = refusal(cmd, interruption)
            pending["data"]["retry_after_ms"] = 20
            return [pending]
        return [refusal(cmd, answer_to_retry)]

    phone, worker = connect(answer, branch="A")
    phone.do("send", chat="c", text="only A", **{"as": "m"})
    phone.until("sent", taken=answer_to_retry == "request_admitted")
    first, again = worker.chats
    assert first["expected_branch_id"] == "A" and "branch_id" not in first
    assert repeats(again, first)
    if answer_to_retry == "request_admitted":
        assert phone.alerts() == []
    else:
        assert "branch" in phone.until("alert")["text"]


@pytest.mark.parametrize("chat,branch,capabilities", [("far", "A", ("repeat_send",)), ("c", "A", ()),
                                                      ("c", None, ("repeat_send",)), ("c", "", ("repeat_send",))])
def test_ios_send_branch_guard_omitted_if_unsupported(connect, chat, branch, capabilities):
    phone, worker = connect(lambda cmd, _: [ack(cmd)], chat=chat, branch=branch, capabilities=capabilities)
    phone.do("send", chat=chat, text="legacy", **{"as": "m"})
    phone.until("sent", taken=True)
    [first] = worker.chats
    assert "expected_branch_id" not in first and "branch_id" not in first


def test_ios_send_branch_guard_at_enqueue_and_manual_retry(connect):
    phone, worker = connect(lambda cmd, n: [] if n == 1 else [refusal(cmd, "branch_config_conflict")], branch="A")
    phone.do("send", chat="c", text="first", random=11, **{"as": "first"})
    phone.do("send", chat="c", text="queued", random=12, **{"as": "queued"})
    assert phone.shown()["waiting"] == 1
    assert wait_until(lambda: worker.chats)
    worker.branch = "B"
    worker.push(ack(worker.chats[0]))
    worker.push({"type": "running_task_clear", "data": {"session_id": "c"}})
    phone.until("sent", **{"as": "first"}, taken=True)
    phone.until("sent", **{"as": "queued"}, taken=False)
    assert wait_until(lambda: phone.shown()["branch"] == "B")
    phone.do("send", chat="c", text="queued", random=12, **{"as": "retry"})
    phone.until("sent", **{"as": "retry"}, taken=False)
    first, queued, again = worker.chats
    assert first["expected_branch_id"] == queued["expected_branch_id"] == "A"
    assert repeats(again, queued)


@pytest.mark.parametrize("initial", ["A", None])
def test_ios_send_branch_guard_survives_app_restart(connect, client_binary, tmp_path, initial):
    phone, worker = connect(lambda cmd, n: [] if n == 1 else [refusal(cmd, "request_admitted")], branch=initial)
    phone.do("send", chat="c", text="on first branch", random=-9, **{"as": "m"})
    assert wait_until(lambda: worker.chats)
    phone.close()
    worker.branch = "B"
    restarted = Phone(client_binary, worker.origin, tmp_path)
    try:
        restarted.until("ready")
        restarted.do("read", chat="c")
        restarted.until("read", found=True)
        assert wait_until(lambda: restarted.shown()["branch"] == "B")
        restarted.do("send", chat="c", text="on first branch", random=-9, **{"as": "m"})
        restarted.until("sent", taken=True)
        first, again = worker.chats
        assert first.get("expected_branch_id") == initial
        assert repeats(again, first)
        assert not kept(tmp_path, "own.json").get("sendTargets")
    finally:
        restarted.close()


def test_ios_send_branch_guard_uncertain_delivery_is_not_a_refusal(connect):
    phone, _ = connect(lambda cmd, _: [failed(cmd, "handler_error")],
                            branch="A", capabilities=(), language="zh-Hans")
    phone.do("send", chat="c", text="hello", **{"as": "m"})
    phone.until("sent", taken=False)
    assert phone.until("alert")["text"] == "电脑可能已经收到这条消息，但尚未确认。请先核对会话再重发。"


def test_ios_send_branch_guard_restores_a_queued_message_before_its_first_attempt(connect, again, tmp_path):
    phone, worker = connect(lambda cmd, n: [] if n == 1 else [ack(cmd)], branch="A")
    phone.do("send", chat="c", text="first", **{"as": "first"})
    phone.do("send", chat="c", text="private draft", random=12, **{"as": "queued"})
    assert phone.shown()["waiting"] == 1 and wait_until(lambda: worker.chats)
    phone.close()
    assert "private draft" not in json.dumps(kept(tmp_path, "own.json"))
    worker.branch = "B"
    phone = again(worker.origin)
    phone.do("read", chat="c")
    phone.until("read", found=True)
    assert wait_until(lambda: phone.shown()["branch"] == "B")
    phone.do("send", chat="c", text="private draft", random=12, **{"as": "queued"})
    phone.until("sent", taken=True)
    assert [cmd["expected_branch_id"] for cmd in worker.chats] == ["A", "A"]
    assert not kept(tmp_path, "own.json").get("sendTargets")


@pytest.mark.parametrize("mode", ["default", "custom", "manual", "legacy"])
def test_offline_new_chat_first_replay(client_binary, tmp_path, two_branches, monkeypatch, mode):  # noqa: F811
    """The computer listed the chat, but Telegram never received the first ack."""
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    directory = support(tmp_path) / "computers" / "one"
    directory.mkdir(parents=True)

    def listed(ids):
        (directory / "lists.json").write_text(json.dumps({
            "projects": [{"id": "default", "name": "Project", "is_default": True, "session_ids": ids}],
            "sessions": [{"id": sid, "title": "Chat", "created_at": 1.0, "updated_at": 2.0} for sid in ids],
            "agents": [],
        }))

    def restart():
        return contextlib.closing(Phone(client_binary, ["--offline", "repeat_send"], tmp_path))

    def submit(command):
        ws = _WebSocket()
        asyncio.run(handle_chat(ws, dict(command)))
        return ws.frames

    custom = mode != "default"
    listed([])
    with restart() as phone:
        phone.do("create", random=0 if mode == "manual" else 72)
        sid = phone.until("created")["chat"]
        if custom:
            for kind, value in [("agent", "main"), ("effort", "high"), ("web", False)]:
                phone.do("set", chat=sid, kind=kind, value=value)
                phone.until("settings", after=kind)
        phone.do("send", chat=sid, text="on A", random=72, **{"as": "first"})
        first, = outgoing(phone)
        assert first["project_id"] == "default" and "expected_branch_id" not in first
        if custom:
            assert first["agent_id"] == "main" and first["thinking_effort"] == "high" and not first["web_search"]
        else:
            assert "agent_id" not in first and "thinking_effort" not in first

    own = kept(tmp_path, "own.json")
    assert "on A" not in json.dumps(own["sendTargets"])
    if mode == "legacy":
        # An earlier client kept only the draft and its first message number.
        del own["sendTargets"]
        (directory / "own.json").write_text(json.dumps(own))

    h = two_branches
    if custom:
        from openprogram.runtime.agent_registry import manager

        monkeypatch.setattr(manager, "_state_root", lambda: tmp_path)
        manager.create("main", name="Default", make_default=True)
        manager.update("main", {"model": {"provider": "branch-slots-provider", "id": "branch-slots-model"}})
    h.provider.gate("on A").set()
    monkeypatch.setattr(h.server, "_get_or_create_session", lambda *a, **kw: {"id": sid})
    frames = submit(first)
    ack_data = next((f["data"] for f in frames if f["type"] == "chat_ack"), None)
    assert ack_data, frames
    assert wait_until(lambda: not h.server._is_run_active(sid))
    listed([sid])
    with restart() as phone:
        assert not phone.shown(sid)["local"]
        phone.do("readBranch", chat=sid, branch=ack_data["admitted_branch_id"])
        phone.do("send", chat=sid, text="on A", random=72, **{"as": "retry"})
        retry, = outgoing(phone)
        result = next(f for f in submit(retry) if f["type"] == "chat_response")
        assert result["data"]["code"] == "request_admitted"
        assert result["data"]["execution_id"] == ack_data["execution_id"]
        assert repeats(retry, first)
        phone.do("frame", frame=result)
        phone.until("sent", taken=True)
        assert not phone.alerts()
    own = kept(tmp_path, "own.json")
    assert not own.get("sendTargets") and not own["begun"]
    with restart() as phone:
        phone.do("readBranch", chat=sid, branch="B")
        phone.do("send", chat=sid, text="on B", random=73, **{"as": "next"})
        later, = outgoing(phone)
        assert later["expected_branch_id"] == "B"
        assert not {"project_id", "agent_id", "thinking_effort", "web_search"} & later.keys()


def _permissions(phone, computer="one"):
    phone.do("permission frames", on=computer)
    return phone.until("permission frames")["frames"]


def _permission(phone, branch, mode, version=1, computer="one", **more):
    phone.do("frame", on=computer, frame={"type": "permission_changed", "data": {
        "session_id": "c", "branch_id": branch, "mode": mode, "version": version, **more}})


def _shown_permission(phone, computer="one"):
    phone.do("settings", chat="c", on=computer)
    return phone.until("settings", after="")["permission"]


def test_offline_permission_on_the_shown_branch(offline, tmp_path):
    lists(tmp_path, "one", "git:host/a/b", "c")
    lists(tmp_path, "two", "git:host/a/b", "c")
    phone = offline("repeat_send")
    phone.do("add", id="two")
    for computer in ("one", "two"):
        phone.do("offline connection", open=True, on=computer)
        phone.do("readBranch", chat="c", branch="A", on=computer)
    _permission(phone, "A", "ask")
    _permission(phone, "A", "plan", computer="two")
    _permission(phone, "B", "plan", active_branch_id="A")
    assert _shown_permission(phone) == "ask"
    assert _shown_permission(phone, "two") == "plan"
    phone.do("set", chat="c", kind="permission", value="auto", on="one")
    [write] = _permissions(phone)
    assert (write["branch_id"], write["expected_version"], write["mode"]) == ("A", 1, "auto")
    assert not _permissions(phone, "two")
    _permission(phone, "A", "ask", 2, request_id=write["request_id"], active_branch_id="B",
                error="permission_version_conflict")
    retry = _permissions(phone)[-1]
    assert (retry["branch_id"], retry["expected_version"]) == ("A", 2)
    _permission(phone, "A", "auto", 3, request_id=retry["request_id"], active_branch_id="B")
    _permission(phone, "A", "ask", 1)
    assert _shown_permission(phone) == "auto"
    assert _shown_permission(phone, "two") == "plan"


def test_offline_permission_change_cannot_move_to_another_branch(offline):
    phone = offline("repeat_send")
    phone.do("offline connection", open=True)
    phone.do("readBranch", chat="c", branch="A")
    _permission(phone, "A", "ask")
    phone.do("set", chat="c", kind="permission", value="auto")
    [first] = _permissions(phone)
    phone.do("set", chat="c", kind="permission", value="plan")
    phone.do("readBranch", chat="c", branch="B")
    _permission(phone, "B", "ask")
    _permission(phone, "A", "auto", 2, request_id=first["request_id"])
    assert _shown_permission(phone) == "ask"
    assert all(w["mode"] != "plan" for w in _permissions(phone))
    phone.do("set", chat="c", kind="permission", value="auto")
    last = _permissions(phone)[-1]
    assert last["branch_id"] == "B"
    phone.do("offline connection", open=False)
    _permission(phone, "B", "auto", 2, request_id=last["request_id"])
    assert _shown_permission(phone) == "ask"
    assert not _permissions(phone)


def test_offline_permission_without_a_branch_identity_only_asks(offline):
    phone = offline("repeat_send")
    phone.do("offline connection", open=True)
    phone.do("readBranch", chat="c", branch="A")
    phone.do("set", chat="c", kind="permission", value="auto")
    [read] = _permissions(phone)
    assert "mode" not in read and read["branch_id"] == "A"
    phone.do("frame", frame={"type": "permission_changed", "data": {
        "session_id": "c", "mode": "ask", "version": 1, "request_id": read["request_id"]}})
    assert _shown_permission(phone) == ""
    assert all("mode" not in cmd for cmd in _permissions(phone))
    assert phone.alerts()


def test_offline_permission_worker_changes_only_the_shown_branch(offline, tmp_path, two_branches):  # noqa: F811
    """The actual phone frames reach the permission handler with no remapping."""
    from openprogram.interfaces.server.websocket_actions.permissions import handle_set_permission
    from tests.component.webui.chat.test_branch_run_slots import _switch, _WebSocket as PermissionSocket

    h = two_branches
    sid = h.session_id

    def ask(**cmd):
        ws = PermissionSocket()
        asyncio.run(handle_set_permission(ws, {"session_id": sid, "action": "set_permission", **cmd}))
        return ws.frames[0]

    lists(tmp_path, "one", None, sid)
    phone = offline("repeat_send")
    phone.do("offline connection", open=True)
    phone.do("readBranch", chat=sid, branch=h.branch_a)
    ask(branch_id=h.branch_a, expected_version=0, mode="ask")
    ask(branch_id=h.branch_b, expected_version=0, mode="plan")
    _switch(h, "r2")
    phone.do("set", chat=sid, kind="permission", value="auto")
    [read] = _permissions(phone)
    assert read["branch_id"] == h.branch_a and "mode" not in read
    phone.do("frame", frame=ask(**read))
    write = _permissions(phone)[-1]
    assert (write["session_id"], write["branch_id"], write["expected_version"]) == (sid, h.branch_a, 1)
    phone.do("frame", frame=ask(**write))
    assert phone.until("settings", after="permission", pending=False)["permission"] == "auto"
    a, b = [ask(branch_id=branch)["data"] for branch in (h.branch_a, h.branch_b)]
    assert (a["mode"], a["version"], a["active_branch_id"]) == ("auto", 2, h.branch_b)
    assert (b["mode"], b["version"]) == ("plan", 1)


def test_offline_permission_unknown_branch_does_not_follow_the_desktop(offline):
    phone = offline("repeat_send")
    phone.do("offline connection", open=True)
    phone.do("set", chat="c", kind="permission", value="auto")
    [read] = _permissions(phone)
    assert "mode" not in read
    _permission(phone, "B", "plan", request_id=read["request_id"], active_branch_id="B")
    assert _shown_permission(phone) == ""
    assert all("mode" not in cmd for cmd in _permissions(phone))
    assert phone.alerts()


def test_offline_permission_conflict_on_another_branch_does_not_retry(offline):
    phone = offline("repeat_send")
    phone.do("offline connection", open=True)
    phone.do("readBranch", chat="c", branch="A")
    _permission(phone, "A", "ask")
    phone.do("set", chat="c", kind="permission", value="auto")
    [first] = _permissions(phone)
    _permission(phone, "B", "plan", 2, request_id=first["request_id"], error="permission_version_conflict")
    assert _shown_permission(phone) == "ask"
    assert _permissions(phone) == [first]
    assert phone.alerts()


def test_offline_permission_second_conflict_keeps_latest_snapshot_without_retry(offline):
    phone = offline("repeat_send")
    phone.do("offline connection", open=True)
    phone.do("readBranch", chat="c", branch="A")
    _permission(phone, "A", "ask")
    phone.do("set", chat="c", kind="permission", value="auto")
    [first] = _permissions(phone)
    _permission(phone, "A", "plan", 2, request_id=first["request_id"], error="permission_version_conflict")
    _, retry = _permissions(phone)
    assert (retry["branch_id"], retry["expected_version"]) == ("A", 2)
    _permission(phone, "A", "ask", 3, request_id=retry["request_id"], error="permission_version_conflict")
    assert _permissions(phone) == [first, retry]
    assert _shown_permission(phone) == "ask"
    assert "latest mode" in phone.alerts()[-1]
    _permission(phone, "A", "plan", 2)
    assert _shown_permission(phone) == "ask"
    phone.do("set", chat="c", kind="permission", value="auto")
    _, _, manual = _permissions(phone)
    assert (manual["branch_id"], manual["expected_version"], manual["mode"]) == ("A", 3, "auto")


def test_ios_voice_note_sends_explicit_audio_metadata_and_receives_live_transcription(connect):
    """Voice notes upload with explicit audio/voice/duration metadata and push Telegram transcription updates."""
    audio_path = "/tmp/c/files/voice_001.m4a"
    pending_att = {
        "attachmentId": "att_ios_1",
        "sha256": "abc123",
        "path": audio_path,
        "filename": "voice_001.m4a",
        "mimeType": "audio/mp4",
        "sizeBytes": 12,
        "durationMs": 8000,
        "kind": "voice",
        "origin": "ios_voice_note",
        "trustLevel": "user_voice_note",
        "transcription": {
            "status": "transcribing",
            "text": "",
            "language": "auto",
            "engine": "",
            "model": "",
            "updatedAt": 100.0,
        },
    }
    completed_att = {
        **pending_att,
        "transcription": {
            "status": "completed",
            "text": "Please check the build",
            "language": "en",
            "engine": "local",
            "model": "large-v3-turbo-q5_0",
            "updatedAt": 105.0,
        },
    }

    def answer(cmd, _number):
        stored = f'[attachment: voice_001.m4a (m4a, 1 KB) @json "{audio_path}"]\n\n(see attachment)'
        return [
            {
                "type": "chat_ack",
                "data": {
                    "session_id": cmd["session_id"],
                    "msg_id": "m_voice_1",
                    "client_request_id": cmd["client_request_id"],
                    "text": stored,
                    "audioAttachments": [pending_att],
                },
            },
            {
                "type": "chat_response",
                "data": {
                    "type": "audio_transcription_updated",
                    "session_id": cmd["session_id"],
                    "msg_id": "m_voice_1",
                    "attachment_id": "att_ios_1",
                    "attachment": completed_att,
                },
            },
        ]

    phone, worker = connect(answer)
    phone.do("read", chat="c")
    assert phone.until("read")["found"] is True

    phone.do(
        "send",
        chat="c",
        text="",
        **{"as": "voice"},
        files=[{
            "name": "voice_001.m4a",
            "content": "fake-m4a-data",
            "media_type": "audio/mp4",
            "seconds": 8,
            "voice": True,
        }],
    )
    assert phone.until("sent", **{"as": "voice"})["taken"] is True

    chat_cmd = worker.chats[0]
    check_frame(chat_cmd)
    assert chat_cmd.get("client") == {"name": "ios"}
    assert len(chat_cmd["attachments"]) == 1
    att = chat_cmd["attachments"][0]
    assert att["type"] == "audio"
    assert att["voice"] is True
    assert att["duration_ms"] == 8000
    assert att["media_type"] == "audio/mp4"

    # Wait for the live completed updateTranscribedAudio push
    final_tx = phone.until("transcribed", pending=False)
    assert final_tx["text"] == "Please check the build"
    assert final_tx["transcription_id"] > 0


def test_ios_voice_cloud_policy_syncs_local_only_dictation_flag(offline):
    """voice_policy_changed frames keep UserDefaults openprogram.voice.localOnly in sync."""
    phone = offline("repeat_send")
    phone.do("offline connection", open=True)
    phone.do("frame", frame={"type": "voice_policy_changed", "data": {"cloud_policy": "local_only"}})
    phone.do("voice local only")
    assert phone.until("voice local only")["localOnly"] is True

    phone.do("frame", frame={"type": "voice_policy_changed", "data": {"cloud_policy": "ask_before_cloud"}})
    phone.do("voice local only")
    assert phone.until("voice local only")["localOnly"] is False

    # Multi-computer persistence: computer "one" is local_only; adding/updating "two" to ask_before_cloud
    # must NOT clear localOnly while "one" remains local_only.
    phone.do("frame", frame={"type": "voice_policy_changed", "data": {"cloud_policy": "local_only"}})
    phone.do("add", id="two")
    phone.do("frame", on="two", frame={"type": "voice_policy_changed", "data": {"cloud_policy": "ask_before_cloud"}})
    phone.do("voice local only")
    assert phone.until("voice local only")["localOnly"] is True

    # Reset back to ask_before_cloud for clean state.
    phone.do("frame", on="one", frame={"type": "voice_policy_changed", "data": {"cloud_policy": "ask_before_cloud"}})
    phone.do("voice local only")
    assert phone.until("voice local only")["localOnly"] is False


def test_ios_messages_transcribe_audio_rpc_and_isolation(again):
    """messages.transcribeAudio handles pending/retry/cache over HTTP POST, and updates stay isolated and monotonic."""
    shared_path = "/tmp/c/files/same.m4a"
    att1_failed = {
        "attachmentId": "att_1",
        "sha256": "deadbeef",
        "path": shared_path,
        "filename": "voice_a.m4a",
        "mimeType": "audio/mp4",
        "sizeBytes": 16,
        "durationMs": 5000,
        "kind": "voice",
        "origin": "ios_voice_note",
        "trustLevel": "user_voice_note",
        "transcription": {
            "status": "failed",
            "text": "",
            "errorCode": "local",
            "errorMessage": "Retry me",
            "updatedAt": 100.0,
        },
    }
    att2_running = {
        **att1_failed,
        "attachmentId": "att_2",
        "filename": "voice_b.m4a",
        "transcription": {
            "status": "transcribing",
            "text": "",
            "updatedAt": 100.0,
        },
    }
    att1_done = {
        **att1_failed,
        "transcription": {
            "status": "completed",
            "text": "First message transcript",
            "language": "en",
            "engine": "local",
            "updatedAt": 120.0,
        },
    }
    att2_done = {
        **att2_running,
        "transcription": {
            "status": "completed",
            "text": "Second message transcript",
            "language": "en",
            "engine": "local",
            "updatedAt": 130.0,
        },
    }
    turns = [
        {
            "id": "m1",
            "rows": [{
                "id": "m1",
                "role": "user",
                "rowKind": "user",
                "content": f'[attachment: voice_a.m4a (m4a, 1 KB) @json "{shared_path}"]\n\n(see attachment)',
                "timestamp": 1000.0,
                "audioAttachments": [att1_failed],
            }],
        },
        {
            "id": "m2",
            "rows": [{
                "id": "m2",
                "role": "user",
                "rowKind": "user",
                "content": f'[attachment: voice_b.m4a (m4a, 1 KB) @json "{shared_path}"]\n\n(see attachment)',
                "timestamp": 1010.0,
                "audioAttachments": [att2_running],
            }],
        },
        {
            "id": "m3",
            "rows": [{
                "id": "m3",
                "role": "user",
                "rowKind": "user",
                "content": '[attachment: bad.m4a (m4a, 1 KB) @json "/tmp/c/files/bad.m4a"]\n\n(see attachment)',
                "timestamp": 1020.0,
                "audioAttachments": [{
                    **att1_failed,
                    "attachmentId": "../escape",
                    "path": "/tmp/c/files/bad.m4a",
                    "filename": "bad.m4a",
                }],
            }],
        },
    ]

    worker = Worker(lambda cmd, _n: [], turns=turns)
    worker_port = int(worker.origin.rsplit(":", 1)[1])
    post_calls: list[tuple[str, dict]] = []
    post_routes = {
        "/api/sessions/c/audio/att_1/transcribe": (
            200,
            {"session_id": "c", "msg_id": "m1", "public_attachment": att1_done},
        ),
    }

    # Lightweight TCP front-end: answers HTTP POST locally (websockets.server rejects POST)
    # and proxies GET / WebSocket connections transparently to ``worker``.
    proxy_ready = threading.Event()
    proxy_port_box: list[int] = []
    proxy_stop_box: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []

    async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while chunk := await reader.read(65536):
                writer.write(chunk)
                await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except Exception:
            writer.close()
            return
        first_line = head.split(b"\r\n", 1)[0].decode("latin-1")
        parts = first_line.split(" ")
        method = parts[0] if parts else ""
        path = (parts[1] if len(parts) > 1 else "").partition("?")[0]
        if method == "POST":
            headers_raw = head.decode("latin-1").split("\r\n")[1:]
            content_len = 0
            for line in headers_raw:
                if line.lower().startswith("content-length:"):
                    content_len = int(line.split(":", 1)[1].strip())
            body_bytes = await reader.readexactly(content_len) if content_len > 0 else b""
            payload = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            post_calls.append((path, payload))
            status, resp_obj = post_routes.get(path, (404, {"error": "not_found"}))
            resp_bytes = json.dumps(resp_obj).encode("utf-8")
            writer.write(
                f"HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(resp_bytes)}\r\nConnection: close\r\n\r\n".encode("ascii")
                + resp_bytes
            )
            await writer.drain()
            writer.close()
            return
        try:
            up_r, up_w = await asyncio.open_connection("127.0.0.1", worker_port)
        except Exception:
            writer.close()
            return
        up_w.write(head)
        await up_w.drain()
        await asyncio.gather(_pipe(reader, up_w), _pipe(up_r, writer))

    async def _serve_proxy() -> None:
        stop = asyncio.Event()
        proxy_stop_box.append((asyncio.get_running_loop(), stop))
        srv = await asyncio.start_server(_handle_conn, "127.0.0.1", 0)
        proxy_port_box.append(srv.sockets[0].getsockname()[1])
        proxy_ready.set()
        async with srv:
            await stop.wait()

    proxy_thread = threading.Thread(target=lambda: asyncio.run(_serve_proxy()), daemon=True)
    proxy_thread.start()
    assert proxy_ready.wait(5)
    proxy_origin = f"http://127.0.0.1:{proxy_port_box[0]}"

    try:
        phone = again(proxy_origin)
        # Seed file facts by opening the chat and handing messages to Telegram.
        phone.do("read", chat="c")
        assert phone.until("read")["found"] is True
        phone.do("messages", chat="c")
        msgs = phone.until("messages")["messages"]
        assert len(msgs) >= 3
        id1, id2, id3 = msgs[0]["id"], msgs[1]["id"], msgs[2]["id"]

        # 1. Mid-flight attachment returns pending without firing a duplicate HTTP transcribe request.
        phone.do("transcribe", chat="c", msg_id=id2)
        rpc2 = phone.until("transcribe_rpc")
        assert rpc2["pending"] is True
        assert post_calls == []

        # 2. Failed attachment invokes POST /api/sessions/c/audio/att_1/transcribe and returns completed text.
        phone.do("transcribe", chat="c", msg_id=id1)
        rpc1 = phone.until("transcribe_rpc")
        assert rpc1["pending"] is False
        assert rpc1["text"] == "First message transcript"
        assert post_calls == [("/api/sessions/c/audio/att_1/transcribe", {"force": True})]

        # 3. Calling transcribe again on completed m1 serves cached transcript without another HTTP call.
        phone.do("transcribe", chat="c", msg_id=id1)
        rpc1_cached = phone.until("transcribe_rpc")
        assert rpc1_cached["text"] == "First message transcript"
        assert len(post_calls) == 1

        # 4. Out-of-order stale frame (updatedAt=105 < 120, even with cloud_blocked) must NOT regress m1 or lock local_only.
        worker.push({
            "type": "chat_response",
            "data": {
                "type": "audio_transcription_updated",
                "session_id": "c",
                "msg_id": "m1",
                "attachment_id": "att_1",
                "attachment": {
                    **att1_failed,
                    "transcription": {
                        "status": "blocked_by_privacy",
                        "errorCode": "cloud_blocked",
                        "text": "",
                        "updatedAt": 105.0,
                    },
                },
            },
        })
        # 5. Live completion for m2 (same shared_path!) updates m2 and leaves m1 intact.
        worker.push({
            "type": "chat_response",
            "data": {
                "type": "audio_transcription_updated",
                "session_id": "c",
                "msg_id": "m2",
                "attachment_id": "att_2",
                "attachment": att2_done,
            },
        })
        tx2 = phone.until("transcribed", msg_id=id2, pending=False)
        assert tx2["text"] == "Second message transcript"

        phone.do("voice local only")
        assert phone.until("voice local only")["localOnly"] is False

        phone.do("transcribe", chat="c", msg_id=id1)
        assert phone.until("transcribe_rpc")["text"] == "First message transcript"

        # 6. Unknown message ID returns MSG_ID_INVALID.
        phone.do("transcribe", chat="c", msg_id=999999)
        assert phone.until("transcribe_rpc")["error"] == "MSG_ID_INVALID"

        # 7. Path-traversal attachmentId ("../escape") must be rejected with MSG_ID_INVALID and zero HTTP POST.
        post_count_before = len(post_calls)
        phone.do("transcribe", chat="c", msg_id=id3)
        assert phone.until("transcribe_rpc")["error"] == "MSG_ID_INVALID"
        assert len(post_calls) == post_count_before
    finally:
        if proxy_stop_box:
            loop, ev = proxy_stop_box[0]
            loop.call_soon_threadsafe(ev.set)
        proxy_thread.join(5)
        worker.close()


def test_computer_custom_name_persists_across_pair_learn_link_and_clears(offline):
    """Renaming a computer locally survives re-pair, host learn, and linked updates; clearing restores default."""
    phone = offline()
    phone.do("list", change="pair", id="mac-1", name="MacBook", addresses=["http://127.0.0.1:18100"], host="host-mac")
    phone.until("list")
    phone.do("list rename", id="mac-1", name="  Studio Mac  ")
    renamed = phone.until("list rename")
    assert renamed["updated"] == "Studio Mac"
    assert renamed["computers"][0]["displayName"] == "Studio Mac"
    assert renamed["computers"][0]["customName"] == "Studio Mac"

    # Re-pairing, learning server host name, and linking preserve the user's custom name.
    phone.do("list", change="pair", id="mac-1", name="MacBook-Renamed-On-Server", addresses=["http://127.0.0.1:18100"], host="host-mac")
    phone.until("list")
    phone.do("list", change="learn", id="mac-1", host="host-mac", key="key-mac")
    phone.until("list")
    phone.do("list rename", id="mac-1", name="Studio Mac")
    after_learn = phone.until("list rename")
    assert after_learn["computers"][0]["displayName"] == "Studio Mac"

    # Clearing restores the server-reported default name.
    phone.do("list rename", id="mac-1", name="   ")
    cleared = phone.until("list rename")
    assert cleared["updated"] == "MacBook-Renamed-On-Server"
    assert cleared["computers"][0]["displayName"] == "MacBook-Renamed-On-Server"
    assert cleared["computers"][0]["customName"] == ""


def test_new_chat_draft_turn_choices_carry_into_first_message_and_reset_on_switch(client_binary, tmp_path):
    """Composer choices on a New Chat tab update TelegramGlance, carry into the first chat frame, and reset on computer switch."""
    one = Worker(lambda cmd, n: [ack(cmd)], host={"id": "host-one", "name": "One"})
    two = Worker(lambda cmd, n: [ack(cmd)], host={"id": "host-two", "name": "Two"})
    one.same_as = "shared-repo"
    two.same_as = "shared-repo"
    phone = Phone(client_binary, [one.origin, two.origin], tmp_path)
    try:
        phone.until("ready")
        assert wait_until(lambda: one.reads["list_sessions"] >= 1 and two.reads["list_sessions"] >= 1)

        # Renaming computer "one" updates project/tab marks immediately.
        phone.do("rename computer", id="one", name="Workstation")
        assert phone.until("renamed computer")["name"] == "Workstation"

        def has_workstation_tab() -> bool:
            phone.do("tabs")
            return any(t["title"] == "Workstation" for t in phone.until("tabs")["tabs"])

        assert wait_until(has_workstation_tab)

        phone.do("rows")
        channel = phone.until("rows")["rows"][0]["channel"]

        # Target computer "one" and make draft composer choices on the New Chat tab.
        phone.do("choose", on="one", channel=channel)
        phone.do("draft open", on="one", channel=channel)
        phone.until("draft opened")
        phone.do("draft set", on="one", channel=channel, kind="harness", value=["claude-code", "claude-code-harness", "claude-opus-4-6", "low", "high", "max"])
        state = phone.until("draft state")
        assert state["harness"] == "claude-code"
        assert state["model"] == ["claude-code-harness", "claude-opus-4-6"]
        assert state["glance"]["harness"] == "claude-code"
        assert state["glance"]["model"] == "claude-opus-4-6"

        phone.do("draft set", on="one", channel=channel, kind="effort", value="max")
        state = phone.until("draft state")
        assert state["effort"] == "max"
        assert state["glance"]["effort"] == "max"

        phone.do("draft set", on="one", channel=channel, kind="permission", value="acceptEdits")
        state = phone.until("draft state")
        assert state["permission"] == "acceptEdits"

        phone.do("draft set", on="one", channel=channel, kind="web", value=True)
        phone.until("draft state")
        phone.do("draft set", on="one", channel=channel, kind="fast", value=True)
        phone.until("draft state")
        phone.do("draft set", on="one", channel=channel, kind="sandbox", value=True)
        phone.until("draft state")

        # Switching target computer clears stale draft choices from the previous computer.
        phone.do("choose", on="two", channel=channel)
        phone.do("draft state", on="two", channel=channel)
        switched = phone.until("draft state")
        assert switched["harness"] == ""
        assert switched["effort"] == "default"
        assert switched["permission"] == ""

        # Choose again on computer "two" and send the first message on the New Chat tab.
        phone.do("draft set", on="two", channel=channel, kind="model", value=["anthropic", "claude-sonnet-4-6", "medium", "high"])
        phone.until("draft state")
        phone.do("draft set", on="two", channel=channel, kind="effort", value="high")
        phone.until("draft state")
        phone.do("draft set", on="two", channel=channel, kind="permission", value="plan")
        phone.until("draft state")
        phone.do("draft set", on="two", channel=channel, kind="web", value=True)
        phone.until("draft state")

        phone.do("write", on="two", text="Start with draft settings", **{"as": "first"})
        assert phone.until("written", **{"as": "first"})["error"] == ""
        assert wait_until(lambda: len(two.chats) == 1)
        sent = two.chats[0]
        assert sent["turn_model"] == "anthropic/claude-sonnet-4-6"
        assert sent["thinking_effort"] == "high"
        assert sent["permission_mode"] == "plan"
        assert sent["web_search"] is True

        # Draft choices are consumed once the chat begins, so the next New Chat starts fresh.
        phone.do("draft state", on="two", channel=channel)
        after_send = phone.until("draft state")
        assert after_send["effort"] == "default"
        assert after_send["permission"] == ""
        assert after_send["web"] is False
    finally:
        phone.close()
        one.close()
        two.close()


def test_composer_defaults_sync_harness_effort_preservation_and_agent_rename_push(client_binary, tmp_path):
    """Covers Spec Review invariants:
    - defaultSettings loads on connect and clears stale fields on null agent_settings_changed;
    - agent_settings_changed with empty data refreshes open existing chats;
    - New Chat draft harness + effort replays thinking_effort after POST /harness;
    - Built-in OpenProgram harness on New Chat still loads thinking options from /api/agent_settings;
    - Renaming a computer live-pushes disambiguated agent user names via updateUserStatus.
    """
    agent_settings_payload: dict = {
        "chat": {
            "provider": "anthropic",
            "model": "claude-sonnet-4-6",
            "harness": None,
            "thinking": {"options": [{"value": "low"}, {"value": "high"}, {"value": "max"}]},
        }
    }
    branch_values: dict = {
        "provider_override": "anthropic",
        "model_override": "claude-sonnet-4-6",
        "harness": None,
        "thinking_effort": "low",
        "web_search": False,
        "service_tier": "default",
        "sandbox_enabled": False,
    }
    http_calls: list[tuple[str, str, dict]] = []

    def make_proxy(worker: Worker, agents: list[dict], *, handle_settings: bool = False):
        inner_port = int(worker.origin.rsplit(":", 1)[1])
        stop_box: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        ready = threading.Event()
        port_box: list[int] = []

        async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                head = await reader.readuntil(b"\r\n\r\n")
            except asyncio.IncompleteReadError:
                writer.close()
                return
            first_line = head.split(b"\r\n", 1)[0].decode("latin1")
            parts = first_line.split()
            method = parts[0] if parts else ""
            path = parts[1] if len(parts) > 1 else ""
            if path == "/api/agents" or (handle_settings and (
                path.startswith("/api/agent_settings")
                or "/branch_settings" in path
                or path.endswith("/harness")
            )):
                headers = {}
                for line in head.split(b"\r\n")[1:]:
                    if b": " in line:
                        k, v = line.split(b": ", 1)
                        headers[k.lower()] = v
                length = int(headers.get(b"content-length", b"0"))
                raw_body = await reader.readexactly(length) if length else b""
                body = json.loads(raw_body) if raw_body else {}
                http_calls.append((method, path, body))
                if path == "/api/agents":
                    payload = {"agents": agents}
                elif path.startswith("/api/agent_settings"):
                    payload = agent_settings_payload
                elif path.endswith("/harness"):
                    target_h = body.get("harness") or "openprogram"
                    payload = {"chat": {"harness": None if target_h == "openprogram" else target_h, "provider": f"{target_h}-harness" if target_h != "openprogram" else "anthropic", "model": body.get("model") or "claude-opus-4-6"}}
                elif "/branch_settings" in path and method == "POST":
                    payload = {"values": dict(body)}
                else:
                    payload = {"values": dict(branch_values)}
                encoded = json.dumps(payload).encode("utf-8")
                writer.write(
                    f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(encoded)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + encoded
                )
                await writer.drain()
                writer.close()
                return
            upstream_r, upstream_w = await asyncio.open_connection("127.0.0.1", inner_port)
            upstream_w.write(head)
            await upstream_w.drain()

            async def pipe(src, dst):
                try:
                    while chunk := await src.read(65536):
                        dst.write(chunk)
                        await dst.drain()
                except OSError:
                    pass
                dst.close()

            await asyncio.gather(pipe(reader, upstream_w), pipe(upstream_r, writer))

        def run_loop():
            async def runner():
                srv = await asyncio.start_server(handle_conn, "127.0.0.1", 0)
                port_box.append(srv.sockets[0].getsockname()[1])
                ev = asyncio.Event()
                stop_box.append((asyncio.get_running_loop(), ev))
                ready.set()
                await ev.wait()
                srv.close()
                await srv.wait_closed()
            asyncio.run(runner())

        t = threading.Thread(target=run_loop, daemon=True)
        t.start()
        ready.wait(10)
        return f"http://127.0.0.1:{port_box[0]}", stop_box, t

    one = Worker(lambda cmd, n: [ack(cmd)], host={"id": "host-one", "name": "One"})
    two = Worker(lambda cmd, n: [ack(cmd)], host={"id": "host-two", "name": "Two"})
    one_origin, one_stop, one_thread = make_proxy(one, [{"id": "rev", "name": "Reviewer", "about": ""}], handle_settings=True)
    two_origin, two_stop, two_thread = make_proxy(two, [{"id": "rev", "name": "Reviewer", "about": ""}], handle_settings=False)
    phone = Phone(client_binary, [one_origin, two_origin], tmp_path, retry="0.05")
    try:
        phone.until("ready")
        assert wait_until(lambda: one.reads["list_sessions"] >= 1 and two.reads["list_sessions"] >= 1)

        phone.do("rows")
        rows = phone.until("rows")["rows"]
        one_channel = next(r["channel"] for r in rows if r["computers"] == ["one"])

        # 1. Opening a New Chat tab loads defaultSettings, and dropping/reconnecting reloads it while open.
        phone.do("draft open", on="one", channel=one_channel)
        phone.until("draft opened")
        assert wait_until(lambda: any(p.startswith("/api/agent_settings") for _, p, _ in http_calls))
        assert wait_until(lambda: (phone.do("draft state", on="one", channel=one_channel), phone.until("draft state"))[1]["model"] == ["anthropic", "claude-sonnet-4-6"])

        agent_settings_payload["chat"] = {
            "provider": "openai",
            "model": "gpt-5.4",
            "harness": None,
            "thinking": {"options": [{"value": "low"}, {"value": "high"}, {"value": "max"}]},
        }
        one.drop()
        assert wait_until(lambda: (phone.do("draft state", on="one", channel=one_channel), phone.until("draft state"))[1]["model"] == ["openai", "gpt-5.4"])

        # 2. Empty agent_settings_changed refreshes both open existing chat AND defaultSettings (clearing nulls).
        phone.do("open", on="one", chat="c")
        agent_settings_payload["chat"] = {"provider": None, "model": None, "harness": None, "thinking": {"options": [{"value": "low"}, {"value": "high"}, {"value": "max"}]}}
        branch_values["thinking_effort"] = "high"
        branch_values["model_override"] = "claude-opus-4-6"
        one.push({"type": "agent_settings_changed", "data": {}})

        def chat_c_refreshed() -> bool:
            phone.do("settings", on="one", chat="c")
            st = phone.until("settings")
            return st["effort"] == "high" and st["model"] == ["anthropic", "claude-opus-4-6"]

        assert wait_until(chat_c_refreshed)

        def draft_cleared() -> bool:
            phone.do("draft state", on="one", channel=one_channel)
            st = phone.until("draft state")
            return st["model"] == ["", ""] and st["harness"] == ""

        assert wait_until(draft_cleared)

        # 3. Built-in OpenProgram harness on New Chat still loads thinking options from /api/agent_settings.
        phone.do("draft set", on="one", channel=one_channel, kind="harness", value=["openprogram", "", ""])
        phone.until("draft state")
        phone.do("draft efforts", on="one", channel=one_channel)
        assert phone.until("draft efforts")["levels"] == ["low", "high", "max"]

        # 4. New Chat draft harness + effort replays thinking_effort after POST /api/sessions/{id}/harness.
        phone.do("draft set", on="one", channel=one_channel, kind="harness", value=["claude-code", "claude-code-harness", "claude-opus-4-6", "low", "high", "max"])
        phone.until("draft state")
        phone.do("draft set", on="one", channel=one_channel, kind="effort", value="max")
        phone.until("draft state")
        http_calls.clear()
        phone.do("write", on="one", text="Run with harness and max effort", **{"as": "h1"})
        assert phone.until("written", **{"as": "h1"})["error"] == ""
        assert wait_until(lambda: any(m == "POST" and p.endswith("/harness") and b.get("harness") == "claude-code" for m, p, b in http_calls))
        assert wait_until(lambda: any(m == "POST" and p.endswith("/branch_settings") and b.get("thinking_effort") == "max" for m, p, b in http_calls))
        harness_idx = next(i for i, (m, p, b) in enumerate(http_calls) if m == "POST" and p.endswith("/harness"))
        effort_idx = next(i for i, (m, p, b) in enumerate(http_calls) if m == "POST" and p.endswith("/branch_settings") and b.get("thinking_effort") == "max")
        assert effort_idx > harness_idx

        # 5. Renaming a computer live-pushes disambiguated agent user names via updateUserStatus.
        phone.do("rename computer", id="one", name="Studio")
        assert phone.until("renamed computer")["name"] == "Studio"
        assert wait_until(lambda: any("Reviewer · Studio" in ev.get("names", []) for ev in phone.events if ev.get("event") == "users updated"))

        # 6. Removing a computer clears its stale draft glance immediately.
        phone.do("draft set", on="one", channel=one_channel, kind="effort", value="max")
        assert phone.until("draft state")["glance"]["effort"] == "max"
        phone.do("forget", id="one")
        assert wait_until(lambda: (phone.do("draft state", on="two", channel=one_channel), phone.until("draft state"))[1]["glance"]["effort"] == "")
    finally:
        phone.close()
        for stop_box, t in ((one_stop, one_thread), (two_stop, two_thread)):
            if stop_box:
                loop, ev = stop_box[0]
                loop.call_soon_threadsafe(ev.set)
            t.join(5)
        one.close()
        two.close()



