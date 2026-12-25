"""A chat turn that fails before it opens its reply still ends with a visible one.

The failure is raised at each point before the reply exists: while the
attempt is leased, while the driver starts, and while the turn is prepared.
See docs/reference/design/runtime/execution/control.html.
"""
from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path

import pytest

from openprogram.runtime.execution import event_effects
from openprogram.runtime.execution.model import ExecutionStatus
from tests.component.agent.execution import test_agent_continuation_real as _real
from tests.component.agent.execution.test_agent_continuation_real import _wait
from tests.component.providers.scripted_provider import ScriptedText

ROOT = Path(__file__).resolve().parents[4]

# Shared pytest fixture, bound at module level so pytest collects it here.
real_agent_chat = _real.real_agent_chat


@pytest.fixture
def frames(real_agent_chat, monkeypatch):
    sent: list[dict] = []
    monkeypatch.setattr(real_agent_chat.server, "_broadcast", lambda text, *_a, **_k: sent.append(json.loads(text)))
    monkeypatch.setattr("openprogram.runtime.events.emit_ws_frame", sent.append)
    monkeypatch.setattr(event_effects, "_RETRY_DELAY_SECONDS", 0.0)
    return sent


def _send(h, text: str = "hello") -> None:
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    asyncio.run(handle_chat(_real._WebSocket(), {
        "text": text, "session_id": h.session_id, "permission_mode": "bypass",
    }))
    _wait(lambda: not h.server._is_run_active(h.session_id), timeout=20)


def _drain(h) -> None:
    effects = event_effects.ExecutionEventEffects(h.store, after=0)
    for _ in range(4):
        effects.drain()
    assert not effects._retries


def _executions(h):
    return h.store.list_for_session(h.session_id)


def _replies(h) -> list[dict]:
    return [row for row in h.sessions.get_messages(h.session_id) if row["role"] != "user"]


def _error_frames(frames) -> list[dict]:
    return [frame["data"] for frame in frames
            if frame.get("type") == "chat_response" and frame["data"].get("type") == "error"]


def _assert_one_error_reply(h, frames, text: str) -> None:
    _drain(h)
    [reply] = _replies(h)
    assert reply["role"] == "assistant" and reply["id"].endswith("_reply")
    assert reply["status"] == "error"
    assert text in reply["content"]
    [frame] = _error_frames(frames)
    assert text in frame["content"]
    session = h.sessions.get_session(h.session_id)
    assert session.get("status") != "running"
    assert session["head_id"] == reply["id"]
    [execution] = _executions(h)
    assert execution.status is ExecutionStatus.FAILED
    before = h.sessions.get_messages(h.session_id)
    _drain(h)
    assert h.sessions.get_messages(h.session_id) == before


def _assert_next_turn_runs(h) -> None:
    h.provider.add_response(ScriptedText("an answer"))
    _send(h, "again")
    assert h.sessions.get_branch(h.session_id)[-1]["content"] == "an answer"


def _fail_preparation(monkeypatch, *, message="No space left"):
    import openprogram.runtime.conversation.turn_runtime as turn_runtime

    prepare = turn_runtime.prepare_turn
    raised = []

    def once(**kwargs):
        if not raised:
            raised.append(True)
            raise OSError(28, message)
        return prepare(**kwargs)

    monkeypatch.setattr(turn_runtime, "prepare_turn", once)


def _fail_activation(monkeypatch):
    from openprogram.runtime.conversation.production_driver.activation import ActivationOperations

    resolve = ActivationOperations._resolve_activation_input
    raised = []

    def once(self, *args, **kwargs):
        if not raised:
            raised.append(True)
            raise OSError(24, "Too many open files")
        return resolve(self, *args, **kwargs)

    monkeypatch.setattr(ActivationOperations, "_resolve_activation_input", once)


def _fail_lease(monkeypatch):
    from openprogram.runtime.execution.attempts import AttemptStore

    lease = AttemptStore.lease
    raised = []

    def once(self, *args, **kwargs):
        if not raised:
            raised.append(True)
            raise OSError(5, "Input/output error")
        return lease(self, *args, **kwargs)

    monkeypatch.setattr(AttemptStore, "lease", once)


