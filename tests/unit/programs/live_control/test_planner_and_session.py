"""Tests for streaming planner overlap, utterance upgrade, session lifecycle, and realtime preview."""
from __future__ import annotations

import asyncio

import pytest

from openprogram.programs.applications.live_control.decider import LocalDecider
from openprogram.programs.applications.live_control.executor import ExecResult, LiveExecutor
from openprogram.programs.applications.live_control.frames import FrameRing
from openprogram.programs.applications.live_control.killswitch import KillSwitch
from openprogram.programs.applications.live_control.planner import LivePlanner, PlannerConfig
from openprogram.programs.applications.live_control.realtime import LiveEvent, RealtimeLiveSession
from openprogram.programs.applications.live_control.safety import SafetyGate
from openprogram.programs.applications.live_control.service import LiveControlService
from openprogram.programs.applications.live_control.session import LiveControlError, LiveControlSession, clear_active

AppKit = pytest.importorskip("AppKit")
Quartz = pytest.importorskip("Quartz")


def _dummy_jpeg() -> bytes:
    w, h = 640, 400
    cs = Quartz.CGColorSpaceCreateDeviceRGB()
    ctx = Quartz.CGBitmapContextCreate(None, w, h, 8, w * 4, cs, Quartz.kCGImageAlphaPremultipliedLast)
    Quartz.CGContextSetRGBFillColor(ctx, 0.12, 0.16, 0.2, 1.0)
    Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, w, h))
    cg_img = Quartz.CGBitmapContextCreateImage(ctx)
    rep = AppKit.NSBitmapImageRep.alloc().initWithCGImage_(cg_img)
    return bytes(rep.representationUsingType_properties_(AppKit.NSBitmapImageFileTypeJPEG, {}))


def test_streaming_planner_dispatches_line1_before_line2_completes():
    async def scenario():
        ring = FrameRing()
        ring.push(jpeg=_dummy_jpeg(), width=640, height=400, scale=2.0)
        gate = SafetyGate(LocalDecider(), live=False)
        executor = LiveExecutor(mode="dry-run")
        events: list[tuple[str, dict]] = []
        line1_ran = asyncio.Event()
        line1_ran_before_line2_sent = asyncio.Event()

        def on_event(kind: str, data: dict) -> None:
            events.append((kind, data))
            if kind == "command.executed" and data["command"] == "click 100 80":
                line1_ran.set()

        async def fake_stream(_model, _sys, _user, _frame, _max_tokens):
            yield "click 100 80\n"
            await asyncio.wait_for(line1_ran.wait(), timeout=1.0)
            line1_ran_before_line2_sent.set()
            yield 'annotate 100 80 120 30 "Search"\n'
            yield 'done "completed"\n'

        planner = LivePlanner(
            model_ref="test/model",
            ring=ring,
            executor=executor,
            gate=gate,
            decider=LocalDecider(),
            config=PlannerConfig(max_turns=2, verify_done=False),
            stream_fn=fake_stream,
            on_event=on_event,
        )
        res = await planner.run("Search for Jev", partial=True)
        assert res.status == "done" and res.summary == "completed"
        assert res.commands == 3
        assert line1_ran_before_line2_sent.is_set()
        planner.upgrade_utterance("Search for Jev in Directory")
        assert "Directory" in planner.task

    asyncio.run(scenario())


