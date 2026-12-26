from __future__ import annotations

import asyncio
import threading
import time

import pytest
from fastapi.testclient import TestClient


async def _async_noop():
    return None


def test_canonical_execution_recovery_runs_before_legacy_dag_recovery(
    monkeypatch,
):
    from openprogram.interfaces.server import server

    events = []
    dag_done = threading.Event()

    async def recover_execution_control():
        events.append("execution")

    def reconcile_interrupted_runs(**when):
        events.append("dag")
        dag_done.set()
        return 0

    monkeypatch.setattr(server, "_recover_execution_control", recover_execution_control)
    monkeypatch.setattr(
        server, "reconcile_interrupted_runs", reconcile_interrupted_runs
    )
    monkeypatch.setattr("openprogram.extensions.mcp.load_mcp_servers", _async_noop)
    monkeypatch.setattr("openprogram.extensions.mcp.shutdown_mcp_servers", _async_noop)
    monkeypatch.setattr("openprogram.extensions.skills.watcher.start_watcher", lambda **_: None)
    monkeypatch.setattr("openprogram.extensions.plugins.autoupdate.start", lambda: None)

    app = server.create_app(owner_auth=object())

    async def run_lifespan():
        async with app.router.lifespan_context(app):
            pass

    asyncio.run(run_lifespan())

    assert dag_done.wait(timeout=30)
    assert events == ["execution", "dag"]


def test_the_mesh_starts_once_the_first_page_was_served(monkeypatch):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.server_runtime import first_page
    from openprogram.operations.mesh import use

    async def recovered():
        return None

    began = threading.Event()

    def need():
        began.set()
        return use.Need(False)

    monkeypatch.setattr(server, "_recover_execution_control", recovered)
    monkeypatch.setattr(server, "reconcile_interrupted_runs", lambda **_when: 0)
    monkeypatch.setattr(use, "need", need)
    monkeypatch.setattr("openprogram.extensions.mcp.load_mcp_servers", _async_noop)
    monkeypatch.setattr("openprogram.extensions.mcp.shutdown_mcp_servers", _async_noop)
    monkeypatch.setattr("openprogram.extensions.skills.watcher.start_watcher", lambda **_: None)
    monkeypatch.setattr("openprogram.extensions.plugins.autoupdate.start", lambda: None)
    monkeypatch.setattr(first_page, "SETTLE_SECONDS", 0.0)
    first_page.reset()

    app = server.create_app(owner_auth=object())

    async def run_lifespan():
        async with app.router.lifespan_context(app):
            assert not began.is_set()
            first_page.mark()
            assert await asyncio.to_thread(began.wait, 30)

    try:
        asyncio.run(run_lifespan())
    finally:
        first_page.reset()


def test_canonical_execution_recovery_failure_blocks_startup(monkeypatch):
    from openprogram.interfaces.server import server

    events = []

    def fail_recovery():
        raise RuntimeError("canonical recovery unavailable")

    monkeypatch.setattr("openprogram.runtime.execution.default_control_service", fail_recovery)
    monkeypatch.setattr(
        server,
        "reconcile_interrupted_runs",
        lambda **_when: events.append("dag"),
    )
    monkeypatch.setattr("openprogram.extensions.mcp.load_mcp_servers", _async_noop)
    monkeypatch.setattr("openprogram.extensions.mcp.shutdown_mcp_servers", _async_noop)
    monkeypatch.setattr("openprogram.extensions.skills.watcher.start_watcher", lambda **_: None)
    monkeypatch.setattr("openprogram.extensions.plugins.autoupdate.start", lambda: None)

    app = server.create_app(owner_auth=object())
    before = set(threading.enumerate())

    async def run_lifespan():
        async with app.router.lifespan_context(app):
            pass

    with pytest.raises(RuntimeError, match="canonical recovery unavailable"):
        asyncio.run(run_lifespan())

    assert events == []
    # No server came up, so nobody tells the changes of the list either.
    for thread in set(threading.enumerate()) - before:
        if thread.name == "session-list-sender":
            thread.join(10)
            assert not thread.is_alive()


