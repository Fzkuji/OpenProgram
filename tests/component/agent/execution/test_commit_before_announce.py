"""A turn announces its end only once the end is recorded.

Every kind of ending goes through the same order: content stored, execution
ended, slot finishing, one result or error frame, then the terminal
``execution.updated``. The turns run through chat, the driver and the real
stores with a scripted provider.
See docs/reference/design/runtime/execution/dispatcher-split.html.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace

import pytest

from openprogram.runtime.execution import event_effects
from openprogram.runtime.execution.model import ExecutionStatus
from tests.component.agent.execution import test_agent_continuation_real as _real
from tests.component.agent.execution.test_agent_continuation_real import _chat, _command, _wait
from tests.component.channels import test_channels_dispatch_inbound as _channels
from tests.component.providers.scripted_provider import ScriptedError, ScriptedText, ScriptedToolCall

# Shared pytest fixtures, bound at module level so pytest collects them here.
real_agent_chat = _real.real_agent_chat
stub_routing = _channels.stub_routing

_ENDED = {"completed", "failed", "cancelled", "interrupted", "reconciliation_required"}
_IN_ORDER = ["ended", "finishing", "frame", "updated"]


class _Ending:
    """What a turn's ending did, in order, and what was stored at each step."""

    def __init__(self, h) -> None:
        self.h = h
        self.session_id = h.session_id
        self.steps: list[str] = []
        self.frames: list[dict] = []
        self.updates: list[tuple[str, int]] = []
        self.statuses: dict[str, object] = {}
        self.rows: dict[str, tuple] = {}
        self.on_frame = None

    def step(self, name: str) -> None:
        if name not in self.rows:
            rows = _replies(self.h, self.session_id)
            last = rows[-1] if rows else {}
            self.rows.setdefault(name, (last.get("status"), last.get("content")))
        self.steps.append(name)

    def frame(self, message, *_args, **_kwargs) -> None:
        frame = json.loads(message) if isinstance(message, str) else message
        data = frame.get("data") or {}
        if frame.get("type") == "chat_response" and data.get("type") in {"result", "error"}:
            self.frames.append(data)
            self.step("frame")
            if self.on_frame is not None:
                self.on_frame(data)
        elif frame.get("type") == "execution.updated" and data["execution"]["status"] in _ENDED:
            execution = data["execution"]
            self.updates.append((execution["status"], execution["status_version"]))
            self.step("updated")

    def only(self, *names: str) -> list[str]:
        return [step for step in self.steps if step in names]


@pytest.fixture
def ending(real_agent_chat, monkeypatch):
    """Records the ending's steps, with the event thread running as in a Worker."""
    from openprogram.runtime.conversation.run_control import run_slot
    from openprogram.runtime.execution.attempts import AttemptStore

    h = real_agent_chat
    recorded = _Ending(h)
    finish, finishing = AttemptStore.finish, run_slot.finishing

    def record_finish(self, *args, **kwargs):
        done = finish(self, *args, **kwargs)
        recorded.session_id = done[1].session_id
        recorded.statuses["execution"] = done[1].status
        recorded.step("ended")
        return done

    def record_finishing(session_id, owner):
        recorded.step("finishing")
        return finishing(session_id, owner)

    monkeypatch.setattr(AttemptStore, "finish", record_finish)
    monkeypatch.setattr(run_slot, "finishing", record_finishing)
    monkeypatch.setattr(h.server, "_broadcast", recorded.frame)
    monkeypatch.setattr("openprogram.runtime.events.emit_ws_frame", recorded.frame)
    # A continued turn reports its frames as in the product
    # (``layer_registrations.execution_hooks``).
    from openprogram.runtime.conversation.production_driver import AgentProductionDriver

    async def activate(attempt, activation):
        return await AgentProductionDriver(
            h.store, control_service=h.control, question_registry=h.registry, event_sink=recorded.frame,
        ).activate(attempt, activation)

    h.control.activator = activate
    event_effects.start_event_effects(h.store)
    yield recorded
    event_effects.stop_event_effects(h.store)


def _send(h, text: str = "hello") -> _real._WebSocket:
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    ws = _real._WebSocket()
    asyncio.run(handle_chat(ws, {"text": text, "session_id": h.session_id, "permission_mode": "bypass"}))
    return ws


def _refused(ws) -> list[dict]:
    return [frame["data"] for frame in ws.frames if (frame.get("data") or {}).get("type") == "error"]


def _over(h, session_id: str | None = None) -> None:
    session_id = session_id or h.session_id

    def over() -> bool:
        executions = h.store.list_for_session(session_id)
        return (bool(executions) and not h.server._is_run_active(session_id)
                and all(h.store.ending_owed(item.execution_id) is None for item in executions))
    _wait(over)


def _replies(h, session_id: str | None = None) -> list[dict]:
    return [row for row in h.sessions.get_messages(session_id or h.session_id) if row["id"].endswith("_reply")]


def _status(h) -> str:
    return h.sessions.get_session(h.session_id)["status"]


