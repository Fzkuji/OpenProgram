"""Who is given a branch when, and that a turn keeps it to its last work.

A turn sends its terminal frame (``result``, or ``error``) and then still
finishes up: it closes its execution record and context figures and only then
gives its branch back. A message sent on seeing that frame waits for that: it
is admitted once the branch is free, never while the first turn can still
write. ``branch_holder.take`` holds the rule for every kind of work.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from tests.component.agent.execution.test_agent_continuation_real import (  # noqa: F401
    _WebSocket,
    _wait,
    real_agent_chat,
)
from openprogram.runtime.execution import branch_holder
from openprogram.runtime.execution.branch_holder import BranchTaken, take
from openprogram.runtime.execution.model import ExecutionStatus
from tests.component.execution import test_branch_holder as _holder
from tests.component.execution.test_branch_holder import _admit, _run
from tests.support.claims import give_back, have, owners

chat = _holder.chat


def _send(harness, text: str, frames: list, stamps: dict) -> None:
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    class _Socket(_WebSocket):
        async def send_text(self, value: str) -> None:
            frame = json.loads(value)
            if frame.get("type") == "chat_ack":
                stamps.setdefault("ack", time.monotonic())
            frames.append(frame)

    asyncio.run(handle_chat(_Socket(), {
        "text": text, "session_id": harness.session_id, "permission_mode": "bypass",
    }))


def test_a_send_racing_the_result_frame_is_admitted_once_the_branch_is_free(
    real_agent_chat, monkeypatch,
):
    from tests.component.providers.scripted_provider import ScriptedText

    h = real_agent_chat
    server = h.server
    h.provider.add_response(ScriptedText("first"))
    h.provider.add_response(ScriptedText("second"))

    stamps: dict = {}
    second_frames: list[dict] = []
    second_done = threading.Event()
    raced = threading.Event()

    def send_second():
        try:
            _send(h, "second", second_frames, stamps)
        finally:
            second_done.set()

    def broadcast(message, *_args, **_kwargs):
        if raced.is_set() or '"result"' not in message:
            return
        data = json.loads(message).get("data") or {}
        if data.get("type") != "result":
            return
        raced.set()
        # The second message goes out the instant the first turn's result
        # does; the first turn's thread is held at that frame meanwhile.
        threading.Thread(target=send_second, daemon=True).start()
        second_done.wait(0.5)

    monkeypatch.setattr(server, "_broadcast", broadcast)
    release = branch_holder.Claim.release

    def timed_release(claim):
        release(claim)
        stamps.setdefault("first_released", time.monotonic())

    monkeypatch.setattr(branch_holder.Claim, "release", timed_release)

    first_frames: list[dict] = []
    _send(h, "first", first_frames, {})
    assert any(frame.get("type") == "chat_ack" for frame in first_frames)
    assert second_done.wait(30), "the second send never got an answer"

    refusals = [frame["data"] for frame in second_frames
                if (frame.get("data") or {}).get("type") == "error"]
    assert refusals == []
    assert any(frame.get("type") == "chat_ack" for frame in second_frames)
    # Admitted only once the first turn had given its branch back.
    assert stamps["first_released"] <= stamps["ack"]
    _wait(lambda: h.provider.call_count == 2 and not server._is_run_active(h.session_id))


def _later(seconds: float, action) -> None:
    timer = threading.Timer(seconds, action)
    timer.daemon = True
    timer.start()


def _claimed_turn(chat, owner: str = "turn-a", **request):
    """A running turn and its claim, as every launch leaves them."""
    claim = take(chat.sid, request.get("branch_id"), owner=owner)
    execution = _admit(chat, user_msg_id=owner, **request)
    claim.bind(execution.execution_id)
    return claim, _run(chat, execution)


def _end(chat, execution, status: ExecutionStatus) -> None:
    with chat.store._transaction() as tables:
        if status is ExecutionStatus.CANCELLED:
            execution = chat.store._transition_execution(
                tables, execution.execution_id, expected_version=execution.status_version,
                target=ExecutionStatus.CANCELLING, reason_code="t")
        chat.store._transition_execution(tables, execution.execution_id, expected_version=execution.status_version,
                                         target=status, reason_code="t", clear_owner=True)


@pytest.mark.parametrize("status", [ExecutionStatus.COMPLETED, ExecutionStatus.CANCELLED])
@pytest.mark.parametrize("side", [False, True])
def test_a_message_after_the_end_or_a_stop_waits_for_the_last_work(chat, status, side):
    request = {"branch_id": chat.other, "side_branch": True, "advance_head": False} if side else {}
    claim, execution = _claimed_turn(chat, **request)
    started = time.monotonic()
    with pytest.raises(BranchTaken) as refused:
        take(chat.sid, request.get("branch_id"), owner="too-early")
    assert refused.value.holder.execution_id == execution.execution_id
    assert time.monotonic() - started < 1.0, "a turn that still runs is not waited for"

    _end(chat, execution, status)
    assert branch_holder.holder(chat.store, chat.sid, request.get("branch_id")).state == "ending"
    _later(0.2, claim.release)
    following = take(chat.sid, request.get("branch_id"), owner="turn-b")
    assert not claim.given and owners(chat.sid) == ["turn-b"]
    following.release()


def test_the_last_work_of_a_turn_holds_the_branch_for_a_bounded_time(chat, monkeypatch):
    monkeypatch.setattr(branch_holder, "ENDING_SECONDS", 0.2)
    hung, execution = _claimed_turn(chat)
    _end(chat, execution, ExecutionStatus.COMPLETED)
    started = time.monotonic()
    assert take(chat.sid, owner="turn-b", wait=5.0).given
    assert time.monotonic() - started < 3.0
    give_back(chat.sid)


def test_a_claim_does_not_run_out(chat):
    """A turn that runs for hours, an A2A one as well, keeps its conversation."""
    claim = take(chat.sid, owner="a2a")
    claim.started_at -= 100_000
    assert not have(chat.sid, "typed")
    execution = _admit(chat, user_msg_id="a2a", source="a2a")
    claim.bind(execution.execution_id)
    _run(chat, execution)
    assert not have(chat.sid, "typed")
    claim.release()


def test_a_turn_frees_the_branch_it_left_and_has_the_one_it_writes_on(chat):
    """An edit is taken on the branch it leaves; its turn runs on a new one."""
    edit = take(chat.sid, owner="edit", kind="edit")
    assert not have(chat.sid, "typed")
    edit.bind(_run(chat, _admit(chat, branch_id=chat.other, side_branch=True, advance_head=False)).execution_id)
    assert have(chat.sid, "typed") and not have(chat.sid, "typed-there", chat.other)
    give_back(chat.sid)


def test_work_without_a_turn_keeps_a_turn_in_line_from_starting(chat):
    compact = take(chat.sid, owner="compact_1", kind="compact")
    queued = _admit(chat)
    assert branch_holder.in_the_way(chat.store, queued).claim is compact
    compact.release()
    assert branch_holder.in_the_way(chat.store, queued) is None
    # The turn in line is next: nobody else is given the branch.
    assert not have(chat.sid, "typed")


def test_an_operation_on_files_holds_every_branch(chat):
    rewind = take(chat.sid, owner="rewind_1", kind="rewind", scope="conversation")
    assert not have(chat.sid, "typed") and not have(chat.sid, "typed", chat.other)
    rewind.release()
    assert have(chat.sid, "typed", chat.other)
    give_back(chat.sid)


def test_the_repeat_of_a_keyed_operation_waits_for_it(chat):
    first = take(chat.sid, owner="rewind_1", kind="rewind", key="k")
    _later(0.2, first.release)
    again = take(chat.sid, owner="rewind_2", kind="rewind", key="k", repeat_wait=10.0)
    assert not first.given
    with pytest.raises(BranchTaken):
        take(chat.sid, owner="rewind_3", kind="rewind", key="another", repeat_wait=10.0)
    again.release()


def test_one_launch_tells_the_clients_and_gives_the_branch_back(chat, monkeypatch):
    from types import SimpleNamespace

    from openprogram.interfaces.server import server
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
    from openprogram.runtime.conversation.turn_admission.start_turn import start_turn
    from openprogram.runtime.permissions.authority import local_owner_authority

    frames: list[dict] = []
    monkeypatch.setattr(server, "_broadcast", lambda value, *_a, **_k: frames.append(json.loads(value)))
    order: list[str] = []

    def runner(*, request, cancel_event=None):
        order.append("run")
        return SimpleNamespace(failed=False, stopped=False, final_text="", assistant_msg_id=None, error=None)

    claim = take(chat.sid, owner="msg")
    adapter = CanonicalAgentAdapter(store=chat.store, turn_runner=runner)
    admission = adapter.admit(
        TurnRequest(session_id=chat.sid, user_text="x", agent_id="main", source="web", user_msg_id="msg"),
        trusted_actor=local_owner_authority(), user_message_id="msg", config_snapshot_ref="t")
    done = threading.Event()
    start_turn(adapter, admission, claim,
               last_work=lambda _activated, _error: order.append("last work" if claim.given else "too late"),
               on_done=lambda _activated: (order.append("free" if not claim.given else "held"), done.set()))
    assert done.wait(30)
    assert order == ["run", "last work", "free"]
    told = [frame for frame in frames if frame["type"] in ("running_task", "running_task_clear")]
    assert [frame["type"] for frame in told][0] == "running_task" and told[-1]["type"] == "running_task_clear"
    assert {frame["data"]["execution_id"] for frame in told} == {admission.execution_id}
    assert told[0]["data"]["op_id"] == claim.op_id and told[0]["data"]["msg_id"] == "msg"

    # A thread that cannot start ends the turn and gives the branch back.
    claim = take(chat.sid, owner="msg-2")
    admission = adapter.admit(
        TurnRequest(session_id=chat.sid, user_text="x", agent_id="main", source="web", user_msg_id="msg-2"),
        trusted_actor=local_owner_authority(), user_message_id="msg-2", config_snapshot_ref="t")
    monkeypatch.setattr("openprogram.runtime.conversation.turn_admission.start_turn.threading.Thread.start",
                        lambda _thread: (_ for _ in ()).throw(RuntimeError("no more threads")))
    with pytest.raises(RuntimeError, match="no more threads"):
        start_turn(adapter, admission, claim)
    assert not claim.given
    assert chat.store.get_execution(admission.execution_id).status is ExecutionStatus.FAILED
