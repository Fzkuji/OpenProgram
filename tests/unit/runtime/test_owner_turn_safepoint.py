"""Regression tests for owner_turn safepoint suspension handling."""
from __future__ import annotations

import threading
from types import SimpleNamespace

from openprogram.runtime.conversation.turn_admission import owner_turn
from openprogram.runtime.execution.model import ExecutionStatus


def _run_owner_turn(monkeypatch, *, result, execution_status=None, notify_on_pause=False):
    from openprogram.runtime.conversation import production_driver
    from openprogram.runtime.conversation.run_control import run_slot
    from openprogram.runtime.conversation.turn_admission import turn_input
    from openprogram.runtime.permissions import authority

    finished = threading.Event()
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

        async def activate(self, admission):
            return (SimpleNamespace(), result)

        def fail_admission(self, admission, **_kw):
            return True

    orig_finish = run_slot.finish

    def _finish(*args, **kwargs):
        try:
            return orig_finish(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(production_driver, "CanonicalAgentAdapter", FakeAdapter)
    monkeypatch.setattr(turn_input, "build_turn_request", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(authority, "local_owner_authority", lambda: {"actor": "owner"})
    monkeypatch.setattr(run_slot, "reserve", lambda *a, **k: True)
    monkeypatch.setattr(run_slot, "activate", lambda *a, **k: True)
    monkeypatch.setattr(run_slot, "finish", _finish)

    owner_turn.start_owner_turn(
        "sess-1",
        "main",
        "hello",
        on_done=lambda res: called.append(res),
        notify_on_pause=notify_on_pause,
    )
    assert finished.wait(5.0)
    # Give activate() thread a moment after run_slot.finish() to invoke on_done if applicable.
    for thread in threading.enumerate():
        if thread.name == "owner-turn":
            thread.join(timeout=2.0)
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
