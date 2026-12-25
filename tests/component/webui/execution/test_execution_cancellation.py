"""WebSocket and reload contracts for execution cancellation."""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from openprogram.state.store.session.nodes import Call, ROLE_CODE
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.runtime.execution import AttemptStore, ExecutionStore, RuntimeControlService
from openprogram.runtime.execution.driver import DriverRegistry
from openprogram.runtime.execution.model import CapabilitySet, ExecutionStatus
from openprogram.state.store import SessionNodeWriter
from openprogram.state.store.session.session_store import SessionStore
from tests.support.needs import node


class FakeWS:
    def __init__(self) -> None:
        self.frames: list[dict] = []
        self.scope = {
            "state": {"authority": owner_authority("owner/install/0123456789abcdef")},
        }

    async def send_text(self, text: str) -> None:
        self.frames.append(json.loads(text))


def _canonical_execution(
    tmp_path,
    *,
    execution_id="exec-web-cancel",
    source="test",
    **request,
):
    store = ExecutionStore(tmp_path / "executions.sqlite3")
    revision = store.create_revision(
        revision_id=f"revision-{execution_id}",
        manifest={"entrypoint": "agent"},
    )
    record = store.admit_execution(
        execution_id=execution_id,
        run_id=f"run-{execution_id}",
        session_id="session-canonical",
        revision_id=revision.revision_id,
        input_ref=f"agent-turn:{execution_id}",
        input_hash="hash",
        entrypoint="openprogram.runtime.conversation.production_driver:AgentProductionDriver",
        trusted_actor={"subject": "test", "session_id": "session-canonical"},
        config_snapshot_ref="test",
        user_message_id="user-canonical",
        assistant_message_id=None,
        capabilities=CapabilitySet(),
        agent_turn_payload={
            "version": 1,
            "kind": "chat",
            "request": {
                "user_text": "cancel me",
                "agent_id": "main",
                "source": source,
                **request,
            },
        },
    )
    return store, record


def _reach(store, record, status):
    """Bring the turn to ``status`` with the attempt a turn has there."""
    if status is record.status:
        return record
    if status is ExecutionStatus.RUNNING:
        attempts = AttemptStore(store)
        leased, reserved = attempts.lease(
            record.execution_id, expected_version=record.status_version, owner_id="test")
        return attempts.activate(leased.attempt_id, generation=leased.generation,
                                 expected_execution_version=reserved.status_version)[1]
    with store._transaction() as tables:
        return store._transition_execution(
            tables, record.execution_id, expected_version=record.status_version, target=status,
            reason_code=None, clear_owner=status in (ExecutionStatus.PAUSED, ExecutionStatus.CANCELLED))


def _patch_canonical_store(monkeypatch, store):
    service = RuntimeControlService(store, AttemptStore(store), DriverRegistry())
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: store)
    monkeypatch.setattr(
        "openprogram.runtime.execution.default_control_service", lambda: service
    )
    return service