def _stop_while_answering(h) -> None:
    h.provider.block_calls.add(0)
    h.provider.add_response(ScriptedText("never shown"))
    execution = _chat(h)
    _wait(h.provider.entered.is_set)
    _command(h, "execution.cancel", h.store.get_execution(execution.execution_id), "stop-1")


def _answer_a_question(h) -> None:
    h.tools.wait_kind = "ask"
    h.provider.add_response(ScriptedToolCall("first", {}, "first-call"))
    h.provider.add_response(ScriptedText("the answer"))
    execution = _chat(h)
    question = _real._pending_question(h, kind="ask")
    _wait(lambda: h.store.get_execution(execution.execution_id).status is ExecutionStatus.PAUSED)
    _real._question_action(h, "question_reply", question.id, answer="answer")
    _wait(lambda: h.store.get_execution(execution.execution_id).status.value in _ENDED,
          detail=lambda: h.activation_errors)


# Each ending: how it is brought about, then the frame, the execution, the
# reply row and the conversation it leaves.
_ENDINGS = {
    "completed": ("result", ExecutionStatus.COMPLETED, "completed", "done"),
    "failed": ("error", ExecutionStatus.FAILED, "error", "failed"),
    "stopped": ("result", ExecutionStatus.CANCELLED, "cancelled", "idle"),
    "resumed": ("result", ExecutionStatus.COMPLETED, "completed", "done"),
    "reconciliation": ("result", ExecutionStatus.RECONCILIATION_REQUIRED, "completed", "done"),
}


@pytest.mark.parametrize("kind", _ENDINGS)
def test_a_turn_announces_its_end_once_it_is_recorded(real_agent_chat, ending, monkeypatch, kind):
    h = real_agent_chat
    frame, execution, row, session = _ENDINGS[kind]
    if kind == "stopped":
        _stop_while_answering(h)
    elif kind == "resumed":
        _answer_a_question(h)
    else:
        if kind == "reconciliation":
            monkeypatch.setattr(type(h.control.effects), "list_unresolved", lambda *_args, **_kwargs: [object()])
        h.provider.add_response(ScriptedError("provider said no", error_reason="invalid_request", retryable=False)
                                if kind == "failed" else ScriptedText("the answer"))
        _send(h)
    _over(h)
    _wait(lambda: "updated" in ending.steps, detail=lambda: ending.steps)

    assert ending.steps == _IN_ORDER
    assert [data["type"] for data in ending.frames] == [frame]
    assert ending.statuses["execution"] is execution
    # The content was there before the execution ended.
    assert ending.rows["ended"][0] == row
    [reply] = _replies(h)
    assert (reply["status"], reply["content"]) == (row, ending.rows["ended"][1])
    assert _status(h) == session


def _background_work(h):
    """Admits a Job of the conversation that stays unfinished."""
    revision = h.store.create_revision(manifest={"entrypoint": "job"})
    return h.store.admit_execution(
        session_id=h.session_id, revision_id=revision.revision_id, input_ref="job:1", input_hash="job-1",
        entrypoint="job", trusted_actor={"subject": "user-1"}, config_snapshot_ref="config:test")


@pytest.mark.parametrize("beside", ["nothing", "background work"])
def test_a_stopped_turn_never_shows_its_conversation_as_done(real_agent_chat, ending, monkeypatch, beside):
    from openprogram.runtime import interface_link

    h = real_agent_chat
    told: list[str] = []
    broadcast = interface_link.broadcast

    def tell(frame, *args, **kwargs):
        if frame.get("type") == "session_updated" and "status" in frame["data"]:
            told.append(frame["data"]["status"])
        return broadcast(frame, *args, **kwargs)

    monkeypatch.setattr(interface_link, "broadcast", tell)
    job = _background_work(h).execution_id if beside == "background work" else None
    h.provider.block_calls.add(0)
    h.provider.add_response(ScriptedText("never shown"))
    _send(h)
    _wait(h.provider.entered.is_set)
    [turn] = [item for item in h.store.list_for_session(h.session_id) if item.execution_id != job]
    _command(h, "execution.cancel", turn, "stop-1")
    _wait(lambda: "updated" in ending.steps, detail=lambda: ending.steps)
    _wait(lambda: h.store.ending_owed(turn.execution_id) is None)

    assert [reply["status"] for reply in _replies(h)] == ["cancelled"]
    assert (told, _status(h)) == (["idle"], "idle")


@pytest.mark.parametrize("admitted", ["held", "refused"])
def test_a_turn_maintenance_keeps_back_follows_the_same_order(real_agent_chat, ending, monkeypatch, admitted):
    from contextlib import nullcontext

    from openprogram.runtime import maintenance

    monkeypatch.setattr(maintenance, "turn_admission", lambda _source: nullcontext(False))
    monkeypatch.setattr(maintenance, "hold_turn", lambda _request: admitted == "held")
    h = real_agent_chat
    _send(h)
    _over(h)
    _wait(lambda: "updated" in ending.steps, detail=lambda: ending.steps)

    assert ending.steps == _IN_ORDER
    [data] = ending.frames
    if admitted == "held":
        assert (data["type"], data["content"]) == ("result", maintenance.HELD_MESSAGE)
    else:
        assert (data["type"], data["reason_code"]) == ("error", "SELF_UPDATE_MAINTENANCE")
    assert h.provider.call_count == 0