def _fail_attempt(monkeypatch):
    """The attempt is leased and cannot be activated."""
    from openprogram.runtime.execution.attempts import AttemptStore

    activate = AttemptStore.activate
    raised = []

    def once(self, *args, **kwargs):
        if not raised:
            raised.append(True)
            raise OSError(5, "Input/output error")
        return activate(self, *args, **kwargs)

    monkeypatch.setattr(AttemptStore, "activate", once)


@pytest.mark.parametrize("fail, text", [
    (_fail_preparation, "No space left"),
    (_fail_activation, "Too many open files"),
    (_fail_lease, "Input/output error"),
    (_fail_attempt, "Input/output error"),
])
def test_a_turn_that_cannot_start_ends_with_an_error_reply(real_agent_chat, frames, monkeypatch, fail, text):
    fail(monkeypatch)
    _send(real_agent_chat)

    _assert_one_error_reply(real_agent_chat, frames, text)
    assert real_agent_chat.provider.call_count == 0
    _assert_next_turn_runs(real_agent_chat)


def _typed(h, monkeypatch) -> None:
    _send(h)


def _retried(h, monkeypatch) -> None:
    """Retry of a message that has no reply."""
    from openprogram.interfaces.server.routes.chat_branches import _fork_user_turn_and_run

    h.sessions.append_message(h.session_id, {"id": "msg-1", "role": "user", "content": "hello"})
    monkeypatch.setitem(h.server._sessions, h.session_id, {"id": h.session_id, "messages": []})
    started = _fork_user_turn_and_run(h.session_id, "msg-1", None)
    assert "execution_id" in started, started
    _wait(lambda: not h.server._is_run_active(h.session_id), timeout=20)


def _a2a(h, monkeypatch) -> None:
    import time
    from openprogram.interfaces.a2a.runtime_adapter import build_runtime_a2a_handler
    from openprogram.state.protocols.a2a import A2ATaskRecord

    now = time.time()
    record = A2ATaskRecord(
        task_id="task-1", context_id="context-1", workspace_id="default", org_id=None,
        owner_principal_id="owner/install/0123456789abcdef", agent_id=None, state="working",
        status_message=None, history=(), artifacts=(), metadata={}, created_at=now, updated_at=now)
    with pytest.raises(TimeoutError, match="locked by"):
        asyncio.run(build_runtime_a2a_handler()(
            record, {"role": "user", "parts": [{"kind": "text", "text": "hello"}]}))


@pytest.mark.parametrize("start", [_typed, _retried, _a2a], ids=["typed", "retry", "a2a"])
def test_a_start_that_never_gets_the_conversations_lock_ends_the_turn(
    real_agent_chat, frames, monkeypatch, start,
):
    """The lock is held from the lease on, also while the end of the turn is recorded."""
    from openprogram.runtime.conversation.run_control import is_turn_running
    from openprogram.runtime.execution.attempts import AttemptStore
    from openprogram.runtime.execution.store.run_records import RunRecords
    from openprogram.state.store.session.files.session_lock import SessionLockTimeout

    h = real_agent_chat
    lease, lock, refused = AttemptStore.lease, RunRecords.conversation_lock, []

    def held(self, session_id, *, timeout):
        if refused:
            raise SessionLockTimeout(session_id, timeout, "another writer")
        return lock(self, session_id, timeout=timeout)

    def held_from_here(self, execution_id, **kwargs):
        refused.append(self.executions.get_execution(execution_id).session_id)
        return lease(self, execution_id, **kwargs)

    with monkeypatch.context() as locked:
        locked.setattr(AttemptStore, "lease", held_from_here)
        locked.setattr(RunRecords, "conversation_lock", held)
        start(h, monkeypatch)

    [execution] = h.store.list_for_session(refused[0])
    assert (execution.status, execution.reason_code) == (ExecutionStatus.FAILED, "activation_failed")
    assert h.provider.call_count == 0
    assert not is_turn_running(refused[0]) and h.store.list_nonterminal(session_id=refused[0]) == []
    if refused[0] == h.session_id:
        _assert_next_turn_runs(h)