def test_session_confirmation_single_active_and_killswitch():
    async def scenario():
        jpeg = _dummy_jpeg()
        calls = 0

        def fake_capture():
            nonlocal calls
            calls += 1
            if calls > 1:
                return None
            return jpeg, 640, 400, 1, (0.0, 0.0), 2.0

        async def fake_stream(_model, _sys, _user, _frame, _max_tokens):
            yield "press cmd+v\n"
            yield 'done "pasted"\n'

        sess = LiveControlSession(
            mode="background",
            planner_model="test/model",
            capture_fn=fake_capture,
            stream_fn=fake_stream,
            start_capture=True,
            start_input_tap=False,
        )

        # Keep test completely offline without touching OS input.
        async def fake_execute(cmd, _frame):
            if cmd.verb == "done":
                return ExecResult(ok=True, via="done", done_summary=cmd.args["text"])
            return ExecResult(ok=True, via="mock-bg")

        sess.executor.execute = fake_execute
        await sess.start()
        try:
            from openprogram.programs.applications.live_control import session as sess_mod
            sess_mod.register_session(sess)
            with pytest.raises(LiveControlError):
                await LiveControlService.start(mode="dry-run", require_access=False, start_capture=False, start_input_tap=False)

            sub = sess.subscribe()
            await sess.submit_utterance("Paste clipboard", final=True)

            confirm_id = None
            for _ in range(40):
                ev = await asyncio.wait_for(sub[1].get(), timeout=1.0)
                if ev["type"] == "confirmation.requested":
                    confirm_id = ev["data"]["id"]
                    break
            assert confirm_id is not None
            from openprogram.programs.tools.computer_use.computer_use.desktop.macos import event_hub
            clk = [sess._pending_confirms[confirm_id]["shown_at"] + 0.6]
            sess.input_monitor._clock = lambda: clk[0]
            sess.input_monitor._subscription = type("_Sub", (), {"closed": False, "close": lambda self: None})()
            sess._is_own_window_at = lambda _pt: True
            sess.input_monitor.handle_event(event_hub.LEFT_MOUSE_DOWN, point=(50.0, 50.0))
            assert sess.resolve_confirmation(confirm_id, True) is True

            finished = None
            for _ in range(40):
                ev = await asyncio.wait_for(sub[1].get(), timeout=1.0)
                if ev["type"] == "task.finished":
                    finished = ev["data"]
                    break
            assert finished is not None and finished["status"] == "done"
            sess.unsubscribe(sub)
        finally:
            await sess.stop("test_end")
            clear_active(sess.id)

    asyncio.run(scenario())


def test_realtime_live_session_routes_tool_calls_through_safety_gate():
    class FakeBackend:
        max_fps = 5.0

        def __init__(self):
            self.sent_results = []
            self.frames = []
            self.done = asyncio.Event()
            self._queue: asyncio.Queue[LiveEvent] = asyncio.Queue()

        async def connect(self, _sys, _tools):
            await self._queue.put(LiveEvent("tool_call", call_id="c1", name="act", arguments={"lines": ['type "sudo rm -rf /"', "click 50 50"]}))
            await self._queue.put(LiveEvent("tool_call", call_id="c2", name="annotate", arguments={"x": 50, "y": 50, "label": "Target"}))

        async def send_audio(self, _pcm, _sr=24000):
            pass

        async def send_frame(self, frame, *, note=""):
            self.frames.append((frame.seq, note))

        async def send_tool_result(self, call_id, output, *, respond: bool = True):
            self.sent_results.append((call_id, output))
            if len(self.sent_results) >= 2:
                self.done.set()
                await self._queue.put(LiveEvent("closed"))

        async def events(self):
            while True:
                ev = await self._queue.get()
                yield ev
                if ev.kind == "closed":
                    return

        async def close(self):
            pass

    async def scenario():
        ring = FrameRing()
        ring.push(jpeg=_dummy_jpeg(), width=640, height=400, scale=2.0)
        backend = FakeBackend()
        events = []
        rt = RealtimeLiveSession(
            backend=backend,
            ring=ring,
            executor=LiveExecutor(mode="dry-run"),
            gate=SafetyGate(LocalDecider(), live=False),
            decider=LocalDecider(),
            killswitch=KillSwitch(),
            on_event=lambda k, d: events.append((k, d)),
        )
        await rt.start()
        await asyncio.wait_for(backend.done.wait(), timeout=2.0)
        await rt.close()

        assert len(backend.sent_results) == 2
        assert "blocked" in backend.sent_results[0][1]["results"][0]["error"]
        assert backend.sent_results[1][1]["ok"] is True
        assert any(k == "command.blocked" for k, _ in events)

    asyncio.run(scenario())


