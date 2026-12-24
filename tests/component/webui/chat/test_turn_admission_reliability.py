"""A send outlives its connection. Only its own Stop can cancel the admission."""
from __future__ import annotations

import asyncio
import json
import threading

import pytest

from tests.component.agent.execution.test_agent_continuation_real import (  # noqa: F401
    _WebSocket,
    _wait,
    real_agent_chat,
)
from tests.component.providers.scripted_provider import ScriptedText
from tests.component.webui.chat.test_send_after_result import slots  # noqa: F401


def _send(h, request_id: str, text: str, ws=None) -> list[dict]:
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    ws = ws or _WebSocket()
    asyncio.run(handle_chat(ws, {
        "text": text, "session_id": h.session_id, "permission_mode": "bypass",
        "client_request_id": request_id,
    }))
    return ws.frames


def _ack(frames):
    return next(frame["data"] for frame in frames if frame.get("type") == "chat_ack")


def _repeat(frames, request_id, execution_id, *, conflict=False):
    assert not any(frame.get("type") == "chat_ack" for frame in frames)
    data = next(frame["data"] for frame in frames if frame.get("data", {}).get("type") == "error")
    assert data["client_request_id"] == request_id
    assert data["code"] == ("request_conflict" if conflict else "request_admitted")
    assert data["original_msg_id"] and data["original_msg_id"] != data["msg_id"]
    assert data["status_version"] >= 1 and data["status"]
    assert "client_request_fingerprint" not in data
    assert data["execution_id"] == execution_id
    assert "retry_query" not in data


def test_an_old_request_replayed_while_another_turn_runs_is_never_requeued(real_agent_chat):
    h = real_agent_chat
    h.provider.add_response(ScriptedText("done"))
    h.provider.add_response(ScriptedText("another"))
    first = _ack(_send(h, "original", "one"))["execution_id"]
    _wait(lambda: h.provider.call_count == 1 and not h.server._is_run_active(h.session_id))
    h.provider.block_calls.add(1)
    try:
        second = _ack(_send(h, "another", "two"))["execution_id"]
        assert h.provider.entered.wait(20)
        for text in ("one", "changed after the first request"):
            _repeat(_send(h, "original", text), "original", first, conflict=text != "one")
        assert h.server._run_identity(h.session_id)["execution_id"] == second
    finally:
        h.provider.release.set()
    _wait(lambda: h.provider.call_count == 2 and not h.server._is_run_active(h.session_id))


def test_reconnect_after_release_reuses_the_receipt_before_config_or_attachment_writes(real_agent_chat, monkeypatch):
    from openprogram.interfaces.server.websocket_actions.chat import turn

    h = real_agent_chat
    h.provider.add_response(ScriptedText("done"))
    first = _ack(_send(h, "a", "first request"))["execution_id"]
    _wait(lambda: h.provider.call_count == 1 and not h.server._is_run_active(h.session_id))

    def unexpected(*args, **kwargs):
        pytest.fail("an already admitted request must not write the session a second time")

    monkeypatch.setattr(turn, "_save_run_config", unexpected)
    monkeypatch.setattr(turn, "_persist_turn_attachments", unexpected)
    # Reopen the execution log through a fresh store, as after a restart.
    fresh = h.store.fresh_view()
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: fresh)
    _repeat(_send(h, "a", "changed payload"), "a", first, conflict=True)
    _repeat(_send(h, "a", "first request"), "a", first)
    assert h.store.execution_for_request(h.session_id, "a") == first
    assert h.provider.call_count == 1
    assert not h.server._is_run_active(h.session_id)
    assert [row["content"] for row in h.sessions.get_branch(h.session_id)
            if row.get("role") == "user"] == ["first request"]


