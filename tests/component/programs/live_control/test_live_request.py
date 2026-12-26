"""A spoken request on its whole way: to an Agent turn in the chat and back to the voice."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from openprogram.programs.applications.live_control import history, jobs, session as sessions
from openprogram.programs.applications.live_control.realtime import LiveEvent
from openprogram.programs.applications.live_control.service import LiveControlService
from tests.support.transcript.live_server import live_chat

DRAFT = "local_draft"
WORDS = "写一条买牛奶的笔记"


class Voice:
    """The voice service in memory: ``hears`` is what it makes of the user, ``told`` what it is given."""

    max_fps = 1.0
    resume_handle = None

    def __init__(self) -> None:
        self.hears: asyncio.Queue[LiveEvent] = asyncio.Queue()
        self.told: list[tuple] = []

    async def connect(self, *_):
        pass

    async def send_audio(self, *_):
        pass

    async def send_frame(self, *_args, **_options):
        pass

    async def send_text(self, text, *, respond=False):
        self.told.append(("text", text, respond))

    async def send_tool_result(self, call_id, output, *, respond=True):
        self.told.append((call_id, output, respond))

    async def events(self):
        while True:
            yield await self.hears.get()

    async def close(self):
        pass

    def say(self, *events: LiveEvent) -> None:
        for event in events:
            self.hears.put_nowait(event)


def _turns(chat, monkeypatch) -> list[SimpleNamespace]:
    """Turns that store their messages as real ones do; the test plays the Agent."""
    turns: list[SimpleNamespace] = []

    def start(job, text, note, pictures, model, *, msg_id, source, on_event, on_done):
        def use(**args):
            on_event({"data": {"type": "stream_event", "event": {
                "type": "tool_use", "tool": "computer_use", "input": json.dumps(args)}}})

        def end(answer):
            chat.sessions.append_after_head(job.conversation, {"id": f"{msg_id}_reply", "role": "assistant", "content": answer})
            on_done(SimpleNamespace(last_round_text=answer, final_text=answer, failed=False, error=None))

        chat.sessions.append_after_head(job.conversation, {"id": msg_id, "role": "user", "content": text, "source": source})
        turns.append(SimpleNamespace(text=text, note=note, use=use, end=end, source=source,
                                     says=lambda words: on_event({"data": {"type": "stream_event", "event": {
                                         "type": "text", "text": words}}})))
        return f"exec_{len(turns)}"

    monkeypatch.setattr(jobs, "_model", lambda conversation, tried=(): "" if tried else "provider/model")
    monkeypatch.setattr(jobs, "_start_turn", start)
    monkeypatch.setattr(jobs, "_hold_steps", lambda *_args: None)
    monkeypatch.setattr(jobs, "_state", lambda _execution_id: "completed")
    return turns


async def _until(found, seconds: float = 15.0):
    async with asyncio.timeout(seconds):
        while not found():
            await asyncio.sleep(0)


def test_what_the_user_says_is_done_and_answered_in_the_chat(tmp_path, monkeypatch):
    async def scenario(chat):
        turns, voice = _turns(chat, monkeypatch), Voice()
        live = await LiveControlService.start(
            mode="background", planner_model="provider/model", draft_id=DRAFT, realtime_backend=voice, require_access=False,
            capture_fn=lambda: (b"\xff\xd8screen\xff\xd9", 32, 20, 1, (0.0, 0.0), 1.0), start_capture=False, start_input_tap=False)
        try:
            voice.say(LiveEvent("barge_in", item_id="u1"), LiveEvent("speech_stopped", item_id="u1"),
                      LiveEvent("transcript", role="user", text=WORDS, item_id="u1"),
                      LiveEvent("tool_call", call_id="call_1", name="background_agent", arguments={"prompt": "Write a note: buy milk"}))
            await _until(lambda: turns)
            assert turns[0].text == WORDS, "the user's own words, not what the voice model made of them"
            assert "<input>Write a note: buy milk</input>" in turns[0].note
            assert live.busy and live.snapshot()["conversation"] == DRAFT

            turns[0].says("我打开备忘录。")
            turns[0].use(type="window", app="Notes", action="click", args={"text": "New"})
            await _until(lambda: any("我打开备忘录。" in str(one[1]) for one in voice.told))
            assert live.snapshot()["job"]["doing"] == 'click "New"'
            assert not any(one[0] == "call_1" for one in voice.told), "answered when the work has ended"
            turns[0].end("笔记里现在写着买牛奶。")
            await _until(lambda: any(one[0] == "call_1" for one in voice.told))
            _, output, respond = next(one for one in voice.told if one[0] == "call_1")
            assert (output["status"], output["result"], respond) == ("done", "笔记里现在写着买牛奶。", True)
            assert not live.busy and live.snapshot()["job"]["status"] == "done"

            voice.say(LiveEvent("transcript", role="assistant", text="写好了。", item_id="a1"), LiveEvent("answered"),
                      LiveEvent("transcript", role="user", text="谢谢", item_id="u2"),
                      LiveEvent("transcript", role="assistant", text="不客气。", item_id="a2"), LiveEvent("answered"))
            await _until(lambda: live.snapshot()["talk"][-1]["text"] == "不客气。")
        finally:
            await LiveControlService.stop(live.id)
            sessions._SESSIONS.clear()
        await asyncio.to_thread(history.flush, 10)

        rows = chat.sessions.get_messages(DRAFT)
        assert [(row["role"], row["content"]) for row in rows] == [
            ("user", WORDS), ("assistant", "笔记里现在写着买牛奶。"), ("user", "谢谢"), ("assistant", "不客气。")]
        assert {row["live_control"]["session"] for row in rows} == {live.id}
        assert chat.sessions.get_session_meta(DRAFT)["title"] == WORDS

    with live_chat(tmp_path) as chat:
        asyncio.run(scenario(chat))


def test_the_agent_is_told_what_was_said_last_and_not_the_whole_conversation(tmp_path):
    from openprogram.programs.applications.live_control import recall

    with live_chat(tmp_path) as chat:
        history.ensure_conversation("", "weekly report", draft_id=DRAFT)
        assert recall.recent_talk("local_nobody") == ""
        for at in range(60):
            chat.sessions.append_after_head(DRAFT, {"id": f"u{at}", "role": "user", "content": f"request {at} " + "word " * 400})
        said = recall.recent_talk(DRAFT)
        assert "request 59" in said and "request 0 " not in said and len(said) < 8000
