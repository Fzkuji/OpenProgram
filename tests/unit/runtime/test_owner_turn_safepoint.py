"""Regression tests for owner_turn safepoint suspension handling."""
from __future__ import annotations

import threading
from types import SimpleNamespace

from openprogram.runtime.conversation.turn_admission import owner_turn
from openprogram.runtime.execution.model import ExecutionStatus
from tests.support.claims import stand_in


def _run_owner_turn(monkeypatch, *, result, execution_status=None, notify_on_pause=False):
    from openprogram.runtime.conversation import production_driver
    from openprogram.runtime.conversation.turn_admission import turn_input
    from openprogram.runtime.permissions import authority

    called: list[object] = []

    class FakeStore:
        def get_execution(self, _exec_id):
            if execution_status is None:
                return None
            return SimpleNamespace(status=execution_status)

    class FakeAdapter:
        def __init__(self, event_sink=None):
            self.store = FakeStore()

        def admit(self, request, **_kw):
            return SimpleNamespace(execution_id="exec-1", status_version=1)

        async def activate(self, admission, *, on_activated=None):
            return (SimpleNamespace(), result)

        def fail_admission(self, admission, **_kw):
            return True

    monkeypatch.setattr(production_driver, "CanonicalAgentAdapter", FakeAdapter)
    monkeypatch.setattr(turn_input, "build_turn_request", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(authority, "local_owner_authority", lambda: {"actor": "owner"})
    claims = stand_in(monkeypatch)

    owner_turn.start_owner_turn(
        "sess-1",
        "main",
        "hello",
        on_done=lambda res: called.append(res),
        notify_on_pause=notify_on_pause,
    )
    # ``on_done`` runs after the branch was given back.
    for thread in threading.enumerate():
        if thread.name == "owner-turn":
            thread.join(timeout=5.0)
    assert claims[-1][0] == "release"
    return called


def test_owner_turn_does_not_call_on_done_when_suspended_at_safepoint(monkeypatch):
    paused_result = SimpleNamespace(final_text="partial", _execution_safe_point_handoff=True)
    called = _run_owner_turn(
        monkeypatch,
        result=paused_result,
        execution_status=ExecutionStatus.PAUSED,
        notify_on_pause=False,
    )
    assert called == []


def test_owner_turn_calls_on_done_when_completed(monkeypatch):
    done_result = SimpleNamespace(final_text="all done")
    called = _run_owner_turn(
        monkeypatch,
        result=done_result,
        execution_status=ExecutionStatus.COMPLETED,
        notify_on_pause=False,
    )
    assert called == [done_result]


def test_owner_turn_calls_on_done_on_safepoint_when_notify_on_pause_enabled(monkeypatch):
    paused_result = SimpleNamespace(final_text="", _execution_safe_point_handoff=True)
    called = _run_owner_turn(
        monkeypatch,
        result=paused_result,
        execution_status=ExecutionStatus.PAUSED,
        notify_on_pause=True,
    )
    assert called == [paused_result]
