"""Unit tests for fast deciders and layered SafetyGate."""
from __future__ import annotations

import asyncio
import json

from openprogram.programs.applications.live_control.commands import parse_line
from openprogram.programs.applications.live_control.decider import (
    Answer,
    GatewayDecider,
    LocalDecider,
    is_for_me,
    risk,
)
from openprogram.programs.applications.live_control.safety import SafetyGate


def test_local_decider_scores_low_and_high_risk():
    async def scenario():
        decider = LocalDecider()
        low = await decider.decide([risk()], text="Proposed action: scroll 10 10 0 100")
        high = await decider.decide([risk()], text="Proposed action: click 500 500 Send email")
        for_me = await decider.decide([is_for_me()], text="Open Safari")
        assert low[0].score == 0
        assert high[0].score == 4
        assert for_me[0].probability is not None and for_me[0].probability > 0.5

    asyncio.run(scenario())


def test_gateway_decider_delegates_to_decisions_serve():
    async def scenario():
        seen = {}

        async def fake_serve(body: bytes, *, harness: str):
            seen["harness"] = harness
            seen["body"] = json.loads(body.decode("utf-8"))
            return 200, json.dumps({"answers": [{"name": "risk", "type": "score", "score": 3}]}).encode("utf-8")

        decider = GatewayDecider("openai/gpt-6-luna", serve_fn=fake_serve)
        answers = await decider.decide([risk()], text="Proposed action: click 10 10")
        assert seen["harness"] == "live_control"
        assert seen["body"]["model"] == "openai/gpt-6-luna"
        assert answers[0].score == 3

    asyncio.run(scenario())


def test_safety_gate_rules_timeouts_and_ordered_confirmations():
    class SlowDecider:
        name = "slow"

        async def decide(self, questions, *, text="", images=(), state=None):
            await asyncio.Event().wait()
            return [Answer("risk", "score", score=0)]

    async def scenario():
        gate_dry = SafetyGate(SlowDecider(), timeout_s=0.05, live=False)
        deny_cmd = parse_line('type "sudo rm -rf /"')
        assert (await gate_dry.check(deny_cmd)).action == "deny"

        paste_cmd = parse_line("press cmd+v")
        dry_paste = await gate_dry.check(paste_cmd)
        assert dry_paste.action == "confirm"
        assert "would ask" in dry_paste.reason

        # Timeout falls back cleanly to LocalDecider
        safe_click = parse_line("click 100 200")
        v = await gate_dry.check(safe_click)
        assert v.action == "allow" and "local" in v.backend

        # Live confirmation approves or denies per user decision
        approved_gate = SafetyGate(LocalDecider(), live=True, confirm=lambda _c, _v: asyncio.sleep(0, result=True))
        assert (await approved_gate.check(paste_cmd)).action == "allow"

        rejected_gate = SafetyGate(LocalDecider(), live=True, confirm=lambda _c, _v: asyncio.sleep(0, result=False))
        assert (await rejected_gate.check(paste_cmd)).action == "deny"

        # Held modifier forces ordered confirmation on subsequent actions
        hold_cmd = parse_line("hold cmd")
        assert (await approved_gate.check(hold_cmd)).action == "allow"
        assert "cmd" in approved_gate.held
        rejected_gate.held.add("cmd")
        assert (await rejected_gate.check(parse_line("click 10 10"))).action == "deny"

    asyncio.run(scenario())


def test_gateway_decider_supports_images_and_text_only_system_one_safety_gate():
    from openprogram.programs.applications.live_control.commands import Command
    from openprogram.programs.applications.live_control.frames import Frame

    assert GatewayDecider("google/gemini-decision-1").supports_images is True
    assert GatewayDecider("openai/gpt-6-luna").supports_images is True
    assert GatewayDecider("jev-latest").supports_images is False
    assert GatewayDecider("openrouter/~typesafe/jev-latest").supports_images is False
    assert GatewayDecider("bailian/decision-model-preview").supports_images is False
    assert GatewayDecider("ark/doubao-seed-2-1-lite-260915").supports_images is False
    assert GatewayDecider("ollama/qwen-decide").supports_images is False

    async def scenario():
        seen_parts: list[dict] = []

        async def fake_serve(body: bytes, *, harness: str):
            payload = json.loads(body.decode("utf-8"))
            seen_parts.extend(payload["input"][0]["content"])
            return 200, json.dumps({"answers": [{"name": "risk", "type": "score", "score": 1}]}).encode("utf-8")

        text_only = GatewayDecider("jev-latest", serve_fn=fake_serve)
        gate = SafetyGate(text_only, live=False)
        frame = Frame(jpeg=b"\xff\xd8\xff", width=100, height=100, ts=1.0, seq=1)
        verdict = await gate.check(parse_line("click 20 30"), frame=frame)
        assert verdict.action == "allow"
        assert verdict.backend == "jev-latest"
        assert not any(p.get("type") == "input_image" for p in seen_parts)

        # Rolling 256-char typed-text buffer blocks split rm -r / -f commands
        assert (await gate.check(parse_line('type "rm "'))).action == "allow"
        assert (await gate.check(parse_line('type "-r "'))).action == "allow"
        split_deny = await gate.check(parse_line('type "-f /tmp/foo"'))
        assert split_deny.action == "deny"

        # Reset clears rolling buffer
        gate.reset()
        assert (await gate.check(parse_line('type "-f harmless"'))).action == "allow"

        # Expanded CONFIRM_COMBOS
        for chord in ("cmd+backspace", "cmd+return", "cmd+enter", "cmd+w", "cmd+shift+backspace", "cmd+shift+delete"):
            cmd = parse_line(f"press {chord}")
            assert isinstance(cmd, Command)
            v = gate.rule_check(cmd)
            assert v is not None and v.action == "confirm", f"expected confirm for {chord}"
        direct_enter = Command("press", {"keys": ["cmd", "enter"]}, "press cmd+enter")
        v_enter = gate.rule_check(direct_enter)
        assert v_enter is not None and v_enter.action == "confirm"

    asyncio.run(scenario())