@pytest.fixture
def stop_hook():
    """Installs a stop hook that asks for one more turn."""
    from openprogram.runtime.events import get_event_bus

    unsubscribe = get_event_bus().subscribe_gate(
        "turn.stop", lambda event: None if event.payload.get("stop_hook_active") else "go on", name="once")
    yield
    unsubscribe()


def test_a_stop_hook_run_ends_after_its_last_turn(real_agent_chat, ending, stop_hook):
    h = real_agent_chat
    h.provider.add_response(ScriptedText("first"))
    h.provider.add_response(ScriptedText("second"))
    _send(h)
    _over(h)
    _wait(lambda: "updated" in ending.steps, detail=lambda: ending.steps)

    assert [data["content"] for data in ending.frames] == ["first", "second"]
    # The first reply is shown while the run goes on; only the last one is the end.
    assert ending.steps[:2] == ["frame", "ended"]
    assert ending.only("ended", "frame", "updated") == ["frame", "ended", "frame", "updated"]
    assert ending.steps.index("finishing") > ending.steps.index("ended")
    assert _status(h) == "done"


def test_a_stop_hook_after_a_held_turn_keeps_its_answer(real_agent_chat, ending, stop_hook, monkeypatch):
    from contextlib import nullcontext

    from openprogram.runtime import maintenance

    monkeypatch.setattr(maintenance, "turn_admission", lambda _source: nullcontext(False))
    monkeypatch.setattr(maintenance, "hold_turn", lambda _request: True)
    h = real_agent_chat
    _send(h)
    _over(h)
    _wait(lambda: "updated" in ending.steps, detail=lambda: ending.steps)

    # Shown when the hook went on, and once more for the hook's own turn.
    assert [data["content"] for data in ending.frames] == [maintenance.HELD_MESSAGE] * 2
    assert ending.only("ended", "frame", "updated") == ["frame", "ended", "frame", "updated"]


def test_a_crashed_stop_hook_turn_leaves_the_conversation_done(real_agent_chat, ending, stop_hook, monkeypatch):
    import openprogram.runtime.conversation.turn_runtime as turn_runtime

    h = real_agent_chat
    h.provider.add_response(ScriptedText("first"))
    once, turns = turn_runtime._process_turn_once, []

    def crash_second(*args, **kwargs):
        turns.append(True)
        if len(turns) == 2:
            raise RuntimeError("the hook's turn could not start")
        return once(*args, **kwargs)

    monkeypatch.setattr(turn_runtime, "_process_turn_once", crash_second)
    _send(h)
    _over(h)
    _wait(lambda: "updated" in ending.steps, detail=lambda: ending.steps)

    # Its one frame was sent before the hook went on; the rest waits for the end.
    assert ending.steps == ["frame", "ended", "finishing", "updated"]
    assert _status(h) == "done"


def test_a_stop_during_the_stop_hook_ends_the_run_once(real_agent_chat, ending, monkeypatch):
    """The stop lands after the reply was stored, while a hook decides."""
    from openprogram.runtime.events import get_event_bus

    h = real_agent_chat
    h.provider.add_response(ScriptedText("the answer"))

    def stop_now(_event):
        [execution] = h.store.list_for_session(h.session_id)
        _command(h, "execution.cancel", execution, "stop-in-hook")
        return "go on"

    unsubscribe = get_event_bus().subscribe_gate("turn.stop", stop_now, name="stops")
    try:
        _send(h)
        _over(h)
        _wait(lambda: "updated" in ending.steps, detail=lambda: ending.steps)
    finally:
        unsubscribe()
    assert ending.only("ended", "updated") == ["ended", "updated"]
    assert ending.statuses["execution"] is ExecutionStatus.CANCELLED
    assert h.provider.call_count == 1
    # The conversation stands as its last reply does.
    assert [reply["status"] for reply in _replies(h)] == ["completed", "cancelled"]
    assert _status(h) == "idle"


def _refuse_finish(monkeypatch, refuse):
    from openprogram.runtime.execution.control.service import RuntimeControlService

    finish = RuntimeControlService.finish_attempt
    refused: list[float] = []

    def call(self, *args, **kwargs):
        if refuse(refused):
            refused.append(time.monotonic())
            raise OSError(28, "No space left on device")
        return finish(self, *args, **kwargs)

    monkeypatch.setattr(RuntimeControlService, "finish_attempt", call)
    return refused