def test_disconnect_during_ack_cannot_strand_a_durable_execution(real_agent_chat):
    h = real_agent_chat
    h.provider.add_response(ScriptedText("first"))
    h.provider.add_response(ScriptedText("second"))

    class LostSocket(_WebSocket):
        async def send_text(self, value: str):
            frame = json.loads(value)
            self.frames.append(frame)
            if frame.get("type") == "chat_ack":
                raise asyncio.CancelledError

    ws = LostSocket()
    with pytest.raises(asyncio.CancelledError):
        _send(h, "lost", "first", ws)
    first = _ack(ws.frames)
    try:
        _wait(lambda: h.provider.call_count == 1 and not h.server._is_run_active(h.session_id), timeout=8)
    finally:
        if h.provider.call_count == 0:
            # On the broken baseline release only this failed test's slot.
            h.server._release_run_reservation(h.session_id, first["msg_id"])
    _repeat(_send(h, "lost", "first"), "lost", first["execution_id"])
    assert _ack(_send(h, "new", "after disconnect"))["execution_id"] != first["execution_id"]
    _wait(lambda: h.provider.call_count == 2 and not h.server._is_run_active(h.session_id))


@pytest.mark.parametrize("second", ["a", "b"])
def test_two_clients_racing_a_single_request_admit_exactly_one_execution(real_agent_chat, second):
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    h = real_agent_chat
    h.provider.add_response(ScriptedText("one answer"))
    clients = [_WebSocket(), _WebSocket()]

    async def send_both():
        await asyncio.gather(*(handle_chat(client, {
            "session_id": h.session_id, "permission_mode": "bypass",
            "text": value, "client_request_id": "race",
        }) for client, value in zip(clients, ("a", second), strict=True)))

    asyncio.run(send_both())
    frames = [frame for client in clients for frame in client.frames]
    assert sum(frame["type"] == "chat_ack" for frame in frames) == 1
    errors = [frame["data"] for frame in frames if frame["data"].get("type") == "error"]
    assert [error["code"] for error in errors] == ["request_admitted" if second == "a" else "request_conflict"]
    assert _ack(frames)["client_request_id"] == "race"
    assert errors[0]["original_msg_id"] == _ack(frames)["msg_id"]
    assert errors[0]["execution_id"] == _ack(frames)["execution_id"]
    assert "retry_query" not in errors[0]
    _wait(lambda: h.provider.call_count == 1 and not h.server._is_run_active(h.session_id))
    assert h.store.execution_for_request(h.session_id, "race") == _ack(frames)["execution_id"]
    assert len([row for row in h.sessions.get_branch(h.session_id) if row.get("role") == "user"]) == 1


def test_a_send_racing_the_old_owners_final_release_is_not_refused(slots, monkeypatch):
    """Removal between the busy observation and wait must count as release."""
    from openprogram.interfaces.server.server_runtime import session_lifecycle

    sid = "s-finishing"
    assert slots._try_reserve_run(sid, "old")
    session_lifecycle.mark_run_finishing(sid, "old")
    original = slots._try_reserve_run_locked
    released = threading.Event()

    def inspect_then_release(session_id, msg_id, **kwargs):
        result = original(session_id, msg_id, **kwargs)
        if not result and not released.is_set():
            assert slots._finish_owned_run(sid, "old")
            released.set()
        return result

    monkeypatch.setattr(slots, "_try_reserve_run_locked", inspect_then_release)
    assert slots._try_reserve_run(sid, "new")
    assert released.is_set()
    assert slots._run_identity(sid)["msg_id"] == "new"
    assert not slots._finish_owned_run(sid, "old")


@pytest.mark.parametrize("phase", ["_save_run_config", "_admit_and_commit", "_publish_running_task"])
def test_socket_cancelled_mid_transition_cannot_lose_a_turn(real_agent_chat, monkeypatch, phase):
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat, turn

    h = real_agent_chat
    h.provider.add_response(ScriptedText("finished"))
    entered, release = threading.Event(), threading.Event()
    original = getattr(turn, phase)

    def held(*args, **kwargs):
        result = original(*args, **kwargs)
        entered.set()
        assert release.wait(10)
        return result

    monkeypatch.setattr(turn, phase, held)

    async def run():
        task = asyncio.create_task(handle_chat(_WebSocket(), {
            "text": "one", "session_id": h.session_id, "permission_mode": "bypass",
            "client_request_id": "cancelled-socket",
        }))
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    _wait(lambda: h.provider.call_count == 1 and not h.server._is_run_active(h.session_id))
    eid = h.store.execution_for_request(h.session_id, "cancelled-socket")
    assert h.store.get_execution(eid).status.value == "completed"
    _repeat(_send(h, "cancelled-socket", "one"), "cancelled-socket", eid)