def test_legacy_dag_recovery_does_not_block_public_lifespan(
    monkeypatch,
):
    """A legacy history lock must not delay the public health endpoint."""
    from openprogram.interfaces.server import server

    entered = threading.Event()
    released = threading.Event()
    finished = threading.Event()

    def blocked_recovery(**_when):
        entered.set()
        released.wait(timeout=5)
        finished.set()
        return 0

    monkeypatch.setattr(server, "reconcile_interrupted_runs", blocked_recovery)
    monkeypatch.setattr(server, "_recover_execution_control", _async_noop)
    monkeypatch.setattr("openprogram.extensions.mcp.load_mcp_servers", _async_noop)
    monkeypatch.setattr("openprogram.extensions.mcp.shutdown_mcp_servers", _async_noop)
    monkeypatch.setattr("openprogram.extensions.skills.watcher.start_watcher", lambda **_: None)
    monkeypatch.setattr("openprogram.extensions.plugins.autoupdate.start", lambda: None)

    app = server.create_app()
    started_at = time.monotonic()
    try:
        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            assert time.monotonic() - started_at < 2
            assert entered.wait(timeout=30)
            response = client.get("/healthz")
            assert response.status_code == 200
            assert response.json() .get("status") == "ok"
    finally:
        released.set()

    assert finished.wait(timeout=30)