def test_a_store_that_refuses_the_end_for_many_delays(real_agent_chat, ending, monkeypatch, caplog):
    """An outage of ten seconds with the delays of the product, all of it at a tenth."""
    from openprogram.runtime.conversation.production_driver import finalization

    first, longest = finalization.FINISH_BACKOFF_SECONDS
    monkeypatch.setattr(finalization, "FINISH_BACKOFF_SECONDS", (first / 10, longest / 10))
    h = real_agent_chat
    until = []

    def refuse(refused):
        if not refused:
            until.append(time.monotonic() + 1.0)
        return time.monotonic() < until[0]

    refused = _refuse_finish(monkeypatch, refuse)
    h.provider.add_response(ScriptedText("the answer"))
    _send(h)
    _wait(lambda: refused)
    while time.monotonic() < until[0] - 0.1:
        assert ending.steps == []
        time.sleep(0.02)
    _over(h)
    _wait(lambda: "updated" in ending.steps, detail=lambda: ending.steps)

    assert ending.steps == _IN_ORDER
    # Refused in the quick tries, and after each of the first growing delays.
    assert len(refused) >= finalization.FINISH_RETRIES + 3
    assert len([record for record in caplog.records if "could not be recorded" in record.message]) == 1
    h.provider.add_response(ScriptedText("again"))
    assert _refused(_send(h, "again")) == []
    _over(h)
    assert [reply["content"] for reply in _replies(h)] == ["the answer", "again"]


def test_a_stop_ends_the_wait_for_a_store_that_refused(real_agent_chat, ending, monkeypatch):
    from openprogram.runtime.conversation.production_driver import finalization

    monkeypatch.setattr(finalization, "FINISH_BACKOFF_SECONDS", (30.0, 30.0))
    refused = _refuse_finish(monkeypatch, lambda refused: len(refused) < finalization.FINISH_RETRIES)
    h = real_agent_chat
    h.provider.add_response(ScriptedText("the answer"))
    _send(h)
    _wait(lambda: len(refused) == finalization.FINISH_RETRIES)
    [execution] = h.store.list_for_session(h.session_id)
    started = time.monotonic()
    _command(h, "execution.cancel", execution, "stop-late")
    _over(h)
    assert time.monotonic() - started < 10
    _wait(lambda: "updated" in ending.steps, detail=lambda: ending.steps)
    # Stop answers with the stored execution. When the end is recorded first, that
    # answer is the ended execution, the same one the ending announces.
    steps = ending.only("ended", "frame", "updated")
    assert steps[0] == "ended"
    assert steps.count("ended") == steps.count("frame") == 1
    assert len(set(ending.updates)) == 1
    assert ending.statuses["execution"] is ExecutionStatus.CANCELLED


def _worker_stops_before_the_end_is_recorded(h, monkeypatch):
    """Runs the turn up to its content, then ends the Worker under it."""
    from openprogram.runtime.conversation import run_control

    stopping = threading.Event()
    with monkeypatch.context() as patch:
        patch.setattr(run_control, "_worker_stopping", stopping)

        def refuse(_refused):
            stopping.set()
            return True

        _refuse_finish(patch, refuse)
        _send(h)
        _wait(stopping.is_set)
        _wait(lambda: h.outcomes)
    [execution] = h.store.list_for_session(h.session_id)
    assert execution.status is ExecutionStatus.RUNNING
    return execution


@pytest.mark.parametrize("first", ["completed", "failed"])
def test_a_worker_stopped_between_content_and_end_is_continued(real_agent_chat, ending, monkeypatch, first):
    from openprogram.runtime.execution.recovery import restart

    h = real_agent_chat
    h.provider.add_response(ScriptedText("the answer") if first == "completed"
                            else ScriptedError("provider said no", error_reason="invalid_request", retryable=False))
    if first == "failed":
        h.provider.add_response(ScriptedText("the answer"))
    execution = _worker_stops_before_the_end_is_recorded(h, monkeypatch)
    assert ending.steps == []
    # The end of the reply is written with that of the execution: neither is there alone.
    assert [reply["status"] for reply in _replies(h)] == ["running"]

    # The next Worker finds the owner gone and continues the turn.
    h.control.recover_owner_loss(execution.execution_id, continuable=True)
    restart.reconcile(SimpleNamespace(_execution_store=h.store, _execution_control=h.control))
    _wait(lambda: h.store.get_execution(execution.execution_id).status is ExecutionStatus.COMPLETED,
          detail=lambda: (h.store.get_execution(execution.execution_id), h.activation_errors))
    _over(h)

    assert h.provider.call_count == (1 if first == "completed" else 2)
    [reply] = _replies(h)
    assert (reply["status"], reply["content"]) == ("completed", "the answer")
    assert not reply.get("error") and not reply.get("error_reason")
    assert [data["type"] for data in ending.frames] == ["result"]
    assert _status(h) == "done"