def _install_fake_monitor(sess, *, clock_box: list[float], own_point: list[bool], hud_focused: list[bool]):
    """Attach an active fake event_hub subscription & deterministic clock to ``sess.input_monitor``."""

    class _FakeSub:
        closed = False

        def close(self) -> None:
            self.closed = True

    sess.input_monitor._clock = lambda: clock_box[0]
    sess.input_monitor._subscription = _FakeSub()
    sess._is_own_window_at = lambda _pt: own_point[0]
    sess._is_hud_focused = lambda: hud_focused[0]


def test_physical_confirmation_rejects_synthetic_old_other_window_reused_and_early_clicks():
    import pytest

    from openprogram.programs.applications.live_control.killswitch import (
        COMPUTER_USE_EVENT_TAG,
        LIVE_CONTROL_EVENT_TAG,
    )
    from openprogram.programs.applications.live_control.safety import Verdict
    from openprogram.programs.applications.live_control.session import LiveControlError, LiveControlSession
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import event_hub

    async def scenario():
        clock = [100.0]
        own_point = [True]
        hud_focused = [False]
        s = LiveControlSession(
            mode="background",
            planner_model="t/m",
            target_app="Mail",
            start_capture=False,
            start_input_tap=False,
            confirm_timeout_s=15.0,
        )
        s._loop = asyncio.get_running_loop()
        _install_fake_monitor(s, clock_box=clock, own_point=own_point, hud_focused=hud_focused)

        cmd = parse_line("press cmd+v")
        t1 = asyncio.create_task(s._request_confirmation(cmd, Verdict("confirm", "clipboard contents are unknown")))
        while len(s._pending_confirms) < 1:
            await asyncio.sleep(0)
        cid1 = next(iter(s._pending_confirms))

        # Confirmation payload includes what, which app, and why.
        snap_confirm = s.snapshot()["pending_confirmations"][0]
        assert snap_confirm["command"] == "press cmd+v"
        assert snap_confirm["app"] == "Mail"
        assert "clipboard" in snap_confirm["reason"]

        # 1. Synthetic click (tagged by OpenProgram) -> 403 physical_input_required, stays pending.
        clock[0] = 100.7
        s.input_monitor.handle_event(event_hub.LEFT_MOUSE_DOWN, user_data=LIVE_CONTROL_EVENT_TAG, point=(50.0, 50.0))
        s.input_monitor.handle_event(event_hub.LEFT_MOUSE_DOWN, user_data=COMPUTER_USE_EVENT_TAG, point=(50.0, 50.0))
        with pytest.raises(LiveControlError) as exc1:
            s.resolve_confirmation(cid1, True)
        assert exc1.value.status_code == 403 and exc1.value.code == "physical_input_required"
        assert cid1 in s._pending_confirms

        # 2. Click before 0.5s minimum display time -> 403 physical_input_required.
        clock[0] = 100.2
        s.input_monitor.handle_event(event_hub.LEFT_MOUSE_DOWN, point=(50.0, 50.0))
        with pytest.raises(LiveControlError) as exc_early:
            s.resolve_confirmation(cid1, True)
        assert exc_early.value.status_code == 403 and exc_early.value.code == "physical_input_required"

        # 3. Click 2.0s ago (stale outside 1.5s window) -> 403 physical_input_required.
        clock[0] = 102.5
        with pytest.raises(LiveControlError) as exc_old:
            s.resolve_confirmation(cid1, True)
        assert exc_old.value.status_code == 403 and exc_old.value.code == "physical_input_required"

        # 4. Physical click in another application (Owner.own is False) -> 403 physical_input_required.
        own_point[0] = False
        clock[0] = 103.0
        s.input_monitor.handle_event(event_hub.LEFT_MOUSE_DOWN, point=(500.0, 500.0))
        with pytest.raises(LiveControlError) as exc_other:
            s.resolve_confirmation(cid1, True)
        assert exc_other.value.status_code == 403 and exc_other.value.code == "physical_input_required"

        # 5. Valid physical click in OpenProgram window after >= 0.5s display -> approved!
        own_point[0] = True
        clock[0] = 103.2
        s.input_monitor.handle_event(event_hub.LEFT_MOUSE_DOWN, point=(100.0, 100.0))
        clock[0] = 103.3
        assert s.resolve_confirmation(cid1, True) is True
        assert await t1 is True

        # 6. Same click cannot approve a second confirmation!
        t2 = asyncio.create_task(s._request_confirmation(cmd, Verdict("confirm", "second action")))
        while len(s._pending_confirms) < 1:
            await asyncio.sleep(0)
        cid2 = next(iter(s._pending_confirms))
        clock[0] = 103.9
        with pytest.raises(LiveControlError) as exc_reused:
            s.resolve_confirmation(cid2, True)
        assert exc_reused.value.status_code == 403 and exc_reused.value.code == "physical_input_required"

        # 7. Return key when HUD is NOT focused -> 403; when HUD IS focused -> approved!
        hud_focused[0] = False
        clock[0] = 104.0
        s.input_monitor.handle_event(event_hub.KEY_DOWN, keycode=36)  # Return
        with pytest.raises(LiveControlError) as exc_unfocused:
            s.resolve_confirmation(cid2, True)
        assert exc_unfocused.value.status_code == 403 and exc_unfocused.value.code == "physical_input_required"

        hud_focused[0] = True
        clock[0] = 104.1
        s.input_monitor.handle_event(event_hub.KEY_DOWN, keycode=49)  # Space
        assert s.resolve_confirmation(cid2, True) is True
        assert await t2 is True

    asyncio.run(scenario())