def test_planner_inspect_crop_notes_mode_prompt_and_needs_replan():
    from openprogram.programs.applications.live_control.decider import Answer

    class ReplanDecider:
        name = "replan_mock"
        supports_images = True

        async def decide(self, questions, *, text="", images=(), state=None):
            out = []
            for q in questions:
                if q.name == "needs_replan":
                    out.append(Answer(q.name, q.kind, probability=0.9))
                elif q.name == "risk":
                    out.append(Answer(q.name, q.kind, score=0))
                else:
                    out.append(Answer(q.name, q.kind, probability=0.9))
            return out

    async def scenario():
        ring = FrameRing()
        jpeg = _dummy_jpeg()
        ring.push(jpeg=jpeg, width=640, height=400, scale=2.0)
        decider = ReplanDecider()
        gate = SafetyGate(decider, live=False)

        class ClickingExecutor(LiveExecutor):
            """Background mode with the desktop click itself left out: it lands."""

            async def execute(self, cmd, frame):
                if cmd.verb == "click":
                    return ExecResult(ok=True, via="ax+pid")
                return await super().execute(cmd, frame)

        executor = ClickingExecutor(mode="background")

        seen_turns: list[tuple[str, str, object]] = []

        async def fake_stream(_model, sys_prompt, user_text, _frame, _max_tokens, *, inspect_crop=None):
            turn_idx = len(seen_turns) + 1
            seen_turns.append((sys_prompt, user_text, inspect_crop))
            if turn_idx == 1:
                yield 'note "found search box at top"\n'
                yield "inspect 40 20 120 80\n"
            elif turn_idx == 2:
                # Simulate sudden modal jumping > 45% of screen after first click
                yield "click 80 50\n"
                yield "click 300 300\n"
            else:
                yield 'done "recovered after replan"\n'

        events: list[tuple[str, dict]] = []

        def on_event(kind: str, data: dict) -> None:
            events.append((kind, data))
            if kind == "command.executed" and data["command"] == "click 80 50":
                ring.push(jpeg=jpeg, width=640, height=400, scale=2.0, changed=True, changed_fraction=0.72)

        planner = LivePlanner(
            model_ref="test/model",
            ring=ring,
            executor=executor,
            gate=gate,
            decider=decider,
            config=PlannerConfig(max_turns=4, verify_done=False),
            stream_fn=fake_stream,
            on_event=on_event,
        )
        res = await planner.run("Inspect and click")
        assert res.status == "done" and res.summary == "recovered after replan"
        # Turn 1 system prompt in background mode must NOT advise cmd+space / cmd+tab
        assert "cmd+space" not in seen_turns[0][0]
        # Turn 2 must receive the inspect crop and persistent note
        assert seen_turns[1][2] is not None
        crop_bytes, crop_rect = seen_turns[1][2]
        assert len(crop_bytes) > 50 and crop_rect == (40, 20, 120, 80)
        assert "found search box at top" in seen_turns[1][1]
        # Second click in turn 2 must have been aborted by needs_replan
        executed_cmds = [d["command"] for k, d in events if k == "command.executed"]
        assert "click 300 300" not in executed_cmds
        assert any(k == "planner.replan" for k, _ in events)

    asyncio.run(scenario())


def test_session_mid_turn_voice_steering_ambient_filter_and_session_eviction():
    from openprogram.programs.applications.live_control import session as sess_mod
    from openprogram.programs.applications.live_control.decider import Answer

    class AmbientDecider:
        name = "ambient"
        supports_images = False

        async def decide(self, questions, *, text="", images=(), state=None):
            out = []
            for q in questions:
                if q.name == "is_for_me":
                    prob = 0.1 if "coffee" in text.lower() else 0.95
                    out.append(Answer(q.name, q.kind, probability=prob))
                else:
                    out.append(Answer(q.name, q.kind, score=0))
            return out

    async def scenario():
        sess_mod._SESSIONS.clear()
        jpeg = _dummy_jpeg()
        turn1_started = asyncio.Event()
        block_old_stream = asyncio.Event()
        prompts: list[str] = []

        async def fake_stream(_model, _sys, user_text, _frame, _max_tokens):
            prompts.append(user_text)
            if user_text.startswith("Task: Open Mail"):
                yield "hold shift\n"
                turn1_started.set()
                await block_old_stream.wait()
                yield "click 999 999\n"
            else:
                yield "click 42 42\n"
                yield 'done "opened calendar"\n'

        sess = LiveControlSession(
            mode="dry-run",
            planner_model="test/model",
            capture_fn=lambda: (jpeg, 640, 400, 1, (0.0, 0.0), 2.0),
            stream_fn=fake_stream,
            decider=AmbientDecider(),
            ambient_filter=True,
            start_capture=False,
            start_input_tap=False,
        )
        sess.ring.push(jpeg=jpeg, width=640, height=400, scale=2.0)
        await sess.start()
        try:
            # Ambient speech not for assistant is filtered out
            ignored = await sess.submit_utterance("Want some coffee?", final=True)
            assert ignored["accepted"] is False and ignored["reason"] == "not_for_me"

            # Start initial task, wait until mid-stream, then steer with final utterance!
            started = await sess.submit_utterance("Open Mail", final=True)
            assert started["action"] == "started"
            await asyncio.wait_for(turn1_started.wait(), timeout=1.0)

            steered = await sess.submit_utterance("Actually open Calendar", final=True)
            assert steered["accepted"] is True and steered["action"] == "steered"

            assert sess._task is not None
            res = await asyncio.wait_for(sess._task, timeout=2.0)
            assert res.status == "done" and res.summary == "opened calendar"
            assert not sess.executor.held and not sess.gate.held
            cmds = [s["command"] for s in sess.snapshot()["steps"]]
            assert "click 999 999" not in cmds
            assert "click 42 42" in cmds
        finally:
            await sess.stop("done")
            assert sess.ring.newest() is None

        # Verify _SESSIONS retains at most 5 stopped sessions
        for i in range(8):
            s = LiveControlSession(mode="dry-run", planner_model="test/m", start_capture=False, start_input_tap=False)
            sess_mod.register_session(s)
            await s.stop(f"stop_{i}")
        stopped_kept = [s for s in sess_mod._SESSIONS.values() if s.state == "stopped"]
        assert len(stopped_kept) <= 5
        sess_mod._SESSIONS.clear()

    asyncio.run(scenario())