def test_a_stop_hook_turn_cut_off_before_its_end_is_continued(real_agent_chat, ending, stop_hook, monkeypatch):
    from openprogram.runtime.execution.recovery import restart

    h = real_agent_chat
    h.provider.add_response(ScriptedText("first"))
    h.provider.add_response(ScriptedText("second"))
    execution = _worker_stops_before_the_end_is_recorded(h, monkeypatch)
    h.control.recover_owner_loss(execution.execution_id, continuable=True)
    restart.reconcile(SimpleNamespace(_execution_store=h.store, _execution_control=h.control))
    _wait(lambda: h.store.get_execution(execution.execution_id).status is ExecutionStatus.COMPLETED,
          detail=lambda: (h.store.get_execution(execution.execution_id), h.activation_errors))
    _over(h)

    # The hook's answer was stored, so the model is not asked again.
    assert h.provider.call_count == 2
    assert [(reply["status"], reply["content"]) for reply in _replies(h)] == [
        ("completed", "first"), ("completed", "second")]
    assert [data["content"] for data in ending.frames] == ["first", "second"]
    assert _status(h) == "done"


def test_a_failure_after_a_tool_is_continued_without_running_the_tool_again(real_agent_chat, ending, monkeypatch):
    from openprogram.runtime.execution.recovery import restart

    h = real_agent_chat
    h.provider.add_response(ScriptedToolCall("first", {}, "first-call"))
    h.provider.add_response(ScriptedError("provider said no", error_reason="invalid_request", retryable=False))
    h.provider.add_response(ScriptedText("the answer"))
    execution = _worker_stops_before_the_end_is_recorded(h, monkeypatch)
    h.control.recover_owner_loss(execution.execution_id, continuable=True)
    restart.reconcile(SimpleNamespace(_execution_store=h.store, _execution_control=h.control))
    _wait(lambda: h.store.get_execution(execution.execution_id).status is ExecutionStatus.COMPLETED,
          detail=lambda: (h.store.get_execution(execution.execution_id), h.activation_errors))
    _over(h)

    assert (h.tools.calls, h.provider.call_count) == (["first"], 3)
    [reply] = _replies(h)
    assert (reply["status"], reply["content"]) == ("completed", "the answer")
    assert not reply.get("error")


@pytest.mark.timeout(400)    # A turn takes a second or more on a busy Windows computer.
def test_a_send_on_every_result_is_accepted(real_agent_chat, ending):
    """Each message goes out the moment the previous result arrives."""
    h = real_agent_chat
    turns = 100
    for index in range(turns + 1):
        h.provider.add_response(ScriptedText(f"answer {index}"))
    refused, threads = [], []

    def send_next(_data) -> None:
        index = len(ending.frames)
        if index > turns:
            return
        thread = threading.Thread(target=lambda: refused.extend(_refused(_send(h, f"message {index}"))), daemon=True)
        threads.append(thread)
        thread.start()

    ending.on_frame = send_next
    _send(h, "message 0")
    _wait(lambda: len(ending.frames) == turns + 1 or refused, timeout=300)
    for thread in threads:
        thread.join(30)
    _over(h)
    assert refused == []
    assert h.provider.call_count == turns + 1
    assert [reply["status"] for reply in _replies(h)] == ["completed"] * (turns + 1)


# What arrives between two steps of the ending. The step it arrives before:
_BETWEEN = ["content", "ended", "finishing", "frame", "updated"]


@pytest.mark.parametrize("arrives", ["stop", "send"])
@pytest.mark.parametrize("before", _BETWEEN)
def test_a_stop_or_send_between_two_steps_leaves_one_ending(
    real_agent_chat, ending, monkeypatch, before, arrives,
):
    """The turn waits at the step while the request is made in another thread."""
    import openprogram.runtime.conversation.turn_runtime as turn_runtime
    from openprogram.runtime.conversation.run_control import run_slot
    from openprogram.runtime.execution.control.service import RuntimeControlService

    h = real_agent_chat
    h.provider.add_response(ScriptedText("the answer"))
    h.provider.add_response(ScriptedText("the second answer"))
    sockets, threads, came = [], [], []

    def arrive():
        if came:
            return
        came.append(True)
        [execution] = h.store.list_for_session(h.session_id)

        def request():
            if arrives == "send":
                sockets.append(_send(h, "second"))
            else:
                _command(h, "execution.cancel", h.store.get_execution(execution.execution_id), "stop-between")

        thread = threading.Thread(target=request, daemon=True)
        thread.start()
        threads.append(thread)  # once started: the test joins what it finds here
        thread.join(0.3)

    def before_call(owner, name):
        call = getattr(owner, name)

        def run(*args, **kwargs):
            arrive()
            return call(*args, **kwargs)
        monkeypatch.setattr(owner, name, run)

    if before == "content":
        before_call(turn_runtime, "persist_assistant_message")
    elif before == "ended":
        before_call(RuntimeControlService, "finish_attempt")
    elif before == "finishing":
        before_call(run_slot, "finishing")
    else:
        record = ending.frame

        def frame(message, *args, **kwargs):
            data = json.loads(message) if isinstance(message, str) else message
            kind = (data.get("data") or {}).get("type")
            if (kind == "result" if before == "frame" else data.get("type") == "execution.updated"
                    and data["data"]["execution"]["status"] in _ENDED):
                arrive()
            record(message, *args, **kwargs)
        monkeypatch.setattr(h.server, "_broadcast", frame)
        monkeypatch.setattr("openprogram.runtime.events.emit_ws_frame", frame)

    _send(h, "first")
    _wait(lambda: threads)
    for thread in threads:
        thread.join(30)
    _over(h)

    executions = h.store.list_for_session(h.session_id)
    first = min(executions, key=lambda item: item.created_at)
    if arrives == "send" and not _refused(sockets[0]):
        _wait(lambda: len(ending.frames) == 2, detail=lambda: ending.steps)
        _over(h)
        assert [reply["status"] for reply in _replies(h)] == ["completed", "completed"]
    else:
        # A message sent while the turn still runs is refused, never lost.
        assert len(ending.frames) == 1
        assert len(_replies(h)) == 1
        if arrives == "send":
            assert before in {"content", "ended", "finishing"}
    if arrives == "stop" and before in {"content", "ended"}:
        assert first.status is ExecutionStatus.CANCELLED
    else:
        assert first.status is ExecutionStatus.COMPLETED
    assert ending.steps.index("ended") < ending.steps.index("frame")
    assert _status(h) in {"done", "idle"}


