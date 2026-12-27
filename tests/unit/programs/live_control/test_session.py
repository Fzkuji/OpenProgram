"""The session: what it takes, what it gives to the work, how it ends; and the live voice's own protocol."""
from __future__ import annotations

import asyncio
import io

from PIL import Image
import pytest

from openprogram.programs.applications.live_control import session as sess_mod
from openprogram.programs.applications.live_control.executor import LiveExecutor
from openprogram.programs.applications.live_control.frames import FrameRing
from openprogram.programs.applications.live_control.session import LiveControlSession
from openprogram.programs.applications.live_control.talk import Talk


def _dummy_jpeg() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (640, 400), (26, 30, 40)).save(out, "JPEG")
    return out.getvalue()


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
        events: list[tuple[str, dict]] = []
        barge_ready = asyncio.Event()

        def on_ev(kind: str, data: dict) -> None:
            events.append((kind, data))
            if kind == "realtime.barge_in":
                barge_ready.set()

        rt = RealtimeLiveSession(
            backend=backend,
            ring=ring,
            executor=executor,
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

        # Unexpected audio from a relay cannot start playback. Text and interruption still arrive.
        pcm_b64 = base64.b64encode(b"\x01\x02\x03\x04").decode("ascii")
        await incoming.put(json.dumps({"type": "response.created", "response": {"id": "resp_1"}}))
        await incoming.put(json.dumps({
            "type": "response.output_text.delta",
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

        await incoming.put(json.dumps({"type": "input_audio_buffer.speech_started"}))
        await asyncio.wait_for(barge_ready.wait(), timeout=1.0)
        await rt.close()

        assert any(k == "realtime.transcript" and d["text"] == "Hello" and d["role"] == "assistant" for k, d in events)
        assert not any(k == "audio" for k, d in events)
        assert any(f.get("type") == "response.cancel" for f in sent_frames)

    asyncio.run(scenario())


def test_ambient_speech_is_left_out_and_few_stopped_sessions_are_kept(work):
    from openprogram.programs.applications.live_control.decider import Answer

    class AmbientDecider:
        name = "ambient"
        supports_images = False

        async def decide(self, questions, *, text="", images=(), state=None):
            return [Answer(q.name, q.kind, probability=0.1 if "coffee" in text else 0.95) for q in questions]

    async def scenario():
        sess_mod._SESSIONS.clear()
        sess = _typed_session(decider=AmbientDecider(), ambient_filter=True)
        await sess.start()
        ignored = await sess.submit_utterance("Want some coffee?")
        assert ignored["accepted"] is False and ignored["reason"] == "not_for_me"
        assert (await sess.submit_utterance("Open Mail"))["action"] == "started"
        await sess.stop("done")
        assert sess.ring.newest() is None

        for i in range(8):
            stopped = _typed_session()
            sess_mod.register_session(stopped)
            await stopped.stop(f"stop_{i}")
        assert len([s for s in sess_mod._SESSIONS.values() if s.state == "stopped"]) <= 5
        sess_mod._SESSIONS.clear()

    asyncio.run(scenario())


def test_annotations_go_when_their_time_is_over(monkeypatch):
    async def scenario():
        monkeypatch.setattr(sess_mod, "ANNOTATION_TTL_S", 0.06)
        sess = _typed_session(mode="dry-run")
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


def _typed_session(**options) -> LiveControlSession:
    session = LiveControlSession(**{"mode": "background", "planner_model": "test/model", "start_capture": False,
                                    "start_input_tap": False, **options})
    session.ring.push(jpeg=_dummy_jpeg(), width=640, height=400, scale=1.0)
    return session


def test_typed_work_is_shown_with_its_answer_and_is_not_written_a_second_time(work):
    async def scenario():
        session = _typed_session()
        await session.start()
        assert await session.submit_utterance("open notes") == {"accepted": True, "action": "started"}
        assert session.busy and session.snapshot()["job"]["status"] == "queued"
        assert session.snapshot()["conversation"] == "chat_1"
        work.jobs[0].result = "Notes is open."
        work.end(work.jobs[0], "done")
        assert await session.work_ended() == "done"
        assert [(entry["role"], entry["text"]) for entry in session.snapshot()["talk"]] == [
            ("user", "open notes"), ("assistant", "Notes is open.")]
        await session.stop()
        assert work.written == [], "its message and its reply are the turn's"

    asyncio.run(scenario())


def test_typed_text_ends_a_pause_and_overheard_speech_does_not(work):
    async def scenario():
        session = _typed_session()
        await session.start()
        session.pause()
        assert await session.submit_utterance("lunch?", spoken=True) == {"accepted": False, "reason": "paused"}
        assert session.state == "paused" and work.jobs == []
        assert (await session.submit_utterance("first"))["action"] == "started"
        # Work on files goes on through a pause, and takes the words.
        session.pause()
        assert (await session.submit_utterance("second"))["action"] == "steered" and session.state == "idle"
        assert work.jobs[0]._words == ["second"]
        # Work on the screen is stopped, and goes on when the pause ends.
        work.jobs[0].operates = True
        session.pause()
        assert work.jobs[0]._stopping
        work.end(work.jobs[0], "stopped")
        session.resume()
        await asyncio.gather(*session._later_tasks)
        assert [job.text for job in work.jobs] == ["first", "Go on."]
        await session.stop()

    asyncio.run(scenario())


def test_the_work_goes_on_in_the_session_that_takes_the_place_of_another(work):
    from openprogram.programs.applications.live_control.service import LiveControlService as service

    async def start(**options):
        return await service.start(mode="background", planner_model="t/m", require_access=False, start_capture=False,
                                   start_input_tap=False, **options)

    async def scenario():
        old = await start()
        await old.submit_utterance("open notes")
        work.jobs[0].operates = True
        await service.stop(old.id, reason=sess_mod.REPLACED)
        new = await start(continues=old.id)
        assert new.busy and not work.jobs[0]._stopping and new.conversation == "chat_1"
        work.jobs[0].result = "Notes is open."
        work.end(work.jobs[0], "done")
        assert await new.work_ended() == "done"
        assert [entry["text"] for entry in new.snapshot()["talk"]] == ["open notes", "Notes is open."]
        await service.stop(new.id)

    asyncio.run(scenario())


def test_guide_mode_gives_nothing_to_the_work(work):
    async def scenario():
        session = _typed_session(mode="dry-run")
        await session.start()
        try:
            await session.submit_utterance("where is the save button?")
        except sess_mod.LiveControlError as refused:
            assert refused.code == "guide_needs_voice" and work.jobs == []
        else:
            raise AssertionError("not refused")
        await session.stop()

    asyncio.run(scenario())


def test_a_step_that_waits_for_another_agent_gets_a_notice():
    session = _typed_session()

    def notice(**data):
        session._notice = None
        session._on_voice_event("command.executed", data)
        return (session.snapshot()["notice"] or {}).get("code")

    assert notice(command="page back", ok=False, error="screen_busy: another agent") == "busy"
    assert notice(command="page back", ok=False, error="target_changed") is None


class _Voice:
    """A voice service that hears nothing. ``connecting`` is awaited by each connection."""

    max_fps = 1.0
    resume_handle = None

    def __init__(self, connecting=None) -> None:
        self.connecting = connecting
        self.told: list[tuple[str, bool]] = []

    async def connect(self, *_):
        if self.connecting is not None:
            await self.connecting()

    async def send_audio(self, *_):
        pass

    async def send_frame(self, *_args, **_options):
        pass

    async def send_text(self, text, *, respond=False):
        self.told.append((text, respond))

    async def send_tool_result(self, _call_id, output, *, respond=True):
        self.told.append((str(output), respond))

    async def events(self):
        await asyncio.Event().wait()
        yield

    async def close(self):
        pass

    async def tells(self, text: str) -> bool:
        """Whether the model is given ``text``, to say it."""
        async with asyncio.timeout(10):
            while not (found := [respond for told, respond in self.told if text in told]):
                await asyncio.sleep(0)
        return found[0]


async def _start(**options):
    from openprogram.programs.applications.live_control.service import LiveControlService

    return await LiveControlService.start(**{
        "mode": "background", "planner_model": "t/m", "require_access": False, "start_capture": False,
        "start_input_tap": False, **options})


async def _switched_off(work):
    """A session with work on the screen, closed for the one that takes its place."""
    old = await _start(private=True)
    await old.submit_utterance("open notes")
    work.jobs[0].operates = True
    await old.stop(sess_mod.REPLACED)
    return old


def test_work_paused_before_its_first_step_goes_on_after_the_pause(work):
    async def scenario():
        session = _typed_session()
        await session.start()
        await session.submit_utterance("open notes")
        session.pause()
        assert not work.jobs[0]._stopping
        work.jobs[0].stop()  # as its first step on the screen does while it is paused
        work.end(work.jobs[0], "stopped")
        session.resume()
        await asyncio.gather(*session._later_tasks)
        assert [job.text for job in work.jobs] == ["open notes", "Go on."]
        await session.stop()

    asyncio.run(scenario())


def test_the_result_of_typed_work_is_spoken_after_a_stop(work):
    async def scenario():
        voice = _Voice()
        session = _typed_session(realtime_backend=voice)
        await session.start()
        await session.submit_utterance("stop")
        await session.submit_utterance("open notes")
        work.jobs[0].result = "Notes is open."
        work.end(work.jobs[0], "done")
        assert await voice.tells("Notes is open.") is True
        await session.stop()

    asyncio.run(scenario())


def test_work_that_ends_while_the_new_voice_connects_is_told_to_it(work):
    async def scenario():
        old = await _switched_off(work)

        async def connecting():
            work.jobs[0].result = "Notes is open."
            work.end(work.jobs[0], "done")
            await asyncio.sleep(0)

        voice = _Voice(connecting)
        new = await _start(continues=old.id, realtime_backend=voice)
        assert new.private, "a switch of the microphone keeps the chat private"
        assert await voice.tells("Notes is open.") is True
        await new.stop()

    asyncio.run(scenario())


def test_a_voice_that_does_not_connect_leaves_the_work_to_the_next_session(work):
    async def scenario():
        old = await _switched_off(work)

        async def connecting():
            raise RuntimeError("no network")

        with pytest.raises(RuntimeError, match="no network"):
            await _start(continues=old.id, realtime_backend=_Voice(connecting))
        assert not work.jobs[0]._stopping
        new = await _start(continues=old.id)
        assert new.busy
        await new.stop()

    asyncio.run(scenario())


def test_a_result_that_a_lost_voice_did_not_tell_is_shown_and_told_by_the_next(work):
    async def scenario():
        voice = _Voice()
        session = _typed_session(realtime_backend=voice)
        await session.start()
        await session.submit_utterance("open notes")
        lost = session._realtime
        lost._reconnecting = True
        lost._connected_event.clear()
        work.jobs[0].result = "Notes is open."
        work.end(work.jobs[0], "done")
        await session.work_ended()
        assert "Notes is open." not in str(voice.told)
        await lost._cleanup_after_failure("no network")
        assert session.snapshot()["talk"][-1]["text"] == "Notes is open."
        await session.reconnect()
        assert await voice.tells("Notes is open.") is True
        await session.stop()

    asyncio.run(scenario())


def test_speech_holds_the_work_until_it_is_known_what_it_was(work):
    async def scenario():
        session = _typed_session()
        await session.start()
        await session.submit_utterance("open notes")
        job = work.jobs[0]
        session._on_voice_event("realtime.barge_in", {"item_id": "u1"})
        assert not job._go.is_set()
        session._on_voice_event("realtime.dealt_with", {})
        assert job._go.is_set() and not job._turned
        session._on_voice_event("realtime.barge_in", {"item_id": "u2"})
        await session.submit_utterance("in the other window")
        assert job._go.is_set() and job._turned and job._words == ["in the other window"]
        # Said before the newer speech: the work stops, and a request on its way does not.
        async with session._order:
            newer = asyncio.create_task(session.submit_utterance("open mail"))
            while not session._giving:
                await asyncio.sleep(0)
            session._on_voice_event("realtime.late_stop", {"item_id": "u2"})
            assert job._stopping
        assert (await newer)["action"] == "started"
        await session.stop()

    asyncio.run(scenario())


def test_silence_drops_only_what_was_neither_answered_nor_done():
    settled = []
    talk = Talk(lambda entries: settled.append([(entry["role"], entry["text"]) for entry in entries]))
    talk.line("user", "did you feed the cat")
    talk.left_unanswered()
    talk.line("user", "scroll down")
    talk.step("scroll down", ok=True)
    talk.left_unanswered()
    talk.line("user", "where is save")
    talk.line("assistant", "Here.")
    talk.left_unanswered()
    talk.settle(final=True)
    assert settled == [[("user", "scroll down"), ("step", "scroll down")], [("user", "where is save"), ("assistant", "Here.")]]


def test_what_is_said_in_a_private_chat_stays_private(monkeypatch):
    from openprogram.programs.applications.live_control import history

    asked = {}
    monkeypatch.setattr(history, "ensure_conversation", lambda *_args, **options: asked.update(options) or "chat_1")

    async def scenario():
        session = await _start(draft_id="local_1", private=True)
        await session.submit_utterance("open notes")
        assert asked == {"draft_id": "local_1", "project_id": "", "private": True}
        await session.stop()

    asyncio.run(scenario())


def test_late_stop_cannot_cancel_tasks_started_by_newer_speech(work):
    async def scenario():
        session = _typed_session()
        await session.start()
        await session.submit_utterance("open notes")
        session._on_voice_event("realtime.barge_in", {"item_id": "u1"})
        session._on_voice_event("realtime.barge_in", {"item_id": "u2"})
        session._on_voice_event("realtime.transcript", {"item_id": "u2", "role": "user", "text": "Read the report"})
        result = await session._manage_tasks(
            {"action": "start", "tasks": [{"label": "report", "prompt": "Read the report"}]}, lambda: False)
        assert result["ok"]
        session._on_voice_event("realtime.dealt_with", {})
        old, new = work.jobs
        session._on_voice_event("realtime.late_stop", {"item_id": "u1"})
        assert old._stopping and not new._stopping and new._go.is_set()
        await session.stop()

    asyncio.run(scenario())


def test_late_stop_drops_a_correction_queued_before_the_stop(work):
    async def scenario():
        session = _typed_session()
        await session.start()
        await session.submit_utterance("open notes")
        async with session._order:
            earlier = asyncio.create_task(session.submit_utterance("change the title"))
            while not session._giving:
                await asyncio.sleep(0)
            session._on_voice_event("realtime.barge_in", {"item_id": "stop"})
            session._on_voice_event("realtime.barge_in", {"item_id": "next"})
            session._on_voice_event("realtime.late_stop", {"item_id": "stop"})
        assert (await earlier)["action"] == "stopped"
        assert len(work.jobs) == 1 and work.jobs[0]._stopping
        await session.stop()

    asyncio.run(scenario())


def test_stop_clears_frames_before_join_and_discards_a_capture_already_in_progress(monkeypatch):
    from openprogram.programs.applications.live_control import macos_capture

    def interrupt_during_comparison(*_args):
        session.killswitch.trip("double_escape")
        assert session.ring.newest() is None
        return 1.0, (0, 0, 64, 40)

    monkeypatch.setattr(macos_capture, "diff_box", interrupt_during_comparison)
    session = LiveControlSession(
        mode="dry-run", planner_model="t/m", capture_fn=lambda: (b"next", 64, 40, 1, (0, 0), 1.0),
        start_capture=False, start_input_tap=False)
    first = session.ring.push(jpeg=b"before", width=64, height=40)
    try:
        assert session.capture.step_once() is None
        assert session.ring.newest() is None and session.ring.seq == first.seq
    finally:
        asyncio.run(session.stop())
