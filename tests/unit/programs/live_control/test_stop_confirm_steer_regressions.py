"""Regression tests: killswitch teardown, barge-in, and steering races."""
from __future__ import annotations

import asyncio
import time

import pytest

from openprogram.programs.applications.live_control import session as sess_mod
from openprogram.programs.applications.live_control.commands import parse_line
from openprogram.programs.applications.live_control.executor import ExecResult, LiveExecutor
from openprogram.programs.applications.live_control.frames import FrameRing
from openprogram.programs.applications.live_control.killswitch import KillSwitch
from openprogram.programs.applications.live_control.realtime import LiveEvent, RealtimeLiveSession
from openprogram.programs.applications.live_control.service import LiveControlService
from openprogram.programs.applications.live_control.session import LiveControlSession, clear_active


@pytest.fixture(autouse=True)
def _no_wait_for_a_program_to_draw(monkeypatch):
    from openprogram.programs.applications.live_control import realtime

    monkeypatch.setattr(realtime, "SETTLE_S", 0.0)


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
            killswitch=ks,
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
        ex = LiveExecutor(mode="background")
        exec_started = asyncio.Event()
        never = asyncio.Event()

        async def slow_exec(cmd, frame):
            exec_started.set()
            await never.wait()
            return ExecResult(ok=True, via="mock")

        ex.execute = slow_exec
        rt = RealtimeLiveSession(
            backend=b, ring=FrameRing(), executor=ex,
            killswitch=KillSwitch(),
        )
        await rt.start()
        await b.q.put(LiveEvent("tool_call", call_id="c1", name="act", arguments={"lines": ["page back"]}))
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


def test_two_requests_at_once_are_one_work_and_a_stop_drops_what_is_not_begun(work):
    async def scenario():
        s = LiveControlSession(planner_model="t/m", start_capture=False, start_input_tap=False)
        await s.start()
        r = await asyncio.gather(s.submit_utterance("open safari"), s.submit_utterance("no, open chrome"))
        assert [x["action"] for x in r] == ["started", "steered"]
        assert [job.text for job in work.jobs] == ["open safari"] and work.jobs[0]._words == ["no, open chrome"]
        s.halt()
        assert work.jobs[0]._stopping and s.state == "idle"
        work.end(work.jobs[0], "stopped")

        async with s._order:
            asked = asyncio.create_task(s.submit_utterance("open mail"))
            assert await _until(lambda: s.busy)
            s.halt()
        assert (await asked)["action"] == "stopped" and len(work.jobs) == 1
        await s.stop()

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


def test_barge_in_lets_the_step_end_and_drops_the_call_that_waits():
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
        ex = LiveExecutor(mode="background")
        orig_release = ex.release_all

        def tracked_release():
            release_calls.append("release_all")
            orig_release()

        ex.release_all = tracked_release
        step_started = asyncio.Event()
        step_finish = asyncio.Event()
        step_cancelled = False

        async def fake_exec(cmd, frame):
            nonlocal step_cancelled
            executed_cmds.append(cmd.raw)
            step_started.set()
            try:
                await step_finish.wait()
            except asyncio.CancelledError:
                step_cancelled = True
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
            killswitch=KillSwitch(),
            on_event=on_ev,
        )
        await rt.start()
        try:
            await b.q.put(LiveEvent(
                "tool_call",
                call_id="c1",
                name="act",
                arguments={"lines": ["page back"]},
            ))
            await b.q.put(LiveEvent(
                "tool_call",
                call_id="c2",
                name="act",
                arguments={"lines": ["page forward"]},
            ))
            await asyncio.wait_for(step_started.wait(), timeout=2.0)

            await b.q.put(LiveEvent("barge_in"))
            assert await _until(lambda: "realtime.barge_in" in events_emitted)
            await _flush_loop()

            # HUD stop playback emitted first; the step goes on.
            assert events_emitted[0] == "realtime.barge_in"
            assert not step_cancelled
            assert release_calls == []

            # Let step complete cleanly.
            step_finish.set()
            assert await _until(lambda: len(sent_results) == 2)
            await _flush_loop()
        finally:
            await rt.close()

        assert executed_cmds == ["page back"]
        # The call that waited is answered too, or the model would wait for it.
        assert sent_results.pop(0) == ("c2", {"ok": False, "error": "not run: the user spoke"}, False)
        cid, out, respond = sent_results[0]
        assert (cid, out["ok"], respond) == ("c1", True, False)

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
            mode="background",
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

            await b.queues[0].put(LiveEvent("tool_call", call_id="c1", name="act", arguments={"lines": ["page back"]}))
            await asyncio.wait_for(cmd_started.wait(), timeout=2.0)

            # Drop connection while command is running!
            await b.queues[0].put(LiveEvent("closed"))
            assert await _until(lambda: len(connect_prompts) == 2, timeout=2.0)
            # The step still runs, and with the real mouse the user can still take over.
            assert s.state == "working"

            # Now let the in-flight command finish; it must NOT replay and MUST send outcome note to new session.
            cmd_finish.set()
            assert await _until(lambda: len(sent_texts) == 1, timeout=2.0)
            await _flush_loop()
        finally:
            s.unsubscribe(sub)
            await s.stop()

        assert executed_cmds == ["page back"]
        assert len(connect_prompts) == 2
        # Recent 6 turns (turns 3..8) included; earliest turns (1..2) excluded.
        assert "user turn 8" in connect_prompts[1]
        assert "user turn 3" in connect_prompts[1]
        assert "user turn 1" not in connect_prompts[1]
        assert "page back" in sent_texts[0]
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
        orig_on_ev = s._on_voice_event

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