def test_ws_execution_cancel_returns_canonical_status_and_releases_occupancy(
    tmp_path,
    monkeypatch,
):
    store, record = _canonical_execution(tmp_path)
    _patch_canonical_store(monkeypatch, store)
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions import runtime

    released: list[str] = []
    emitted: list[dict] = []
    monkeypatch.setattr("openprogram.runtime.events.emit_ws_frame", emitted.append)
    broadcasts: list[dict] = []
    monkeypatch.setattr(
        server,
        "_release_session_occupancy_for_execution",
        lambda execution: released.append(execution["execution_id"]),
    )
    monkeypatch.setattr(
        server,
        "_broadcast",
        lambda payload: broadcasts.append(json.loads(payload)),
    )
    ws = FakeWS()

    asyncio.run(
        runtime.ACTIONS["execution.cancel"](
            ws,
            {
                "type": "execution.command",
                "action": "execution.cancel",
                "command_id": "cancel-web-1",
                "execution_id": record.execution_id,
                "expected_version": record.status_version,
            },
        )
    )

    execution = store.get_execution(record.execution_id)
    assert execution is not None
    assert execution.status is ExecutionStatus.CANCELLED
    update = next(frame for frame in broadcasts if frame["type"] == "execution.updated")
    assert update["execution"]["execution_id"] == record.execution_id
    assert update["event_cursor"]["execution_id"] == record.execution_id
    assert update["data"]["execution"] == update["execution"]
    assert update["data"]["event_cursor"] == update["event_cursor"]
    command = next(
        frame for frame in ws.frames if frame["type"] == "execution.command.updated"
    )
    assert command["command"]["status"] == "applied"
    assert released == [record.execution_id]
    assert not any(frame["type"] == "error" for frame in ws.frames)

    # Repeating the exact cancel is idempotent after the terminal transition.
    asyncio.run(
        runtime.ACTIONS["execution.cancel"](
            ws,
            {
                "type": "execution.command",
                "action": "execution.cancel",
                "command_id": "cancel-web-1",
                "execution_id": record.execution_id,
                "expected_version": record.status_version,
            },
        )
    )
    assert not any(frame["type"] == "error" for frame in ws.frames)

    asyncio.run(
        runtime.ACTIONS["execution.cancel"](
            ws,
            {
                "type": "execution.command",
                "action": "execution.cancel",
                "command_id": "cancel-web-stale",
                "execution_id": record.execution_id,
                "expected_version": 999,
            },
        )
    )
    # A stop of an ended execution, whatever version it names, is answered
    # with the final state: not a refusal, and no command is written.
    ended = ws.frames[-2]["command"]
    assert ended["status"] == "already_terminal"
    assert ended["latest_snapshot"]["status_version"] == execution.status_version
    assert store.get_command("cancel-web-stale") is None


def test_ws_rejected_control_does_not_publish_an_unauthorized_snapshot(
    tmp_path,
    monkeypatch,
):
    store, record = _canonical_execution(tmp_path, execution_id="exec-private")
    _patch_canonical_store(monkeypatch, store)
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions import runtime

    broadcasts: list[dict] = []
    monkeypatch.setattr(
        server,
        "_broadcast",
        lambda payload: broadcasts.append(json.loads(payload)),
    )
    ws = FakeWS()
    ws.scope = {"state": {}}

    asyncio.run(
        runtime.ACTIONS["execution.cancel"](
            ws,
            {
                "type": "execution.command",
                "action": "execution.cancel",
                "command_id": "cancel-private",
                "execution_id": record.execution_id,
                "expected_version": record.status_version,
            },
        )
    )

    assert len(ws.frames) == 1
    assert ws.frames[0]["type"] == "execution.command.updated"
    assert ws.frames[0]["command"]["rejection_code"] == "unauthorized"
    assert "execution" not in ws.frames[0]
    assert "execution" not in ws.frames[0]["data"]
    assert broadcasts == []


