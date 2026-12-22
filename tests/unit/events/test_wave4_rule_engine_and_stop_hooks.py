"""Wave 4A tests: priority EventBus gates/transforms, ProactiveRuleEngine, hot-reload, and canonical turn.stop."""
from __future__ import annotations

from types import SimpleNamespace

from openprogram.runtime.events import (
    EventRule,
    ProactiveRuleEngine,
    create_event_bus,
    get_event_bus,
    load_rules_from_config,
    make_event,
    matches_condition,
    reload_config_hooks,
)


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


def test_proactive_rule_engine_conditions_cooldown_budget_and_hot_reload():
    bus = create_event_bus()
    clock = [100.0]
    engine = ProactiveRuleEngine(bus=bus, clock=lambda: clock[0], max_sessions=16)
    seen_alerts: list[dict] = []
    bus.subscribe(lambda ev: seen_alerts.append(dict(ev.payload)), types={"security.permission_denied"})

    ev_match = make_event(
        "tool.before", "tool",
        {"tool": "bash", "path": "/repo/src/secret.env"},
        metadata={"session": "s1"},
    )
    ev_other = make_event(
        "tool.before", "tool",
        {"tool": "read", "path": "/repo/README.md"},
        metadata={"session": "s1"},
    )
    assert matches_condition(ev_match, {"tool": {"in": ["bash", "write"]}, "path": {"glob": "*/secret.*"}})
    assert not matches_condition(ev_other, {"tool": {"in": ["bash", "write"]}})

    rule = EventRule(
        name="deny-secret-bash",
        event_types=frozenset({"tool.before"}),
        kind="gate",
        priority=5,
        match={"tool": "bash", "path": {"regex": r"secret\.env$"}},
        cooldown_s=30.0,
        max_fires_per_session=2,
        fail_closed=True,
        deny_reason="secret file protected",
        emit_event=("security.permission_denied", {"severity": "high"}),
    )
    engine.add_rule(rule)

    # First match denies & fires follow-up event
    out1 = bus.emit_gate(ev_match)
    assert not out1.allowed and out1.reasons == ["secret file protected"]
    assert len(seen_alerts) == 1 and seen_alerts[0]["rule"] == "deny-secret-bash"

    # Within 30s cooldown: condition still checked, but rule does not re-fire
    clock[0] = 110.0
    out2 = bus.emit_gate(ev_match)
    assert out2.allowed

    # After cooldown: fires 2nd time, then hits max_fires_per_session=2
    clock[0] = 135.0
    assert not bus.emit_gate(ev_match).allowed
    clock[0] = 200.0
    assert bus.emit_gate(ev_match).allowed  # budget exhausted for session s1

    # Different session has its own budget
    ev_s2 = make_event("tool.before", "tool", {"tool": "bash", "path": "/repo/src/secret.env"}, metadata={"session": "s2"})
    assert not bus.emit_gate(ev_s2).allowed

    # replace_rules atomically removes old rules and installs parsed config rules
    parsed = load_rules_from_config([
        {
            "name": "block-rm",
            "event_types": ["tool.before"],
            "kind": "gate",
            "when": {"tool": "bash", "command": {"contains": "rm -rf"}},
            "deny_reason": "destructive command",
        },
        {"name": "invalid", "event_types": ["not.registered"]},
    ])
    assert engine.replace_rules(parsed) == 1
    assert engine.active_rules() == ["block-rm"]
    assert bus.emit_gate(ev_s2).allowed  # old rule removed!
    assert not bus.emit_gate(make_event("tool.before", "tool", {"tool": "bash", "command": "rm -rf /"})).allowed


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
        monkeypatch.setattr(turn_runtime._run_slot, "finishing", lambda sid, owner: events.append(owner))

        def deferred(*args, **kwargs):
            result = _fake_once(*args, **kwargs)
            result._deferred_turn_close = lambda continuing=False: events.append(
                "continue" if continuing else "result"
            )
            return result

        monkeypatch.setattr(turn_runtime, "_process_turn_once", deferred)
        res_gated = turn_runtime.execute_turn(_Req(), execution_context={"canonical_execution": True})
        assert events == ["continue", "u1", "result"]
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


def test_wave4_rule_engine_non_firing_handlers_and_null_priority():
    bus = create_event_bus()
    engine = ProactiveRuleEngine(bus=bus)
    follow_ups: list[dict] = []
    bus.subscribe(lambda ev: follow_ups.append(dict(ev.payload)), types={"security.permission_denied"})

    # Gate handler returning None must NOT consume budget or emit follow-up event
    gate_decisions: list[str | None] = [None, None, "blocked"]
    engine.add_rule(EventRule(
        name="conditional-gate",
        event_types=frozenset({"tool.before"}),
        kind="gate",
        max_fires_per_session=1,
        handler=lambda _ev: gate_decisions.pop(0),
        emit_event=("security.permission_denied", {"k": "v"}),
    ))
    ev = make_event("tool.before", "tool", {"tool": "bash"}, metadata={"session": "s-nf"})
    assert bus.emit_gate(ev).allowed
    assert bus.emit_gate(ev).allowed
    assert len(follow_ups) == 0
    assert not bus.emit_gate(ev).allowed
    assert len(follow_ups) == 1

    # Transform handler returning None must NOT consume budget
    t_decisions: list[str | None] = [None, "rewritten"]
    engine.add_rule(EventRule(
        name="conditional-tx",
        event_types=frozenset({"tool.result"}),
        kind="transform",
        max_fires_per_session=1,
        handler=lambda _ev, _v: t_decisions.pop(0),
    ))
    tx_ev = make_event("tool.result", "tool", {"tool": "read"}, metadata={"session": "s-nf"})
    assert bus.emit_transform(tx_ev, "orig") == "orig"
    assert bus.emit_transform(tx_ev, "orig") == "rewritten"

    # Null priority in config falls back cleanly to 100
    parsed = load_rules_from_config([{
        "name": "null-prio",
        "event_types": ["tool.before"],
        "kind": "gate",
        "priority": None,
    }])
    assert parsed[0].priority == 100
    assert reload_config_hooks(bus=bus, hooks_config={"tool.before": [{"command": "true", "priority": None}]}) == 1
    bus.clear()
    assert not bus._gate_order and not bus._transform_order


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
            self.journal = SimpleNamespace(state=SimpleNamespace(turn={"user_message_id": "u1"}))
            self.reset_calls = 0

        def reset_turn(self):
            self.reset_calls += 1
            self.journal.state.turn = {}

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
        seen_hooks.append(dict(hook.journal.state.turn))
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