def test_voice_commands_exact_match_non_triggers_and_both_transports(work):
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
        s = LiveControlSession(mode="dry-run", planner_model="t/m", start_capture=False, start_input_tap=False)
        await s.start()
        try:
            r1 = await s.submit_utterance("停！")
            assert r1["action"] == "halted" and s.state == "idle"
            s.pause()
            r2 = await s.submit_utterance("继续。")
            assert r2["action"] == "resumed" and s.state == "idle"
            r3 = await s.submit_utterance("stop live control!")
            assert r3["action"] == "stopped" and s.state == "stopped"
            assert work.jobs == []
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
            assert await _until(lambda: s._realtime._halted, timeout=1.0)
            assert s.state == "listening", "it stops what it does and goes on hearing"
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
            await b.q.put(LiveEvent("tool_call", call_id="c1", name="show", arguments={"lines": ['mark 1 1 "hi"']}))
            assert await _until(lambda: b.frames >= 2, timeout=1.0)
        finally:
            await rt.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------- the live voice session: what it tells, and its end


class _VoiceBackend:
    """A live voice service in memory: ``q`` is what it says, ``results`` what it is told of its tool calls."""

    max_fps = 1.0
    resume_handle = None

    def __init__(self) -> None:
        self.q: asyncio.Queue[LiveEvent] = asyncio.Queue()
        self.connects = 0
        self.drops = False
        self.refuses = False
        self.audio: list[bytes] = []
        self.texts: list[str] = []
        self.results: list[tuple[str, dict]] = []

    async def connect(self, *_):
        self.connects += 1
        await asyncio.sleep(0)
        if self.refuses:
            raise RuntimeError("no network")
        self.q = asyncio.Queue()
        if self.drops:
            self.q.put_nowait(LiveEvent("closed", text="quota used up"))

    async def send_audio(self, pcm, *_):
        self.audio.append(pcm)

    async def send_frame(self, *a, **k):
        pass

    async def send_text(self, text, *, respond=False):
        self.texts.append(text)

    async def send_tool_result(self, call_id, out, *, respond=True):
        self.results.append((call_id, out))

    async def events(self):
        while True:
            ev = await self.q.get()
            yield ev
            if ev.kind == "closed":
                return

    async def close(self):
        pass

    def say(self, *events: LiveEvent) -> None:
        for ev in events:
            self.q.put_nowait(ev)


def _voice_session(backend, **options) -> LiveControlSession:
    session = LiveControlSession(**{
        "mode": "dry-run", "planner_model": "t/m", "realtime_backend": backend,
        "start_capture": False, "start_input_tap": False, **options,
    })

    async def done(cmd, _frame):
        return ExecResult(ok=True, via="mock")

    session.executor.execute = done  # type: ignore[method-assign]
    return session


def _voice_scenario(run, **options) -> None:
    async def scenario():
        backend = _VoiceBackend()
        session = _voice_session(backend, **options)
        await session.start()
        session._realtime._reconnect_backoffs = (0.0, 0.0, 0.0)
        try:
            await run(session, backend)
        finally:
            await session.stop()

    asyncio.run(scenario())


