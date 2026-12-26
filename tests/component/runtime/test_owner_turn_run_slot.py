"""A turn the runtime starts on its own has the conversation's branch like a typed one."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from openprogram.runtime.execution import branch_holder
from openprogram.runtime.execution.branch_holder import BranchTaken, take
from openprogram.runtime.execution.model import ExecutionStatus
from tests.component.agent.execution.test_agent_continuation_real import _wait
from tests.component.execution import test_branch_holder as _holder
from tests.support.claims import give_back, have, owners

chat = _holder.chat


@pytest.fixture
def turns(chat, monkeypatch):
    """The conversation, with a stub in place of the model that runs until ``go`` is set."""
    from openprogram.interfaces.server import server
    from openprogram.runtime.conversation import production_driver

    real = production_driver.CanonicalAgentAdapter
    ran, go = [], threading.Event()

    def runner(*, request, cancel_event=None):
        ran.append(request.user_text)
        assert go.wait(30)
        return SimpleNamespace(failed=False, stopped=False, final_text="ok", assistant_msg_id=None, error=None)

    monkeypatch.setattr(production_driver, "CanonicalAgentAdapter",
                        lambda **kw: real(store=chat.store, turn_runner=runner, **kw))
    told: list[tuple] = []
    monkeypatch.setattr(server, "_emit_running_task_event", lambda _sid, **ids: told.append((None, ids)))
    monkeypatch.setattr(server, "_emit_branch_running_task_event",
                        lambda _sid, branch, **ids: told.append((branch, ids)))
    chat.ran, chat.go, chat.told = ran, go, told
    yield chat
    go.set()
    _wait(lambda: not owners(chat.sid))


def test_an_owner_turn_is_refused_while_another_turn_has_the_branch(turns):
    from openprogram.runtime.conversation.turn_admission.owner_turn import (
        start_owner_turn, start_owner_turn_when_free,
    )

    assert have(turns.sid, "typed")
    with pytest.raises(BranchTaken):
        start_owner_turn(turns.sid, "main", "wake")
    assert start_owner_turn_when_free(turns.sid, "main", "wake", wait_s=0.1) is None
    assert turns.store.list_for_session(turns.sid) == []
    give_back(turns.sid, "typed")


def test_an_owner_turn_has_the_branch_until_it_ends(turns):
    from openprogram.runtime.conversation.turn_admission.owner_turn import start_owner_turn

    done: list = []
    execution_id = start_owner_turn(turns.sid, "main", "wake", on_done=done.append)
    _wait(lambda: turns.ran == ["wake"])
    assert branch_holder.holder(turns.store, turns.sid).execution_id == execution_id
    assert not have(turns.sid, "typed")
    turns.go.set()
    _wait(lambda: done)
    assert done[0].final_text == "ok" and not owners(turns.sid)
    assert have(turns.sid, "typed")
    give_back(turns.sid, "typed")


@pytest.mark.parametrize("side", [False, True])
def test_a_turn_in_line_starts_when_the_branch_is_free_and_is_then_told(turns, side):
    """A Goal's next turn is admitted while another turn has the branch. It
    has a claim once it starts, on the branch it writes on, and is told there."""
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation import production_driver
    from openprogram.runtime.conversation.turn_admission.start_turn import start_turn
    from openprogram.runtime.permissions.authority import local_owner_authority

    branch = turns.other if side else None
    before = take(turns.sid, branch, owner="notice")
    adapter = production_driver.CanonicalAgentAdapter()
    request = TurnRequest(session_id=turns.sid, user_text="next", agent_id="main", source="goal", user_msg_id="goal",
                          **({"branch_id": branch, "side_branch": True, "advance_head": False} if side else {}))
    admission = adapter.admit(request, trusted_actor=local_owner_authority(), user_message_id="goal",
                              config_snapshot_ref="t")
    start_turn(adapter, admission)
    time.sleep(0.2)
    assert turns.ran == [] and owners(turns.sid) == ["notice"] and turns.told == []
    before.release()
    _wait(lambda: turns.ran == ["next"])
    assert owners(turns.sid) == ["goal"] and turns.told[-1] == (branch, {})
    assert not have(turns.sid, "typed", branch)
    turns.go.set()
    # The claim is gone before the clients are told of it.
    _wait(lambda: not owners(turns.sid) and turns.told[-1][1])
    assert turns.told[-1] == (branch, {"cleared_msg_id": "goal", "cleared_execution_id": admission.execution_id})


def test_a_turn_ended_while_it_waits_never_has_the_branch(turns):
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation import production_driver
    from openprogram.runtime.conversation.turn_admission.start_turn import start_turn
    from openprogram.runtime.permissions.authority import local_owner_authority

    before = take(turns.sid, owner="notice")
    adapter = production_driver.CanonicalAgentAdapter()
    admission = adapter.admit(
        TurnRequest(session_id=turns.sid, user_text="next", agent_id="main", source="goal", user_msg_id="goal"),
        trusted_actor=local_owner_authority(), user_message_id="goal", config_snapshot_ref="t")
    done: list = []
    start_turn(adapter, admission, on_done=lambda activated: done.append(activated))
    assert adapter.fail_admission(admission)
    _wait(lambda: done)
    assert done == [None] and turns.ran == [] and owners(turns.sid) == ["notice"]
    assert turns.store.get_execution(admission.execution_id).status is ExecutionStatus.FAILED
    before.release()


def test_a_notice_does_not_wait_for_a_held_lock(turns):
    """``at_once`` waits for nothing, on another branch either: a
    conversation whose lock is held gets the notice at the next sweep."""
    from openprogram.state.store.session.files.session_lock import SessionLockTimeout, session_interprocess_lock

    held, done = threading.Event(), threading.Event()

    def hold():
        with session_interprocess_lock(turns.sid):
            held.set()
            done.wait(10)

    holding = threading.Thread(target=hold)
    holding.start()
    try:
        assert held.wait(5)
        started = time.monotonic()
        with pytest.raises(SessionLockTimeout):
            take(turns.sid, turns.other, owner="m", at_once=True)
        assert time.monotonic() - started < 1
    finally:
        done.set()
        holding.join()