def test_handoff_failure_settles_the_execution_and_releases_its_slot(real_agent_chat, monkeypatch):
    h = real_agent_chat
    h.provider.add_response(ScriptedText("next"))

    def fail(*args, **kwargs):
        raise RuntimeError("broadcast failed")

    with monkeypatch.context() as failure:
        failure.setattr(h.server, "_emit_slot_state", fail)
        with pytest.raises(RuntimeError, match="broadcast failed"):
            _send(h, "first", "one")
    eid = h.store.execution_for_request(h.session_id, "first")
    assert h.store.get_execution(eid).status.value == "failed"
    assert not h.server._is_run_active(h.session_id)
    assert h.provider.call_count == 0
    assert _ack(_send(h, "second", "two"))["execution_id"] != eid
    _wait(lambda: h.provider.call_count == 1 and not h.server._is_run_active(h.session_id))


def test_stop_before_ack_fences_only_the_original_request(real_agent_chat):
    from tests.component.execution.control.test_stop_by_request import _stop, _submit

    h = real_agent_chat
    stop = _stop(request_id="first", session_id=h.session_id)
    command, _ = _submit(stop, bound_session=h.session_id)
    assert command["status"] == "marked"
    first = _ack(_send(h, "first", "stop before ack"))
    _wait(lambda: not h.server._is_run_active(h.session_id))
    assert h.store.get_execution(first["execution_id"]).status.value == "cancelled"
    assert h.provider.call_count == 0
    _repeat(_send(h, "first", "stop before ack"), "first", first["execution_id"])
    h.provider.add_response(ScriptedText("next"))
    assert _ack(_send(h, "second", "two"))["execution_id"] != first["execution_id"]
    _wait(lambda: h.provider.call_count == 1 and not h.server._is_run_active(h.session_id))


def test_competing_requests_on_other_branches_share_one_request_identity(slots):
    sid = "s-finishing"
    assert slots._try_reserve_run(sid, "main-1", key="send:one")
    assert not slots._try_reserve_branch_run(sid, "side", "side-1", key="send:one")
    assert slots._try_reserve_branch_run(sid, "side", "side-2", key="send:two")
    assert slots._finish_owned_run(sid, "main-1")
    assert not slots._try_reserve_run(sid, "main-2", key="send:two")
    assert slots._try_reserve_run(sid, "main-3", key="send:three")
    assert slots._finish_owned_run(sid, "main-3")
    assert slots._finish_owned_run(sid, "side-2")


def test_durable_request_lookup_does_not_walk_the_history(tmp_path, monkeypatch):
    from tests.component.execution.control.test_stop_by_request import SESSION, _admit, _world

    store, _ = _world(tmp_path, monkeypatch)
    for index in range(32):
        _admit(store, f"req-{index}", execution_id=f"turn-{index}")

    class MeasuredRows(dict):
        reads = 0

        def __getitem__(self, key):
            self.reads += 1
            return super().__getitem__(key)

        def values(self):
            pytest.fail("a request lookup walked all execution inputs")

    rows = MeasuredRows(store.tables.stored["execution_inputs"])
    monkeypatch.setitem(store.tables.stored, "execution_inputs", rows)
    assert store.execution_for_request(SESSION, "req-3") == "turn-3"
    assert store.request_receipt(SESSION, "req-18", None)["execution_id"] == "turn-18"
    assert store.request_receipt(SESSION, "missing", None) is None
    assert rows.reads == 2


def test_a_retiring_execution_outlives_its_slot_without_refusing_the_next_send(slots, monkeypatch):
    from openprogram.runtime.execution.run_control.tokens import turn_ended

    sid = "s-finishing"
    checked, terminal = threading.Event(), threading.Event()

    def task(session_id):
        if terminal.is_set():
            return None
        checked.set()
        return {"session_id": session_id, "status": "cancelling", "execution_id": "old"}

    monkeypatch.setattr(slots, "_canonical_foreground_task", task)
    result = []
    worker = threading.Thread(target=lambda: result.append(slots._try_reserve_run(sid, "new")))
    worker.start()
    try:
        assert checked.wait(5)
        assert not result
        assert sid not in slots._running_tasks
    finally:
        terminal.set()
        turn_ended(sid)
        worker.join(5)
    assert result == [True]
    assert slots._run_identity(sid)["msg_id"] == "new"


