"""A background command that ends unseen starts a notice turn once its conversation is idle."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from openprogram.runtime.conversation import process_notices as notices
from openprogram.host.processes.store import ProcessStore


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
    def __init__(self, *, busy=False, chat=True):
        self.busy, self.chat = busy, chat

    def list_nonterminal(self, *, session_id):
        return [object()] if self.busy else []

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

        async def activate(self, admission):
            return None

    state = SimpleNamespace(executions=_Executions(), running=False, admitted=admitted)
    monkeypatch.setattr(driver, "CanonicalAgentAdapter", Adapter)
    monkeypatch.setattr(run_control, "is_turn_running", lambda session_id: state.running)
    monkeypatch.setattr(run_control, "is_worker_stopping", lambda: False)
    monkeypatch.setattr(execution, "default_store", lambda: state.executions)
    # No hosting server: the slot answers from the turn registry alone.
    from openprogram.runtime.conversation.run_control import run_slot
    monkeypatch.setattr(run_slot, "_port", None)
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
    runtime.running = True
    notices.sweep(store)
    assert runtime.admitted == [] and store.get(record["id"])["reported"] is False
    runtime.running = False
    runtime.executions.busy = True
    notices.sweep(store)
    assert runtime.admitted == []
    runtime.executions.busy = False
    notices.sweep(store)
    assert len(runtime.admitted) == 1
    assert store.get(record["id"])["reported"] is True
    notices.sweep(store)
    assert len(runtime.admitted) == 1


def test_the_notice_turn_reuses_the_last_chat_request(store, runtime):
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


def test_the_notice_turn_holds_the_run_slot_while_it_runs(store, runtime, monkeypatch):
    """The notice takes the conversation's run slot before it is admitted
    (never waiting for it) and gives it back when its turn ends, so the
    conversation shows as running and no other turn starts beside it."""
    import threading
    from openprogram.runtime.conversation.run_control import run_slot

    calls = []
    ended = threading.Event()

    class Port:
        free = False

        def reserve(self, session_id, owner, *, lock_wait=None, branch_id=None):
            calls.append(("reserve", session_id, lock_wait))
            return self.free

        def activate(self, session_id, owner, *, execution_id, status_version, runner):
            calls.append(("activate", owner, execution_id))
            return True

        def finish(self, session_id, owner, *, execution_id):
            calls.append(("finish", owner, execution_id))
            ended.set()

        def release(self, session_id, owner):
            calls.append(("release", owner))

    port = Port()
    monkeypatch.setattr(run_slot, "_port", port)
    record = _exited(store)

    notices.sweep(store)
    assert runtime.admitted == [] and store.get(record["id"])["reported"] is False

    port.free = True
    notices.sweep(store)
    assert ended.wait(5)
    owner = runtime.admitted[0]["user_message_id"]
    assert calls == [("reserve", "conversation", 0), ("reserve", "conversation", 0),
                     ("activate", owner, "new"), ("finish", owner, "new")]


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


def test_deliver_drops_notice_and_releases_slot_if_cancelled_before_reserve(store, runtime, monkeypatch):
    from openprogram.runtime.conversation.run_control import run_slot

    calls = []
    latest = SimpleNamespace(execution_id="latest", status="completed")
    runtime.executions.list_for_session = lambda _sid: [latest]

    class Port:
        def reserve(self, session_id, owner, *, lock_wait=None, branch_id=None):
            calls.append(("reserve", session_id))
            latest.status = "cancelled"
            return True

        def release(self, session_id, owner):
            calls.append(("release", session_id))

    monkeypatch.setattr(run_slot, "_port", Port())
    record = _exited(store)
    notices.sweep(store)
    assert runtime.admitted == []
    assert store.get(record["id"])["reported"] is True
    assert calls == [("reserve", "conversation"), ("release", "conversation")]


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
