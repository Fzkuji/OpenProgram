"""A spoken request on its whole way: to an Agent turn in the chat and back to the voice."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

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

    async def connect(self, prompt, tools):
        self.tools = {t["name"] for t in tools}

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
            capture_fn=lambda: (b"\xff\xd8\xff\xe0screen\xff\xd9", 32, 20, 1, (0.0, 0.0), 1.0), start_capture=False, start_input_tap=False)
        try:
            voice.say(LiveEvent("barge_in", item_id="u1"), LiveEvent("speech_stopped", item_id="u1"),
                      LiveEvent("transcript", role="user", text=WORDS, item_id="u1"),
                      LiveEvent("tool_call", call_id="call_1", name="run_task", arguments={"prompt": "Write a note: buy milk"}))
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


def test_independent_spoken_tasks_keep_their_identity(tmp_path, monkeypatch):
    async def scenario(chat):
        turns, voice = _turns(chat, monkeypatch), Voice()
        cancelled = []
        monkeypatch.setattr(jobs, "_cancel", lambda job: cancelled.append(job.text))
        live = await LiveControlService.start(
            mode="background", planner_model="provider/model", draft_id=DRAFT, realtime_backend=voice,
            require_access=False, start_capture=False, start_input_tap=False)

        async def control(call_id, action, **args):
            voice.say(LiveEvent("tool_call", call_id=call_id, name="manage_tasks", arguments={"action": action, **args}))
            await _until(lambda: any(k == call_id for k, _, _ in voice.told), 3)
            return next(output for k, output, _ in voice.told if k == call_id)

        try:
            voice.say(LiveEvent("transcript", role="user", text="整理报告，同时查日历", item_id="u1"))
            opened = await control("start", "start", tasks=[
                {"label": "报告", "prompt": "整理报告"}, {"label": "日历", "prompt": "查日历", "app": "Calendar"}])
            assert opened.get("ok"), opened
            await _until(lambda: len(turns) == 2, 3)
            assert sorted(t.text for t in turns) == ["整理报告", "查日历"]
            ids = {t["label"]: t["id"] for t in opened["tasks"]}
            assert len(set(ids.values())) == 2
            assert (await control("pause", "pause", task=ids["报告"]))["ok"]
            states = {t["id"]: t["status"] for t in (await control("list", "list"))["tasks"]}
            assert states[ids["报告"]] == "paused" and states[ids["日历"]] == "running"
            assert (await control("resume", "resume", task="报告"))["ok"]
            assert (await control("cancel", "cancel", task=ids["日历"]))["ok"]
            await _until(lambda: cancelled, 3)
            assert cancelled == ["查日历"] and live.busy
            next(t for t in turns if t.text == "整理报告").end("整理完毕")
            await _until(lambda: any("整理完毕" in str(result) and "报告" in str(result)
                                     for _, result, _ in voice.told), 3)
            assert not live.busy
            assert live.snapshot()["tasks"] == []
        finally:
            live.halt()
            await LiveControlService.stop(live.id)
            sessions._SESSIONS.clear()
        await asyncio.to_thread(history.flush, 3)

    with live_chat(tmp_path) as chat:
        asyncio.run(scenario(chat))


def test_parallel_turns_reach_tools_together_and_pause_only_one(tmp_path, monkeypatch):
    """Real execution store, turn admission, action gate and conversation. Only the model and tools are scripted."""
    from tests.component.providers.scripted_provider import ScriptedText, ScriptedToolCall

    async def scenario(chat):
        monkeypatch.setattr(jobs, "_model", lambda _sid, tried=(): "" if tried else "provider/model")
        from openprogram.programs.tools.computer_use.computer_use.context import operator

        operators = {}
        for tool in ("lookup", "build"):
            chat.tools.during[tool] = lambda name=tool: operators.update({name: operator(chat.session_id)})
        chat.tools.extra.append(chat.tools.tool("verify"))
        chat.tools.held.update({"lookup", "build"})
        chat.model.by_prompt.update({
            "查找笔记": (ScriptedToolCall("lookup", {}, "one"),),
            "编写报告": (ScriptedToolCall("build", {}, "two"),),
            "lookup:ok": (ScriptedToolCall("verify", {}, "three"),),
            "build:ok": (ScriptedText("Report ready"),),
            "verify:ok": (ScriptedText("Notes ready"),),
        })
        live = await LiveControlService.start(
            mode="background", planner_model="provider/model", conversation=chat.session_id,
            require_access=False, start_capture=False, start_input_tap=False)
        try:
            response = await live.submit_utterance("并行任务：查找笔记 | 编写报告")
            assert response["accepted"] and len(response["tasks"]) == 2
            await _until(lambda: all(chat.tools.started[t].is_set() for t in ("lookup", "build")) or not live.busy, 6)
            assert all(chat.tools.started[t].is_set() for t in ("lookup", "build")), live.snapshot()["talk"]
            await _until(lambda: len(operators) == 2, 2)
            assert set(operators.values()) == {f"{chat.session_id}\n{job.execution_id}" for job in live._tasks()}
            assert len(set(operators.values())) == 2
            assert (await live.submit_utterance("暂停任务查找笔记"))["accepted"]
            for name in ("lookup", "build"):
                chat.tools.release[name].set()
            await _until(lambda: any("Report ready" in row["text"] for row in live.snapshot()["talk"]), 5)
            assert not chat.tools.started["verify"].is_set()
            assert (await live.submit_utterance("继续任务查找笔记"))["accepted"]
            await _until(lambda: any("Notes ready" in row["text"] for row in live.snapshot()["talk"]), 5)
            assert chat.tools.started["verify"].is_set()
        finally:
            for name in ("lookup", "build"):
                chat.tools.release[name].set()
            live.halt()
            await _until(lambda: not live.snapshot()["tasks"], 3)
            await LiveControlService.stop(live.id)
            sessions._SESSIONS.clear()
            await asyncio.to_thread(history.flush, 3)

    with live_chat(tmp_path) as chat:
        asyncio.run(scenario(chat))


def test_direct_file_tool_uses_the_conversation_permission_and_no_planner(tmp_path, monkeypatch):
    from openprogram.runtime.conversation.session_settings import session_config

    async def scenario(chat):
        voice = Voice()
        live = await LiveControlService.start(
            mode="background", planner_model="provider/model", conversation=chat.session_id, realtime_backend=voice,
            require_access=False, start_capture=False, start_input_tap=False)
        path = tmp_path / "sample.txt"
        path.write_text("confirmed local contents")

        async def use(key, **args):
            voice.say(LiveEvent("tool_call", call_id=key, name="use_tool", arguments=args))
            await _until(lambda: any(k == key for k, _, _ in voice.told), 4)
            return next(row for k, row, _ in voice.told if k == key)

        try:
            voice.say(LiveEvent("transcript", role="user", text="读一下 sample.txt", item_id="u1"))
            options = await use("search", query="查找当前目录里的文本文件")
            assert options["fallback"] and {"glob", "read"} <= set(options["available_names"])
            assert {"glob", "read"} <= {row["name"] for row in options["tools"]}
            assert live.job is None, "discovery must not execute a tool or spin up work"
            found = await use("lookup", query="read")
            assert found["ok"] and found["tools"][0]["name"] == "read" and not found["fallback"]
            params = json.dumps({"file_path": str(path)})
            result = await use("file", name="read", arguments=params)
            assert result["status"] == "tool" and "confirmed local contents" in result["result"], result
            assert not live.busy and live.job.execution_id == ""
            original = session_config.conversation_permission

            def refused(*args, **kwargs):
                permission = original(*args, **kwargs)
                permission["permission_rules"].deny.append("read")
                return permission

            monkeypatch.setattr(session_config, "conversation_permission", refused)
            denied = await use("denied", name="read", arguments=params)
            assert denied["status"] == "failed" and "confirmed local contents" not in str(denied), denied
            assert (await use("invalid", name="read", arguments="[]"))["ok"] is False
            assert "confirmed local contents" not in str(live.snapshot()["talk"])
        finally:
            live.halt()
            await LiveControlService.stop(live.id)
            sessions._SESSIONS.clear()
            await asyncio.to_thread(history.flush, 3)

    with live_chat(tmp_path) as chat:
        asyncio.run(scenario(chat))


def test_correction_and_cancel_are_scoped_to_real_parallel_turns(tmp_path, monkeypatch):
    from tests.component.providers.scripted_provider import ScriptedText, ScriptedToolCall

    async def scenario(chat):
        monkeypatch.setattr(jobs, "_model", lambda _sid, tried=(): "" if tried else "provider/model")
        chat.tools.held.update({"lookup", "build"})
        chat.model.by_prompt.update({
            "校对报告": (ScriptedToolCall("lookup", {}, "work1"),),
            "核对发票": (ScriptedToolCall("build", {}, "work2"),),
            "只看附录": (ScriptedText("Appendix checked"),),
        })
        live = await LiveControlService.start(
            mode="background", planner_model="provider/model", conversation=chat.session_id,
            require_access=False, start_capture=False, start_input_tap=False)
        try:
            opened = await live.submit_utterance("并行任务：校对报告 | 核对发票")
            assert opened["accepted"]
            await _until(lambda: all(chat.tools.started[t].is_set() for t in ("lookup", "build")), 5)
            assert (await live.submit_utterance("只看附录"))["reason"] == "ambiguous_task"
            assert (await live.submit_utterance("修改任务校对报告，只看附录"))["accepted"]
            assert (await live.submit_utterance("取消任务核对发票"))["accepted"]
            await _until(lambda: len(live.snapshot()["tasks"]) == 1, 3)
            assert live.snapshot()["tasks"][0]["label"] == "校对报告"
            chat.tools.release["lookup"].set()
            await _until(lambda: not live.busy, 5)
            await asyncio.to_thread(history.flush, 2)
            rows = chat.sessions.get_branch(chat.session_id)
            contents = [r.get("content") for r in rows]
            assert contents.count("Appendix checked") == 1, contents
            assert contents.count("校对报告") == 1 and contents.count("核对发票") == 1, contents
        finally:
            for name in ("lookup", "build"):
                chat.tools.release[name].set()
            live.halt()
            await LiveControlService.stop(live.id)
            sessions._SESSIONS.clear()
            await asyncio.to_thread(history.flush, 2)

    with live_chat(tmp_path) as chat:
        asyncio.run(scenario(chat))


@pytest.mark.parametrize("words", ["你现在给我再去，把他弄到前台。", "是的，是的。", None])
def test_show_app_dispatches_the_model_call_without_matching_speech(tmp_path, monkeypatch, words):
    """Status, speech and a named tool call are independent events, even if ASR is late."""
    from openprogram.programs.applications.live_control import computer_status, host
    from openprogram.programs.applications.live_control.executor import ExecResult

    monkeypatch.setattr(host, "system", lambda: "darwin")
    checks, commands = [], []

    def status(_executor, app):
        checks.append(app)
        return {"running": True, "pid": 42, "active": False, "current_desktop_window": True}

    async def execute(cmd, _frame):
        commands.append(cmd)
        return ExecResult(ok=True, via="ax+pid", observed={
            "pid": 42, "app": "Steam", "active": True, "visible": True, "current_desktop_window": True})

    monkeypatch.setattr(computer_status, "_app", status)

    async def scenario(chat):
        voice, turns = Voice(), _turns(chat, monkeypatch)
        live = await LiveControlService.start(
            mode="drive", drive_consent=True, planner_model="provider/model", conversation=chat.session_id,
            realtime_backend=voice, require_access=False, start_capture=False, start_input_tap=False)
        monkeypatch.setattr(live.executor, "execute", execute)
        try:
            if words:
                voice.say(LiveEvent("barge_in", item_id="one"), LiveEvent("speech_stopped"),
                          LiveEvent("transcript", role="user", text="Steam 怎么样？", item_id="one"),
                          LiveEvent("tool_call", name="computer_status", arguments={"apps": ["Steam"]}, call_id="state"))
                await _until(lambda: any(k == "state" for k, *_ in voice.told), 2)
                assert checks == ["Steam"] and not commands
                voice.say(LiveEvent("transcript", role="assistant", text="你要我把哪个应用切到前台？如果是 Steam，我可以再试一次；如果不是，请告诉我应用的名字。"),
                          LiveEvent("answered"), LiveEvent("barge_in", item_id="two"), LiveEvent("speech_stopped"),
                          LiveEvent("transcript", role="user", text=words, item_id="two"))
            call = LiveEvent("tool_call", name="show_app", arguments={"app": "Steam"}, call_id="focus")
            voice.say(call, call)
            await _until(lambda: any(k == "focus" for k, *_ in voice.told), 2)
            assert [cmd.raw for cmd in commands] == ['show "Steam"']
            assert commands[0].args == {"app": "Steam", "foreground": True}
            assert checks == (["Steam"] if words else []) and not turns
            assert "show_app" in voice.tools and live.executor.mode == "drive"
            result = next(r for k, r, _ in voice.told if k == "focus")
            assert result["ok"] and result["active"] and result["visible"]
            voice.say(LiveEvent("transcript", role="assistant", text="Steam 已在前台。"), LiveEvent("answered"))
            await _until(lambda: live.snapshot()["talk"][-1]["text"] == "Steam 已在前台。", 2)
        finally:
            await LiveControlService.stop(live.id)
            sessions._SESSIONS.clear()
            await asyncio.to_thread(history.flush, 5)

    with live_chat(tmp_path) as chat:
        asyncio.run(scenario(chat))
        if words:
            loaded = next(frame["data"] for frame in chat.read() if frame["type"] == "session_loaded")
            steps = [block for turn in loaded["turns"] for row in turn["rows"] for block in row.get("blocks", [])
                     if block.get("tool") == "live_control"]
            assert [step["result"] for step in steps] == [
                "running in background, window on current desktop", "visible in foreground"]


def test_show_app_works_in_background_mode_without_changing_mode(tmp_path, monkeypatch):
    """Background mode keeps normal actions in place, while explicit show_app brings an app to front."""
    from openprogram.programs.applications.live_control import host
    from openprogram.programs.applications.live_control.executor import ExecResult

    monkeypatch.setattr(host, "system", lambda: "darwin")
    commands = []

    async def execute(cmd, _frame):
        commands.append(cmd)
        return ExecResult(ok=True, via="ax+pid", observed={
            "pid": 42, "app": "Google Chrome", "active": bool(cmd.args.get("foreground")),
            "visible": bool(cmd.args.get("foreground")), "current_desktop_window": True})

    async def scenario(chat):
        voice = Voice()
        live = await LiveControlService.start(
            mode="background", planner_model="provider/model", conversation=chat.session_id,
            realtime_backend=voice, require_access=False, start_capture=False, start_input_tap=False)
        monkeypatch.setattr(live.executor, "execute", execute)
        try:
            assert "show_app" in voice.tools and live.executor.mode == "background"
            voice.say(LiveEvent("tool_call", name="show_app", arguments={"app": "Google Chrome"}, call_id="show-bg"))
            await _until(lambda: any(k == "show-bg" for k, *_ in voice.told), 2)
            result = next(r for k, r, _ in voice.told if k == "show-bg")
            assert result["ok"] and result["active"] and result["visible"]
            assert [cmd.raw for cmd in commands] == ['show "Google Chrome"']
            assert commands[0].args == {"app": "Google Chrome", "foreground": True}
            assert live.executor.mode == "background"
        finally:
            await LiveControlService.stop(live.id)
            sessions._SESSIONS.clear()
            await asyncio.to_thread(history.flush, 5)

    with live_chat(tmp_path) as chat:
        asyncio.run(scenario(chat))


def test_voice_screen_action_delivers_post_input_pixels_before_answer(tmp_path, monkeypatch):
    from openprogram.programs.applications.live_control import host
    from openprogram.programs.applications.live_control.executor import ExecResult

    monkeypatch.setattr(host, "system", lambda: "darwin")
    seen, sent = [], []

    async def scenario(chat):
        voice, turns = Voice(), _turns(chat, monkeypatch)

        async def frame(frame, **_options):
            seen.append(frame.seq)

        voice.send_frame = frame
        live = await LiveControlService.start(
            mode="background", planner_model="provider/model", conversation=chat.session_id, realtime_backend=voice,
            require_access=False, start_capture=False, start_input_tap=False)

        def capture():
            return live.ring.push(jpeg=b"after", width=800, height=480)

        async def execute(cmd, frame):
            sent.append((cmd.raw, frame.seq))
            return ExecResult(ok=True, via="test")

        monkeypatch.setattr(live.executor, "execute", execute)
        monkeypatch.setattr(live._realtime, "_look", capture)
        monkeypatch.setattr(live.elements, "aget_prompt_elements", _empty_elements)
        recorded = []
        monkeypatch.setattr(live.talk, "on_settled", recorded.extend)
        live.ring.push(jpeg=b"before", width=800, height=480)
        try:
            voice.say(LiveEvent("barge_in", item_id="one"), LiveEvent("speech_stopped"),
                      LiveEvent("transcript", role="user", text="直接右键点这个图标", item_id="one"))
            for index, line in enumerate(("click 180 220 right", "double 65 33", "drag 1 2 25 32"), 1):
                event = LiveEvent("tool_call", call_id=f"step{index}", name="quick_step", arguments={"line": line})
                voice.say(event, event)
                await _until(lambda: any(k == event.call_id for k, *_ in voice.told), 2)
                out = next(o for k, o, _ in voice.told if k == event.call_id)
                assert out.get("ok") and out.get("view_sent"), out
                assert len(sent) == index and sent[-1][0] == line
                assert seen and seen[-1] > sent[-1][1]
                if index > 1:
                    assert out["effect"] == "unchanged"
            live.talk.settle(final=True)
            steps = [entry for entry in recorded if entry["role"] == "step"]
            assert [step.get("jpeg") for step in steps] == [b"after"] * 3
            assert "unchanged" in steps[-1]["result"]
            assert not turns and "app_action" in voice.tools
        finally:
            await LiveControlService.stop(live.id)
            sessions._SESSIONS.clear()
            await asyncio.to_thread(history.flush, 5)

    async def _empty_elements(_frame):
        return ""

    with live_chat(tmp_path) as chat:
        asyncio.run(scenario(chat))


def test_voice_takes_over_only_its_target_app(tmp_path, monkeypatch):
    from openprogram.programs.applications.live_control import host
    from openprogram.programs.applications.live_control.executor import ExecResult
    from openprogram.programs.applications.live_control.programs import Program

    monkeypatch.setattr(host, "system", lambda: "darwin")
    manager = jobs.JobManager()
    monkeypatch.setattr(jobs, "manager", lambda: manager)
    steam = Program(8, "Steam", "pid:8", ("com.valvesoftware.steam",))

    async def scenario(chat):
        voice = Voice()
        live = await LiveControlService.start(
            mode="drive", drive_consent=True, planner_model="provider/model", conversation=chat.session_id,
            realtime_backend=voice, require_access=False, start_capture=False, start_input_tap=False)
        foreground, other = [jobs.Job(name, live.id, chat.session_id, name, apps=frozenset({name}), _live=live)
                             for name in ("steam", "mail")]
        manager._jobs.update({j.id: j for j in (foreground, other)})
        monkeypatch.setattr(live.executor, "_program_for", lambda *_: steam)
        monkeypatch.setattr(live.programs, "allowed", lambda _: True)
        monkeypatch.setattr(live.executor, "_exec_open", lambda *_: ExecResult(ok=True, via="test", observed={
            "app": "Steam", "active": True, "visible": True, "current_desktop_window": True}))
        try:
            for call in ("direct", "already-paused"):
                if call == "already-paused":
                    foreground.set_paused(True)
                voice.say(LiveEvent("tool_call", name="show_app", arguments={"app": "Steam"}, call_id=call))
                await _until(lambda: any(k == call for k, *_ in voice.told), 2)
                out = next(o for k, o, _ in voice.told if k == call)
                assert out.get("ok"), out
                assert foreground.paused and not other.paused
                assert out.get("paused_tasks", []) == (["steam"] if call == "direct" else [])
                foreground.set_paused(False)
                assert "not sent" in (foreground._may_step() or "").lower()
                assert foreground._may_step() is None
        finally:
            manager._jobs.clear()
            await LiveControlService.stop(live.id)
            sessions._SESSIONS.clear()
            await asyncio.to_thread(history.flush, 5)

    with live_chat(tmp_path) as chat:
        asyncio.run(scenario(chat))


def test_spoken_restart_waits_for_exit_and_a_new_instance(tmp_path, monkeypatch):
    """A delayed exit, a stale lookup and a slow launch must not become twelve separate inputs."""
    from contextlib import nullcontext
    from unittest.mock import Mock

    from openprogram.programs.applications.live_control import host, mac_apps
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import computer, frameworks

    elapsed, launches = [0.0], []
    bundle = "org.test.player"
    old, new, comp = Mock(), Mock(), Mock()
    for pid, app in [(11, old), (22, new)]:
        app.localizedName.return_value = "Player"
        app.bundleIdentifier.return_value = bundle
        app.processIdentifier.return_value = pid
        app.isTerminated.return_value = False
    old.terminate.return_value = True
    new.isFinishedLaunching.side_effect = lambda: elapsed[0] >= 28
    comp._running_match.return_value = old
    comp._running_matches.side_effect = lambda _: [old, new] if launches else [old]
    comp._installed_match.return_value = {"bundle_id": bundle, "path": "/Applications/Player.app", "display_name": "Player"}
    monkeypatch.setattr(host, "system", lambda: "darwin")
    monkeypatch.setattr(computer, "backend", lambda: comp)
    monkeypatch.setattr(frameworks, "_screen_locked", lambda: False)
    monkeypatch.setattr(mac_apps.locks, "held", lambda *_a, **_k: nullcontext())
    monkeypatch.setattr(mac_apps, "time", SimpleNamespace(
        monotonic=lambda: elapsed[0], sleep=lambda dt: elapsed.__setitem__(0, elapsed[0] + dt)))
    monkeypatch.setattr(mac_apps, "process_alive", lambda pid: elapsed[0] < 26 if pid == 11 else pid == 22 and bool(launches))

    def launch(path, bundle_id, *, background):
        assert elapsed[0] >= 26 and background and bundle_id == bundle
        launches.append(path)

    monkeypatch.setattr(mac_apps, "_launch", launch, raising=False)

    async def scenario(chat):
        voice, turns = Voice(), _turns(chat, monkeypatch)
        live = await LiveControlService.start(
            mode="background", planner_model="provider/model", conversation=chat.session_id, realtime_backend=voice,
            require_access=False, start_capture=False, start_input_tap=False)
        monkeypatch.setattr(live.executor.programs, "allowed", lambda _: True)
        try:
            call = LiveEvent("tool_call", name="app_action", arguments={"app": "Player", "action": "restart"},
                             call_id="restart")
            voice.say(LiveEvent("barge_in", item_id="one"), LiveEvent("speech_stopped"),
                      LiveEvent("transcript", role="user", text="好像没有用，你把播放程序重启一下吧", item_id="one"),
                      call, call)
            await _until(lambda: any(k == "restart" for k, *_ in voice.told), 3)
            result = next(o for k, o, _ in voice.told if k == "restart")
            assert result["ok"], result
            assert result["verified"] and result["ui_ready"] == "unknown"
            assert (result["previous_pid"], result["pid"]) == (11, 22)
            assert len(launches) == 1 and launches[0] == "/Applications/Player.app" and elapsed[0] >= 28
            old.terminate.assert_called_once_with()
            old.forceTerminate.assert_not_called()
            new.terminate.assert_not_called()
            assert not turns
        finally:
            await LiveControlService.stop(live.id)
            sessions._SESSIONS.clear()
            await asyncio.to_thread(history.flush, 5)

    with live_chat(tmp_path) as chat:
        asyncio.run(scenario(chat))


def test_spoken_target_uses_local_label_then_independent_vision_and_discards_late_input(tmp_path, monkeypatch):
    from openprogram.models.providers.catalog import models
    from openprogram.models.providers.streaming import stream
    from openprogram.programs.applications.live_control import pointing
    from openprogram.programs.applications.live_control.executor import ExecResult
    from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import ocr
    from openprogram.state import settings

    async def scenario(chat):
        voice = Voice()
        seen, sent, calls = [], [], []
        interrupted, release = asyncio.Event(), asyncio.Event()
        original = settings.setting_value
        monkeypatch.setattr(settings, "setting_value", lambda key, *a, **kw:
                            "images/locator" if key == "live_control.vision_model" else original(key, *a, **kw))
        image_model = SimpleNamespace(input=["image", "text"], id="locator", provider="images")
        old_find = models.find_model_ref
        monkeypatch.setattr(models, "find_model_ref", lambda ref, *a, **kw:
                            image_model if ref == "images/locator" else old_find(ref, *a, **kw))

        async def complete(model, context, options):
            assert model is image_model
            assert len(context.messages) == 1 and not context.tools
            blocks = context.messages[0].content
            assert [b.type for b in blocks] == ["text", "image"] and "private-chat-history" not in blocks[0].text
            calls.append(blocks[0].text)
            if len(calls) > 1:
                interrupted.set()
                await release.wait()
            data = {"points": [[130, 160], [500, 160]] if len(calls) == 1 else [[20, 30]]}
            return SimpleNamespace(stop_reason="stop", content=[SimpleNamespace(type="text", text=json.dumps(data))])

        async def recording(frame, **_):
            seen.append(frame.seq)

        async def no_elements(*a, **kw):
            return ""

        monkeypatch.setattr(stream, "complete_simple", complete)
        monkeypatch.setattr(pointing, "_read", lambda _: [ocr.TextBox("Install.dmg", 60, 50, 100, 20)])
        voice.send_frame = recording
        live = await LiveControlService.start(
            mode="background", planner_model="chat/base", conversation=chat.session_id, realtime_backend=voice,
            require_access=False, start_capture=False, start_input_tap=False)
        active = live._realtime

        async def execute(cmd, frame):
            sent.append((cmd.verb, cmd.args))
            return ExecResult(ok=True, via="test")

        def capture():
            return live.ring.push(jpeg=b"installer", width=800, height=480)

        monkeypatch.setattr(live.executor, "execute", execute)
        monkeypatch.setattr(active, "_look", capture)
        monkeypatch.setattr(live.elements, "aget_prompt_elements", no_elements)

        def action(name, **args):
            voice.say(LiveEvent("tool_call", call_id=name, name="quick_step", arguments=args))

        async def result(name):
            await _until(lambda: any(k == name for k, *_ in voice.told), 2)
            return next(o for k, o, _ in voice.told if k == name)

        try:
            capture()
            voice.say(LiveEvent("barge_in", item_id="u"), LiveEvent("speech_stopped"),
                      LiveEvent("transcript", role="user", text="private-chat-history", item_id="u"))
            await _until(lambda: bool(seen), 2)
            action("local", line="double", target="Install.dmg")
            one = await result("local")
            assert one.get("ok") and len(sent) == 1 and not calls, one
            assert sent[0] == ("double", {"x": 110, "y": 60})
            action("graphic", line="drag", target="round icon at left", destination="folder at right")
            two = await result("graphic")
            assert two.get("ok") and two.get("effect") == "unchanged" and len(calls) == 1, two
            assert sent[-1] == ("drag", {"x1": 130, "y1": 160, "x2": 500, "y2": 160})
            assert two["locator"] == "images/locator" and "folder at right" in calls[0]
            action("slow", line="click", target="the top star")
            await asyncio.wait_for(interrupted.wait(), 2)
            voice.say(LiveEvent("barge_in", item_id="v"))
            await _until(lambda: active._speech_item == "v", 1)
            rejected = await result("slow")
            assert not rejected["ok"] and len(sent) == 2
        finally:
            release.set()
            await LiveControlService.stop(live.id)
            sessions._SESSIONS.clear()
            await asyncio.to_thread(history.flush, 5)

    with live_chat(tmp_path) as chat:
        asyncio.run(scenario(chat))