@pytest.mark.parametrize("before", ["content", "ended"])
def test_a_pause_after_the_last_safe_point_lets_the_turn_complete(real_agent_chat, ending, monkeypatch, before):
    import openprogram.runtime.conversation.turn_runtime as turn_runtime
    from openprogram.runtime.execution.control.service import RuntimeControlService
    from openprogram.runtime.execution.model import CommandKind, CommandStatus

    h = real_agent_chat
    owner, name = {"content": (turn_runtime, "persist_assistant_message"),
                   "ended": (RuntimeControlService, "finish_attempt")}[before]
    step, came = getattr(owner, name), []

    def pause_first(*args, **kwargs):
        if not came:
            [execution] = h.store.list_for_session(h.session_id)
            came.append(threading.Thread(target=_command, args=(h, "execution.pause", execution, "pause-late")))
            came[0].start()
            came[0].join(30)
        return step(*args, **kwargs)

    monkeypatch.setattr(owner, name, pause_first)
    h.provider.add_response(ScriptedText("the answer"))
    _send(h)
    _over(h)
    _wait(lambda: "updated" in ending.steps, detail=lambda: ending.steps)

    assert ending.steps == _IN_ORDER
    [execution] = h.store.list_for_session(h.session_id)
    assert execution.status is ExecutionStatus.COMPLETED
    [pause] = [item for item in h.store.list_commands(execution.execution_id) if item.kind is CommandKind.PAUSE]
    assert (pause.status, pause.rejection_code) == (CommandStatus.REJECTED, "execution_terminal")
    assert _status(h) == "done"


def test_a_stop_signal_without_a_recorded_command_ends_the_turn(real_agent_chat, ending, monkeypatch):
    """A transport may only set the run's cancel event, as A2A does."""
    from openprogram.runtime.conversation.production_driver import AgentProductionDriver
    from openprogram.runtime.execution.run_control.wakeups import set_and_fire

    h = real_agent_chat
    run, signals = AgentProductionDriver._run_turn, []

    def keep_signal(self, attempt, request, cancel_event, *args, **kwargs):
        signals.append(cancel_event)
        return run(self, attempt, request, cancel_event, *args, **kwargs)

    monkeypatch.setattr(AgentProductionDriver, "_run_turn", keep_signal)
    h.provider.block_calls.add(0)
    h.provider.add_response(ScriptedText("never shown"))
    execution = _chat(h)
    _wait(h.provider.entered.is_set)
    set_and_fire(signals[0])
    _over(h)
    _wait(lambda: "updated" in ending.steps, detail=lambda: ending.steps)

    assert h.store.get_execution(execution.execution_id).status is ExecutionStatus.INTERRUPTED
    assert [data["type"] for data in ending.frames] == ["result"]
    assert _status(h) != "running"


@pytest.mark.parametrize("before", ["content", "ended"])
def test_a_worker_stopping_before_the_end_is_recorded_announces_nothing(
    real_agent_chat, ending, monkeypatch, before,
):
    import openprogram.runtime.conversation.turn_runtime as turn_runtime
    from openprogram.runtime.conversation import run_control
    from openprogram.runtime.execution.control.service import RuntimeControlService

    h = real_agent_chat
    h.provider.add_response(ScriptedText("the answer"))
    stopping = threading.Event()
    monkeypatch.setattr(run_control, "_worker_stopping", stopping)

    def stop_and_fail(*_args, **_kwargs):
        stopping.set()
        raise OSError(9, "store closed")

    if before == "content":
        monkeypatch.setattr(turn_runtime, "persist_assistant_message", stop_and_fail)
    else:
        monkeypatch.setattr(RuntimeControlService, "finish_attempt", stop_and_fail)
    _send(h)
    _wait(lambda: h.outcomes)
    [execution] = h.store.list_for_session(h.session_id)
    assert execution.status in {ExecutionStatus.RUNNING, ExecutionStatus.PAUSED}
    assert ending.frames == []