def test_function_route_cannot_reuse_a_chat_request_before_writing_the_project(real_agent_chat, monkeypatch):
    from types import SimpleNamespace

    from openprogram.interfaces.server.routes.chat import run_agent_method_call
    from openprogram.programs._host import runtime

    h = real_agent_chat
    h.provider.add_response(ScriptedText("done"))
    original = _ack(_send(h, "one", "message"))
    _wait(lambda: h.provider.call_count == 1 and not h.server._is_run_active(h.session_id))
    monkeypatch.setattr(runtime, "get", lambda _: SimpleNamespace(_is_agent_method=True))
    monkeypatch.setattr(h.server.runtime_management, "_enabled_model_keys", lambda: ["model"])
    monkeypatch.setattr(h.server, "_get_or_create_session", lambda *a, **k: pytest.fail("duplicate mutated session"))
    refusal = run_agent_method_call(
        "example", {"text": "message"}, h.session_id, project_id="changed", client_request_id="one")
    assert refusal["status_code"] == 409
    assert refusal["code"] == "request_conflict"
    assert refusal["execution_id"] == original["execution_id"]
    assert refusal["original_msg_id"] == original["msg_id"]


def test_web_send_interrupts_a_waiting_wake_even_after_the_send_finishes(real_agent_chat, monkeypatch):
    from openprogram.runtime.conversation.turn_admission import owner_turn
    from openprogram.runtime.scheduler import reminders

    h = real_agent_chat
    h.provider.add_response(ScriptedText("finished"))
    session = {"agent_id": "main"}
    monkeypatch.setattr(reminders, "_session", lambda _: session)
    interruptions = []

    def waiting(*args, give_up_when, **kwargs):
        assert not give_up_when()
        assert _ack(_send(h, "human", "one"))["execution_id"]
        _wait(lambda: h.provider.call_count == 1 and not h.server._is_run_active(h.session_id))
        interruptions.append(give_up_when())
        return None

    monkeypatch.setattr(owner_turn, "start_owner_turn_when_free", waiting)
    reminders._wake({"session_id": h.session_id, "task_id": "wake", "message": "Wake",
                     "agent_id": "main", "fired_at": 1.0}, session)
    assert interruptions == [True]


def test_owner_completion_after_stop_clears_only_that_owner(slots, monkeypatch):
    from openprogram.interfaces.server.server_runtime.session_lifecycle import ServerRunSlot

    sid = "s-finishing"
    assert slots._try_reserve_run(sid, "old")
    slots._set_branch_run_execution(sid, "old", execution_id="old-exec", status_version=1)
    assert slots._release_session_occupancy_for_execution({"session_id": sid, "execution_id": "old-exec"})
    assert slots._try_reserve_run(sid, "new")
    slots._set_branch_run_execution(sid, "new", execution_id="new-exec", status_version=1)
    frames = []
    monkeypatch.setattr(slots, "_broadcast", lambda message, *a, **kw: frames.append(json.loads(message)))
    ServerRunSlot().finish(sid, "old", execution_id="old-exec")
    assert frames[-1]["type"] == "running_task_clear"
    assert frames[-1]["data"]["execution_id"] == "old-exec"
    assert slots._run_identity(sid)["execution_id"] == "new-exec"