def test_gateway_realtime_backend_connect_ga_events_and_barge_in(monkeypatch):
    import base64
    import json
    from openprogram.models.gateway import key_scope, media, realtime as gw_rt
    from openprogram.programs.applications.live_control.realtime import GatewayRealtimeBackend, RealtimeLiveSession

    sent_frames: list[dict] = []
    incoming: asyncio.Queue[str] = asyncio.Queue()

    class FakeUpstream:
        subprotocol = None

        async def send(self, data: str | bytes) -> None:
            if isinstance(data, str):
                msg = json.loads(data)
                sent_frames.append(msg)
                if msg.get("type") == "session.update":
                    await incoming.put(json.dumps({"type": "session.created"}))
                    await incoming.put(json.dumps({"type": "session.updated"}))

        async def recv(self) -> str | bytes:
            item = await incoming.get()
            if item == "__CLOSE__":
                raise RuntimeError("closed")
            return item

        async def close(self, code: int, reason: str) -> None:
            await incoming.put("__CLOSE__")

    dial_called: dict = {}

    async def fake_dial(url: str, headers: dict[str, str], offered: list[str]):
        dial_called["url"] = url
        dial_called["headers"] = headers
        dial_called["offered"] = offered
        return FakeUpstream()

    monkeypatch.setattr(gw_rt, "resolve", lambda asked: ("openai", "gpt-realtime"))
    monkeypatch.setattr(gw_rt, "url_of", lambda p, m: f"wss://api.openai.com/v1/realtime?model={m}")
    monkeypatch.setattr(key_scope, "key_allows", lambda _o, _m: "allowed")
    monkeypatch.setattr(media, "_key", lambda _p: "sk-test-123")
    monkeypatch.setattr(media, "_api", lambda _p: "openai-responses")

    async def scenario():
        backend = GatewayRealtimeBackend("openai/gpt-realtime", dialer=fake_dial)
        ring = FrameRing()
        ring.push(jpeg=_dummy_jpeg(), width=640, height=400, scale=2.0)
        executor = LiveExecutor(mode="dry-run")
        executor.held.add("cmd")
        gate = SafetyGate(LocalDecider(), live=False)
        gate.held.add("cmd")
        events: list[tuple[str, dict]] = []
        audio_ready = asyncio.Event()
        barge_ready = asyncio.Event()

        def on_ev(kind: str, data: dict) -> None:
            events.append((kind, data))
            if kind == "audio":
                audio_ready.set()
            elif kind == "realtime.barge_in":
                barge_ready.set()

        rt = RealtimeLiveSession(
            backend=backend,
            ring=ring,
            executor=executor,
            gate=gate,
            decider=LocalDecider(),
            on_event=on_ev,
        )
        await rt.start()
        assert dial_called["url"] == "wss://api.openai.com/v1/realtime?model=gpt-realtime"
        assert dial_called["headers"]["Authorization"] == "Bearer sk-test-123"
        assert "OpenAI-Beta" not in dial_called["headers"]
        assert sent_frames[0]["type"] == "session.update"
        sess_cfg = sent_frames[0]["session"]
        assert sess_cfg["type"] == "realtime"
        assert sess_cfg["audio"]["input"]["turn_detection"] == {
            "type": "semantic_vad",
            "create_response": True,
            "interrupt_response": True,
        }
        assert sess_cfg["audio"]["input"]["transcription"] == {"model": "gpt-transcribe"}

        # GA output_audio + output_audio_transcript deltas + speech_started barge-in
        pcm_b64 = base64.b64encode(b"\x01\x02\x03\x04").decode("ascii")
        await incoming.put(json.dumps({"type": "response.created", "response": {"id": "resp_1"}}))
        await incoming.put(json.dumps({
            "type": "response.output_audio_transcript.delta",
            "item_id": "item_1",
            "content_index": 0,
            "delta": "Hello",
        }))
        await incoming.put(json.dumps({
            "type": "response.output_audio.delta",
            "item_id": "item_1",
            "content_index": 0,
            "delta": pcm_b64,
        }))
        await asyncio.wait_for(audio_ready.wait(), timeout=1.0)

        await incoming.put(json.dumps({"type": "input_audio_buffer.speech_started"}))
        await asyncio.wait_for(barge_ready.wait(), timeout=1.0)
        await rt.close()

        assert any(k == "realtime.transcript" and d["text"] == "Hello" and d["role"] == "assistant" for k, d in events)
        assert any(k == "audio" and d["pcm16_b64"] == pcm_b64 for k, d in events)
        assert any(f.get("type") == "response.cancel" for f in sent_frames)
        assert not executor.held and not gate.held

    asyncio.run(scenario())