def test_a_retry_right_after_a_failed_turn_is_accepted(real_agent_chat, ending, monkeypatch):
    h = real_agent_chat
    # The route looks the conversation up in the server's session cache.
    monkeypatch.setitem(h.server._sessions, h.session_id, {"id": h.session_id, "messages": []})
    monkeypatch.setattr(h.server, "_save_session", lambda *_a, **_k: None)
    h.provider.add_response(ScriptedText("an earlier answer"))
    h.provider.add_response(ScriptedError("provider said no", error_reason="invalid_request", retryable=False))
    h.provider.add_response(ScriptedText("the answer"))
    answers, threads = [], []

    def retry(data) -> None:
        if data["type"] == "error" and not threads:
            thread = threading.Thread(target=lambda: answers.append(_retry(h, data)), daemon=True)
            thread.start()
            threads.append(thread)  # Started first: the test joins it as soon as it is listed.

    ending.on_frame = retry
    _send(h, "first")
    _over(h)
    _send(h, "second")
    _wait(lambda: threads)
    threads[0].join(30)
    _wait(lambda: len(ending.frames) == 3, detail=lambda: (ending.steps, answers))
    _over(h)
    assert [data["type"] for data in ending.frames] == ["result", "error", "result"], ending.frames[-1]
    assert _status(h) == "done"


def _retry(h, data):
    from openprogram.interfaces.server.routes.chat_branches import post_chat_retry

    answer = asyncio.run(post_chat_retry(body={"session_id": h.session_id, "msg_id": data["msg_id"]}))
    return getattr(answer, "body", answer)


# The other ways into a turn. Each is entered where its transport enters it.


def _channel(h, ending, monkeypatch, request, _tmp_path):
    request.getfixturevalue("stub_routing")
    from openprogram.interfaces.channels.inbound import _conversation

    monkeypatch.setattr(_conversation, "_emit_ws_frame", ending.frame)
    assert _conversation.dispatch_inbound(
        channel="wechat", account_id="a", peer_kind="direct", peer_id="bob",
        user_text="hello", user_display="Bob", speaker_id="bob",
    ) == "the answer"


def _scheduled(h, ending, monkeypatch, request, tmp_path):
    from functools import partial

    from openprogram.runtime.conversation import production_driver
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.scheduler import worker

    # A run's own process drops the frames of its turn.
    monkeypatch.setattr(production_driver, "CanonicalAgentAdapter",
                        partial(production_driver.CanonicalAgentAdapter, event_sink=ending.frame))
    # The signed spec counts as verified, as in the channel tests.
    monkeypatch.setattr(worker, "_verify_execution_spec", lambda spec: (spec, None))
    worker._run_prompt_job({
        "prompt": "hello", "agent_id": "main", "session_id": h.session_id,
        "permission_mode": "ask", "job_authority": local_owner_authority(),
    }, str(tmp_path / "run.log"))


def _shown_to(ending, turn):
    """``turn`` with its frames recorded: these callers keep or drop them."""
    def run(request, *, on_event=None, **options):
        def seen(frame):
            ending.frame(frame)
            if on_event is not None:
                on_event(frame)
        return turn(request, on_event=seen, **options)
    return run


def _a2a(h, ending, monkeypatch, request, _tmp_path):
    import openprogram.runtime.conversation.turn_runtime as turn_runtime
    from openprogram.interfaces.a2a.runtime_adapter import build_runtime_a2a_handler
    from openprogram.state.protocols.a2a import A2ATaskRecord

    monkeypatch.setattr(turn_runtime, "process_user_turn", _shown_to(ending, turn_runtime.process_user_turn))
    now = time.time()
    record = A2ATaskRecord(
        task_id="task-1", context_id="context-1", workspace_id="default", org_id=None,
        owner_principal_id="owner/install/0123456789abcdef", agent_id=None, state="working",
        status_message=None, history=(), artifacts=(), metadata={}, created_at=now, updated_at=now)
    answer = asyncio.run(build_runtime_a2a_handler()(
        record, {"role": "user", "parts": [{"kind": "text", "text": "hello"}]}))
    assert answer["parts"] == [{"kind": "text", "text": "the answer"}]


def _mcp(h, ending, monkeypatch, request, _tmp_path):
    from openprogram.interfaces.mcp_server.service import MCPClientContext, MCPService
    from openprogram.runtime.conversation.turn_runtime import process_user_turn
    from openprogram.runtime.permissions.authority import mcp_client_authority

    client = "0123456789abcdef"
    service = MCPService(MCPClientContext(client, mcp_client_authority(client)), session_db=h.sessions,
                         process_user_turn=_shown_to(ending, process_user_turn))
    answer = asyncio.run(service.prompt_send("hello", session_id=None, request_id="request-1"))
    assert "the answer" in answer.content[0].text


def _print(h, ending, monkeypatch, request, tmp_path):
    from openprogram.interfaces.cli.print_mode import print_turn

    run = print_turn.run_in_process(h.session_id, "hello", agent_id="main", cwd=tmp_path,
                                    project_binding=False, on_event=ending.frame)
    assert run.reply == "the answer"