def test_dag_recovery_waits_for_another_writer_of_the_record_after_health(
    tmp_path,
    monkeypatch,
):
    """A writer of a conversation's record cannot prevent the public lifespan from yielding."""
    import sqlite3

    from openprogram.runtime.execution import ExecutionStore
    from openprogram.state.store.session.session_store import SessionStore
    from openprogram.runtime.execution.projections import dag as _exec_dag
    from openprogram.interfaces.server import server

    sessions = SessionStore(tmp_path / "sessions")
    session_id = "legacy-lock-session"
    sessions.create_session(session_id, "main")
    sessions.append_after_head(session_id, {"id": "left", "role": "user", "content": "q", "status": "running", "timestamp": 1.0})
    executions = ExecutionStore(tmp_path / "executions.sqlite")
    entered = threading.Event()
    finished = threading.Event()

    def reconcile_interrupted_runs(**when):
        entered.set()
        result = _exec_dag.reconcile_interrupted_runs(**when)
        finished.set()
        return result

    monkeypatch.setattr(
        server, "reconcile_interrupted_runs", reconcile_interrupted_runs
    )
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: sessions)
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: executions)
    monkeypatch.setattr(server, "_recover_execution_control", _async_noop)
    monkeypatch.setattr("openprogram.extensions.mcp.load_mcp_servers", _async_noop)
    monkeypatch.setattr("openprogram.extensions.mcp.shutdown_mcp_servers", _async_noop)
    monkeypatch.setattr("openprogram.extensions.skills.watcher.start_watcher", lambda **_: None)
    monkeypatch.setattr("openprogram.extensions.plugins.autoupdate.start", lambda: None)

    record, = tmp_path.rglob("record.sqlite")
    writer = sqlite3.connect(record, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        app = server.create_app()
        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            assert entered.wait(timeout=30)
            response = client.get("/healthz")
            assert response.status_code == 200
            assert response.json() .get("status") == "ok"
            assert not finished.wait(timeout=0.1)
            writer.execute("ROLLBACK")
            assert finished.wait(timeout=30)
    finally:
        writer.close()


def test_dag_recovery_preserves_canonical_paused_execution_after_wait_resolution(
    tmp_path,
    monkeypatch,
):
    """A resolved wait can leave a paused execution before continuation owns it."""
    from openprogram.state.store.session.nodes import Call, ROLE_CODE
    from openprogram.runtime.execution import CapabilitySet, ExecutionStore
    from openprogram.runtime.execution.attempts import AttemptStore
    from openprogram.state.store import SessionNodeWriter
    from openprogram.state.store.session.session_store import SessionStore
    from openprogram.runtime.execution.projections import dag as _exec_dag
    from openprogram.runtime.execution.model import ExecutionStatus

    sessions = SessionStore(tmp_path / "sessions")
    sessions.create_session("system-recovery", "main")
    sessions.update_session("system-recovery", status="running")
    sessions.update_session("system-recovery", status="running")
    SessionNodeWriter(sessions, "system-recovery").append(
        Call(
            id="assistant-system-recovery",
            role=ROLE_CODE,
            name="agentic_workflow",
            output="",
            metadata={"status": "running", "execution_kind": "agent_method"},
        )
    )
    # Before the first run is written: the runs go into the record of the store in use.
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: sessions)
    executions = ExecutionStore(tmp_path / "executions.sqlite")
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: executions)
    revision = executions.create_revision(manifest={"entrypoint": "agent"})
    execution = executions.admit_execution(
        execution_id="execution-system-recovery",
        run_id="run-system-recovery",
        session_id="system-recovery",
        revision_id=revision.revision_id,
        input_ref="input:system-recovery",
        input_hash="hash:system-recovery",
        entrypoint="openprogram.runtime.conversation.production_driver:AgentProductionDriver",
        trusted_actor={"subject": "owner"},
        config_snapshot_ref="config:system-recovery",
        assistant_message_id="assistant-system-recovery",
        capabilities=CapabilitySet(pause=True),
    )
    executions.transition_execution(
        execution.execution_id,
        expected_version=execution.status_version,
        target=ExecutionStatus.PAUSED,
        reason_code="system_access_required",
    )
    current_node_id = "assistant-current-recovery"
    SessionNodeWriter(sessions, "system-recovery").append(
        Call(
            id=current_node_id,
            role=ROLE_CODE,
            name="agentic_workflow",
            output="",
            metadata={"status": "running", "execution_kind": "agent_method"},
        )
    )
    current = executions.admit_execution(
        execution_id="execution-current-recovery",
        run_id="run-current-recovery",
        session_id="system-recovery",
        revision_id=revision.revision_id,
        input_ref="input:current-recovery",
        input_hash="hash:current-recovery",
        entrypoint="openprogram.runtime.conversation.production_driver:AgentProductionDriver",
        trusted_actor={"subject": "owner"},
        config_snapshot_ref="config:current-recovery",
        assistant_message_id=current_node_id,
        capabilities=CapabilitySet(pause=True),
    )
    current_attempts = AttemptStore(executions)
    leased, reserved = current_attempts.lease(
        current.execution_id,
        expected_version=current.status_version,
        owner_id="current-worker",
        attempt_id="current-attempt",
    )
    _current_attempt, current = current_attempts.activate(
        leased.attempt_id,
        generation=leased.generation,
        expected_execution_version=reserved.status_version,
    )

    _exec_dag.reconcile_interrupted_runs()

    node = sessions.get_nodes("system-recovery")[0]
    assert node.metadata["status"] == "paused"
    assert node.metadata.get("error") is None
    assert node.output == ""
    current_node = next(
        item
        for item in sessions.get_nodes("system-recovery")
        if item.id == current_node_id
    )
    assert current_node.metadata["status"] == "running"
    assert sessions.get_session("system-recovery")["status"] == "running"


def test_projection_cleans_only_synthetic_marker_and_preserves_cancel_output():
    from types import SimpleNamespace

    from openprogram.state.store.session.nodes import Call, ROLE_CODE
    from openprogram.runtime.execution.model import ExecutionStatus
    from openprogram.runtime.execution.projections import dag as _exec_dag

    node = Call(
        id="cancelled-system-recovery",
        role=ROLE_CODE,
        output="user-visible cancellation output",
        metadata={
            "status": "interrupted",
            "error": "Worker restarted before this turn finished",
            "interrupted_at": 2.0,
            "reason_code": "cancel.user",
        },
    )
    updates = []

    class _Shim:
        def update(self, node_id, **fields):
            updates.append((node_id, fields))

    changed = _exec_dag._repair_canonical_node(
        node,
        SimpleNamespace(status=ExecutionStatus.CANCELLED),
        _Shim(),
    )

    assert changed is True
    assert updates == [
        (
            "cancelled-system-recovery",
            {
                "metadata": {
                    "status": "cancelled",
                    "error": None,
                    "error_type": None,
                    "interrupted_at": None,
                }
            },
        )
    ]
    assert node.output == "user-visible cancellation output"