@pytest.fixture
def goal_form(tmp_path, monkeypatch):
    """The public function entry with real Goal persistence and the runner held before activation."""
    from types import SimpleNamespace

    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.routes.chat import run_agent_method_call
    from openprogram.programs.tools.planning import goal as goals
    from openprogram.programs.tools.planning.goal import chat
    from openprogram.runtime.context.session_database import SessionDB
    from tests.component.execution.control.test_stop_by_request import SESSION, _world

    db = SessionDB(tmp_path / "sessions")
    db.create_session(SESSION, "main")
    store, service = _world(tmp_path, monkeypatch)
    monkeypatch.setattr(goals, "_db", lambda: db)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(server, "_get_or_create_session", lambda sid: {"id": sid})
    monkeypatch.setattr(server.runtime_management, "_enabled_model_keys", lambda: ["test:model"])
    monkeypatch.setattr(goals, "_emit_goal_update", lambda *a: None)
    reached = threading.Event()
    hold = chat._hold_run_slot
    monkeypatch.setattr(chat, "_hold_run_slot", lambda *args: reached.set() or False)

    def submit(text="test", request_id="req-1", **options):
        return run_agent_method_call(
            "goal", {"prompt": text}, session_id=SESSION, client_request_id=request_id, **options)

    try:
        yield SimpleNamespace(sid=SESSION, submit=submit, store=store, service=service,
                              reached=reached, goals=goals, chat=chat, server=server, hold=hold)
    finally:
        db.close()


@pytest.mark.parametrize("stop_first", [False, True])
def test_goal_form_binds_the_initial_execution_to_its_request_and_stop(goal_form, stop_first):
    from tests.component.execution.control.test_stop_by_request import _activate, _stop, _submit

    form = goal_form
    if stop_first:
        command, _ = _submit(_stop())
        assert command["status"] == "marked"
    first = form.submit()
    assert form.reached.wait(5)
    eid = first["execution_id"]
    assert form.store.execution_for_request(form.sid, "req-1") == eid
    goal = form.goals.load_goal(form.sid)
    assert goal["execution_id"] == eid
    assert goal["text"] == "test"
    assert goal["phase"] == "queued"
    assert form.sid not in form.server._running_tasks
    for text, code in (("test", "request_admitted"), ("changed", "request_conflict")):
        response = form.submit(text)
        assert response["status_code"] == 409
        assert response["code"] == code
        assert response["execution_id"] == eid
        assert response["original_msg_id"] == first["msg_id"]
        assert "retry_query" not in response
    if stop_first:
        assert _activate(form.store, form.service, eid)
    else:
        command, _ = _submit(_stop())
        assert command.execution_id == eid
    assert form.store.get_execution(eid).status.value == "cancelled"
    assert form.submit()["status"] == "cancelled"
    assert [row.execution_id for row in form.store.list_for_session(form.sid)] == [eid]