def _goal(h, ending, monkeypatch, request, _tmp_path):
    from openprogram.programs.tools.planning.goal import chat

    monkeypatch.setattr(chat, "start_next", lambda *_args, **_kwargs: None)
    chat.create(h.session_id, "finish the requested work")
    chat.start_from_controls(h.session_id)


@pytest.mark.parametrize("enter", [_channel, _scheduled, _a2a, _mcp, _print, _goal],
                         ids=lambda enter: enter.__name__.strip("_"))
def test_every_entry_ends_its_turn_in_the_same_order(
    real_agent_chat, ending, monkeypatch, request, tmp_path, enter,
):
    h = real_agent_chat
    h.provider.add_response(ScriptedText("the answer"))
    enter(h, ending, monkeypatch, request, tmp_path)
    _wait(lambda: "updated" in ending.steps, detail=lambda: ending.steps)
    _over(h, ending.session_id)

    assert ending.steps == _IN_ORDER
    assert ending.statuses["execution"] is ExecutionStatus.COMPLETED
    assert ending.rows["ended"] == ("completed", "the answer")
    [reply] = _replies(h, ending.session_id)
    assert reply["status"] == "completed"


@pytest.mark.parametrize("through", ["watch", "steering"])
def test_who_waits_for_the_execution_reads_an_announced_turn(
    real_agent_chat, ending, monkeypatch, as_owner, through,
):
    """An execution is terminal before its conversation is; a wait covers both."""
    from fastapi import FastAPI

    from openprogram.interfaces.server.routes import sessions as routes
    from openprogram.runtime.conversation.turn_runtime import turn_writer

    h = real_agent_chat
    closing, seen = threading.Event(), []
    finished = turn_writer.mark_session_finished

    def slow(*args, **kwargs):
        closing.set()
        time.sleep(0.5)
        return finished(*args, **kwargs)

    # ``completion`` calls the name it imported.
    monkeypatch.setattr("openprogram.runtime.conversation.turn_runtime.completion.mark_session_finished", slow)
    reads = routes._execution_reply

    def read_reply(db, store, record):
        assert record.execution_id == execution.execution_id
        seen.append(_status(h))
        return reads(db, store, record)

    monkeypatch.setattr(routes, "_execution_reply", read_reply)
    h.provider.add_response(ScriptedText("the answer"))
    execution = _chat(h)
    assert closing.wait(30)
    assert h.store.get_execution(execution.execution_id).status is ExecutionStatus.COMPLETED
    if through == "watch":
        app = FastAPI()
        routes.register(app)
        answer = as_owner(app).post("/api/sessions/cross/watch",
                                    json={"target": execution.execution_id, "timeout": 10}).json()
        assert answer["execution_status"] == "completed"
    else:
        monkeypatch.setattr(routes, "resolve_cross_target", lambda *_a, **_k: (h.session_id, None, None))
        from openprogram.runtime.conversation.peer_agents import dispatch
        from openprogram.runtime.execution.model import CommandKind, CommandStatus

        # Model a steer the execution consumed before closing. The send waits
        # for that exact execution, not the conversation's latest reply.
        cmd = SimpleNamespace(command_id="cmd_steer", execution_id=execution.execution_id,
                              kind=CommandKind.STEER, status=CommandStatus.APPLIED)
        get_command = h.store.get_command

        def deliver(*, on_admitted, **_kwargs):
            on_admitted(dispatch.DeliveryAdmission("steering", h.session_id, "", cmd.execution_id, cmd.command_id))
            return "[steering]"

        monkeypatch.setattr(dispatch, "deliver", deliver)
        monkeypatch.setattr(h.store, "get_command", lambda cid: cmd if cid == cmd.command_id else get_command(cid))
        answer, _code = routes._cross_send_sync(
            {"to": h.session_id, "message": "one more thing", "timeout": 10, "steer": True}, {}
        )
        assert answer["steered"] is True
    assert answer["reply"] == "the answer"
    assert seen == ["done"]
    _over(h)


def test_a_failure_shown_by_somebody_else_is_not_overwritten(real_agent_chat, ending, monkeypatch):
    """The execution was ended as failed under the turn, which answers later."""
    h = real_agent_chat
    h.provider.add_response(ScriptedText("too late"))
    h.provider.block_calls.add(0)
    execution = _chat(h)
    _wait(h.provider.entered.is_set)
    current = h.store.get_execution(execution.execution_id)
    h.sessions.merge_node_metadata(h.session_id, _replies(h)[0]["id"], {"status": "error", "error": "lost"})
    h.control.finish_attempt(
        attempt_id=current.current_attempt_id, generation=current.owner_lease["generation"],
        expected_execution_version=current.status_version, target=ExecutionStatus.FAILED,
        outcome="failed", reason_code="agent_runner_error", failure_text="lost")
    h.provider.release.set()
    _wait(lambda: h.outcomes)
    [reply] = _replies(h)
    assert reply["status"] == "error" and reply["error"]
    assert _status(h) != "running"