def test_a_reply_that_cannot_be_written_at_the_end_is_written_by_the_event_thread(
    real_agent_chat, frames, monkeypatch,
):
    write = event_effects.EndingProjection._write_failed_reply
    refused = []

    def refuse_first(self, *args):
        if len(refused) < 3:
            refused.append(True)
            raise OSError(28, "No space left")
        return write(self, *args)

    _fail_preparation(monkeypatch, message="Disk quota exceeded")
    monkeypatch.setattr(event_effects.EndingProjection, "_write_failed_reply", refuse_first)
    _send(real_agent_chat)

    # With the ending, and again when it was settled right after.
    assert len(refused) == 2 and _replies(real_agent_chat) == []
    [execution] = _executions(real_agent_chat)
    assert real_agent_chat.store.ending_owed(execution.execution_id) == execution.status_version
    _assert_one_error_reply(real_agent_chat, frames, "Disk quota exceeded")
    assert len(refused) == 3
    assert real_agent_chat.store.ending_owed(execution.execution_id) is None


def test_a_failed_activation_leaves_nothing_for_a_restart(real_agent_chat, frames, monkeypatch):
    from openprogram.runtime.execution.recovery import restart

    h = real_agent_chat
    _fail_activation(monkeypatch)
    _send(h)

    [execution] = _executions(h)
    assert (execution.status, execution.reason_code) == (ExecutionStatus.FAILED, "activation_failed")
    assert "execution.restart.requested" not in {
        event.kind for event in h.store.list_events_after(0, limit=500)}
    from types import SimpleNamespace
    restart.reconcile(SimpleNamespace(_execution_store=h.store, get_job=lambda _id: None))
    assert h.provider.call_count == 0


def test_an_activation_cut_off_by_a_stopping_worker_is_kept_for_the_next_one(
    real_agent_chat, frames, monkeypatch,
):
    from openprogram.runtime.conversation import run_control

    h = real_agent_chat
    _fail_activation(monkeypatch)
    monkeypatch.setattr(run_control, "is_worker_stopping", lambda: True)
    _send(h)

    [execution] = _executions(h)
    assert (execution.status, execution.reason_code) == (ExecutionStatus.PAUSED, "restart_pending")
    _drain(h)
    assert _replies(h) == []


def test_a_failed_activation_that_cannot_be_recorded_still_ends_the_turn(real_agent_chat, frames, monkeypatch):
    """The Worker goes on, so no restart may start the turn later."""
    from openprogram.runtime.execution.control import RuntimeControlService

    h = real_agent_chat
    _fail_activation(monkeypatch)

    def unwritable(*_args, **_kwargs):
        raise OSError(28, "No space left")

    monkeypatch.setattr(RuntimeControlService, "finish_attempt", unwritable)
    _send(h)

    [execution] = _executions(h)
    assert (execution.status, execution.reason_code) == (ExecutionStatus.INTERRUPTED, "owner_lost")
    assert "execution.restart.requested" not in {
        event.kind for event in h.store.list_events_after(0, limit=500)}


def _admit_chat(h, *, user_id="msg-1", already_persisted=True):
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter

    adapter = CanonicalAgentAdapter(store=h.store)
    return adapter, adapter.admit(
        TurnRequest(session_id=h.session_id, user_text="hello", agent_id="main", source="web",
                    user_msg_id=user_id, user_already_persisted=already_persisted),
        trusted_actor={"subject": "user-1"}, user_message_id=user_id,
        assistant_message_id=f"{user_id}_reply", config_snapshot_ref=f"session:{h.session_id}",
    )


