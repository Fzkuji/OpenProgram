"""Regression tests: killswitch teardown, confirmation cancellation, barge-in, and steering races."""
from __future__ import annotations

import asyncio
import time

import pytest

from openprogram.programs.applications.live_control import session as sess_mod
from openprogram.programs.applications.live_control.commands import parse_line
from openprogram.programs.applications.live_control.decider import LocalDecider
from openprogram.programs.applications.live_control.executor import ExecResult, LiveExecutor
from openprogram.programs.applications.live_control.frames import FrameRing
from openprogram.programs.applications.live_control.killswitch import KillSwitch
from openprogram.programs.applications.live_control.realtime import LiveEvent, RealtimeLiveSession
from openprogram.programs.applications.live_control.safety import SafetyGate, Verdict
from openprogram.programs.applications.live_control.service import LiveControlService
from openprogram.programs.applications.live_control.session import LiveControlSession, clear_active


def _jpeg(i: int = 1) -> bytes:
    return b"\xff\xd8" + bytes([i % 256]) * 64 + b"\xff\xd9"


@pytest.fixture(autouse=True)
def _isolated_registry():
    sess_mod._SESSIONS.clear()
    sess_mod._ACTIVE_ID = None
    yield
    sess_mod._SESSIONS.clear()
    sess_mod._ACTIVE_ID = None