def test_a_tool_call_that_raises_is_answered_and_the_next_one_runs():
    async def run(session, backend):
        async def fails(*_):
            raise RuntimeError("no drawing")

        session._realtime.executor.execute = fails
        backend.say(
            LiveEvent("tool_call", call_id="c1", name="show", arguments={"lines": ['mark 1 1 "a"']}),
            LiveEvent("tool_call", call_id="c2", name="show", arguments={"lines": ['mark "b"']}),
            LiveEvent("tool_call", call_id="c3", name="remain_silent"),
        )
        assert await _until(lambda: len(backend.results) == 3)
        assert backend.results[0][1]["ok"] is False and "no drawing" in backend.results[0][1]["error"]
        assert backend.results[1][1]["line"] == 1 and "#ID" in backend.results[1][1]["error"]
        assert backend.results[2] == ("c3", {})
        assert [step["ok"] for step in session.snapshot()["talk"]] == [False]

    _voice_scenario(run)


def test_a_loop_of_the_voice_session_that_ends_by_an_error_is_told(monkeypatch):
    async def run(session, backend):
        monkeypatch.setattr(session._realtime.ring, "newest", lambda: 1 / 0)
        session._realtime._request_frame(force=True)
        assert await _until(lambda: session.state == "error")
        assert "division" in session.snapshot()["error"] and session.snapshot()["reconnectable"]
        await session._realtime.close()
        assert not session._realtime._backend_state_tasks

    _voice_scenario(run)


def test_a_connection_that_opens_and_drops_is_not_tried_forever(monkeypatch):
    from openprogram.programs.applications.live_control import realtime

    async def run(session, backend):
        backend.drops = True
        backend.say(LiveEvent("closed", text="first"))
        assert await _until(lambda: session.state == "error")
        assert backend.connects == 4 and session.snapshot()["error"] == "quota used up"

    async def lasting(session, backend):
        # Each of these connections was a working one.
        monkeypatch.setattr(realtime, "STEADY_CONNECTION_S", 0.0)
        for connects in range(2, 8):
            backend.say(LiveEvent("closed"))
            assert await _until(lambda: backend.connects == connects and session.state == "listening")

    _voice_scenario(run)
    _voice_scenario(lasting)


def test_what_is_heard_answered_and_refused_by_the_voice_model_is_in_the_snapshot(work):
    async def run(session, backend):
        def shown():
            snapshot = session.snapshot()
            return [entry["text"] for entry in snapshot["talk"]], snapshot["error"]

        backend.say(LiveEvent("barge_in", item_id="u1"), LiveEvent("transcript", role="assistant", text="I will ", item_id="a1"),
                    LiveEvent("transcript", role="user", text="open Mail", item_id="u1"),
                    LiveEvent("transcript", role="assistant", text="open it", item_id="a1"))
        assert await _until(lambda: shown() == (["open Mail", "I will open it"], None))
        backend.say(LiveEvent("error", text="no such response", code="response_cancel_not_active"),
                    LiveEvent("error", text="quota used up", code="insufficient_quota"),
                    LiveEvent("transcript", role="user", text="hello?", item_id="u2"))
        assert await _until(lambda: shown() == (["open Mail", "I will open it", "hello?"], "quota used up"))
        # A service that names no items sends both sides in pieces, one after the other.
        backend.say(*(LiveEvent("transcript", role=role, text=text) for role, text in (
            ("user", "close "), ("user", "it"), ("assistant", "Clo"), ("assistant", "sed"))))
        assert await _until(lambda: shown() == (["open Mail", "I will open it", "hello?", "close it", "Closed"], None))
        # What is answered goes into the conversation.
        backend.say(LiveEvent("answered"))
        assert await _until(lambda: len(work.written) == 2)
        assert [entry["text"] for entry in work.written[0][1]] == ["open Mail", "I will open it"]
        # What was not meant for it does not.
        backend.say(LiveEvent("transcript", role="user", text="lunch?"), LiveEvent("tool_call", call_id="c1", name="remain_silent"))
        assert await _until(lambda: backend.results)
        backend.say(LiveEvent("answered"), LiveEvent("transcript", role="user", text="thanks"))
        assert await _until(lambda: shown()[0][-1] == "thanks")
        await session.stop()
        assert "lunch?" not in str(work.written)

    _voice_scenario(run)