def test_http_execution_cancel_returns_canonical_status_and_body(
    tmp_path,
    monkeypatch,
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    store, record = _canonical_execution(tmp_path, execution_id="exec-http-cancel")
    _patch_canonical_store(monkeypatch, store)
    from openprogram.interfaces.server.routes.execution import lifecycle

    released: list[str] = []
    emitted: list[dict] = []
    monkeypatch.setattr(lifecycle, "emit_ws_frame", emitted.append)
    monkeypatch.setattr("openprogram.runtime.events.emit_ws_frame", emitted.append)
    monkeypatch.setattr(
        "openprogram.interfaces.server.server._release_session_occupancy_for_execution",
        lambda execution: released.append(execution["execution_id"]),
    )
    app = FastAPI()
    app.state.owner_auth = type(
        "OwnerAuth",
        (),
        {
            "authority": owner_authority("owner/install/0123456789abcdef"),
        },
    )()
    lifecycle.register(app)
    response = TestClient(app).post(
        "/api/execution/cancel",
        json={
            "type": "execution.command",
            "action": "execution.cancel",
            "command_id": "cancel-http-1",
            "execution_id": record.execution_id,
            "expected_version": record.status_version,
        },
    )

    assert response.status_code == 200
    result = response.json()
    body = result["execution"]
    assert body["execution_id"] == record.execution_id
    assert body["status"] == "cancelled"
    assert result["command"]["status"] == "applied"
    update = next(
        frame
        for frame in emitted
        if frame["type"] == "execution.updated"
        and frame.get("event_cursor", {}).get("execution_id") == record.execution_id
    )
    assert update["event_cursor"]["execution_id"] == record.execution_id
    assert update["data"]["execution"] == update["execution"]
    assert update["data"]["event_cursor"] == update["event_cursor"]
    assert released == [record.execution_id]
    repeated = TestClient(app).post(
        "/api/execution/cancel",
        json={
            "type": "execution.command",
            "action": "execution.cancel",
            "command_id": "cancel-http-1",
            "execution_id": record.execution_id,
            "expected_version": record.status_version,
        },
    )
    assert repeated.status_code == 200
    assert repeated.json()["execution"]["status"] == "cancelled"

    stale = TestClient(app).post(
        "/api/execution/cancel",
        json={
            "type": "execution.command",
            "action": "execution.cancel",
            "command_id": "cancel-http-stale",
            "execution_id": record.execution_id,
            "expected_version": 999,
        },
    )
    assert stale.status_code == 200
    assert stale.json()["command"]["status"] == "already_terminal"
    latest = store.get_execution(record.execution_id)
    assert latest is not None
    assert (
        stale.json()["command"]["latest_snapshot"]["status_version"]
        == latest.status_version
    )


@pytest.mark.parametrize("quiet_seconds", [0, 600])
def test_reload_checks_foreground_thread_liveness_and_preserves_cancel_identity(
    tmp_path,
    monkeypatch,
    quiet_seconds,
):
    import time
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions.session import handle_load_session
    from openprogram.runtime.conversation.run_control import (
        register_active_runtime,
        unregister_active_runtime,
    )

    sessions = SessionStore(tmp_path / "reload-sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: sessions)
    monkeypatch.setattr(
        "openprogram.state.store.session.session_store.shared._default_store", sessions
    )
    execution_store = ExecutionStore(tmp_path / "reload-executions.sqlite3")
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: execution_store)
    monkeypatch.setattr(server, "_get_provider_info", lambda sid=None: {})
    monkeypatch.setattr(server, "refresh_context_stats", lambda sid: None)
    monkeypatch.setattr(server, "_broadcast", lambda payload: None)
    sid = "reload-thread-liveness"
    sessions.create_session(sid, "main")
    with server._sessions_lock:
        server._sessions[sid] = {"id": sid}
    release = threading.Event()
    worker = threading.Thread(target=release.wait)
    register_active_runtime(sid, worker)
    try:
        # Registration precedes start: this handoff must still block admission.
        assert server._is_run_active(sid)
        assert not server._try_reserve_run(sid, "other-user")
        worker.start()
        with server._running_tasks_lock:
            server._running_tasks[sid] = {
                "msg_id": "user-1",
                "func_name": "agent",
                "execution_id": "execution-quiet",
                "status_version": 7,
                "started_at": time.time() - quiet_seconds,
                "last_event_at": time.time() - quiet_seconds,
            }
        ws = FakeWS()
        asyncio.run(handle_load_session(ws, {"session_id": sid}))
        loaded = next(f["data"] for f in ws.frames if f["type"] == "session_loaded")
        assert loaded["run_active"] is True
        replay = next(
            (f["data"] for f in ws.frames if f["type"] == "running_task"), None
        )
        assert replay is not None, (
            "quiet live executions retain their cancellation controls"
        )
        assert (replay["execution_id"], replay["status_version"]) == (
            "execution-quiet",
            7,
        )
        assert server._is_run_active(sid)
    finally:
        release.set()
        if worker.ident is not None:
            worker.join(timeout=5)
        unregister_active_runtime(sid)
        with server._running_tasks_lock:
            server._running_tasks.pop(sid, None)
        with server._sessions_lock:
            server._sessions.pop(sid, None)


def test_reload_prunes_completed_orphan_foreground_thread(tmp_path, monkeypatch):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions.session import handle_load_session
    from openprogram.runtime.conversation.run_control import (
        register_active_runtime,
        unregister_active_runtime,
    )

    sessions = SessionStore(tmp_path / "orphan-sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: sessions)
    monkeypatch.setattr(
        "openprogram.state.store.session.session_store.shared._default_store", sessions
    )
    execution_store = ExecutionStore(tmp_path / "orphan-executions.sqlite3")
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: execution_store)
    monkeypatch.setattr(server, "_get_provider_info", lambda sid=None: {})
    monkeypatch.setattr(server, "refresh_context_stats", lambda sid: None)
    monkeypatch.setattr(server, "_broadcast", lambda payload: None)
    sid = "reload-completed-orphan"
    sessions.create_session(sid, "main")
    with server._sessions_lock:
        server._sessions[sid] = {"id": sid}
    worker = threading.Thread(target=lambda: None)
    worker.start()
    worker.join(timeout=30)
    assert not worker.is_alive()
    register_active_runtime(sid, worker)
    try:
        for _ in range(2):
            ws = FakeWS()
            asyncio.run(handle_load_session(ws, {"session_id": sid}))
            loaded = next(f["data"] for f in ws.frames if f["type"] == "session_loaded")
            assert loaded["run_active"] is False
            assert not any(f["type"] == "running_task" for f in ws.frames)
        assert server._try_reserve_run(sid, "new-user"), (
            "orphan cleanup permits a new turn"
        )
    finally:
        unregister_active_runtime(sid)
        with server._running_tasks_lock:
            server._running_tasks.pop(sid, None)
        with server._sessions_lock:
            server._sessions.pop(sid, None)


def test_orphan_cleanup_preserves_new_reservation(monkeypatch):
    from openprogram.interfaces.server import server as s
    from openprogram.runtime.conversation.run_control import (
        register_active_runtime,
        unregister_active_runtime,
    )

    sid = "orphan-cleanup-replacement"
    old = threading.Thread(target=lambda: None)
    old.start()
    old.join(timeout=30)
    assert not old.is_alive()
    register_active_runtime(sid, old)
    s._running_tasks[sid] = {"msg_id": "old", "func_name": "agent"}
    original = s._has_active_runtime
    injected = False

    def check(session):
        nonlocal injected
        result = original(session)
        if not result and not injected:
            injected = True
            # Another observer runs after the first liveness result, before
            # its caller acquires the running-task lock for stale cleanup.
            assert s._try_reserve_run(sid, "new")
        return result

    monkeypatch.setattr(s, "_has_active_runtime", check)
    monkeypatch.setattr(s, "_emit_running_task_event", lambda *a, **kw: None)
    try:
        assert s._is_run_active(sid)
        assert s._running_tasks.get(sid, {}).get("msg_id") == "new"
    finally:
        s._running_tasks.pop(sid, None)
        unregister_active_runtime(sid)


@pytest.mark.parametrize(
    "source,request_fields,foreground",
    [
        ("web", {}, True),
        ("mcp", {"interaction": "non-interactive"}, True),
        ("web", {"background": True, "advance_head": False}, False),
    ],
)
def test_canonical_continuation_restores_hydration_and_live_controls(
    tmp_path,
    monkeypatch,
    source,
    request_fields,
    foreground,
):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions.session import handle_load_session
    from openprogram.runtime.execution.event_effects import ExecutionEventEffects

    executions, record = _canonical_execution(
        tmp_path, source=source, **request_fields
    )
    _patch_canonical_store(monkeypatch, executions)
    sessions = SessionStore(tmp_path / "foreground-sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: sessions)
    monkeypatch.setattr(
        "openprogram.state.store.session.session_store.shared._default_store", sessions
    )
    monkeypatch.setattr(server, "_get_provider_info", lambda sid=None: {})
    monkeypatch.setattr(server, "refresh_context_stats", lambda sid: None)
    transport_frames = []
    monkeypatch.setattr(
        server,
        "_broadcast",
        lambda payload: transport_frames.append(json.loads(payload)),
    )
    frames = []
    monkeypatch.setattr("openprogram.runtime.events.emit_ws_frame", frames.append)
    dispatcher = ExecutionEventEffects(executions, after=0)
    sid = record.session_id
    sessions.create_session(sid, "main")
    with server._sessions_lock:
        server._sessions[sid] = {"id": sid}
    try:
        # No transport thread or in-memory task survives a durable wait.
        for status in (
            ExecutionStatus.QUEUED,
            ExecutionStatus.RUNNING,
            ExecutionStatus.PAUSING,
            ExecutionStatus.PAUSED,
            ExecutionStatus.RUNNING,
            ExecutionStatus.CANCELLING,
            ExecutionStatus.CANCELLED,
        ):
            record = _reach(executions, record, status)
            active = foreground and status not in {
                ExecutionStatus.PAUSED,
                ExecutionStatus.CANCELLED,
            }
            ws = FakeWS()
            asyncio.run(handle_load_session(ws, {"session_id": sid}))
            loaded = next(f["data"] for f in ws.frames if f["type"] == "session_loaded")
            assert loaded["run_active"] is active
            replay = next(
                (f["data"] for f in ws.frames if f["type"] == "running_task"), None
            )
            assert (replay is not None) is active
            if active:
                assert replay["execution_id"] == record.execution_id
                assert replay["status_version"] == record.status_version
                assert not server._try_reserve_run(sid, "another-turn")
                server._emit_running_task_event(
                    sid, cleared_execution_id=record.execution_id
                )
                assert transport_frames[-1]["type"] == "running_task", (
                    "late transport cleanup preserves a resumed execution"
                )
                assert (
                    transport_frames[-1]["data"]["status_version"]
                    == record.status_version
                )
            dispatcher.drain()
            projected = frames[-1]["data"].get("foreground_task")
            assert (projected is not None) is active
            if active:
                assert projected["execution_id"] == record.execution_id
                assert projected["status_version"] == record.status_version
                from openprogram.interfaces.server.websocket_actions.runtime import handle_execution_replay

                replay_ws = FakeWS()
                asyncio.run(
                    handle_execution_replay(
                        replay_ws,
                        {
                            "execution_id": record.execution_id,
                            "after_sequence": 0,
                        },
                    )
                )
                recovered = replay_ws.frames[-1]["data"]["snapshot"].get(
                    "foreground_task"
                )
                assert recovered == projected, (
                    "cursor recovery carries the same foreground controls as live projection"
                )
        assert server._try_reserve_run(sid, "after-cancel")
    finally:
        with server._sessions_lock:
            server._sessions.pop(sid, None)
        with server._running_tasks_lock:
            server._running_tasks.pop(sid, None)


def test_session_reload_replays_system_access_with_native_wait_frame(
    tmp_path,
    monkeypatch,
):
    from openprogram.runtime.execution.waits import DurableWaitStore
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions.session import handle_load_session

    session_id = "reload-system-access-frame"
    sessions = SessionStore(tmp_path / "system-access-replay-sessions")
    sessions.create_session(session_id, "main")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: sessions)
    executions = ExecutionStore(tmp_path / "system-access-replay.sqlite3")
    revision = executions.create_revision(manifest={"entrypoint": "agent"})
    execution = executions.create_execution(
        execution_id="exec-system-access-replay",
        run_id="run-system-access-replay",
        session_id=session_id,
        revision_id=revision.revision_id,
        capabilities=CapabilitySet(),
    )
    attempts = AttemptStore(executions)
    leased, reserved = attempts.lease(
        execution.execution_id,
        expected_version=execution.status_version,
        owner_id="system-access-replay-test",
    )
    attempt, execution = attempts.activate(
        leased.attempt_id,
        generation=leased.generation,
        expected_execution_version=reserved.status_version,
    )
    waits = DurableWaitStore(executions)
    ordinary = waits.open_wait(
        execution_id=execution.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        kind="approval",
        request={"prompt": "Allow this file write?", "options": ["allow", "deny"]},
        policy_snapshot={"version": 1, "kind": "approval"},
        expires_at=9_999_999_999,
        wait_id="wait-ordinary-replay",
    )
    system = waits.open_wait(
        execution_id=execution.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        kind="system_access",
        request={
            "required_capabilities": ["screen_recording"],
            "capabilities": ["screen_recording"],
        },
        policy_snapshot={"version": 1, "kind": "system_access", "on_grant": "continue"},
        expires_at=0,
        wait_id="wait-system-access-replay",
    )

    monkeypatch.setattr(
        "openprogram.state.store.session.session_store.shared._default_store", sessions
    )
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: executions)
    monkeypatch.setattr(server, "_get_provider_info", lambda sid=None: {})
    monkeypatch.setattr(server, "refresh_context_stats", lambda sid: None)
    monkeypatch.setattr(server, "_is_run_active", lambda sid: False)
    with server._sessions_lock:
        server._sessions[session_id] = {"id": session_id}

    try:
        ws = FakeWS()
        asyncio.run(handle_load_session(ws, {"session_id": session_id}))
    finally:
        with server._sessions_lock:
            server._sessions.pop(session_id, None)

    approval_frame = next(
        frame for frame in ws.frames if frame["type"] == "question.asked"
    )
    assert approval_frame["data"] == {
        "id": ordinary.wait_id,
        "session_id": session_id,
        "kind": "approval",
        "execution_id": execution.execution_id,
        "wait_generation": ordinary.claim_generation,
        "expected_version": execution.status_version,
        "allowed_scopes": None,
        "tool": None,
        "args": None,
        "risk_level": None,
        "prompt": "Allow this file write?",
        "options": ["allow", "deny"],
        "multi": False,
        "allow_custom": True,
        "detail": "",
        "schema": {},
        "questions": [],
        "created_at": ordinary.created_at,
        "expires_at": ordinary.expires_at,
    }
    assert not any(
        frame["type"] == "question.asked"
        and frame["data"].get("kind") == "system_access"
        for frame in ws.frames
    )
    system_frame = next(
        frame for frame in ws.frames if frame["type"] == "system_access.waiting"
    )
    assert system_frame == {
        "type": "system_access.waiting",
        "data": {
            "id": system.wait_id,
            "wait_id": system.wait_id,
            "kind": "system_access",
            "session_id": session_id,
            "execution_id": execution.execution_id,
            "required_capabilities": ["screen_recording"],
            "capabilities": ["screen_recording"],
            "wait_generation": system.claim_generation,
            "expected_version": execution.status_version,
            "expires_at": 0,
            "reason_code": "system_access_required",
            "live": False,
        },
    }