def test_goal_form_reserves_before_creating_and_never_replaces_a_concurrent_request(goal_form, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from tests.component.execution.control.test_stop_by_request import _stop, _submit

    form = goal_form
    entered, release = threading.Event(), threading.Event()
    start = form.chat.start_from_controls

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return start(*args, **kwargs)

    monkeypatch.setattr(form.chat, "start_from_controls", held)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(form.submit)
        try:
            assert entered.wait(5)
            repeat = form.submit()
            assert repeat["code"] == "request_pending"
            assert "execution_id" not in repeat
            assert form.submit("another", "new")["code"] == "run_active"
            assert form.goals.load_goal(form.sid)["text"] == "test"
        finally:
            release.set()
        result = first.result(timeout=10)
    assert form.reached.wait(5)
    assert form.submit()["execution_id"] == result["execution_id"]
    _submit(_stop())


def test_goal_form_transfers_the_reserved_slot_to_its_real_goal_runner(goal_form, monkeypatch):
    """Force adoption to start before the form returns its provisional slot."""
    from openprogram.interfaces.server.server_runtime.session_lifecycle import ServerRunSlot
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
    from openprogram.runtime.conversation.run_control import run_slot
    from tests.component.execution.control.test_stop_by_request import _stop, _submit

    form = goal_form
    attempted, active, release, finished = (threading.Event() for _ in range(4))
    release_slot = form.server._release_run_reservation

    class Slot(ServerRunSlot):
        def adopt(self, sid, owner, **kwargs):
            result = super().adopt(sid, owner, **kwargs)
            attempted.set()
            return result

        def finish(self, sid, owner, **kwargs):
            super().finish(sid, owner, **kwargs)
            finished.set()

    def return_slot(sid, owner):
        assert attempted.wait(5)
        release_slot(sid, owner)

    async def activate(self, admission):
        active.set()
        assert await asyncio.to_thread(release.wait, 8)

    monkeypatch.setattr(run_slot, "_port", Slot())
    monkeypatch.setattr(form.server, "_release_run_reservation", return_slot)
    monkeypatch.setattr(form.chat, "_hold_run_slot", form.hold)
    monkeypatch.setattr(CanonicalAgentAdapter, "activate", activate)
    try:
        first = form.submit()
        assert active.wait(5)
        with form.server._running_tasks_lock:
            task = form.server._running_tasks[form.sid]
            assert task["msg_id"] == first["msg_id"]
            assert task["execution_id"] == first["execution_id"]
            assert not task.get("_reserved")
        response = form.submit()
        assert response["code"] == "request_admitted"
        assert response["execution_id"] == first["execution_id"]
        command, _ = _submit(_stop())
        assert command.execution_id == first["execution_id"]
    finally:
        release.set()
    assert finished.wait(5)
    assert form.sid not in form.server._running_tasks


def test_function_http_normalizes_structured_receipts_and_checks_authority_before_lookup(
    goal_form, monkeypatch,
):
    from fastapi import FastAPI
    from openprogram.interfaces.server.routes import chat
    from openprogram.interfaces.server import rbac
    from tests.component.execution.control.test_stop_by_request import _stop, _submit
    from tests.support.owner_client import owner_client

    form = goal_form
    app = FastAPI()
    chat.register(app)
    client = owner_client(app)
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    body = {"session_id": form.sid, "kwargs": {"prompt": "test"},
            "client_request_id": "req-1", "response_format": schema}
    path = "/api/function/goal"
    first = client.post(path, json=body)
    assert first.status_code == 200, first.text
    assert form.reached.wait(5)
    eid = first.json()["execution_id"]
    try:
        assert form.store.execution_for_request(form.sid, "req-1") == eid
        explicit = {"type": "json_schema", "schema": schema, "strict": True}
        replay = client.post(path, json={**body, "response_format": explicit})
        assert replay.status_code == 409
        assert replay.json()["code"] == "request_admitted"
        assert replay.json()["execution_id"] == eid
        conflict = client.post(path, json={**body, "response_format": {**explicit, "strict": False}})
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "request_conflict"
        monkeypatch.setattr(rbac, "authorize_session_tenant", lambda *a, **kw: (False, None))
        monkeypatch.setattr(form.server, "repeated_request_refusal",
                            lambda *a, **kw: pytest.fail("read the receipt before authorization"))
        denied = client.post(path, json=body)
        assert denied.status_code == 403
        assert eid not in denied.text
    finally:
        _submit(_stop())


@pytest.mark.parametrize("override", [
    {"project_id": "other"}, {"origin_window_id": "window"},
    {"surface_ref": {"tab_id": "other", "window_id": "window"}},
    {"anchor_msg_id": "changed"}, {"retry_of": "another"}, {"fork_of_node": "fork-2"},
])
def test_function_execution_inputs_are_part_of_the_receipt(goal_form, override):
    from tests.component.execution.control.test_stop_by_request import _stop, _submit

    form = goal_form
    first = form.submit()
    try:
        assert form.reached.wait(5)
        response = form.submit(**override)
        assert response["code"] == "request_conflict"
        assert response["execution_id"] == first["execution_id"]
        assert form.goals.load_goal(form.sid)["text"] == "test"
    finally:
        _submit(_stop())


def test_receipt_survives_model_and_tool_availability_changes(goal_form, monkeypatch):
    from openprogram.programs._host import runtime
    from tests.component.execution.control.test_stop_by_request import _stop, _submit

    form = goal_form
    first = form.submit()
    try:
        assert form.reached.wait(5)
        monkeypatch.setattr(form.server.runtime_management, "_enabled_model_keys", lambda: [])
        assert form.submit()["code"] == "request_admitted"
        assert form.submit(request_id="another")["code"] == "no_model"
        monkeypatch.setattr(runtime, "get", lambda _name: None)
        assert form.submit()["execution_id"] == first["execution_id"]
        assert form.submit(request_id="another")["status_code"] == 404
    finally:
        _submit(_stop())


def test_chat_receipt_uses_the_same_normalized_schema_semantics(real_agent_chat):
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat
    from tests.component.execution.control.test_stop_by_request import _stop, _submit

    h = real_agent_chat
    _submit(_stop(session_id=h.session_id), bound_session=h.session_id)
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}

    def send(output):
        ws = _WebSocket()
        asyncio.run(handle_chat(ws, {
            "session_id": h.session_id, "client_request_id": "req-1",
            "permission_mode": "bypass", "text": "test", "response_format": output,
        }))
        return ws.frames

    eid = _ack(send(schema))["execution_id"]
    _wait(lambda: h.store.get_execution(eid).status.value == "cancelled")
    explicit = {"type": "json_schema", "schema": schema, "strict": True}
    _repeat(send(explicit), "req-1", eid)
    _repeat(send({**explicit, "strict": False}), "req-1", eid, conflict=True)
    assert h.provider.call_count == 0