def test_projection_leaves_real_canonical_interruption_unchanged():
    from types import SimpleNamespace

    from openprogram.state.store.session.nodes import Call, ROLE_CODE
    from openprogram.runtime.execution.model import ExecutionStatus
    from openprogram.runtime.execution.projections import dag as _exec_dag

    node = Call(
        id="real-interruption",
        role=ROLE_CODE,
        output="real interruption output",
        metadata={"status": "interrupted", "error": "process crashed"},
    )
    updates = []

    class _Shim:
        def update(self, node_id, **fields):
            updates.append((node_id, fields))

    assert (
        _exec_dag._repair_canonical_node(
            node,
            SimpleNamespace(status=ExecutionStatus.INTERRUPTED),
            _Shim(),
        )
        is False
    )
    assert updates == []


@pytest.mark.parametrize("shared_parent", [False, True])
def test_hydration_projects_cancelled_wait_without_erasing_output(
    tmp_path, monkeypatch, shared_parent
):
    from openprogram.state.store.session.nodes import Call, ROLE_CODE
    from openprogram.runtime.execution import CapabilitySet, ExecutionStore
    from openprogram.runtime.execution.model import ExecutionStatus
    from openprogram.state.store import SessionNodeWriter
    from openprogram.state.store.session.session_store import SessionStore
    from openprogram.runtime.execution.projections import dag as _exec_dag

    sessions = SessionStore(tmp_path / "sessions")
    sessions.create_session("cancel-wait", "main")
    SessionNodeWriter(sessions, "cancel-wait").append(
        Call(
            id="cancel-anchor",
            role=ROLE_CODE,
            name="gui_agent",
            output="recorded partial output",
            metadata={"status": "running"},
        )
    )
    # Before the first run is written: the runs go into the record of the store in use.
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: sessions)
    executions = ExecutionStore(tmp_path / "executions.sqlite")
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: executions)
    revision = executions.create_revision(manifest={"entrypoint": "agent"})
    execution = executions.admit_execution(
        execution_id="cancel-execution",
        run_id="cancel-run",
        session_id="cancel-wait",
        revision_id=revision.revision_id,
        input_ref="input:cancel",
        input_hash="hash:cancel",
        entrypoint="openprogram.runtime.conversation.production_driver:AgentProductionDriver",
        trusted_actor={"subject": "owner"},
        config_snapshot_ref="config:cancel",
        assistant_message_id="cancel-anchor",
        capabilities=CapabilitySet(pause=True),
    )
    if shared_parent:
        execution = executions.admit_execution(
            execution_id="cancel-child",
            run_id="cancel-run",
            session_id="cancel-wait",
            parent_execution_id=execution.execution_id,
            revision_id=revision.revision_id,
            input_ref="input:child",
            input_hash="hash:child",
            entrypoint="openprogram.runtime.conversation.production_driver:AgentProductionDriver",
            trusted_actor={"subject": "owner"},
            config_snapshot_ref="config:child",
            assistant_message_id="cancel-anchor",
            capabilities=CapabilitySet(pause=True),
        )
    execution = executions.transition_execution(
        execution.execution_id,
        expected_version=execution.status_version,
        target=ExecutionStatus.CANCELLING,
        reason_code="cancel.user",
    )
    executions.transition_execution(
        execution.execution_id,
        expected_version=execution.status_version,
        target=ExecutionStatus.CANCELLED,
        reason_code="cancel.user",
    )
    _exec_dag.reconcile_session_projection("cancel-wait")
    node = sessions.get_nodes("cancel-wait")[0]
    assert node.metadata["status"] == ("running" if shared_parent else "cancelled")
    assert node.output == "recorded partial output"