@node
def test_real_web_stop_envelope_is_applied_by_runtime_handler(tmp_path, monkeypatch):
    import os
    import subprocess
    from pathlib import Path
    from openprogram.interfaces.server.websocket_actions import runtime
    from openprogram.interfaces.server import server

    executions, record = _canonical_execution(tmp_path, execution_id="frontend-cancel")
    _patch_canonical_store(monkeypatch, executions)
    monkeypatch.setattr(server, "_broadcast", lambda payload: None)
    monkeypatch.setattr(
        server, "_release_session_occupancy_for_execution", lambda execution: None
    )
    root = Path(__file__).resolve().parents[4]
    output = tmp_path / "frontend-command.json"
    env = {
        **os.environ,
        "OPENPROGRAM_TEST_CANCEL_FRAME": str(output),
        "OPENPROGRAM_TEST_CANCEL_TARGET": json.dumps(
            {
                "session_id": record.session_id,
                "msg_id": "user-canonical",
                "execution_id": record.execution_id,
                "status_version": record.status_version,
            }
        ),
    }
    subprocess.run(
        [
            "node",
            "--no-warnings",
            "--experimental-strip-types",
            "--test",
            "apps/web/tests/chat/send/send-queue.test.mjs",
        ],
        cwd=root,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=100,
    )
    frame = json.loads(output.read_text())
    ws = FakeWS()
    asyncio.run(runtime.ACTIONS["execution.cancel"](ws, frame))
    command = next(
        f["command"] for f in ws.frames if f["type"] == "execution.command.updated"
    )
    assert command["status"] == "applied", command
    assert (
        executions.get_execution(record.execution_id).status
        is ExecutionStatus.CANCELLED
    )
