"""Wave 4A tests: priority EventBus gates/transforms, hook conditions, hot-reload, and canonical turn.stop."""
from __future__ import annotations

from types import SimpleNamespace

from openprogram.runtime.events import (
    create_event_bus,
    get_event_bus,
    make_event,
    reload_config_hooks,
)
from openprogram.runtime.events.hook_match import matches_condition


def test_event_bus_priority_ordering_and_has_gates():
    bus = create_event_bus()
    assert not bus.has_gates("tool.before")
    order: list[str] = []

    def g_late(_ev):
        order.append("p200")
        return None

    def g_default_1(_ev):
        order.append("p100_a")
        return None

    def g_default_2(_ev):
        order.append("p100_b")
        return None

    def g_early(_ev):
        order.append("p10")
        return None

    bus.subscribe_gate("tool.before", g_late, priority=200)
    bus.subscribe_gate("tool.before", g_default_1)
    bus.subscribe_gate("tool.before", g_default_2)
    u_early = bus.subscribe_gate("tool.before", g_early, priority=10)
    assert bus.has_gates("tool.before")

    out = bus.emit_gate(make_event("tool.before", "tool", {"tool": "bash"}))
    assert out.allowed
    assert order == ["p10", "p100_a", "p100_b", "p200"]

    u_early()
    order.clear()
    bus.emit_gate(make_event("tool.before", "tool", {"tool": "bash"}))
    assert order == ["p100_a", "p100_b", "p200"]

    t_order: list[str] = []
    bus.subscribe_transform("tool.result", lambda _ev, v: (t_order.append("t50"), v + ":50")[1], priority=50)
    bus.subscribe_transform("tool.result", lambda _ev, v: (t_order.append("t10"), v + ":10")[1], priority=10)
    rewritten = bus.emit_transform(make_event("tool.result", "tool", {"tool": "read"}), "raw")
    assert t_order == ["t10", "t50"]
    assert rewritten == "raw:10:50"


def test_when_conditions_read_the_events_fields():
    secret = make_event("tool.before", "tool", {"tool": "bash", "path": "/repo/src/secret.env"})
    other = make_event("tool.before", "tool", {"tool": "read", "path": "/repo/README.md"})
    condition = {"tool": {"in": ["bash", "write"]}, "path": {"glob": "*/secret.*"}}
    assert matches_condition(secret, condition) and not matches_condition(other, condition)
    assert matches_condition(secret, {"path": {"regex": r"secret\.env$"}, "command": {"exists": False}})


def test_reload_config_hooks_and_when_filter():
    bus = create_event_bus()
    ran: list[str] = []
    # Prompt/http style notifiers or shell gates with `when` skip non-matching events cleanly
    count1 = reload_config_hooks(bus=bus, hooks_config={
        "tool.before": [{
            "name": "g1",
            "command": "echo nope >&2; exit 2",
            "when": {"tool": "blocked_only"},
            "fail_closed": True,
            "priority": 15,
        }],
    })
    assert count1 == 1
    # Non-matching tool skips shell invocation completely
    assert bus.emit_gate(make_event("tool.before", "tool", {"tool": "read"})).allowed
    # Reload replaces previous hook cleanly
    count2 = reload_config_hooks(bus=bus, hooks_config={})
    assert count2 == 0
    assert not bus.has_gates("tool.before")
    assert ran == []