def test_structured_function_receipt_survives_actual_forced_tool_admission(goal_form, monkeypatch, tmp_path):
    """Keep model activation isolated while exercising the ordinary function and execution input."""
    from types import SimpleNamespace

    from openprogram.interfaces.server.routes import chat
    from openprogram.models.providers.structured_output import normalize_response_format
    from openprogram.programs._host import runtime
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
    from tests.component.execution.control.test_stop_by_request import _activate, _stop, _submit

    form = goal_form
    monkeypatch.setattr(runtime, "get", lambda _: SimpleNamespace(_is_agent_method=True))
    monkeypatch.setattr(chat, "_resolve_work_dir", lambda sid: str(tmp_path))
    monkeypatch.setattr(form.server.runtime_management, "_resolve_session_provider_model",
                        lambda conv: ("test-provider", "test-model"))
    stopped = threading.Event()

    async def stop_before_provider(self, admission, **kwargs):
        assert await asyncio.to_thread(_activate, form.store, form.service, admission.execution_id)
        stopped.set()
        return None

    monkeypatch.setattr(CanonicalAgentAdapter, "activate", stop_before_provider)
    _submit(_stop())
    output = normalize_response_format({"type": "object", "properties": {"ok": {"type": "boolean"}}})

    def send(**options):
        return chat.run_agent_method_call("example", {"arg": 1}, form.sid,
                                          response_format=output, client_request_id="req-1", **options)

    first = send()
    assert "execution_id" in first, first
    assert stopped.wait(5)
    _wait(lambda: not form.server._is_run_active(form.sid))
    eid = first["execution_id"]
    assert form.store.get_agent_turn_input(eid)["response_format"]["schema"] == output.schema
    monkeypatch.setattr(form.server.runtime_management, "_enabled_model_keys", lambda: [])
    assert send()["code"] == "request_admitted"
    assert send(project_id="another")["code"] == "request_conflict"
    assert [row.execution_id for row in form.store.list_for_session(form.sid)] == [eid]


def test_local_command_keeps_its_original_chat_identity_when_dispatching_a_function(goal_form, monkeypatch):
    from types import SimpleNamespace

    from openprogram.interfaces.server.websocket_actions.chat import handle_chat, turn_local_command
    from tests.component.execution.control.test_stop_by_request import _stop, _submit

    form = goal_form
    calls = []

    def invoke(context, args):
        calls.append(args)
        return {"invoke": {"name": "goal", "kwargs": {"prompt": "test"}}}

    def send(text):
        ws = _WebSocket()
        asyncio.run(handle_chat(ws, {"text": text, "session_id": form.sid, "client_request_id": "req-1"}))
        return ws.frames

    monkeypatch.setattr(form.server, "_get_or_create_session", lambda sid, **kwargs: {"id": sid})
    monkeypatch.setattr(turn_local_command, "_resolve_local_command", lambda text, sid: SimpleNamespace(
        kind="local", command_name="start", raw_args=text, local_handler=invoke))
    first = _ack(send("/start test"))
    try:
        assert form.reached.wait(5)
        assert first["function_run"] is True
        _repeat(send("/start test"), "req-1", first["execution_id"])
        _repeat(send("/start changed"), "req-1", first["execution_id"], conflict=True)
        assert calls == ["/start test"]
    finally:
        _submit(_stop())