def test_the_voice_session_listens_again_when_its_work_is_over():
    async def run(session, backend):
        session._realtime.busy_hold_s = 0.0
        during = []

        async def click(cmd, _frame):
            during.append((session.state, session.input_monitor.watch_takeover()))
            return ExecResult(ok=True, via="mock")

        session.executor.execute = click
        backend._active_response = True
        backend.say(LiveEvent("tool_call", call_id="c1", name="act", arguments={"lines": ["page back"]}))
        assert await _until(lambda: backend.results)
        await _flush_loop(20)
        assert session.state == "working" and session.input_monitor.watch_takeover(), "the model still answers"
        backend._active_response = False
        assert await _until(lambda: session.state == "listening")
        assert not session.input_monitor.watch_takeover()
        assert during == [("working", True)]

    _voice_scenario(run, mode="drive", drive_consent=True)


def test_a_dead_voice_link_is_opened_again():
    async def run(session, backend):
        backend.refuses = True
        backend.say(LiveEvent("closed"))
        assert await _until(lambda: session.state == "error")
        session.resume()
        assert session.snapshot()["reconnectable"], "whatever the state says since"
        with pytest.raises(RuntimeError, match="no network"):
            await session.reconnect()
        assert session.snapshot()["reconnectable"] and session.snapshot()["error"] == "no network"
        backend.refuses = False
        before = backend.connects
        await asyncio.gather(session.reconnect(), session.reconnect())
        assert backend.connects == before + 1, "two windows ask, one connection is opened"
        assert session.state == "listening" and not session.snapshot()["reconnectable"]
        session.feed_realtime_audio(b"\0\0")
        assert await _until(lambda: backend.audio == [b"\0\0"])
        # An error of a typed task is none of the link.
        session.state = "error"
        assert not session.snapshot()["reconnectable"]
        session.state = "listening"

    _voice_scenario(run)


def test_a_stop_while_the_voice_link_is_opened_again_leaves_none_open():
    async def run(session, backend):
        opening, go_on, closed = asyncio.Event(), asyncio.Event(), []

        async def connect(*_):
            opening.set()
            await go_on.wait()

        async def close():
            closed.append(True)

        backend.connect, backend.close = connect, close
        again = asyncio.create_task(session.reconnect())
        await opening.wait()
        await session.stop()
        closed.clear()
        go_on.set()
        with pytest.raises(sess_mod.LiveControlError):
            await again
        assert closed and session._realtime is None and session.state == "stopped"

    _voice_scenario(run)


def test_a_lost_voice_link_leaves_a_pause_and_a_step_alone():
    async def run(session, backend):
        def link(*kinds):
            for kind in kinds:
                session._on_voice_event(kind, {"error": "lost"})
                yield session.state

        lost = ("realtime.reconnecting", "realtime.reconnected", "realtime.failed")
        session.state = "paused"
        assert set(link(*lost)) == {"paused"}
        # A step goes on, and with it the watch for the user taking the mouse.
        session.state, session._executing_cmd = "working", True
        assert set(link(*lost)) == {"working"}
        assert session.snapshot()["error"] == "lost"
        session._executing_cmd = False
        assert list(link(*lost)) == ["connecting", "listening", "error"]

    _voice_scenario(run)


def test_the_first_voice_step_after_a_typed_task_can_be_taken_over():
    async def run(session, _backend):
        for state in ("idle", "error"):
            session.state = state
            session._on_voice_event("command.executing", {"active": True})
            assert session.input_monitor.watch_takeover()
            session._on_voice_event("command.executing", {"active": False})

    _voice_scenario(run, mode="drive", drive_consent=True)


def test_work_is_not_over_while_the_voice_link_is_opened_again():
    async def run(session, _backend):
        rt = session._realtime
        session.state, rt._reconnecting = "working", True
        rt._on_idle()
        assert session.state == "working" and rt._idle_timer is not None
        rt._reconnecting = False
        rt._on_idle()
        assert session.state == "listening"

    _voice_scenario(run)


def test_a_dead_voice_link_is_told_only_when_it_is_closed():
    async def run(session, backend):
        seen = []

        async def close():
            seen.append(session.voice_failed)

        backend.close, backend.refuses = close, True
        backend.say(LiveEvent("closed"))
        assert await _until(lambda: session.state == "error")
        assert session.voice_failed and not any(seen), "or it would be opened again while it still closes"

    _voice_scenario(run)


# -- nothing makes a spoken request end by itself, and nothing asks for a click ----------------------------------


class _AnsweringBackend(_VoiceBackend):
    """Keeps whether the model was asked to go on after each result."""

    def __init__(self) -> None:
        super().__init__()
        self.respond: dict[str, bool] = {}
        self.sent: list[str] = []

    async def send_frame(self, *_a, **_k):
        self.sent.append("frame")

    async def send_text(self, text, *, respond=False):
        await super().send_text(text)
        self.respond[text] = respond

    async def send_tool_result(self, call_id, out, *, respond=True):
        await super().send_tool_result(call_id, out)
        self.respond[call_id] = respond
        self.sent.append(call_id)