def test_physical_confirmation_when_monitor_not_running_refuses_approval_but_allows_denial():
    import pytest

    from openprogram.programs.applications.live_control.safety import Verdict
    from openprogram.programs.applications.live_control.session import LiveControlError, LiveControlSession

    async def scenario():
        s = LiveControlSession(
            mode="background",
            planner_model="t/m",
            start_capture=False,
            start_input_tap=False,
            confirm_timeout_s=15.0,
        )
        s._loop = asyncio.get_running_loop()
        cmd = parse_line("press cmd+v")
        t = asyncio.create_task(s._request_confirmation(cmd, Verdict("confirm", "clipboard")))
        while len(s._pending_confirms) < 1:
            await asyncio.sleep(0)
        cid = next(iter(s._pending_confirms))

        with pytest.raises(LiveControlError) as exc:
            s.resolve_confirmation(cid, True)
        assert exc.value.status_code == 403 and exc.value.code == "physical_check_unavailable"
        assert cid in s._pending_confirms

        # Denial always succeeds without physical input check.
        assert s.resolve_confirmation(cid, False) is True
        assert await t is False

    asyncio.run(scenario())


def test_safety_gate_sensitive_button_text_rule():
    from openprogram.programs.applications.live_control.commands import Command
    from openprogram.programs.applications.live_control.frames import Frame

    async def scenario():
        frame = Frame(jpeg=b"\xff\xd8\xff", width=400, height=300, ts=1.0, seq=1)
        # 1. Explicit button label from D8 triggers confirm for all CN/EN sensitive words.
        gate = SafetyGate(LocalDecider(), live=False, control_name_at=lambda _c, _f: "")
        for word in ("发送", "支付", "购买", "删除", "提交", "发布", "Send", "Pay", "Purchase", "Buy", "Delete", "Submit", "Publish"):
            cmd = Command("click", {"x": 10, "y": 20, "label": word}, f"click 10 20 ({word})")
            verdict = await gate.assess(cmd, frame=frame)
            assert verdict.action == "confirm", f"expected confirm for label={word!r}, got {verdict}"

        # 2. Fallback control_name_at lookup (when D8 is absent) triggers confirm too.
        gate_ax = SafetyGate(LocalDecider(), live=False, control_name_at=lambda _c, _f: "确认支付")
        verdict_ax = await gate_ax.assess(parse_line("click 100 120"), frame=frame)
        assert verdict_ax.action == "confirm" and "支付" in verdict_ax.reason

        # 3. Ordinary button label stays allowed.
        gate_safe = SafetyGate(LocalDecider(), live=False, control_name_at=lambda _c, _f: "Search")
        verdict_safe = await gate_safe.assess(parse_line("click 100 120"), frame=frame)
        assert verdict_safe.action == "allow"

    asyncio.run(scenario())