def test_a_turn_that_wrote_no_message_ends_without_a_row(real_agent_chat, frames, monkeypatch):
    """A channel or scheduled turn writes its own message while it is prepared."""
    h = real_agent_chat
    _fail_preparation(monkeypatch)
    adapter, admission = _admit_chat(h, already_persisted=False)
    _active, result = asyncio.run(adapter.activate(admission))

    assert "No space left" in str(result.error)
    [execution] = _executions(h)
    assert execution.status is ExecutionStatus.FAILED
    _drain(h)
    assert h.sessions.get_messages(h.session_id) == []
    assert h.store.ending_owed(execution.execution_id) is None


def _reason_codes() -> list[str]:
    """Every reason code the product passes to ``fail_admission``, and its default."""
    found = {"activation_failed"}
    for path in sorted((ROOT / "openprogram").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "reason_code" not in source:
            continue
        for call in (node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Call)):
            name = getattr(call.func, "attr", getattr(call.func, "id", ""))
            if name == "fail_admission":
                found.update(keyword.value.value for keyword in call.keywords
                             if keyword.arg == "reason_code" and isinstance(keyword.value, ast.Constant))
    return sorted(found)


def test_the_reason_codes_are_found():
    assert {"activation_failed", "cancel.session", "goal_state_conflict"} <= set(_reason_codes())


@pytest.mark.parametrize("reason_code", _reason_codes())
def test_a_failed_admission_is_shown_once_with_its_reason(real_agent_chat, frames, reason_code):
    h = real_agent_chat
    h.sessions.append_message(h.session_id, {"id": "msg-1", "role": "user", "content": "hello"})
    adapter, admission = _admit_chat(h)
    assert adapter.fail_admission(admission, reason_code=reason_code, failure_text="the store was locked")

    _assert_one_error_reply(h, frames, "the store was locked")


@pytest.mark.parametrize("already_persisted", [True, False])
def test_a_failed_admission_without_its_message_writes_no_reply(real_agent_chat, frames, already_persisted):
    h = real_agent_chat
    adapter, admission = _admit_chat(h, already_persisted=already_persisted)
    assert adapter.fail_admission(admission, reason_code="user_persist_failed", failure_text="disk full")

    _drain(h)
    assert h.sessions.get_messages(h.session_id) == []
    assert _error_frames(frames) == []


def test_a_reply_already_settled_is_not_rewritten_by_a_late_start_failure(real_agent_chat, frames):
    h = real_agent_chat
    h.sessions.append_message(h.session_id, {"id": "msg-1", "role": "user", "content": "hello"})
    h.sessions.append_message(h.session_id, {
        "id": "msg-1_reply", "role": "assistant", "content": "done", "status": "completed", "predecessor": "msg-1"})
    adapter, admission = _admit_chat(h)
    assert adapter.fail_admission(admission, reason_code="activation_failed", failure_text="late")

    _drain(h)
    [reply] = _replies(h)
    assert (reply["status"], reply["content"]) == ("completed", "done")


def test_a_failure_that_is_not_recorded_is_logged_with_why(real_agent_chat, frames, monkeypatch, caplog):
    h = real_agent_chat
    adapter, admission = _admit_chat(h)
    logger = "openprogram.runtime.conversation.production_driver.activation"
    caplog.set_level("INFO", logger=logger)

    def unwritable(*_args, **_kwargs):
        raise OSError(28, "No space left")

    with monkeypatch.context() as broken:
        broken.setattr(adapter.driver.control_service.attempts, "lease", unwritable)
        assert not adapter.fail_admission(admission, reason_code="activation_failed")
    [record] = [item for item in caplog.records if item.name == logger]
    assert record.levelname == "WARNING" and "No space left" in str(record.exc_info[1])
    assert admission.execution_id in record.getMessage() and "activation_failed" in record.getMessage()

    # Another owner that settled the record first is expected.
    caplog.clear()
    assert adapter.fail_admission(admission, reason_code="activation_failed")
    assert not adapter.fail_admission(admission, reason_code="activation_failed")
    [record] = [item for item in caplog.records if item.name == logger]
    assert record.levelname == "INFO" and record.exc_info is None
