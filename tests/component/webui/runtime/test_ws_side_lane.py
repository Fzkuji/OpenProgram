"""A slow read-only action does not hold the connection's other frames.

Once every action on a connection ran in order, so a slow read (a
folder-size walk, a file search) left the user's Send with no bubble and no
``chat_ack`` for as long. Read-only actions whose reply carries its request
id now run beside the ordered lane; frames of the same action still answer
in the order sent.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import uuid

import anyio
import pytest
from starlette.websockets import WebSocketDisconnect

from openprogram.interfaces.server import server
from openprogram.interfaces.server.server_runtime import websocket_dispatch
from openprogram.runtime.permissions.authority import owner_authority


class _WS:
    def __init__(self, frames, until: asyncio.Event):
        self.frames = [json.dumps(f) for f in frames]
        self.until = until
        self.sent: list[dict] = []
        self.scope = {"state": {"authority": owner_authority("owner/install/0123456789abcdef")}}

    async def accept(self):
        pass

    async def send_text(self, text):
        self.sent.append(json.loads(text))

    async def receive_text(self):
        if self.frames:
            return self.frames.pop(0)
        # Stay connected until the test has seen what it waits for.
        await asyncio.wait_for(self.until.wait(), 5)
        raise WebSocketDisconnect(1000)


def _read(action: str, **extra) -> dict:
    return {"action": action, "request_id": str(uuid.uuid4()), **extra}


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(server, "_ws_connections", [])
    monkeypatch.setattr(server, "_discover_functions", lambda: [])
    monkeypatch.setattr(server, "_get_provider_info", lambda: {})
    monkeypatch.setattr(
        "openprogram.operations.self_update.verification.ui_checks.permits_ws_command",
        lambda ws, cmd: True)


def test_a_chat_sent_while_a_slow_read_runs_is_admitted_at_once(monkeypatch):
    events: list[str] = []

    async def exercise():
        chat_seen = asyncio.Event()
        done = asyncio.Event()

        async def slow_list(ws, cmd):
            events.append("list started")
            # Held until the chat behind it is handled: a connection that
            # ran frames in order would wait here for the full timeout.
            await asyncio.wait_for(chat_seen.wait(), 5)
            events.append("list answered")
            done.set()

        async def chat(ws, cmd):
            events.append("chat admitted")
            chat_seen.set()

        monkeypatch.setitem(server.WS_ACTIONS, "project_file_search", slow_list)
        monkeypatch.setitem(server.WS_ACTIONS, "chat", chat)
        ws = _WS([_read("project_file_search"), {"action": "chat", "session_id": "s"}], done)
        await asyncio.wait_for(websocket_dispatch._websocket_handler(ws), 10)

    asyncio.run(exercise())
    assert sorted(events[:2]) == ["chat admitted", "list started"]
    assert events[2:] == ["list answered"]


def test_frames_of_one_read_action_answer_in_order_and_ordered_actions_wait(monkeypatch):
    events: list[str] = []

    async def exercise():
        done = asyncio.Event()
        chat_seen = asyncio.Event()

        async def listing(ws, cmd):
            # The first listing is held until the chat sent after it is
            # handled, so it is the slower one; it still answers first.
            if cmd["n"] == 1:
                await asyncio.wait_for(chat_seen.wait(), 5)
            events.append(f"list {cmd['n']}")
            if cmd["n"] == 2:
                done.set()

        async def bind(ws, cmd):
            # Turns of the loop in which a chat that did not wait would run.
            for _ in range(20):
                await asyncio.sleep(0)
            events.append("bind")

        async def chat(ws, cmd):
            events.append("chat")
            chat_seen.set()

        monkeypatch.setitem(server.WS_ACTIONS, "project_file_tree", listing)
        monkeypatch.setitem(server.WS_ACTIONS, "set_session_project", bind)
        monkeypatch.setitem(server.WS_ACTIONS, "chat", chat)
        ws = _WS([_read("project_file_tree", n=1), {"action": "set_session_project"},
                  {"action": "chat"}, _read("project_file_tree", n=2)], done)
        await asyncio.wait_for(websocket_dispatch._websocket_handler(ws), 10)

    asyncio.run(exercise())
    # bind and chat keep their order; the listings keep theirs.
    assert events == ["bind", "chat", "list 1", "list 2"]


def test_a_failing_read_is_answered_with_an_operation_error(monkeypatch):
    async def exercise():
        done = asyncio.Event()

        async def broken(ws, cmd):
            raise RuntimeError("boom")

        async def chat(ws, cmd):
            pass

        monkeypatch.setitem(server.WS_ACTIONS, "project_file_info", broken)
        monkeypatch.setitem(server.WS_ACTIONS, "chat", chat)
        monkeypatch.setattr(
            "openprogram.interfaces.server.ws_errors.persist_operation_error_frame",
            lambda ws, frame: None)
        ws = _WS([_read("project_file_info"), {"action": "chat"}], done)
        send = ws.send_text

        async def send_text(text):
            await send(text)
            if json.loads(text).get("type") == "operation_error":
                done.set()
        ws.send_text = send_text
        await asyncio.wait_for(websocket_dispatch._websocket_handler(ws), 10)
        return ws.sent

    sent = asyncio.run(exercise())
    errors = [f["data"] for f in sent if f.get("type") == "operation_error"]
    assert [(e["action"], e["code"]) for e in errors] == [("project_file_info", "handler_error")]


def test_list_projects_keeps_the_connection_order(monkeypatch):
    """The web matches ``projects_list`` by type: a listing still running
    when a ``create_project`` sent after it answers would be taken as the
    reply to the re-list that follows, and the new project would vanish."""
    events: list[str] = []

    async def exercise():
        done = asyncio.Event()

        async def listing(ws, cmd):
            await asyncio.sleep(0.05)
            events.append("listed")

        async def create(ws, cmd):
            events.append("created")
            done.set()

        monkeypatch.setitem(server.WS_ACTIONS, "list_projects", listing)
        monkeypatch.setitem(server.WS_ACTIONS, "create_project", create)
        ws = _WS([{"action": "list_projects"}, {"action": "create_project"}], done)
        await asyncio.wait_for(websocket_dispatch._websocket_handler(ws), 10)

    asyncio.run(exercise())
    assert events == ["listed", "created"]


def test_a_flood_of_slow_reads_is_held_back_by_the_socket(monkeypatch):
    """Side reads in flight are bounded; the receive loop stops reading
    until one finishes instead of piling up a task per frame."""
    monkeypatch.setattr(websocket_dispatch, "MAX_SIDE_TASKS", 3)
    peak = {"reads": 0}

    async def exercise():
        gate = asyncio.Event()
        done = asyncio.Event()
        answered: list[int] = []
        frames = [_read(action, n=i) for i in range(6)
                  for action in ("project_file_search", "project_file_info")]
        total = len(frames)

        async def slow(ws, cmd):
            await gate.wait()
            answered.append(cmd["n"])
            if len(answered) == total:
                done.set()

        monkeypatch.setitem(server.WS_ACTIONS, "project_file_search", slow)
        monkeypatch.setitem(server.WS_ACTIONS, "project_file_info", slow)
        ws = _WS(frames, done)
        handler = asyncio.create_task(websocket_dispatch._websocket_handler(ws))
        # Each frame is authorized off the loop, so how long the first four
        # take depends on the machine. Whether a fifth follows does not.
        async with asyncio.timeout(10):
            while total - len(ws.frames) < 4:
                await asyncio.sleep(0.005)
        await asyncio.sleep(0.05)
        peak["reads"] = total - len(ws.frames)
        gate.set()
        await asyncio.wait_for(handler, 10)
        return answered

    answered = asyncio.run(exercise())
    # Three in flight, the fourth frame read and waiting for a free slot.
    assert peak["reads"] == 4
    assert len(answered) == 12


def test_a_chat_sent_while_a_long_conversation_opens_is_admitted_at_once(monkeypatch):
    """The first read of a long conversation once held a Send or Stop sent
    after it for as long as the read took."""
    events: list[str] = []

    async def exercise():
        chat_seen = asyncio.Event()
        done = asyncio.Event()

        async def slow_load(ws, cmd):
            events.append("load started")
            await asyncio.wait_for(chat_seen.wait(), 5)
            events.append("load answered")
            done.set()

        async def chat(ws, cmd):
            events.append("chat admitted")
            chat_seen.set()

        monkeypatch.setitem(server.WS_ACTIONS, "load_session", slow_load)
        monkeypatch.setitem(server.WS_ACTIONS, "chat", chat)
        ws = _WS([_read("load_session", session_id="s", history_version=3),
                  {"action": "chat", "session_id": "s"}], done)
        await asyncio.wait_for(websocket_dispatch._websocket_handler(ws), 10)

    asyncio.run(exercise())
    assert sorted(events[:2]) == ["chat admitted", "load started"]
    assert events[2:] == ["load answered"]


def test_a_load_sees_ordered_frames_before_it_and_loads_answer_in_order(monkeypatch):
    """A checkout sent before a load is applied before the load reads, and
    two loads (a page, then the next) answer in the order sent."""
    events: list[str] = []

    async def exercise():
        done = asyncio.Event()

        async def checkout(ws, cmd):
            await asyncio.sleep(0.03)
            events.append("checkout")

        async def load(ws, cmd):
            events.append(f"load {cmd['n']} started")
            await asyncio.sleep(0.05 if cmd["n"] == 1 else 0)
            events.append(f"load {cmd['n']} answered")
            if cmd["n"] == 2:
                done.set()

        async def chat(ws, cmd):
            # The connection already reads turns: the load said so first.
            events.append(f"chat protocol {getattr(ws, '_history_protocol', 0)}")

        monkeypatch.setitem(server.WS_ACTIONS, "checkout_branch", checkout)
        monkeypatch.setitem(server.WS_ACTIONS, "load_session", load)
        monkeypatch.setitem(server.WS_ACTIONS, "chat", chat)
        ws = _WS([{"action": "checkout_branch"},
                  _read("load_session", n=1, session_id="s", history_version=3),
                  {"action": "chat"},
                  _read("load_session", n=2, session_id="s", history_version=3)], done)
        await asyncio.wait_for(websocket_dispatch._websocket_handler(ws), 10)

    asyncio.run(exercise())
    assert events[0] == "checkout"
    assert "chat protocol 3" in events
    assert events.index("load 1 answered") < events.index("load 2 started")


def test_read_only_probes_and_per_session_lanes_do_not_block_other_sessions(monkeypatch):
    assert websocket_dispatch._is_concurrent_command("set_sandbox", {"session_id": "s1"}) is True
    assert websocket_dispatch._is_concurrent_command("set_sandbox", {"session_id": "s1", "sandbox_enabled": True}) is False
    assert websocket_dispatch._is_concurrent_command("set_permission", {"session_id": "s1"}) is True
    assert websocket_dispatch._is_concurrent_command("set_permission", {"session_id": "s1", "mode": "auto"}) is False
    assert websocket_dispatch._side_lane_key("load_session", {"session_id": "s1"}) != websocket_dispatch._side_lane_key("load_session", {"session_id": "s2"})

    events: list[str] = []

    async def exercise():
        slow_started = asyncio.Event()
        fast_answered = asyncio.Event()
        done = asyncio.Event()

        async def load(ws, cmd):
            if cmd["session_id"] == "slow":
                events.append("slow started")
                slow_started.set()
                await asyncio.wait_for(fast_answered.wait(), 5)
                events.append("slow answered")
                done.set()
            else:
                # Each frame is authorized off the event loop, so either
                # session's read may reach its action first; the fast one
                # answers while the slow one is still running.
                await asyncio.wait_for(slow_started.wait(), 5)
                events.append("fast answered")
                fast_answered.set()

        monkeypatch.setitem(server.WS_ACTIONS, "load_session", load)
        ws = _WS([
            _read("load_session", session_id="slow", history_version=3),
            _read("load_session", session_id="fast", history_version=3),
        ], done)
        await asyncio.wait_for(websocket_dispatch._websocket_handler(ws), 10)

    asyncio.run(exercise())
    assert events == ["slow started", "fast answered", "slow answered"]


def test_searches_and_glances_do_not_hold_a_chat_a_stop_or_a_ping(monkeypatch):
    slow = ("search_messages", "search_session", "get_session_glance", "list_security_audit_events",
            "get_security_posture", "computer_use_apps", "list_ssh_hosts",
            "load_sub_agent_transcript", "get_full_tool_output")
    handled: list[str] = []

    async def exercise():
        gate = asyncio.Event()
        done = asyncio.Event()

        async def read(ws, cmd):
            await gate.wait()
            handled.append(cmd["action"])
            if len(handled) == len(slow) + 2:
                done.set()

        async def ordered(ws, cmd):
            handled.append(cmd["action"])
            if cmd["action"] == "execution.cancel":
                gate.set()

        for action in slow:
            monkeypatch.setitem(server.WS_ACTIONS, action, read)
        monkeypatch.setitem(server.WS_ACTIONS, "chat", ordered)
        monkeypatch.setitem(server.WS_ACTIONS, "execution.cancel", ordered)
        ws = _WS([*(_read(action, session_id="s") for action in slow),
                  {"action": "chat", "session_id": "s"}], done)
        ws.frames += ["ping", json.dumps({"action": "execution.cancel", "session_id": "s"})]
        await asyncio.wait_for(websocket_dispatch._websocket_handler(ws), 10)
        return ws.sent

    sent = asyncio.run(exercise())
    assert handled[:2] == ["chat", "execution.cancel"]
    assert sorted(handled[2:]) == sorted(slow)
    assert {"type": "pong"} in sent


def test_a_newer_query_of_one_search_field_replaces_the_one_still_waiting(monkeypatch):
    """One search runs at a time. A waiting query is skipped only for a newer
    one of its own field, and its reply says so instead of "no results"."""
    from openprogram.interfaces.server.websocket_actions.session import listing

    searched: list[str] = []

    async def exercise():
        done = asyncio.Event()
        first_started = asyncio.Event()
        all_read = asyncio.Event()
        loop = asyncio.get_running_loop()

        class _DB:
            def get_session(self, session_id):
                return None

            def listed_session(self, session_id):
                return None

            def search_messages(self, query, **kwargs):
                loop.call_soon_threadsafe(first_started.set)
                # The first query is still running when the others arrive.
                asyncio.run_coroutine_threadsafe(all_read.wait(), loop).result(5)
                searched.append(query)
                return []

        monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", _DB)
        monkeypatch.setattr(listing, "_project_names", lambda: lambda sid: "")
        ws = _WS([
            _read("search_messages", query="a", search_scope="palette"),
            _read("search_messages", query="ab", search_scope="palette"),
            _read("search_messages", query="history", search_scope="page"),
            _read("search_messages", query="next page"),
            _read("search_messages", query="abc", search_scope="palette"),
        ], done)
        receive, send = ws.receive_text, ws.send_text

        async def receive_text():
            if len(ws.frames) == 4:
                await first_started.wait()
            if not ws.frames:
                all_read.set()
            return await receive()

        async def send_text(text):
            await send(text)
            frame = json.loads(text)
            if frame["type"] == "search_results" and frame["data"]["query"] == "abc":
                done.set()

        ws.receive_text, ws.send_text = receive_text, send_text
        await asyncio.wait_for(websocket_dispatch._websocket_handler(ws), 10)
        return [frame["data"] for frame in ws.sent if frame["type"] == "search_results"]

    replies = asyncio.run(exercise())
    assert searched == ["a", "history", "next page", "abc"]
    assert [(reply["query"], reply.get("superseded", False)) for reply in replies] == [
        ("a", False), ("ab", True), ("history", False), ("next page", False), ("abc", False)]


def test_a_connection_cancelled_while_its_reads_end_reports_its_own_cancellation(monkeypatch):
    """The server cancels a handler and recognises that cancellation by the error
    that comes back; another task's in its place would be a crash of the handler."""
    async def exercise():
        started = asyncio.Event()
        scope = anyio.CancelScope()

        async def slow_to_end(ws, cmd):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                scope.cancel()
                with contextlib.suppress(asyncio.CancelledError):  # it has begun to end
                    await asyncio.Event().wait()

        monkeypatch.setitem(server.WS_ACTIONS, "project_file_search", slow_to_end)
        with scope:
            await websocket_dispatch._websocket_handler(_WS([_read("project_file_search")], started))
        return scope.cancelled_caught

    assert asyncio.run(asyncio.wait_for(exercise(), 10))
