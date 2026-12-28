"""A merge tells the open views once it is stored, a rewind measures the
context again only when the head moved, and a chat message is refused while
the branch it goes to has a run.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import types

import pytest

from tests.support.thread_scope import fake_threads_started_by
from tests.support.claims import give_back, have, owners
from tests.support.owner_client import OWNER_SCOPE

# The module whose run thread these tests replace.
TURN_LAUNCH_MODULE = "openprogram.runtime.conversation.turn_admission.start_turn"


class _FakeWS:
    scope = OWNER_SCOPE

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))


@pytest.fixture
def server_events(monkeypatch):
    """Record context counts and broadcasts in arrival order."""
    from openprogram.interfaces.server import server as _s
    events: list[tuple] = []
    monkeypatch.setattr(
        _s, "_broadcast",
        lambda msg, **_kw: events.append(("broadcast", json.loads(msg).get("type"))),
    )
    monkeypatch.setattr(_s, "refresh_context_stats", lambda sid: events.append(("counted", sid)))
    return events


# --- 2. WS merge_branches ---------------------------------------------------

def test_merge_branches_tells_the_open_views(
    monkeypatch, server_events,
):
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.transcript import publisher
    import openprogram.interfaces.server.websocket_actions.merge as ws_merge

    monkeypatch.setattr(_s, "_is_run_active", lambda sid: False)
    monkeypatch.setattr(publisher, "notice_merged", lambda sid: server_events.append(("merged", sid)))
    monkeypatch.setattr(
        ws_merge, "_run",
        lambda *a, **kw: {
            "target_assistant_id": "asst1", "merged_from": [], "final_text": "x",
            "failed": False, "error": None, "base_peer": None,
        },
    )

    ws = _FakeWS()
    asyncio.run(ws_merge.handle_merge_branches(ws, {
        "session_id": "t1",
        "peers": [{"session_id": "peer_a"}],
        "message": "m",
        "agent_id": "main",
    }))

    result = ws.sent[0]
    assert result["type"] == "merge_branches_result"
    assert not result["data"]["failed"]
    assert ("merged", "t1") in server_events


# --- 3. rewind partial failure ---------------------------------------------

def _rewind_payload(**overrides):
    base = dict(
        session_id="s1", target_msg_id="u2", user_text="redo this",
        turns_reverted=1, nodes_rewound=2, total_restored_paths=[],
        new_head_id="n1", head_changed=True, status="committed", errors=[],
    )
    base.update(overrides)
    return base


def test_a_rewind_that_could_not_restore_a_file_counts_nothing(monkeypatch, server_events):
    from openprogram.interfaces.server import server as _s
    import openprogram.runtime.conversation.rewinds.rewind as rewind_mod
    from openprogram.interfaces.server.websocket_actions.chat import handle_rewind

    monkeypatch.setattr(_s, "_is_run_active", lambda sid: False)
    monkeypatch.setattr(
        rewind_mod, "rewind_to",
        lambda sid, target, **_kwargs: _rewind_payload(
            status="rolled_back", new_head_id=None, head_changed=False,
            errors=["restore failed: f.txt"],
        ),
    )

    ws = _FakeWS()
    asyncio.run(handle_rewind(ws, {
        "session_id": "s1", "target_msg_id": "u2", "phase": "apply",
        "idempotency_key": "failure", "plan_hash": "sha256:test",
    }))

    assert ("counted", "s1") not in server_events
    frame = ws.sent[0]
    assert frame["type"] == "rewind_result"
    assert frame["data"]["errors"] == ["restore failed: f.txt"]


def test_a_rewind_of_an_unknown_message_counts_nothing(monkeypatch, server_events):
    from openprogram.interfaces.server import server as _s
    import openprogram.runtime.conversation.rewinds.rewind as rewind_mod
    from openprogram.interfaces.server.websocket_actions.chat import handle_rewind

    monkeypatch.setattr(_s, "_is_run_active", lambda sid: False)
    # The _err path: nothing was rewound, head never moved.
    monkeypatch.setattr(
        rewind_mod, "rewind_to",
        lambda sid, target, **_kwargs: _rewind_payload(
            status="error", new_head_id=None, head_changed=False,
            errors=["node 'u2' not found"],
            turns_reverted=0, nodes_rewound=0, user_text="",
        ),
    )

    ws = _FakeWS()
    asyncio.run(handle_rewind(ws, {
        "session_id": "s1", "target_msg_id": "u2", "phase": "apply",
        "idempotency_key": "full-failure", "plan_hash": "sha256:test",
    }))

    assert ("counted", "s1") not in server_events


# --- 4. chat run-active guard ----------------------------------------------

def test_handle_chat_rejects_while_run_active(monkeypatch, server_events):
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    monkeypatch.setattr(_s, "_get_or_create_session",
                        lambda sid, **kw: {"id": sid})
    give_back("s1")
    assert have("s1", "typed")
    appended: list = []
    monkeypatch.setattr(_s, "append_user_message", lambda conv, msg: appended.append(msg))

    ws = _FakeWS()
    asyncio.run(handle_chat(ws, {"text": "hi", "session_id": "s1"}))
    give_back("s1")

    assert appended == [], "racing turn wrote into the DAG despite the guard"
    assert len(ws.sent) == 1
    frame = ws.sent[0]
    assert frame["type"] == "chat_response"
    assert frame["data"]["type"] == "error"
    assert frame["data"]["code"] == "run_active"
    assert frame["data"]["content"] == _s.RUN_ACTIVE_ERROR
    assert not any(f.get("type") == "chat_ack" for f in ws.sent)


def test_a_branch_is_given_to_only_one_of_many():
    from openprogram.interfaces.server import server as _s

    session_id = "reserve-race"
    give_back(session_id)

    try:
        with ThreadPoolExecutor(max_workers=16) as pool:
            won = list(pool.map(
                lambda i: have(session_id, f"m{i}", at_once=False),
                range(32),
            ))

        assert won.count(True) == 1
        assert won.count(False) == 31
        assert _s._is_run_active(session_id), \
            "the claim must block the next chat before the turn starts"
    finally:
        give_back(session_id)


def test_get_run_state_does_not_change_socket_focus(monkeypatch):
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.websocket_actions.session import handle_get_run_state

    ws = _FakeWS()
    ws._focused_session_id = "visible"
    running = {"msg_id": "m", "execution_id": "e", "op_kind": "reply"}
    monkeypatch.setattr(_s, "_run_identity", lambda sid: running if sid == "background" else None)
    monkeypatch.setattr(_s, "_running_branches", lambda sid: [])

    asyncio.run(handle_get_run_state(
        ws, {"session_id": "background"},
    ))

    assert ws._focused_session_id == "visible"
    assert isinstance(ws.sent[0]["data"].pop("run_seq"), int)
    assert ws.sent == [{
        "type": "run_state",
        "data": {"session_id": "background", "run_active": True, "run_task": running,
                 "running_branches": []},
    }]


def test_a_client_that_connects_mid_turn_is_told_which_conversations_run(monkeypatch):
    """One answer lists every conversation with a turn running, on the
    selected branch or another one, and leaves out the idle ones."""
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.websocket_actions.session import ACTIONS

    ws = _FakeWS()
    monkeypatch.setattr(_s, "running_session_ids", lambda: {"ended", "goal", "typed"})
    monkeypatch.setattr(_s, "_run_identity", lambda sid: (
        {"msg_id": "m", "execution_id": "e", "op_kind": "reply"} if sid == "typed" else None))
    monkeypatch.setattr(_s, "_running_branches", lambda sid: (
        [{"branch_id": "branch_goal", "execution_id": "e-goal", "selected": False}] if sid == "goal" else []))

    asyncio.run(ACTIONS["get_running_sessions"](ws, {}))

    (frame,) = ws.sent
    assert frame["type"] == "running_sessions"
    sessions = {state["session_id"]: state for state in frame["data"]["sessions"]}
    assert sorted(sessions) == ["goal", "typed"]
    assert sessions["typed"]["run_active"] is True and sessions["typed"]["run_task"]["execution_id"] == "e"
    assert sessions["goal"]["run_active"] is False
    assert sessions["goal"]["running_branches"][0]["branch_id"] == "branch_goal"
    assert all(isinstance(state["run_seq"], int) for state in sessions.values())

    guest = _FakeWS()
    guest.scope = {"state": {"authority": {"speaker_kind": "external", "authority_tier": "paired",
                                           "scopes": ["chat:read"], "session_ids": ["typed"]}}}
    asyncio.run(ACTIONS["get_running_sessions"](guest, {}))
    assert [state["session_id"] for state in guest.sent[0]["data"]["sessions"]] == ["typed"]


def test_handle_chat_releases_reservation_when_setup_fails(monkeypatch):
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat
    import openprogram.runtime.conversation.session_settings.session_config as session_config

    session_id = "setup-fails"
    give_back(session_id)
    monkeypatch.setattr(_s, "_get_or_create_session",
                        lambda sid, **kw: {"id": sid})
    monkeypatch.setattr(
        session_config,
        "save_session_run_config",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("bad config")),
    )

    with pytest.raises(RuntimeError, match="bad config"):
        asyncio.run(handle_chat(
            _FakeWS(), {"text": "hi", "session_id": session_id},
        ))

    assert not owners(session_id)


@pytest.mark.parametrize("failure_phase", ["construct", "start"])
def test_chat_startup_failure_fails_exact_admission_and_clears_task(
    monkeypatch, failure_phase,
):
    """A post-ACK thread failure must not leave a queued execution or task."""
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.websocket_actions import chat as chat_actions
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat
    import openprogram.runtime.conversation.session_settings.session_config as session_config
    import openprogram.runtime.context.session_database as session_db
    import openprogram.runtime.conversation.surface_context as surface_context
    import openprogram.interfaces.server.websocket_actions.session as session_actions

    session_id = f"startup-failure-{failure_phase}"
    conv = {"id": session_id}
    failures: list[tuple[str, str]] = []
    released: list[object] = []
    events: list[dict] = []

    class _DB:
        def get_session(self, _sid):
            return {"extra_meta": {"_user_titled": True}}

        def is_created(self, _sid):
            return True

        def update_session(self, _sid, **_fields):
            return None

    class _Admission:
        execution_id = "exec_startup_failure"
        status_version = 0

    class _Adapter:
        def __init__(self, **_kwargs):
            pass

        def admit(self, request, **kwargs):
            from openprogram.runtime.permissions.tool_authority import decide_tool_authority
            assert decide_tool_authority(request, "list", {}).allowed
            assert request.permission_mode == "bypass"
            assert request.permission_rules is not None
            return _Admission()

        def fail_admission(self, admission, *, reason_code="activation_failed", failure_text=None):
            failures.append((admission.execution_id, reason_code))

    class _StartFailureThread:
        def start(self):
            if failure_phase == "start":
                raise RuntimeError("thread start unavailable")

    monkeypatch.setattr(_s, "_get_or_create_session", lambda sid, **kw: conv)
    monkeypatch.setattr(chat_actions.turn, "_db_agent_id", lambda _sid: "main")
    monkeypatch.setattr(_s, "append_user_message", lambda _conv, _msg: None)
    monkeypatch.setattr(_s, "_emit_running_task_event", lambda _sid, **kw: events.append(kw))
    monkeypatch.setattr(session_actions, "broadcast_sessions_list", lambda: None)
    monkeypatch.setattr(session_db, "default_db", lambda: _DB())
    monkeypatch.setattr(
        session_config, "save_session_run_config",
        lambda *a, **kw: types.SimpleNamespace(
            tools_override=None, web_search=False,
            thinking_effort="medium", permission_mode=None,
            sandbox_enabled=None,
        ),
    )
    monkeypatch.setattr(session_config, "project_defaults", lambda sid: {"permission_mode": "bypass"})
    monkeypatch.setattr(surface_context, "capture", lambda *_a, **_kw: {"window_id": "w1"})
    monkeypatch.setattr(surface_context, "release_bindings", lambda value: released.append(value))
    monkeypatch.setattr(
        "openprogram.runtime.conversation.production_driver.CanonicalAgentAdapter", _Adapter,
    )
    fake_threads_started_by(
        monkeypatch, TURN_LAUNCH_MODULE,
        (lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("thread constructor unavailable")))
        if failure_phase == "construct" else (lambda **_kwargs: _StartFailureThread()),
    )

    with pytest.raises(RuntimeError):
        asyncio.run(handle_chat(
            _FakeWS(), {"text": "hi", "session_id": session_id},
        ))

    assert failures == [("exec_startup_failure", "activation_failed")]
    assert released == [{"window_id": "w1"}]
    assert events and events[-1]["cleared_execution_id"] == "exec_startup_failure"
    assert not owners(session_id)


def test_handle_chat_starts_turn_when_ack_socket_is_gone(monkeypatch, tmp_path):
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.websocket_actions import chat as chat_actions
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat
    import openprogram.runtime.conversation.session_settings.session_config as session_config
    import openprogram.runtime.context.session_database as session_db
    import openprogram.runtime.conversation.turn_admission.turn_lifecycle as turn_lifecycle
    import openprogram.interfaces.server.websocket_actions.session as session_actions

    session_id = "ack-disconnected"
    conv, stored = {"id": session_id}, []
    give_back(session_id)
    monkeypatch.setattr(_s, "_get_or_create_session", lambda sid, **kw: conv)
    monkeypatch.setattr(chat_actions.turn, "_db_agent_id", lambda sid: "main")
    monkeypatch.setattr(_s, "append_user_message", lambda _conv, msg: stored.append(msg))
    monkeypatch.setattr(_s, "_emit_running_task_event", lambda sid, **_ids: None)
    monkeypatch.setattr(session_actions, "broadcast_sessions_list", lambda: None)
    monkeypatch.setattr(
        session_config,
        "save_session_run_config",
        lambda *a, **kw: types.SimpleNamespace(
            tools_override=None,
            web_search=False,
            thinking_effort="medium",
            permission_mode="default",
            sandbox_enabled=None,
        ),
    )
    monkeypatch.setattr(
        session_db,
        "default_db",
        lambda: types.SimpleNamespace(
            root_path=tmp_path,
            get_session=lambda sid: {"extra_meta": {"_user_titled": True}},
            get_branch=lambda sid: [],
            update_session=lambda sid, **fields: None,
            is_created=lambda sid: True,
        ),
    )
    monkeypatch.setattr(turn_lifecycle, "insert_placeholder", lambda *a, **k: True)
    started: list[tuple] = []

    class _Thread:
        def __init__(self, *, target, name, daemon):
            self.payload = (target, name, daemon)

        def start(self):
            started.append(self.payload)

    fake_threads_started_by(monkeypatch, TURN_LAUNCH_MODULE, _Thread)

    class _GoneWS:
        scope = OWNER_SCOPE

        async def send_text(self, text: str) -> None:
            raise ConnectionError("closed before ack")

    asyncio.run(handle_chat(
        _GoneWS(), {"text": "hi", "session_id": session_id},
    ))

    assert len(started) == 1, \
        "the persisted user turn must still start when its ACK cannot be delivered"
    assert [m["content"] for m in stored] == ["hi"]

    competing_ws = _FakeWS()
    asyncio.run(handle_chat(
        competing_ws, {"text": "second", "session_id": session_id},
    ))
    assert competing_ws.sent[0]["data"]["code"] == "run_active"
    assert [m["content"] for m in stored] == ["hi"]
    give_back(session_id)


def test_chat_ack_exposes_only_a_durable_cancellable_execution(
    monkeypatch, tmp_path,
):
    from openprogram.runtime.permissions.authority import owner_authority
    from openprogram.runtime.execution import default_store
    from openprogram.state.store.session.session_store import SessionStore
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.websocket_actions import chat as chat_actions
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat
    import openprogram.runtime.conversation.session_settings.session_config as session_config
    import openprogram.runtime.context.session_database as session_db
    import openprogram.state.store.session.session_store as store_module
    import openprogram.interfaces.server.websocket_actions.session as session_actions

    session_id = "durable-chat-ack"
    store = SessionStore(tmp_path / "sessions-git")
    store.create_session(session_id, "main")
    conv = {"id": session_id}
    monkeypatch.setattr(session_db, "default_db", lambda: store)
    monkeypatch.setattr(store_module.shared, "_default_store", store)
    monkeypatch.setattr(_s, "_get_or_create_session", lambda sid, **kw: conv)
    monkeypatch.setattr(chat_actions.turn, "_db_agent_id", lambda sid: "main")
    running_frames: list[dict] = []

    def _emit_running_task_event(sid, **_kwargs):
        task = _s._run_identity(sid)
        if task:
            running_frames.append({"type": "running_task", "data": {
                "session_id": sid,
                "execution_id": task.get("execution_id"),
                "status_version": task.get("status_version"),
            }})

    monkeypatch.setattr(_s, "_emit_running_task_event", _emit_running_task_event)
    monkeypatch.setattr(session_actions, "broadcast_sessions_list", lambda: None)
    monkeypatch.setattr(
        session_config,
        "save_session_run_config",
        lambda *a, **kw: types.SimpleNamespace(
            tools_override=None,
            web_search=False,
            thinking_effort="medium",
            permission_mode="default",
            sandbox_enabled=None,
        ),
    )

    class _Thread:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def start(self):
            return None

    fake_threads_started_by(monkeypatch, TURN_LAUNCH_MODULE, _Thread)
    observed: dict = {}

    class _WS:
        scope = OWNER_SCOPE

        async def send_text(self, text: str) -> None:
            frame = json.loads(text)
            if frame.get("type") != "chat_ack":
                return
            execution_id = frame["data"]["execution_id"]
            observed["execution_id"] = execution_id
            observed["status_version"] = frame["data"]["status_version"]
            observed["record_exists"] = default_store().get_execution(execution_id) is not None

    try:
        asyncio.run(handle_chat(
            _WS(), {"text": "hi", "session_id": session_id},
        ))
    finally:
        give_back(session_id)

    assert observed["execution_id"]
    assert observed["record_exists"] is True
    assert running_frames[-1]["data"] == {
        "session_id": session_id,
        "execution_id": observed["execution_id"],
        "status_version": observed["status_version"],
    }

    class _ControlWS:
        def __init__(self):
            self.scope = {"state": {
                "authority": owner_authority("owner/install/0123456789abcdef"),
            }}
            self.sent: list[dict] = []

        async def send_text(self, text: str) -> None:
            self.sent.append(json.loads(text))

    control_ws = _ControlWS()
    from openprogram.interfaces.server.websocket_actions import runtime
    asyncio.run(runtime.ACTIONS["execution.cancel"](control_ws, {
        "type": "execution.command",
        "action": "execution.cancel",
        "command_id": "chat-ack-stop",
        "execution_id": running_frames[-1]["data"]["execution_id"],
        "expected_version": running_frames[-1]["data"]["status_version"],
    }))
    command = next(frame for frame in control_ws.sent
                   if frame["type"] == "execution.command.updated")
    assert command["command"]["status"] == "applied"


def test_chat_ack_echoes_the_default_when_missing_or_invalid(
    monkeypatch, tmp_path,
):
    from openprogram.state.store.session.session_store import SessionStore
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.websocket_actions import chat as chat_actions
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat
    import openprogram.runtime.context.session_database as session_db
    import openprogram.state.store.session.session_store as store_module
    import openprogram.interfaces.server.websocket_actions.session as session_actions

    session_id = "perm-ack"
    store = SessionStore(tmp_path / "sessions-git")
    store.create_session(session_id, "main")
    conv = {"id": session_id}
    monkeypatch.setattr(session_db, "default_db", lambda: store)
    monkeypatch.setattr(store_module.shared, "_default_store", store)
    monkeypatch.setattr(_s, "_get_or_create_session", lambda sid, **kw: conv)
    monkeypatch.setattr(chat_actions.turn, "_db_agent_id", lambda sid: "main")
    monkeypatch.setattr(_s, "_emit_running_task_event", lambda sid, **_ids: None)
    monkeypatch.setattr(session_actions, "broadcast_sessions_list", lambda: None)
    fake_threads_started_by(
        monkeypatch, TURN_LAUNCH_MODULE, lambda **kwargs: types.SimpleNamespace(start=lambda: None),
    )

    def _ack_mode(cmd):
        observed: dict = {}

        class _WS:
            scope = OWNER_SCOPE

            async def send_text(self, text: str) -> None:
                frame = json.loads(text)
                if frame.get("type") == "chat_ack":
                    observed["permission_mode"] = frame["data"].get("permission_mode")

        try:
            asyncio.run(handle_chat(_WS(), cmd))
        finally:
            give_back(session_id)
            # The fake thread never executes: finish its durable admission
            # before testing another independent mode in this same session.
            from openprogram.runtime.execution import default_store, ExecutionStatus
            executions = default_store()
            for record in executions.list_nonterminal(session_id=session_id):
                cancelling = executions.transition_execution(
                    record.execution_id, expected_version=record.status_version,
                    target=ExecutionStatus.CANCELLING,
                )
                executions.transition_execution(
                    record.execution_id, expected_version=cancelling.status_version,
                    target=ExecutionStatus.CANCELLED,
                )
        return observed.get("permission_mode")

    assert _ack_mode({"text": "hi", "session_id": session_id}) == "bypass"
    assert _ack_mode({
        "text": "hi", "session_id": session_id, "permission_mode": "nope",
    }) == "bypass"
    assert _ack_mode({
        "text": "hi", "session_id": session_id, "permission_mode": "ask",
    }) == "ask"
    # The mode above is saved on this session; inherit keeps it.
    assert _ack_mode({
        "text": "hi", "session_id": session_id, "permission_mode": "inherit",
    }) == "ask"
    assert _ack_mode({
        "text": "hi", "session_id": session_id, "permission_mode": "bypass",
    }) == "bypass"
