"""A background command that ends unseen starts a notice turn once its conversation is idle."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from openprogram.runtime.conversation import process_notices as notices
from openprogram.host.processes.store import ProcessStore
from tests.support.claims import stand_in
from tests.support.waiting import wait_until


@pytest.fixture
def store(tmp_path):
    return ProcessStore(tmp_path / "processes.db")


def _exited(store, **fields):
    record = store.create(session_id="conversation", execution_id=None, tool_call_id=None,
                          command="npm run build", cwd="/work", backend_id="local")
    store.append_output(record["id"], b"compiled 12 files\n")
    return store.update(record["id"], status="exited", exit_code=0, ended_at=record["started_at"] + 42,
                        **{"background": True, **fields})


class _Executions:
    def __init__(self):
        self.chat = True

    def list_for_session(self, session_id):
        return [SimpleNamespace(execution_id="previous")]

    def get_agent_turn_input(self, execution_id):
        return {"kind": "chat" if self.chat else "job", "request": {"user_text": "build it", "source": "web",
                                                                     "branch_from": "x"}}

    def get_execution_input(self, execution_id):
        return SimpleNamespace(trusted_actor={"speaker_kind": "human"}, config_snapshot_ref="session:conversation")

    def admission_execution_id(self, session_id, key):
        return "exec-" + key.replace(":", "-")


@pytest.fixture
def runtime(monkeypatch):
    import openprogram.runtime.conversation.production_driver as driver
    import openprogram.runtime.conversation.run_control as run_control
    import openprogram.runtime.execution as execution

    admitted = []

    class Adapter:
        def __init__(self, **_):
            pass

        def admit_payload(self, **kwargs):
            admitted.append(kwargs)
            return SimpleNamespace(execution_id="new")

        async def activate(self, admission, *, on_activated=None):
            return None

    state = SimpleNamespace(executions=_Executions(), taken=False, admitted=admitted)
    monkeypatch.setattr(driver, "CanonicalAgentAdapter", Adapter)
    monkeypatch.setattr("openprogram.runtime.execution.branch_holder.taken", lambda *_a: state.taken)
    monkeypatch.setattr(run_control, "is_worker_stopping", lambda: False)
    monkeypatch.setattr(execution, "default_store", lambda: state.executions)
    monkeypatch.setattr("openprogram.runtime.execution.recovery.restart.conversation_settling", lambda *_a: False)
    state.claims = stand_in(monkeypatch, lambda _sid: not state.taken)
    return state


def test_only_unseen_background_exits_are_due(store):
    due = _exited(store)
    _exited(store, reported=True)
    _exited(store, background=False)
    stopped = _exited(store)
    store.update(stopped["id"], status="stopped")
    assert [item["id"] for item in store.unreported_exits()] == [due["id"]]


def test_a_busy_conversation_gets_the_notice_after_its_turn(store, runtime):
    record = _exited(store)
    runtime.taken = True
    notices.sweep(store)
    assert runtime.admitted == [] and store.get(record["id"])["reported"] is False
    runtime.taken = False
    notices.sweep(store)
    assert len(runtime.admitted) == 1
    assert store.get(record["id"])["reported"] is True
    notices.sweep(store)
    assert len(runtime.admitted) == 1


def test_the_notice_continues_the_last_turn_of_the_conversation_itself(store, runtime):
    """Not a check-in beside it, and not with what that turn alone was asked."""
    asked = {
        "check-in": {"user_text": "look around", "source": "web", "background": True, "speaker_id": "runtime/always_on"},
        "typed": {"user_text": "/task build it", "source": "web", "speaker_id": "owner", "model_override": "openai/m",
                  "slash_action": "spawn", "restart_resume": True, "application_note": "a note"},
    }
    runtime.executions.list_for_session = lambda _sid: [SimpleNamespace(execution_id=name) for name in asked]
    runtime.executions.get_agent_turn_input = lambda name: {"kind": "chat", "request": asked[name]}
    notices.deliver([_exited(store)], store)
    request = runtime.admitted[0]["payload"]["request"]
    assert (request["speaker_id"], request["model_override"]) == ("owner", "openai/m")
    assert not {"slash_action", "restart_resume", "application_note", "background"} & set(request)


def test_the_notice_turn_continues_the_last_chat_turn(store, runtime):
    record = _exited(store)
    notices.sweep(store)
    (call,) = runtime.admitted
    request = call["payload"]["request"]
    assert request["source"] == "process_exit"
    assert "branch_from" not in request
    assert record["id"] in request["user_text"]
    assert "npm run build" in request["user_text"]
    assert "exited with code 0 after 42 s" in request["user_text"]
    assert "compiled 12 files" in request["user_text"]
    assert call["admission_key"] == f"process_exit:{record['id']}"
    assert call["trusted_actor"] == {"speaker_kind": "human"}


def test_the_notice_of_a_tool_call_carries_the_images_of_its_result(store, runtime, tmp_path):
    from PIL import Image

    drawn = tmp_path / "drawn.png"
    Image.new("RGB", (4, 3), "red").save(drawn)
    record = _exited(store)
    store.update(record["id"], images=[{"path": str(drawn), "mime": "image/png"},
                                       {"path": str(tmp_path / "gone.png"), "mime": "image/png"}])
    notices.sweep(store)
    (attached,) = runtime.admitted[0]["payload"]["request"]["attachments"]
    assert (attached["type"], attached["path"]) == ("image", str(drawn)) and attached["data"]


def test_a_conversation_without_a_chat_is_not_notified(store, runtime):
    record = _exited(store)
    runtime.executions.chat = False
    notices.sweep(store)
    assert runtime.admitted == []
    assert store.get(record["id"])["reported"] is True


def test_the_notice_turn_has_the_branch_while_it_runs(store, runtime, monkeypatch):
    """The notice takes the conversation's branch before it is admitted
    (never waiting for it) and gives it back when its turn ends, so the
    conversation shows as running and no other turn starts beside it."""
    monkeypatch.setattr("openprogram.runtime.execution.branch_holder.taken", lambda *_a: False)
    runtime.taken = True
    record = _exited(store)
    notices.sweep(store)
    assert runtime.admitted == [] and store.get(record["id"])["reported"] is False

    runtime.taken = False
    notices.sweep(store)
    wait_until(lambda: len(runtime.claims) == 4)
    owner = runtime.admitted[0]["user_message_id"]
    assert runtime.claims == [("take", "conversation", True), ("take", "conversation", True),
                              ("bind", owner, "new"), ("release", owner, "new")]


@pytest.mark.parametrize("status_kind", ["str", "enum"])
def test_a_cancelled_conversation_is_not_resurrected_by_process_exit(store, runtime, status_kind):
    from openprogram.runtime.execution.model import ExecutionStatus

    status = "cancelled" if status_kind == "str" else ExecutionStatus.CANCELLED
    runtime.executions.list_for_session = lambda _sid: [
        SimpleNamespace(execution_id="previous", status=status)
    ]
    record = _exited(store)
    notices.sweep(store)
    assert runtime.admitted == []
    assert store.get(record["id"])["reported"] is True


def test_an_exit_owned_by_a_cancelled_execution_is_suppressed(store, runtime):
    runtime.executions.list_for_session = lambda _sid: [
        SimpleNamespace(execution_id="latest", status="completed")
    ]
    runtime.executions.get_execution = lambda eid: (
        SimpleNamespace(execution_id=eid, status="cancelled") if eid == "cancelled-exec" else None
    )
    record = _exited(store, execution_id="cancelled-exec")
    notices.sweep(store)
    assert runtime.admitted == []
    assert store.get(record["id"])["reported"] is True


def test_claim_for_turn_skips_and_marks_reported_exits_from_cancelled_executions(store, runtime):
    runtime.executions.get_execution = lambda eid: (
        SimpleNamespace(execution_id=eid, status="cancelled") if eid == "cancelled-exec"
        else SimpleNamespace(execution_id=eid, status="completed")
    )
    cancelled = _exited(store, execution_id="cancelled-exec")
    completed = _exited(store, execution_id="completed-exec")

    claimed, text = notices.claim_for_turn("conversation", store)
    assert claimed == [completed["id"]]
    assert completed["id"] in text and cancelled["id"] not in text
    assert store.get(cancelled["id"])["reported"] is True
    assert store.get(completed["id"])["reported"] is True


def test_deliver_drops_notice_and_releases_the_branch_if_cancelled_meanwhile(store, runtime, monkeypatch):
    latest = SimpleNamespace(execution_id="latest", status="completed")
    runtime.executions.list_for_session = lambda _sid: [latest]

    def free(_session_id):
        latest.status = "cancelled"
        return True

    claims = stand_in(monkeypatch, free)
    record = _exited(store)
    notices.sweep(store)
    assert runtime.admitted == []
    assert store.get(record["id"])["reported"] is True
    assert [call[0] for call in claims] == ["take", "release"]


def test_a_background_tool_call_hands_over_its_result(store, runtime):
    record = store.create(session_id="conversation", execution_id=None, tool_call_id=None,
                          command="tracker__sync {}", cwd=None, backend_id="mcp")
    store.append_output(record["id"], b"first row\n" + b"x" * 30_000 + b"\n")
    store.update(record["id"], status="exited", exit_code=1, ended_at=record["started_at"] + 90, background=True,
                 kind="mcp", mcp={"server": "tracker", "tool": "sync", "task_id": None})
    notices.sweep(store)
    (call,) = runtime.admitted
    text = call["payload"]["request"]["user_text"]
    assert "server: tracker" in text and "tool: sync" in text and "status: failed after 90 s" in text
    assert "first row" in text and "more characters" in text and len(text) < 21_000


def test_commands_that_ended_during_a_turn_are_told_in_one(store, runtime):
    """Each used to start a reply of its own, one after the other."""
    records = [_exited(store) for _ in range(3)]
    runtime.running = True
    notices.sweep(store)
    runtime.running = False
    notices.sweep(store)
    (call,) = runtime.admitted
    text = call["payload"]["request"]["user_text"]
    assert all(record["id"] in text for record in records)
    assert store.unreported_exits() == []


def test_a_cancelled_command_among_several_is_left_out(store, runtime):
    runtime.executions.get_execution = lambda eid: SimpleNamespace(
        execution_id=eid, status="cancelled" if eid == "cancelled-exec" else "completed")
    cancelled, kept = _exited(store, execution_id="cancelled-exec"), _exited(store, execution_id="other")
    notices.sweep(store)
    (call,) = runtime.admitted
    text = call["payload"]["request"]["user_text"]
    assert kept["id"] in text and cancelled["id"] not in text
    assert store.unreported_exits() == []


def test_what_one_turn_cannot_hold_waits_for_the_next(store, runtime, monkeypatch):
    first, second = _exited(store), _exited(store)
    monkeypatch.setattr(notices, "_TURN_CHARS", 300)
    assert notices.sweep(store) is True
    assert [item["id"] for item in store.unreported_exits()] == [second["id"]]
    assert notices.sweep(store) is False
    assert len(runtime.admitted) == 2 and first["id"] in runtime.admitted[0]["payload"]["request"]["user_text"]