def test_default_stream_text_attaches_inspect_crop_and_session_overlay_ttl_expires(monkeypatch):
    from types import SimpleNamespace
    from openprogram.models.providers.catalog import models as cat_models
    from openprogram.models.providers.streaming import stream as stream_mod
    from openprogram.programs.applications.live_control import planner as planner_mod, session as sess_mod

    seen_messages = []

    async def fake_stream_simple(_model, ctx, _opts):
        seen_messages.extend(ctx.messages)
        yield SimpleNamespace(type="text_delta", delta='done "ok"\n')

    monkeypatch.setattr(cat_models, "find_model_ref", lambda _ref: SimpleNamespace(provider="test", id="m"))
    monkeypatch.setattr(stream_mod, "stream_simple", fake_stream_simple)

    async def scenario():
        jpeg = _dummy_jpeg()
        frame = sess_mod.FrameRing().push(jpeg=jpeg, width=640, height=400, scale=2.0)
        chunks = []
        async for ch in planner_mod.default_stream_text(
            "test/m",
            "sys",
            "user",
            frame,
            100,
            inspect_crop=(jpeg, (10, 20, 80, 60)),
        ):
            chunks.append(ch)
        assert "".join(chunks) == 'done "ok"\n'
        assert len(seen_messages) == 1
        blocks = seen_messages[0].content
        assert len(blocks) == 4
        assert getattr(blocks[2], "text", "") == "Zoomed region (10, 20, 80, 60):"
        assert getattr(blocks[3], "type", "") == "image"

        # Verify overlay glow flag & automatic annotation TTL expiry broadcast
        monkeypatch.setattr(sess_mod, "ANNOTATION_TTL_S", 0.06)
        sess = LiveControlSession(
            mode="dry-run",
            planner_model="test/m",
            start_capture=False,
            start_input_tap=False,
        )
        sess.ring.push(jpeg=jpeg, width=640, height=400, scale=2.0)
        await sess.start()
        sub = sess.subscribe()
        try:
            sess._on_annotation({"x": 50, "y": 60, "w": 0, "h": 0, "label": "Pin", "kind": "pin"})
            inactive_control = None
            for _ in range(20):
                ev = await asyncio.wait_for(sub[1].get(), timeout=1.0)
                if ev["type"] == "overlay.control":
                    ctrl = ev["data"]["control"]
                    assert ctrl["glow"] is False
                    if ctrl["active"] is False:
                        inactive_control = ctrl
                        break
            assert inactive_control is not None
        finally:
            sess.unsubscribe(sub)
            await sess.stop("done")

    asyncio.run(scenario())