def test_canonical_turn_stop_parity(monkeypatch):
    from openprogram.runtime.conversation import turn_runtime
    from openprogram.runtime.conversation.turn_runtime import types as tr_types

    bus = get_event_bus()
    calls: list[str] = []

    def _fake_once(req, on_event=None, cancel_event=None, execution_context=None):
        calls.append(req.user_text)
        return tr_types.TurnResult(
            final_text=f"done:{len(calls)}",
            user_msg_id=f"u{len(calls)}",
            assistant_msg_id=f"a{len(calls)}",
        )

    monkeypatch.setattr(turn_runtime, "_process_turn_once", _fake_once)
    # Without turn.stop gates, canonical_execution returns straight after 1 turn
    req = SimpleNamespace(
        session_id="sess-canon",
        user_text="hi",
        source="chat",
        agent_id="main",
        user_msg_id=None,
        user_already_persisted=False,
    )
    res_no_gate = turn_runtime.execute_turn(req, execution_context={"canonical_execution": True})
    assert res_no_gate.final_text == "done:1" and len(calls) == 1

    # With a turn.stop gate on the bus, canonical_execution honors continue_stop_hook_turns
    monkeypatch.setattr(
        "openprogram.state.authority.runtime_authority",
        lambda *_a, **_k: {},
    )
    monkeypatch.setattr(
        "openprogram.runtime.permissions.identity.detached_from_window",
        lambda *_a: False,
    )

    from dataclasses import dataclass

    @dataclass
    class _Req:
        session_id: str = "sess-canon"
        user_text: str = "hi"
        source: str = "chat"
        agent_id: str = "main"
        user_msg_id: str | None = None
        user_already_persisted: bool = False
        branch_from: str | None = None
        history_override: object = None
        attachments: object = None
        spawn_caller: object = None
        detached: bool = False

    calls.clear()

    def _stop_once_gate(ev):
        if not ev.payload.get("stop_hook_active"):
            return "run verification tests"
        return None

    unsub = bus.subscribe_gate("turn.stop", _stop_once_gate, name="canon-verify")
    try:
        events = []

        def deferred(*args, **kwargs):
            result = _fake_once(*args, **kwargs)
            result._deferred_turn_close = lambda continuing=False: events.append(
                "continue" if continuing else "result"
            )
            return result

        monkeypatch.setattr(turn_runtime, "_process_turn_once", deferred)
        res_gated = turn_runtime.execute_turn(_Req(), execution_context={"canonical_execution": True})
        assert events == ["continue", "result"]
        assert len(calls) == 2
        assert "[hook] run verification tests" in calls[1]
        assert res_gated.final_text == "done:2"

        # A safe-point handoff turn must NOT trigger turn.stop continuation
        calls.clear()

        def _fake_handoff(req, on_event=None, cancel_event=None, execution_context=None):
            calls.append(req.user_text)
            res = tr_types.TurnResult(final_text="paused", user_msg_id="u1", assistant_msg_id="a1")
            setattr(res, "_execution_safe_point_handoff", True)
            return res

        monkeypatch.setattr(turn_runtime, "_process_turn_once", _fake_handoff)
        res_paused = turn_runtime.execute_turn(_Req(), execution_context={"canonical_execution": True})
        assert len(calls) == 1 and res_paused.final_text == "paused"
    finally:
        unsub()


def test_canonical_turn_stop_resets_safepoint_turn_on_continuation():
    from openprogram.runtime.conversation.production_driver.safe_points import _AgentSafePointHook
    from openprogram.runtime.conversation.turn_runtime.stop_hook import continue_stop_hook_turns
    from openprogram.runtime.conversation.turn_runtime import types as tr_types
    from dataclasses import dataclass

    @dataclass
    class _Req:
        session_id: str = "sess-reset"
        user_text: str = "hi"
        source: str = "chat"
        agent_id: str = "main"
        user_msg_id: str | None = "u1"
        user_already_persisted: bool = False
        branch_from: str | None = None
        history_override: object = None
        attachments: object = None
        spawn_caller: object = None
        detached: bool = False

    class _MockHook:
        def __init__(self):
            self.record = SimpleNamespace(state=SimpleNamespace(turn={"user_message_id": "u1"}))
            self.reset_calls = 0

        def reset_turn(self):
            self.reset_calls += 1
            self.record.state.turn = {}

    assert hasattr(_AgentSafePointHook, "reset_turn")
    hook = _MockHook()
    bus = get_event_bus()
    unsub = bus.subscribe_gate(
        "turn.stop",
        lambda ev: None if ev.payload.get("stop_hook_active") else "finish checks",
        name="reset-check",
    )
    seen_hooks: list[dict] = []

    def _run_turn(next_req, on_event=None, cancel_event=None, execution_context=None):
        seen_hooks.append(dict(hook.record.state.turn))
        return tr_types.TurnResult(final_text="ok2", user_msg_id="u2", assistant_msg_id="a2")

    try:
        res1 = tr_types.TurnResult(final_text="ok1", user_msg_id="u1", assistant_msg_id="a1")
        continue_stop_hook_turns(
            _Req(), res1,
            run_turn=_run_turn,
            execution_context={"safe_point_hook": hook},
        )
        assert hook.reset_calls == 1
        assert seen_hooks == [{}]
    finally:
        unsub()
