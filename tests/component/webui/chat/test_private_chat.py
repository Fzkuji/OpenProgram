"""What the server adds for a private conversation: its fields, its refusals and its end."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from openprogram.interfaces.server.server_runtime import private_chats
from openprogram.state.store.record import close_all
from openprogram.state.store.session.session_store import SessionStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "state" / "projects")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    yield store
    store.close()
    close_all()


@pytest.mark.parametrize("asked", [None, False, "true", 1])
def test_only_true_makes_a_private_conversation(asked):
    assert private_chats.session_fields(asked) == {}


def test_what_an_agent_started_from_it_is_found(store):
    store.create_session("local_p", "main", **private_chats.session_fields(True))
    store.create_session("local_c", "main", title="child", private=True, private_of="local_p")
    store.create_session("local_o", "main", title="other")
    assert private_chats.started_from("local_p") == ["local_c"]
    assert private_chats.is_private("local_p") and not private_chats.is_private("local_o")


def test_a_worker_that_starts_ends_those_before_it(store, monkeypatch):
    store.create_session("local_p", "main", **private_chats.session_fields(True))
    monkeypatch.setattr(private_chats, "_started_at", 0.0)
    assert private_chats._left_over(True) == []
    monkeypatch.setattr(private_chats, "_started_at", float("inf"))
    assert private_chats._left_over(True) == ["local_p"]
    assert private_chats._left_over(False) == [], "not idle for a day yet"


def test_a_turn_resumed_after_the_restart_does_not_keep_it(store, monkeypatch):
    store.create_session("local_p", "main", **private_chats.session_fields(True))
    time.sleep(0.02)
    monkeypatch.setattr(private_chats, "_started_at", time.time())
    time.sleep(0.02)
    store.append_message("local_p", {"id": "u", "role": "user", "content": "goes on", "timestamp": time.time()})
    assert private_chats._left_over(True) == ["local_p"]


def test_memory_is_off_in_its_turns(store):
    from openprogram.runtime.conversation import memory_execution

    store.create_session("local_p", "main", **private_chats.session_fields(True))
    req = SimpleNamespace(session_id="local_p", agent_id="main", profile_snapshot={"id": "main"})
    with memory_execution.execution(req):
        assert req.memory_policy_override == {"mode": "off"}
        assert req.memory_policy_snapshot["mode"] == "off"


def test_it_cannot_be_exported(store, as_owner):
    from fastapi import FastAPI

    from openprogram.interfaces.server.routes.files import export

    store.create_session("local_p", "main", **private_chats.session_fields(True))
    app = FastAPI()
    export.register(app)
    assert as_owner(app).get("/api/sessions/local_p/export").status_code == 404


def test_a_session_still_open_elsewhere_is_tried_again(store, monkeypatch):
    replies = iter([False, True])
    tried = []
    monkeypatch.setattr(private_chats, "_RETRY_SECONDS", 0)
    monkeypatch.setattr(private_chats, "_remove_session", lambda *row: tried.append(row) or next(replies))
    private_chats._write_waiting([("claude", "s1", "/work", "")])
    private_chats._remove_waiting()
    assert tried == [("claude", "s1", "/work", "")] * 2
    assert private_chats._read_waiting() == []


def _command(session_id, status, **fields):
    from openprogram.host.processes.store import ProcessStore

    records = ProcessStore()
    record = records.create(session_id=session_id, execution_id=None, tool_call_id=None, command="mcp__x__y {}",
                            cwd=None, backend_id="mcp")
    records.append_output(record["id"], b"what the server answered\n")
    return records.update(record["id"], status=status, background=True, **fields)


def test_the_records_of_its_commands_go_when_nothing_supervises_them(store):
    from openprogram.host.processes.store import ProcessStore

    gone = {"supervisor_pid": 2**22 + 7, "notify_port": 1, "notify_token": "x", "kind": "mcp"}
    for status in ("running", "exited", "unknown", "exited"):
        _command("local_p", status, **gone)
    kept = _command("local_o", "exited")
    private_chats.forget_traces("local_p", [])
    assert [record["id"] for record in ProcessStore().list()] == [kept["id"]]


def test_a_continuation_that_waits_for_a_limit_goes_with_it(store):
    from openprogram.runtime.conversation import limit_continuation as limits

    for reply_id, session_id in (("r1", "local_p"), ("r2", "local_o")):
        record = {"session_id": session_id, "state": "waiting", "created_at": time.time(), "continues_at": 9e9}
        limits._change(reply_id, lambda _before, new=record: new)
    private_chats.forget_traces("local_p", [])
    assert limits.view("local_p", "r1") is None
    assert limits.view("local_o", "r2") is not None


def test_no_turn_of_the_runtimes_own_starts_while_it_is_deleted(store):
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.server_runtime.session_lifecycle import ServerRunSlot

    store.create_session("local_p", "main", **private_chats.session_fields(True))
    with _s._deleting_sessions("local_p"):
        assert ServerRunSlot().reserve("local_p", "notice", lock_wait=0) is False
        store.delete_session("local_p")
    assert ServerRunSlot().reserve("local_p", "notice", lock_wait=0) is False


def test_a_chat_that_another_window_shows_is_not_ended_by_closing_one_tab(store):
    import asyncio
    import json

    from openprogram.interfaces.server.websocket_actions.session import lifecycle

    class Window:
        def __init__(self):
            self.said = []

        async def send_text(self, text):
            self.said.append(json.loads(text)["data"]["status"])

    store.create_session("local_p", "main", **private_chats.session_fields(True))
    first, second = Window(), Window()
    deleted = []

    async def both(monkeypatch):
        async def delete(session_id):
            deleted.append(session_id)

        monkeypatch.setattr(lifecycle, "delete_session_now", delete)
        for window in (first, second):
            await lifecycle.handle_private_chats_open(window, {"session_ids": ["local_p"]})
        close = {"session_id": "local_p", "unless_open": True, "request_id": "r1"}
        await lifecycle.handle_private_chats_open(first, {"session_ids": []})
        await lifecycle.handle_delete_session(first, close)
        assert deleted == [] and first.said == ["open"]
        private_chats.release(second)       # its connection ended with the window
        await lifecycle.handle_delete_session(first, close)
        assert deleted == ["local_p"] and first.said == ["open", "deleted"]

    with pytest.MonkeyPatch.context() as patch:
        asyncio.run(both(patch))


@pytest.mark.parametrize("shown", [True, False])
def test_after_a_restart_only_what_no_window_shows_ends(store, monkeypatch, shown):
    import asyncio

    from openprogram.interfaces.server.websocket_actions.session import lifecycle

    store.create_session("local_p", "main", **private_chats.session_fields(True))
    monkeypatch.setattr(private_chats, "_started_at", float("inf"))
    monkeypatch.setattr(private_chats, "CLAIM_SECONDS", 0.05)
    monkeypatch.setattr(private_chats, "_LOOK_EVERY_SECONDS", 0.01)
    ended = []

    async def delete(session_id):
        ended.append(session_id)

    monkeypatch.setattr(lifecycle, "delete_session_now", delete)
    window = object()

    async def start():
        stop = asyncio.Event()
        worker = asyncio.create_task(private_chats.run(stop))
        if shown:
            private_chats.set_open(window, ["local_p"])
        await asyncio.sleep(0.4)
        stop.set()
        await worker

    try:
        asyncio.run(start())
    finally:
        private_chats.release(window)
    assert ended == ([] if shown else ["local_p"])


def test_the_sessions_of_every_agent_are_named(store, monkeypatch):
    from openprogram.runtime.harnesses import handoff, session_removal

    store.create_session("local_p", "main", **private_chats.session_fields(True))
    handoff.write_record(store, "local_p", "goose-harness", "main", {"thread_id": "g1", "cwd": "/w"})
    handoff.write_record(store, "local_p", "codex-harness", "main", {"thread_id": "c1", "cwd": "/w"})
    rows = private_chats.engine_sessions("local_p")
    assert sorted(rows) == [("codex", "c1", "/w", ""), ("goose-harness", "g1", "/w", "")]
    asked = []
    monkeypatch.setattr(session_removal, "remove", lambda *row: asked.append(row) or True)
    assert private_chats._remove_session("goose-harness", "g1", "/w", "")
    assert private_chats._remove_session("hermes", "h1", "", "")
    assert asked == [("goose-harness", "g1", "/w", ""), ("hermes-harness", "h1", None, "")]