def test_stop_server_requests_exit_and_waits_for_thread(monkeypatch):
    from types import SimpleNamespace
    from openprogram.interfaces.server import server

    events = []
    fake_server = SimpleNamespace(should_exit=False)

    class Loop:
        def is_closed(self):
            return False

        def call_soon_threadsafe(self, fn, *args):
            events.append("exit")
            fn(*args)

    class Thread:
        def join(self, timeout):
            events.append("join")

        def is_alive(self):
            return False

    monkeypatch.setattr(server, "_uvicorn_server", fake_server)
    monkeypatch.setattr(server, "_loop", Loop())
    monkeypatch.setattr(server, "_server_thread", Thread())
    monkeypatch.setattr(server, "_server_stopping", threading.Event())
    assert server.stop_server() is True
    assert fake_server.should_exit
    assert events == ["exit", "join"]


def test_shutdown_rejects_new_websocket_work(monkeypatch):
    import json
    from openprogram.interfaces.server import server

    stop = threading.Event()
    stop.set()
    monkeypatch.setattr(server, "_server_stopping", stop)
    messages = []

    class Socket:
        async def send_text(self, value):
            messages.append(json.loads(value))

    identity = {"action": "chat", "session_id": "s", "request_id": "wire", "client_request_id": "send"}
    asyncio.run(server._handle_ws_command(Socket(), {
        **identity, "text": "private", "attachments": [{"data": "secret"}], "command_id": "x" * 129,
    }))
    assert messages[0]["data"]["code"] == "worker_stopping"
    assert {key: messages[0]["data"][key] for key in identity} == identity
    assert not ({"text", "attachments", "command_id"} & messages[0]["data"].keys())

    stop.clear()
    monkeypatch.setattr("openprogram.operations.self_update.verification.ui_checks.permits_ws_command",
                        lambda *_: False)
    asyncio.run(server._handle_ws_command(Socket(), {**identity, "client_request_id": "bad\nvalue"}))
    assert messages[1]["data"] == {"code": "ui_verification_active", "action": "chat",
                                    "session_id": "s", "request_id": "wire"}


def test_worker_shutdown_blocks_new_invocations_without_user_cancel(monkeypatch):
    from openprogram.runtime.conversation import run_control
    from openprogram.models.providers.failures.errors import ExecInterrupt

    signal = threading.Event()
    monkeypatch.setattr(run_control, "_worker_stopping", signal)
    run_control.begin_worker_shutdown()
    with pytest.raises(ExecInterrupt, match="worker_stopping"):
        run_control.check_cancelled()


def test_the_workers_own_loops_wait_for_the_first_page(monkeypatch):
    """Started with the first answer, their first passes over every conversation delayed it."""
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.server_runtime import first_page
    from openprogram.runtime.jobs import notices

    started = threading.Event()

    async def loop(_stop):
        started.set()

    monkeypatch.setattr(notices, "run_job_notices", loop)
    monkeypatch.setattr(first_page, "UNOPENED_SECONDS", 60.0)
    monkeypatch.setattr(first_page, "SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(server, "_recover_execution_control", _async_noop)
    monkeypatch.setattr("openprogram.extensions.mcp.load_mcp_servers", _async_noop)
    monkeypatch.setattr("openprogram.extensions.mcp.shutdown_mcp_servers", _async_noop)
    monkeypatch.setattr("openprogram.extensions.skills.watcher.start_watcher", lambda **_: None)
    monkeypatch.setattr("openprogram.extensions.plugins.autoupdate.start", lambda: None)

    first_page.reset()
    try:
        with TestClient(server.create_app(), base_url="http://127.0.0.1:18100") as client:
            assert client.get("/healthz").status_code == 200
            assert not started.wait(1)
            first_page.mark()
            assert started.wait(30)
        # A server stopped while they still wait does not start them.
        first_page.reset()
        started.clear()
        with TestClient(server.create_app(), base_url="http://127.0.0.1:18100"):
            stopping = time.monotonic()
        assert time.monotonic() - stopping < 30
        assert not started.is_set()
    finally:
        first_page.reset()