async def _until(pred, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        await asyncio.sleep(0)
    return pred()


async def _flush_loop(ticks: int = 8) -> None:
    for _ in range(ticks):
        await asyncio.sleep(0)


# ---------------------------------------------------------------- D1: killswitch teardown


def test_killswitch_trip_stops_capture_thread_and_clears_ring(monkeypatch):
    import openprogram.programs.applications.live_control.macos_capture as mc

    monkeypatch.setattr(mc, "diff_box", lambda a, b: (1.0, (0, 0, 64, 40)))
    counter = [0]

    def cap():
        counter[0] += 1
        return _jpeg(counter[0]), 64, 40, 1, (0.0, 0.0), 1.0

    async def scenario():
        s = LiveControlSession(
            mode="dry-run", planner_model="t/m", capture_fn=cap, start_capture=True, start_input_tap=False
        )
        sess_mod.register_session(s)
        await s.start()
        try:
            assert await _until(lambda: s.ring.seq > 0)
            s.killswitch.trip("double_escape")
            stopped = await _until(lambda: s.capture._thread is None or not s.capture._thread.is_alive())
            assert stopped, "capture thread still running after Esc x2"
            assert s.ring.newest() is None
            seq0 = s.ring.seq
            await _flush_loop()
            assert s.ring.seq == seq0, "frames still captured after killswitch trip"
            assert s.state == "stopped"
        finally:
            await s.stop()
            clear_active(s.id)

    asyncio.run(scenario())


def test_global_stop_after_killswitch_reports_stopped_and_cleans_up():
    async def scenario():
        s = LiveControlSession(mode="dry-run", planner_model="t/m", start_capture=False, start_input_tap=False)
        sess_mod.register_session(s)
        await s.start()
        # Simulate the trip arriving while the loop is busy, so the scheduled teardown has not run yet.
        s._loop = None
        s.killswitch.trip("double_escape")
        s._loop = asyncio.get_running_loop()
        snap = await LiveControlService.stop_active()
        assert snap is not None, "POST /api/live-control/stop returned stopped=false after Esc x2"
        assert snap["state"] == "stopped"
        assert s.needs_teardown() is False
        # Idempotent: nothing left to stop.
        assert await LiveControlService.stop_active() is None
        await s.stop()

    asyncio.run(scenario())


def test_realtime_sends_no_frames_or_audio_after_killswitch(monkeypatch):
    import openprogram.programs.applications.live_control.realtime as rtm

    monkeypatch.setattr(rtm, "diff_box", lambda a, b: (1.0, (0, 0, 8, 8)))

    class Backend:
        max_fps = 20.0

        def __init__(self) -> None:
            self.frames = 0
            self.audio = 0

        async def connect(self, *_):
            pass

        async def send_audio(self, *a):
            self.audio += 1

        async def send_frame(self, *a, **k):
            self.frames += 1

        async def send_tool_result(self, *a, **k):
            pass

        async def events(self):
            await asyncio.Event().wait()
            yield

        async def close(self):
            pass

    async def pump_only_scenario():
        # Pump loops alone must honour the killswitch even before session teardown closes them.
        b = Backend()
        ks = KillSwitch()
        ring = FrameRing()
        rt = RealtimeLiveSession(
            backend=b, ring=ring, executor=LiveExecutor(mode="dry-run"),
            gate=SafetyGate(LocalDecider(), live=False), killswitch=ks,
        )
        await rt.start()
        ring.push(jpeg=_jpeg(1), width=8, height=8, scale=1.0)
        rt.feed_audio(b"\x00\x01" * 10)
        await _until(lambda: b.frames > 0 and b.audio > 0)
        ks.trip("double_escape")
        f0, a0 = b.frames, b.audio
        for i in range(4):
            ring.push(jpeg=_jpeg(i + 2), width=8, height=8, scale=1.0)
            rt.feed_audio(b"\x00\x01" * 10)
            await _flush_loop()
        assert (b.frames - f0, b.audio - a0) == (0, 0)
        await rt.close()

    async def session_scenario():
        b = Backend()
        s = LiveControlSession(
            mode="dry-run", planner_model="t/m", realtime_backend=b, start_capture=False, start_input_tap=False
        )
        sess_mod.register_session(s)
        await s.start()
        s.killswitch.trip("double_escape")
        await LiveControlService.stop_active()
        f0, a0 = b.frames, b.audio
        for i in range(4):
            s.ring.push(jpeg=_jpeg(i), width=8, height=8, scale=1.0)
            s.feed_realtime_audio(b"\x00\x01" * 100)
            await _flush_loop()
        assert (b.frames - f0, b.audio - a0) == (0, 0)
        assert s._realtime is None
        await s.stop()

    asyncio.run(pump_only_scenario())
    asyncio.run(session_scenario())


# ---------------------------------------------------------------- D2: cancel during confirmation


def test_cancel_during_confirmation_propagates_and_emits_resolved():
    async def scenario():
        s = LiveControlSession(mode="background", planner_model="t/m", start_capture=False, start_input_tap=False)
        s._loop = asyncio.get_running_loop()
        loop, q = s.subscribe()
        cmd = parse_line("press cmd+v")
        t = asyncio.create_task(s.gate.finalize(cmd, Verdict("confirm", "clipboard")))
        assert await _until(lambda: len(s._pending_confirms) == 1)
        cid = next(iter(s._pending_confirms))
        s.verify_physical_approval = lambda **_: pytest.fail("Cancelled request checked physical input")
        t.cancel()
        assert s.resolve_confirmation(cid, True) is False
        with pytest.raises(asyncio.CancelledError):
            await t
        assert t.cancelled()
        assert not s._pending_confirms
        await _flush_loop()
        kinds = []
        while not q.empty():
            kinds.append(q.get_nowait())
        resolved = [e for e in kinds if e["type"] == "confirmation.resolved"]
        assert len(resolved) == 1 and resolved[0]["data"]["approved"] is False
        s.unsubscribe((loop, q))

    asyncio.run(scenario())


@pytest.mark.parametrize("terminal", ["decline", "steer", "pause", "stop", "expired", "expires_during_check"])
def test_confirmation_cannot_be_approved_after_revocation(terminal, monkeypatch):
    async def scenario():
        s = LiveControlSession(mode="background", planner_model="t/m", start_capture=False, start_input_tap=False)
        s.executor.release_all = lambda: None
        s._broadcast_overlay = lambda **_: None
        loop = asyncio.get_running_loop()
        offset = 0
        now = loop.time
        monkeypatch.setattr(loop, "time", lambda: now() + offset)
        checks = []

        def verify(**_):
            nonlocal offset
            checks.append(True)
            if terminal == "expires_during_check":
                offset += s.confirm_timeout_s + 1

        s.verify_physical_approval = verify
        cmd, verdict = parse_line("press cmd+v"), Verdict("confirm", "clipboard")
        task = asyncio.create_task(s._request_confirmation(cmd, verdict))
        assert await _until(lambda: len(s._pending_confirms) == 1)
        cid = next(iter(s._pending_confirms))
        if terminal == "decline":
            assert s.resolve_confirmation(cid, False)
        elif terminal == "steer":
            s._cancel_pending_confirmations()
        elif terminal == "pause":
            s.pause()
        elif terminal == "stop":
            await s.stop()
        elif terminal == "expired":
            offset += s.confirm_timeout_s + 1

        # The owner loop has not run its cleanup or timeout callback yet.
        assert s.resolve_confirmation(cid, True) is False
        assert checks == ([True] if terminal == "expires_during_check" else [])
        assert s.snapshot()["pending_confirmations"] == []
        assert await task is False
        if terminal in ("pause", "stop"):
            assert await asyncio.wait_for(s._request_confirmation(cmd, verdict), 0.5) is False
            assert s.state == ("paused" if terminal == "pause" else "stopped")

    asyncio.run(scenario())


@pytest.mark.parametrize("revocation", ["steer", "pause_resume"])
def test_approval_cannot_cross_a_revocation_before_delivery(revocation):
    async def scenario():
        s = LiveControlSession(mode="background", planner_model="t/m", start_capture=False, start_input_tap=False)
        s._broadcast_overlay = lambda **_: None
        s.executor.release_all = lambda: None
        s.verify_physical_approval = lambda **_: None
        cmd, verdict = parse_line("press cmd+v"), Verdict("confirm", "clipboard")
        old = asyncio.create_task(s._request_confirmation(cmd, verdict))
        assert await _until(lambda: len(s._pending_confirms) == 1)
        cid = next(iter(s._pending_confirms))
        assert s.resolve_confirmation(cid, True)
        assert not s._pending_confirms
        # An acknowledgement has been sent, but the owner has not resumed.
        if revocation == "steer":
            s._cancel_pending_confirmations()
        else:
            s.pause()
            s.resume()
        assert await old is False
        fresh = asyncio.create_task(s._request_confirmation(cmd, verdict))
        assert await _until(lambda: len(s._pending_confirms) == 1)
        assert s.resolve_confirmation(cid, True) is False
        assert s.resolve_confirmation(next(iter(s._pending_confirms)), True)
        assert await fresh is True

    asyncio.run(scenario())


def test_resolve_confirmation_twice_does_not_raise_invalid_state():
    async def scenario():
        s = LiveControlSession(mode="background", planner_model="t/m", start_capture=False, start_input_tap=False)
        s._loop = asyncio.get_running_loop()
        errors: list[dict] = []
        asyncio.get_running_loop().set_exception_handler(lambda _l, ctx: errors.append(ctx))
        cmd = parse_line("press cmd+v")
        t = asyncio.create_task(s._request_confirmation(cmd, Verdict("confirm", "x")))
        assert await _until(lambda: len(s._pending_confirms) == 1)
        cid = next(iter(s._pending_confirms))
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos import event_hub
        clk = [s._pending_confirms[cid]["shown_at"] + 0.6]
        s.input_monitor._clock = lambda: clk[0]
        s.input_monitor._subscription = type("_Sub", (), {"closed": False, "close": lambda self: None})()
        s._is_own_window_at = lambda _pt: True
        s.input_monitor.handle_event(event_hub.LEFT_MOUSE_DOWN, point=(50.0, 50.0))
        assert s.resolve_confirmation(cid, True)
        assert s.resolve_confirmation(cid, False) is False
        assert s.snapshot()["pending_confirmations"] == []
        assert await t is True
        await _flush_loop()
        assert not errors, errors

    asyncio.run(scenario())


# ---------------------------------------------------------------- D3: barge-in


def test_barge_in_does_not_send_response_create_after_cancel():
    log: list[str] = []

    class Backend:
        max_fps = 1.0

        def __init__(self) -> None:
            self.q: asyncio.Queue = asyncio.Queue()

        async def connect(self, *_):
            pass

        async def send_audio(self, *a):
            pass

        async def send_frame(self, *a, **k):
            pass

        async def cancel_response(self):
            log.append("response.cancel")

        async def send_tool_result(self, cid, out, *, respond: bool = True):
            log.append("function_call_output")
            if respond:
                log.append("response.create")

        async def events(self):
            while True:
                yield await self.q.get()

        async def close(self):
            pass

    async def scenario():
        b = Backend()
        ex = LiveExecutor(mode="dry-run")
        exec_started = asyncio.Event()
        never = asyncio.Event()

        async def slow_exec(cmd, frame):
            exec_started.set()
            await never.wait()
            return ExecResult(ok=True, via="mock")

        ex.execute = slow_exec
        rt = RealtimeLiveSession(
            backend=b, ring=FrameRing(), executor=ex,
            gate=SafetyGate(LocalDecider(), live=False), killswitch=KillSwitch(),
        )
        await rt.start()
        await b.q.put(LiveEvent("tool_call", call_id="c1", name="act", arguments={"lines": ["wait 100"]}))
        await asyncio.wait_for(exec_started.wait(), timeout=2.0)
        await b.q.put(LiveEvent("barge_in"))
        assert await _until(lambda: "response.cancel" in log)
        never.set()
        assert await _until(lambda: "function_call_output" in log)
        await _flush_loop()
        await rt.close()
        assert log == ["response.cancel", "function_call_output"], log

    asyncio.run(scenario())


def test_gateway_send_tool_result_respond_false_omits_response_create():
    import json

    from openprogram.programs.applications.live_control.realtime import GatewayRealtimeBackend

    class Up:
        def __init__(self) -> None:
            self.sent: list[dict] = []

        async def send(self, raw):
            self.sent.append(json.loads(raw))

    async def scenario():
        b = GatewayRealtimeBackend("t/m")
        b._upstream = Up()
        await b.send_tool_result("c1", {"cancelled": True}, respond=False)
        assert [m["type"] for m in b._upstream.sent] == ["conversation.item.create"]
        await b.send_tool_result("c2", {"ok": True})
        assert [m["type"] for m in b._upstream.sent][1:] == ["conversation.item.create", "response.create"]

    asyncio.run(scenario())


# ---------------------------------------------------------------- D4: steering races


def test_steer_between_create_task_and_run_start_is_kept(monkeypatch):
    # The look at the screen's holder takes a thread each time, which could let the first task begin in between.
    async def at_once(function, *args, **named):
        return function(*args, **named)

    monkeypatch.setattr(asyncio, "to_thread", at_once)

    async def scenario():
        seen: list[str] = []

        async def stream(_m, _s, user, _f, _t):
            seen.append(user)
            await asyncio.sleep(0)
            yield 'done "ok"\n'

        s = LiveControlSession(
            mode="dry-run", planner_model="t/m", stream_fn=stream, start_capture=False, start_input_tap=False
        )
        s.ring.push(jpeg=_jpeg(), width=64, height=40, scale=1.0)
        await s.start()
        r = await asyncio.gather(s.submit_utterance("open safari"), s.submit_utterance("no, open chrome"))
        assert [x["action"] for x in r] == ["started", "steered"]
        await asyncio.wait_for(s._task, 3)
        assert s.planner.task == "no, open chrome"
        assert seen and "no, open chrome" in seen[0]
        assert all("Task: open safari" not in p for p in seen)
        await s.stop()
        clear_active(s.id)

    asyncio.run(scenario())


def test_steer_while_confirming_resolves_confirmation_immediately():
    async def scenario():
        turns = [0]

        async def stream(_m, _s, _user, _f, _t):
            turns[0] += 1
            if turns[0] == 1:
                yield "press cmd+v\n"
            yield 'done "ok"\n'

        s = LiveControlSession(
            mode="background", planner_model="t/m", stream_fn=stream,
            start_capture=False, start_input_tap=False, confirm_timeout_s=10.0,
        )

        async def fx(cmd, f):
            return ExecResult(ok=True, via="mock", done_summary=cmd.args.get("text") if cmd.verb == "done" else None)

        s.executor.execute = fx
        s.ring.push(jpeg=_jpeg(), width=64, height=40, scale=1.0)
        await s.start()
        await s.submit_utterance("paste it")
        assert await _until(lambda: s.state == "confirming")
        t0 = time.monotonic()
        r = await s.submit_utterance("stop, do something else instead")
        assert r["action"] == "steered"
        assert await _until(lambda: not s._pending_confirms, timeout=1.0)
        assert time.monotonic() - t0 < 1.0
        await asyncio.wait_for(s._task, 3)
        assert s.planner.task == "stop, do something else instead"
        await s.stop()
        clear_active(s.id)

    asyncio.run(scenario())


def test_late_steer_during_post_turn_verify_replans_and_never_hijacks_next_task():
    from openprogram.programs.applications.live_control.decider import Answer

    async def scenario():
        verify_started = asyncio.Event()
        release_verify = asyncio.Event()
        seen_tasks: list[str] = []

        class SlowVerifyDecider:
            name = "slow_verify"
            supports_images = True

            async def decide(self, questions, *, text="", images=(), state=None):
                out = []
                for q in questions:
                    if q.name == "step_done":
                        verify_started.set()
                        await release_verify.wait()
                        out.append(Answer(q.name, q.kind, probability=0.95))
                    else:
                        out.append(Answer(q.name, q.kind, score=0))
                return out

        async def stream(_m, _s, user, _f, _t):
            first_line = user.splitlines()[0]
            seen_tasks.append(first_line)
            yield 'done "ok"\n'

        s = LiveControlSession(
            mode="background",
            planner_model="t/m",
            stream_fn=stream,
            decider=SlowVerifyDecider(),
            start_capture=False,
            start_input_tap=False,
        )

        async def fx(cmd, _f):
            return ExecResult(ok=True, via="mock", done_summary=cmd.args.get("text") if cmd.verb == "done" else None)

        s.executor.execute = fx
        s.ring.push(jpeg=_jpeg(), width=64, height=40, scale=1.0)
        await s.start()

        # 1. Steer arriving during post-turn step_done verification must replan cleanly (not return done with _steer_event set).
        await s.submit_utterance("open notes")
        await asyncio.wait_for(verify_started.wait(), timeout=2.0)
        steered = await s.submit_utterance("actually open mail")
        assert steered["action"] == "steered"
        release_verify.set()
        await asyncio.wait_for(s._task, 3)
        assert s.planner.task == "actually open mail"
        assert "Task: actually open mail" in seen_tasks
        assert not s.planner._steer_event.is_set()

        # 2. Even if a residual steer flag is somehow set before a brand-new task, submit_utterance must not hijack it.
        s.planner.steer("stale task")
        res = await s.submit_utterance("open calculator")
        assert res["action"] == "started"
        await asyncio.wait_for(s._task, 3)
        assert s.planner.task == "open calculator"
        assert seen_tasks[-1] == "Task: open calculator"
        assert not s.planner._steer_event.is_set()

        await s.stop()
        clear_active(s.id)

    asyncio.run(scenario())


def test_cue_emits_overlay_control_active_before_action_cue_and_skylight_recognizes_tag(monkeypatch):
    """Combined Task 3 x Task 4 seam: native.control(active=True) must precede native.action/overlay.cue."""
    from openprogram.host import runtime_facts
    from openprogram.host.resources import native_window
    from openprogram.programs.applications.live_control.killswitch import LIVE_CONTROL_EVENT_TAG
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import skylight

    assert skylight.is_openprogram_synthetic(LIVE_CONTROL_EVENT_TAG)
    assert skylight.is_openprogram_synthetic(skylight.SYNTHETIC_EVENT_USER_DATA)

    order: list[str] = []

    def fake_broadcast(msg):
        if msg.get("type") == "native.control":
            order.append(f"control:{msg.get('data', {}).get('active')}")

    def fake_record_action_point(cue, session_id=None):
        order.append(f"action:{cue.get('action')}")

    monkeypatch.setattr(runtime_facts, "broadcast", fake_broadcast)
    monkeypatch.setattr(native_window, "record_action_point", fake_record_action_point)

    async def scenario():
        s = LiveControlSession(
            mode="dry-run",
            planner_model="t/m",
            start_capture=False,
            start_input_tap=False,
        )
        s.ring.push(jpeg=_jpeg(), width=64, height=40, scale=1.0)
        _, q = s.subscribe()
        s._on_cue("Notes", (120.0, 240.0), "click")
        await asyncio.sleep(0)
        events: list[str] = []
        while not q.empty():
            events.append(q.get_nowait()["type"])
        assert order[:2] == ["control:True", "action:click"], order
        assert events[:2] == ["overlay.control", "overlay.cue"], events
        await s.stop()
        clear_active(s.id)

    asyncio.run(scenario())


# ---------------------------------------------------------------- D2: barge-in, reconnect, voice commands, frame gating


def test_barge_in_finishes_current_command_skips_rest_and_delays_release_all():
    sent_results: list[tuple[str, dict, bool]] = []
    events_emitted: list[str] = []
    executed_cmds: list[str] = []
    release_calls: list[str] = []

    class Backend:
        max_fps = 1.0
        resume_handle = None

        def __init__(self) -> None:
            self.q: asyncio.Queue = asyncio.Queue()

        async def connect(self, *_):
            pass

        async def send_audio(self, *a):
            pass

        async def send_frame(self, *a, **k):
            pass

        async def cancel_response(self):
            events_emitted.append("response.cancel")

        async def send_tool_result(self, cid, out, *, respond: bool = True):
            sent_results.append((cid, out, respond))

        async def events(self):
            while True:
                ev = await self.q.get()
                yield ev
                if ev.kind == "closed":
                    return

        async def close(self):
            pass

    async def scenario():
        b = Backend()
        ex = LiveExecutor(mode="dry-run")
        orig_release = ex.release_all

        def tracked_release():
            release_calls.append("release_all")
            orig_release()

        ex.release_all = tracked_release
        cmd2_started = asyncio.Event()
        cmd2_finish = asyncio.Event()
        cmd2_cancelled = False

        async def fake_exec(cmd, frame):
            nonlocal cmd2_cancelled
            executed_cmds.append(cmd.raw)
            if len(executed_cmds) == 2:
                cmd2_started.set()
                try:
                    await cmd2_finish.wait()
                except asyncio.CancelledError:
                    cmd2_cancelled = True
                    raise
            return ExecResult(ok=True, via="mock")

        ex.execute = fake_exec

        def on_ev(kind, data):
            if kind == "realtime.barge_in":
                events_emitted.append("realtime.barge_in")

        rt = RealtimeLiveSession(
            backend=b,
            ring=FrameRing(),
            executor=ex,
            gate=SafetyGate(LocalDecider(), live=False),
            killswitch=KillSwitch(),
            on_event=on_ev,
        )
        await rt.start()
        try:
            await b.q.put(LiveEvent(
                "tool_call",
                call_id="c1",
                name="act",
                arguments={"lines": ["click 10 20", "drag 10 20 80 90", "click 30 40"]},
            ))
            await b.q.put(LiveEvent(
                "tool_call",
                call_id="c2",
                name="act",
                arguments={"lines": ["click 99 99"]},
            ))
            await asyncio.wait_for(cmd2_started.wait(), timeout=2.0)

            await b.q.put(LiveEvent("barge_in"))
            assert await _until(lambda: "realtime.barge_in" in events_emitted)
            await _flush_loop()

            # HUD stop playback emitted first; cmd2 NOT cancelled and release_all NOT called mid-drag.
            assert events_emitted[0] == "realtime.barge_in"
            assert not cmd2_cancelled
            assert release_calls == []

            # Let cmd2 complete cleanly.
            cmd2_finish.set()
            assert await _until(lambda: len(sent_results) == 1)
            await _flush_loop()
        finally:
            await rt.close()

        assert executed_cmds == ["click 10 20", "drag 10 20 80 90"]
        assert release_calls == ["release_all"]
        cid, out, respond = sent_results[0]
        assert cid == "c1"
        assert respond is False
        assert out["interrupted"] is True
        assert out["completed"] == 2
        assert out["skipped"] == 1
        assert len(out["results"]) == 2
        assert "2" in out["note"] and "1" in out["note"]

    asyncio.run(scenario())


def test_barge_in_during_realtime_confirmation_denies_action():
    sent_results: list[tuple[str, dict, bool]] = []

    class Backend:
        max_fps = 1.0
        resume_handle = None

        def __init__(self) -> None:
            self.q: asyncio.Queue = asyncio.Queue()

        async def connect(self, *_):
            pass

        async def send_audio(self, *a):
            pass

        async def send_frame(self, *a, **k):
            pass

        async def cancel_response(self):
            pass

        async def send_tool_result(self, cid, out, *, respond: bool = True):
            sent_results.append((cid, out, respond))

        async def events(self):
            while True:
                ev = await self.q.get()
                yield ev
                if ev.kind == "closed":
                    return

        async def close(self):
            pass

    async def scenario():
        b = Backend()
        s = LiveControlSession(
            mode="background",
            transport="realtime",
            planner_model="t/m",
            realtime_backend=b,
            start_capture=False,
            start_input_tap=False,
            confirm_timeout_s=10.0,
        )
        executed: list[str] = []

        async def fake_exec(cmd, frame):
            executed.append(cmd.raw)
            return ExecResult(ok=True, via="mock")

        s.executor.execute = fake_exec
        await s.start()
        try:
            await b.q.put(LiveEvent("tool_call", call_id="c1", name="act", arguments={"lines": ["press cmd+v"]}))
            assert await _until(lambda: s.state == "confirming" and len(s._pending_confirms) == 1)
            t0 = time.monotonic()
            await b.q.put(LiveEvent("barge_in"))
            assert await _until(lambda: len(sent_results) == 1, timeout=1.5)
            assert time.monotonic() - t0 < 1.5
            assert not s._pending_confirms
            assert executed == []
            assert "blocked" in sent_results[0][1]["results"][0]["error"]
            assert sent_results[0][2] is False
        finally:
            await s.stop()

    asyncio.run(scenario())


def test_disconnect_during_tool_execution_reconnects_without_replay_and_reports_outcome():
    connect_prompts: list[str] = []
    sent_texts: list[str] = []
    executed_cmds: list[str] = []

    class ReconnectingBackend:
        max_fps = 1.0
        resume_handle = None

        def __init__(self) -> None:
            self.queues: list[asyncio.Queue] = []

        async def connect(self, system_prompt, tools):
            connect_prompts.append(system_prompt)
            self.queues.append(asyncio.Queue())

        async def send_audio(self, *a):
            pass

        async def send_frame(self, *a, **k):
            pass

        async def send_text(self, text: str, *, respond: bool = False):
            sent_texts.append(text)

        async def send_tool_result(self, cid, out, *, respond: bool = True):
            raise RuntimeError("socket closed")

        async def events(self):
            q = self.queues[-1]
            while True:
                ev = await q.get()
                yield ev
                if ev.kind == "closed":
                    return

        async def close(self):
            pass

    async def scenario():
        b = ReconnectingBackend()
        s = LiveControlSession(
            mode="dry-run",
            transport="realtime",
            planner_model="t/m",
            realtime_backend=b,
            start_capture=False,
            start_input_tap=False,
        )
        cmd_started = asyncio.Event()
        cmd_finish = asyncio.Event()

        async def fake_exec(cmd, frame):
            executed_cmds.append(cmd.raw)
            cmd_started.set()
            await cmd_finish.wait()
            return ExecResult(ok=True, via="mock")

        s.executor.execute = fake_exec
        await s.start()
        s._realtime._reconnect_backoffs = (0.01, 0.01, 0.01)
        sub = s.subscribe()
        try:
            # Feed 8 turns of conversation history (expect last 6 turns in reconnect prompt).
            for i in range(1, 9):
                await b.queues[0].put(LiveEvent("transcript", role="user", text=f"user turn {i}", item_id=f"u{i}"))
                await b.queues[0].put(LiveEvent("transcript", role="assistant", text=f"assistant turn {i}", item_id=f"a{i}"))
            await _flush_loop(20)

            await b.queues[0].put(LiveEvent("tool_call", call_id="c1", name="act", arguments={"lines": ["click 10 20"]}))
            await asyncio.wait_for(cmd_started.wait(), timeout=2.0)

            # Drop connection while command is running!
            await b.queues[0].put(LiveEvent("closed"))
            assert await _until(lambda: len(connect_prompts) == 2, timeout=2.0)
            assert s.state == "listening"

            # Now let the in-flight command finish; it must NOT replay and MUST send outcome note to new session.
            cmd_finish.set()
            assert await _until(lambda: len(sent_texts) == 1, timeout=2.0)
            await _flush_loop()
        finally:
            s.unsubscribe(sub)
            await s.stop()

        assert executed_cmds == ["click 10 20"]
        assert len(connect_prompts) == 2
        # Recent 6 turns (turns 3..8) included; earliest turns (1..2) excluded.
        assert "user turn 8" in connect_prompts[1]
        assert "user turn 3" in connect_prompts[1]
        assert "user turn 1" not in connect_prompts[1]
        assert "click 10 20" in sent_texts[0]
        assert "not repeat" in sent_texts[0].lower() or "do not repeat" in sent_texts[0].lower()

        ev_types = []
        while not sub[1].empty():
            ev_types.append(sub[1].get_nowait()["type"])
        assert "realtime.reconnecting" in ev_types
        assert "realtime.reconnected" in ev_types

    asyncio.run(scenario())


def test_disconnect_reconnect_three_failures_sets_error_with_no_residual_tasks():
    attempts = 0
    observed_states: list[str] = []

    class FailingReconnectBackend:
        max_fps = 1.0
        resume_handle = None

        def __init__(self) -> None:
            self.q: asyncio.Queue = asyncio.Queue()

        async def connect(self, *_):
            nonlocal attempts
            attempts += 1
            if attempts > 1:
                raise RuntimeError(f"network down #{attempts - 1}")

        async def send_audio(self, *a):
            pass

        async def send_frame(self, *a, **k):
            pass

        async def send_tool_result(self, *a, **k):
            pass

        async def events(self):
            while True:
                ev = await self.q.get()
                yield ev
                if ev.kind == "closed":
                    return

        async def close(self):
            pass

    async def scenario():
        b = FailingReconnectBackend()
        s = LiveControlSession(
            mode="dry-run",
            transport="realtime",
            planner_model="t/m",
            realtime_backend=b,
            start_capture=False,
            start_input_tap=False,
        )
        await s.start()
        rt = s._realtime
        rt._reconnect_backoffs = (0.01, 0.01, 0.01)
        orig_on_ev = s._on_planner_event

        def spy(kind, data):
            orig_on_ev(kind, data)
            if kind in ("realtime.reconnecting", "realtime.failed"):
                observed_states.append(s.state)

        rt._on_event = spy
        try:
            await b.q.put(LiveEvent("closed"))
            assert await _until(lambda: s.state == "error", timeout=2.0)
            await _flush_loop(10)
            assert attempts == 4  # 1 initial + 3 reconnect attempts
            assert "connecting" in observed_states
            assert s.snapshot()["reconnectable"] is True
            assert "network down #3" in (s._error or "")
            assert all(t.done() for t in rt._loops)
            assert rt._loops == []
        finally:
            await s.stop()

    asyncio.run(scenario())


def test_reconnect_audio_buffer_caps_at_two_seconds_dropping_oldest():
    sent_audio: list[bytes] = []

    class Backend:
        max_fps = 1.0
        resume_handle = "resume_tok_123"

        def __init__(self) -> None:
            self.queues: list[asyncio.Queue] = []
            self.release_connect = asyncio.Event()

        async def connect(self, *_):
            if self.queues:
                await self.release_connect.wait()
            self.queues.append(asyncio.Queue())

        async def send_audio(self, pcm, sample_rate=24000):
            sent_audio.append(pcm)

        async def send_frame(self, *a, **k):
            pass

        async def send_tool_result(self, *a, **k):
            pass

        async def events(self):
            q = self.queues[-1]
            while True:
                ev = await q.get()
                yield ev
                if ev.kind == "closed":
                    return

        async def close(self):
            pass

    async def scenario():
        b = Backend()
        rt = RealtimeLiveSession(
            backend=b,
            ring=FrameRing(),
            executor=LiveExecutor(mode="dry-run"),
            gate=SafetyGate(LocalDecider(), live=False),
            killswitch=KillSwitch(),
            reconnect_backoffs=(0.01, 0.01, 0.01),
        )
        await rt.start()
        try:
            # Drop connection and hold reconnect open while feeding 3s of 24kHz PCM16 (6 * 24000B = 144000B).
            await b.queues[0].put(LiveEvent("closed"))
            assert await _until(lambda: rt._reconnecting, timeout=1.0)
            chunks = [bytes([i]) * 24_000 for i in range(1, 7)]
            for ch in chunks:
                rt.feed_audio(ch)
            b.release_connect.set()
            assert await _until(lambda: not rt._reconnecting and len(sent_audio) == 4, timeout=2.0)
            assert sum(len(c) for c in sent_audio) == 96_000
            assert sent_audio == chunks[2:]  # oldest 2 chunks dropped, newest 4 kept in order
        finally:
            await rt.close()

    asyncio.run(scenario())


def test_voice_commands_exact_match_non_triggers_and_both_transports():
    from openprogram.programs.applications.live_control.voice_commands import match_voice_command

    expected_matches = [
        ("停", "pause"),
        ("停！", "pause"),
        ("停下。", "pause"),
        ("停止...", "pause"),
        ("别动！", "pause"),
        ("stop", "pause"),
        ("  Stop! ", "pause"),
        ("继续", "resume"),
        ("继续。", "resume"),
        ("resume", "resume"),
        ("Continue!", "resume"),
        ("退出实时控制", "stop"),
        ("退出实时控制！", "stop"),
        ("stop live control", "stop"),
        ("Stop, Live Control.", "stop"),
    ]
    for phrase, action in expected_matches:
        assert match_voice_command(phrase) == action, phrase

    non_triggers = [
        "停车场在哪",
        "不要停",
        "please stop",
        "stop, do something else instead",
        "continue scrolling",
        "帮我继续写代码",
        "退出这个窗口",
        "stop the music",
        "别动那个文件",
        "先停一下再继续",
        "resume writing",
        "   ...   ",
    ]
    for phrase in non_triggers:
        assert match_voice_command(phrase) is None, phrase

    async def cascaded_scenario():
        stream_calls = 0

        async def stream(*_a):
            nonlocal stream_calls
            stream_calls += 1
            yield 'done "ok"\n'

        s = LiveControlSession(
            mode="dry-run", planner_model="t/m", stream_fn=stream, start_capture=False, start_input_tap=False
        )
        await s.start()
        try:
            r1 = await s.submit_utterance("停！")
            assert r1["action"] == "paused" and s.state == "paused"
            r2 = await s.submit_utterance("继续。")
            assert r2["action"] == "resumed" and s.state == "idle"
            r3 = await s.submit_utterance("stop live control!")
            assert r3["action"] == "stopped" and s.state == "stopped"
            assert stream_calls == 0
        finally:
            await s.stop()

    async def realtime_scenario():
        class Backend:
            max_fps = 1.0
            resume_handle = None

            def __init__(self) -> None:
                self.q: asyncio.Queue = asyncio.Queue()

            async def connect(self, *_):
                pass

            async def send_audio(self, *a):
                pass

            async def send_frame(self, *a, **k):
                pass

            async def send_tool_result(self, *a, **k):
                pass

            async def events(self):
                while True:
                    ev = await self.q.get()
                    yield ev
                    if ev.kind == "closed":
                        return

            async def close(self):
                pass

        b = Backend()
        s = LiveControlSession(
            mode="dry-run", transport="realtime", planner_model="t/m",
            realtime_backend=b, start_capture=False, start_input_tap=False,
        )
        await s.start()
        try:
            await b.q.put(LiveEvent("transcript", role="user", text="别动！"))
            assert await _until(lambda: s.state == "paused", timeout=1.0)
            await b.q.put(LiveEvent("transcript", role="user", text="continue"))
            assert await _until(lambda: s.state == "listening", timeout=1.0)
            await b.q.put(LiveEvent("transcript", role="user", text="退出实时控制"))
            assert await _until(lambda: s.state == "stopped", timeout=1.0)
        finally:
            await s.stop()

    asyncio.run(cascaded_scenario())
    asyncio.run(realtime_scenario())


def test_stop_or_killswitch_never_triggers_reconnect():
    connect_calls = 0

    class Backend:
        max_fps = 1.0
        resume_handle = None

        def __init__(self) -> None:
            self.q: asyncio.Queue = asyncio.Queue()

        async def connect(self, *_):
            nonlocal connect_calls
            connect_calls += 1

        async def send_audio(self, *a):
            pass

        async def send_frame(self, *a, **k):
            pass

        async def send_tool_result(self, *a, **k):
            pass

        async def events(self):
            while True:
                ev = await self.q.get()
                yield ev
                if ev.kind == "closed":
                    return

        async def close(self):
            await self.q.put(LiveEvent("closed"))

    async def scenario():
        b = Backend()
        s = LiveControlSession(
            mode="dry-run",
            transport="realtime",
            planner_model="t/m",
            realtime_backend=b,
            start_capture=False,
            start_input_tap=False,
        )
        await s.start()
        s._realtime._reconnect_backoffs = (0.01, 0.01, 0.01)
        await s.stop("user_stopped")
        await _flush_loop(10)
        assert connect_calls == 1
        assert s.state == "stopped"

    asyncio.run(scenario())


def test_realtime_frame_gating_paused_idle_speech_and_execution(monkeypatch):
    import openprogram.programs.applications.live_control.realtime as rtm

    monkeypatch.setattr(rtm, "diff_box", lambda a, b: (1.0, (0, 0, 8, 8)))

    class Backend:
        max_fps = 20.0
        resume_handle = None

        def __init__(self) -> None:
            self.frames = 0
            self.audio = 0
            self.q: asyncio.Queue = asyncio.Queue()

        async def connect(self, *_):
            pass

        async def send_audio(self, *a):
            self.audio += 1

        async def send_frame(self, *a, **k):
            self.frames += 1

        async def send_tool_result(self, *a, **k):
            pass

        async def events(self):
            while True:
                ev = await self.q.get()
                yield ev
                if ev.kind == "closed":
                    return

        async def close(self):
            pass

    async def scenario():
        b = Backend()
        ring = FrameRing()
        ex = LiveExecutor(mode="dry-run")
        rt = RealtimeLiveSession(
            backend=b,
            ring=ring,
            executor=ex,
            gate=SafetyGate(LocalDecider(), live=False),
            killswitch=KillSwitch(),
            exec_frame_interval_s=2.0,
        )
        await rt.start()
        try:
            # 1. Idle (no speech): pushing frames must NOT send any frame.
            ring.push(jpeg=_jpeg(1), width=8, height=8, scale=1.0)
            ring.push(jpeg=_jpeg(2), width=8, height=8, scale=1.0)
            await _flush_loop(10)
            assert b.frames == 0

            # 2. Paused: feeding audio and pushing frames must send 0 audio and 0 frames.
            rt.pause()
            ring.push(jpeg=_jpeg(3), width=8, height=8, scale=1.0)
            rt.feed_audio(b"\x01\x02" * 100)
            await _flush_loop(10)
            assert (b.frames, b.audio) == (0, 0)

            # 3. Resumed + user starts speaking: sends 1 frame + audio.
            rt.resume()
            rt.feed_audio(b"\x01\x02" * 100)
            assert await _until(lambda: b.frames == 1 and b.audio == 1, timeout=1.0)

            # 4. Tool execution completes: sends post-action frame.
            ring.push(jpeg=_jpeg(4), width=8, height=8, scale=1.0)
            await b.q.put(LiveEvent("tool_call", call_id="c1", name="say", arguments={"text": "hi"}))
            assert await _until(lambda: b.frames >= 2, timeout=1.0)
        finally:
            await rt.close()

    asyncio.run(scenario())