def _step(call_id: str, line: str = "page back") -> LiveEvent:
    return LiveEvent("tool_call", call_id=call_id, name="act", arguments={"lines": [line]})


def _answering_scenario(run, execute=None, **options) -> None:
    async def scenario():
        backend = _AnsweringBackend()
        session = _voice_session(backend, **{"mode": "background", **options})
        if execute is not None:
            session.executor.execute = execute
        await session.start()
        session._realtime._reconnect_backoffs = (0.0,)
        session._realtime._speech_gap_s = 0.0
        try:
            await run(session, backend)
        finally:
            await session.stop()

    asyncio.run(scenario())


def _held_step():
    begun, goes = asyncio.Event(), asyncio.Event()

    async def execute(_cmd, _frame):
        begun.set()
        await goes.wait()
        return ExecResult(ok=True, via="mock")

    return begun, goes, execute


@pytest.mark.parametrize(("after", "goes_on"), [
    ([LiveEvent("speech_stopped")], True),  # a cough
    ([LiveEvent("speech_stopped"), LiveEvent("transcript", text="打开日历", role="user")], False),
    ([LiveEvent("transcript", text="改成明天", role="user"), LiveEvent("speech_stopped")], False),
    ([], False),  # they still speak, and the service answers when they are done
    ([LiveEvent("speech_stopped"), LiveEvent("transcript", text="停", role="user")], False),
])
def test_a_sound_during_a_step_does_not_end_the_request(after, goes_on):
    async def run(session, backend):
        begun, goes, session.executor.execute = _held_step()
        backend.say(_step("c1"), _step("c2"))
        await begun.wait()
        backend.say(LiveEvent("barge_in"), *after)
        assert await _until(lambda: backend.q.empty() and backend.results)
        await _flush_loop()
        goes.set()
        assert await _until(lambda: "c1" in backend.respond)
        assert backend.results[0] == ("c2", {"ok": False, "error": "not run: the user spoke"})
        assert backend.respond == {"c2": False, "c1": goes_on}
        assert session.state != "paused", "nothing needs a button to go on"

    _answering_scenario(run)


def test_go_on_is_an_instruction_like_any_other_outside_a_pause():
    async def run(session, backend):
        cancelled = []

        async def cancel_response():
            cancelled.append(True)

        backend.cancel_response = cancel_response
        backend.say(LiveEvent("transcript", text="继续", role="user"))
        assert await _until(backend.q.empty)
        await _flush_loop()
        assert not cancelled

    _answering_scenario(run)


def test_a_note_reaches_the_model_while_the_microphone_sends_silence():
    async def run(session, backend):
        session._realtime.notify_when_idle("done elsewhere")

        def told():
            session.feed_realtime_audio(b"\0\0" * 960)
            return "done elsewhere" in backend.respond

        assert await _until(told)

    _answering_scenario(run)


def test_work_cut_off_by_a_pause_or_a_lost_link_goes_on_by_itself():
    async def run(session, backend):
        begun, goes, session.executor.execute = _held_step()
        backend.say(_step("c1"))
        await begun.wait()
        session.pause()
        assert session.snapshot()["paused_by"] == "user"
        goes.set()
        assert await _until(lambda: "c1" in backend.respond)
        assert backend.respond["c1"] is False
        session.resume()
        assert await _until(lambda: any("ended the pause" in text for text in backend.texts))
        assert session.snapshot()["paused_by"] == ""
        backend.say(_step("c2"))
        assert await _until(lambda: "c2" in backend.respond)
        backend.say(LiveEvent("closed", text="network"))
        assert await _until(lambda: any("connection was replaced" in text for text in backend.texts))
        assert backend.connects == 2 and backend.respond[backend.texts[-1]] is True

    _answering_scenario(run)


def test_the_model_sees_the_screen_after_the_step_before_it_answers():
    async def run(session, backend):
        rt, looked = session._realtime, []

        def look():
            looked.append(True)
            return session.ring.push(jpeg=b"\xff\xd8after\xff\xd9", width=64, height=40)

        rt._look = look
        backend.say(_step("c1"))
        assert await _until(lambda: "c1" in backend.respond)
        assert looked and backend.sent.index("frame") < backend.sent.index("c1")

    _answering_scenario(run)
