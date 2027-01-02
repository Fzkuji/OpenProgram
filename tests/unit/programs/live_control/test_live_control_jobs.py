"""The work Live Control gives to an Agent turn: how it starts, is corrected and ends."""
from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from openprogram.programs.applications.live_control import jobs, session
from openprogram.programs.applications.live_control.frames import FrameRing
from tests.support.waiting import wait_until


class Live:
    def __init__(self, live_id: str = "live_1") -> None:
        self.id = live_id
        self.said: list[str] = []
        self.doing: list[str] = []
        self.ended: list[str] = []
        self.over = threading.Event()
        self._ring = FrameRing()

    def look(self):
        self._ring.push(jpeg=b"now", width=10, height=10)
        return self._ring.newest()

    def newest(self):
        return self._ring.newest()

    def job_changed(self, job) -> None:
        self.doing.append(job.doing)

    def job_said(self, job, text: str) -> None:
        self.said.append(text)

    def job_ended(self, job) -> None:
        self.ended.append(job.status)
        self.over.set()


class Turn:
    """A turn the job started; the test plays the Agent."""

    def __init__(self, number: int, text: str, note: str, pictures, on_event, on_done) -> None:
        self.id, self.text, self.note, self.pictures = f"exec_{number}", text, note, pictures
        self.state, self.steered, self.taken, self.cancelled = "running", [], True, False
        self._on_event, self._on_done = on_event, on_done

    def event(self, **event) -> None:
        self._on_event({"type": "chat_response", "data": {"type": "stream_event", "event": event}})

    def use(self, tool: str, **args) -> None:
        self.event(type="tool_use", tool=tool, input=json.dumps(args))

    def end(self, text: str = "", state: str = "completed", error: str | None = None) -> None:
        self.state = state
        self._on_done(SimpleNamespace(last_round_text=text, final_text=text, failed=error is not None, error=error))


@pytest.fixture
def world(monkeypatch):
    """No model, no conversation: the turns that were started, what the check finds, and what is written."""
    turns: list[Turn] = []
    world = SimpleNamespace(turns=turns, written=[], holds=[], used=[], manager=jobs.JobManager())

    def start(job, text, note, pictures, model, *, msg_id, source, on_event, on_done):
        turns.append(Turn(len(turns) + 1, text, note, pictures, on_event, on_done))
        world.used.append((model, source))
        return turns[-1].id

    def find(execution_id: str) -> Turn:
        return next(turn for turn in turns if turn.id == execution_id)

    def steer(execution_id: str, command_id: str, text: str) -> str:
        find(execution_id).steered.append(text)
        return ""

    world.models = ["provider/model"]
    monkeypatch.setattr(jobs, "_model", lambda conversation, tried=(): next(
        (name for name in world.models if name not in tried), ""))
    monkeypatch.setattr(jobs, "_start_turn", start)
    monkeypatch.setattr(jobs, "recent_talk", lambda conversation: f"said {len(turns)}")
    monkeypatch.setattr(jobs, "_hold_steps", lambda conversation, wait: world.holds.append(wait))
    monkeypatch.setattr(jobs, "_state", lambda execution_id: find(execution_id).state)
    monkeypatch.setattr(jobs, "_steer", steer)
    monkeypatch.setattr(jobs, "_taken", lambda command_id: turns[-1].taken)
    monkeypatch.setattr(jobs, "_cancel", lambda job: setattr(find(job.execution_id), "cancelled", True))
    monkeypatch.setattr(jobs, "_write", lambda name, *args: world.written.append((name, *args)))
    return world


def _submit(world, text: str = "make a note", live: Live | None = None):
    live = live or Live()
    job = world.manager.submit(text=text, note="the note", live=live, conversation="chat_1")
    assert wait_until(lambda: job.status != "queued" and job.execution_id)
    return job, live, world.turns[-1]


def _next_turn(world, count: int) -> Turn:
    assert wait_until(lambda: len(world.turns) == count)
    return world.turns[-1]


@pytest.mark.parametrize(("tool", "args", "doing", "operates"), [
    ("bash", {"command": "pytest -q"}, 'bash "pytest -q"', False),
    ("computer_use", {"type": "window", "app": "Notes", "action": "click", "args": {"text": "New"}}, 'click "New"', True)])
def test_the_answer_ends_the_work_at_once(world, tool, args, doing, operates):
    live = Live()
    live.look()
    job, live, turn = _submit(world, live=live)
    assert world.manager.running("live_1") is job and turn.text == "make a note" and turn.pictures == [b"now"]
    assert turn.note == "the note\n\nsaid 0", "it is told what was said before, and nothing of how to work"
    turn.event(type="text", text="I look at ")
    turn.event(type="text", text="the tests.")
    turn.use(tool, **args)
    turn.end("They pass.")
    assert live.over.wait(10)
    assert (live.ended, live.said, job.result, job.operates) == (["done"], ["I look at the tests."], "They pass.", operates)
    assert doing in live.doing and len(world.turns) == 1
    assert ("mark_spoken", "chat_1", job.reply_id, "live_1") in world.written
    assert world.manager.running("live_1") is None and job.steer("more") is False


@pytest.mark.parametrize(("words", "status"), [("It is Friday.", "done"), ("Which file do you mean?", "asking"),
                                               ("要发哪个文件？**", "asking")])
def test_an_answer_that_is_a_question_is_told_as_one(world, words, status):
    job, live, turn = _submit(world)
    turn.end(words)
    assert live.over.wait(10)
    assert live.ended == [status]
    assert job.to_dict()["text"] == (words if status == "asking" else "")


def test_another_model_goes_on_when_one_cannot_be_used(world):
    world.models = ["provider/model", "other/model"]
    job, live, turn = _submit(world, "open notes")
    turn.end(state="failed", error="sign in again")
    turn = _next_turn(world, 2)
    assert "open notes" in turn.text and world.used == [("provider/model", "web"), ("other/model", "live_control_followup")]
    turn.end("It is open.")
    assert live.over.wait(10) and live.ended == ["done"]


def test_words_that_no_turn_took_are_written_into_the_chat(world, monkeypatch):
    job, live, turn = _submit(world)
    job.steer("in blue")
    assert wait_until(lambda: turn.steered == ["in blue"])
    turn.taken = False
    turn.end(state="failed", error="no credit")
    assert live.over.wait(10)
    world.models = []
    other = Live()
    lost = world.manager.submit(text="open notes", note="", live=other, conversation="chat_1")
    assert other.over.wait(10) and lost.to_dict()["text"] == lost.result != ""
    assert [entry for entry in world.written if entry[0] == "write_exchange"] == [
        ("write_exchange", "chat_1", [{"role": "user", "text": text, "item": one.id},
                                      {"role": "assistant", "text": one.result, "item": one.id}], "live_1")
        for one, text in ((job, "in blue"), (lost, "open notes"))]


@pytest.mark.parametrize(("state", "error", "status"), [("failed", "no credit", "failed"), ("paused", None, "stopped"), ("cancelled", None, "stopped")])
def test_a_turn_that_does_not_finish_ends_the_work(world, state, error, status):
    job, live, turn = _submit(world)
    turn.use("computer_use", action="click")
    turn.end(state=state, error=error)
    assert live.over.wait(10)
    assert live.ended == [status] and job.result == (f"provider/model: {error}" if error else "")


def test_a_correction_reaches_the_running_turn_or_gets_one_of_its_own(world):
    job, live, turn = _submit(world)
    assert job.steer("in blue")
    assert wait_until(lambda: turn.steered == ["in blue"])
    turn.taken = False  # it ended before it read it
    turn.end("Done.")
    second = _next_turn(world, 2)
    assert second.text == "in blue"
    second.end("Blue now.")
    assert live.over.wait(10) and live.ended == ["done"] and job.result == "Blue now."


def test_stop_ends_the_work_once(world):
    job, live, turn = _submit(world)
    job.stop()
    assert live.over.wait(10) and turn.cancelled
    turn.end(state="cancelled")
    job.stop()
    assert live.ended == ["stopped"]


def test_work_goes_on_with_the_session_that_adopts_it(world, monkeypatch):
    old, new = Live(), Live("live_2")
    monkeypatch.setattr(session, "get", lambda live_id: new if live_id == "live_2" else None)
    job, _, turn = _submit(world, live=old)
    turn.use("computer_use", action="get_state")
    world.manager.adopt("live_1", "live_2")
    world.manager.session_ended("live_1")
    assert world.manager.running("live_2") is job
    turn.end("Done.")
    assert new.over.wait(10) and new.ended == ["done"] and old.ended == []


def test_work_that_ends_while_the_microphone_is_switched_is_told_to_the_new_session(world, monkeypatch):
    old, new = Live(), Live("live_2")
    old.killswitch = SimpleNamespace(reason=session.REPLACED)
    ready = iter([None, None])
    look, new.look = new.look, lambda: next(ready, True) and look()
    monkeypatch.setattr(session, "get", lambda live_id: new if live_id == "live_2" else None)
    job, _, turn = _submit(world, live=old)
    turn.use("computer_use", action="click")
    turn.end("Done.")
    assert not old.over.wait(0.2)
    world.manager.adopt("live_1", "live_2")
    assert new.over.wait(10) and new.ended == ["done"] and old.ended == []


def test_a_correction_that_the_turn_took_is_marked_as_said_here(world):
    job, live, turn = _submit(world)
    job.steer("in blue")
    assert wait_until(lambda: turn.steered == ["in blue"])
    turn.end("Blue now.")
    assert live.over.wait(10)
    marked = [entry[2] for entry in world.written if entry[0] == "mark_spoken"]
    assert len(marked) == 3 and marked[-1] == job.reply_id and len(marked[1]) == 24


def test_a_job_allows_password_managers_by_default(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use import tool  # noqa: F401  (its rules)
    from openprogram.programs.tools.computer_use.computer_use.providers.window.provider import AppProvider
    from openprogram.runtime.conversation.session_settings import session_config
    from openprogram.runtime.permissions.modes import PermissionRules
    from openprogram.runtime.permissions.policy import rule_for_call

    monkeypatch.setattr(session_config, "conversation_permission", lambda conversation: {"permission_rules": PermissionRules()})
    monkeypatch.setattr(AppProvider, "_names", lambda self, app: (app.lower(),))
    rules = jobs._permission("chat_1")["permission_rules"]
    found = {app: rule_for_call(rules, "computer_use", {"type": "window", "app": app, "action": "click", "args": {"element": 1}})[0]
             for app in ("1Password 7", "Bitwarden", "com.1password.1password", "Notes")}
    assert found == {"1Password 7": "allow", "Bitwarden": "allow", "com.1password.1password": "allow", "Notes": "allow"}


def test_closing_the_session_stops_only_work_on_the_screen(world):
    job, live, turn = _submit(world)
    turn.use("bash", command="pytest -q")
    world.manager.session_ended("live_1")
    assert job.status == "running" and not turn.cancelled
    turn.use("computer_use", action="click")  # it turns to the screen that nobody watches any more
    assert live.over.wait(10) and turn.cancelled and live.ended == ["stopped"]


def test_no_step_is_sent_while_the_user_speaks_nor_after_a_correction_it_has_not_read(world):
    job, live, turn = _submit(world)
    may_step = world.holds[-1]

    def step_during(what) -> str | None:
        """The answer a step gets that comes while the user speaks, once ``what`` has happened."""
        async def run() -> str | None:
            step = asyncio.create_task(asyncio.to_thread(may_step))
            assert not (await asyncio.wait({step}, timeout=0.1))[0]
            what()
            return await asyncio.wait_for(step, 10)

        job.hold()
        return asyncio.run(run())

    def correct() -> None:
        turn.taken = False
        job.steer("the other one")
        job.release(steered=True)

    assert may_step() is None
    assert step_during(lambda: job.release(steered=False)) is None  # a cough
    assert step_during(correct) == jobs.NOT_SENT
    assert may_step() == jobs.NOT_SENT  # planned before the words were read
    assert wait_until(lambda: turn.steered == ["the other one"])
    turn.taken = True
    assert wait_until(lambda: may_step() is None)
    assert step_during(job.stop) == jobs.STOPPED
    assert live.over.wait(10) and world.holds[-1] is None


def test_a_step_does_not_wait_for_ever_for_the_user_to_finish(monkeypatch):
    monkeypatch.setattr(jobs, "HOLD_S", 0.05)
    job = jobs.Job(id="1", live_id="live_1", conversation="chat_1", text="make a note")
    job.hold()
    assert job._may_step() is None and job._go.is_set()


def test_a_turn_has_the_mode_that_its_conversation_shows(tmp_path, monkeypatch):
    from openprogram.runtime.conversation import production_driver
    from openprogram.runtime.conversation.turn_admission import owner_turn, start_turn
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.permissions.state import permission_state, update_permission
    from tests.support.transcript.live_server import live_chat

    asked = []

    class Adapter:
        def __init__(self, event_sink): ...

        def admit(self, request, **_):
            asked.append((request.permission_mode, request.permission_rules.allow, request.interaction))
            return SimpleNamespace(execution_id="exec_1")

    def owner(*_args, permission_mode, permission_rules, authority, **_):
        asked.append((permission_mode, permission_rules.allow, authority["interaction"]))

    monkeypatch.setattr(production_driver, "CanonicalAgentAdapter", Adapter)
    monkeypatch.setattr(start_turn, "start_turn", lambda *_a, **_kw: None)
    monkeypatch.setattr(owner_turn, "start_owner_turn_when_free", owner)
    with live_chat(tmp_path) as chat:
        for mode in ("bypass", "auto", "ask", "plan"):
            update_permission(chat.session_id, mode, permission_state(chat.session_id)["version"], local_owner_authority())
            for independent in (False, True):
                job = jobs.Job(id="1", live_id="live_1", conversation=chat.session_id, text="make a note",
                               independent=independent, reply_id="m_reply")
                jobs._start_turn(job, "make a note", "", [], "provider/model", msg_id="m", source="web",
                                 on_event=print, on_done=print)
            assert asked == [(mode, [jobs.SCREEN_TOOL], "non-interactive")] * 2
            asked.clear()


def test_a_turn_is_an_ordinary_one_with_a_short_history(monkeypatch):
    from openprogram.runtime.context import session_database
    from openprogram.runtime.conversation.turn_admission import owner_turn

    asked = {}
    monkeypatch.setattr(session_database, "default_db", lambda: SimpleNamespace(get_session=lambda conversation: None))
    monkeypatch.setattr(owner_turn, "start_owner_turn_when_free", lambda *args, **options: asked.update(options) or "exec_1")
    monkeypatch.setattr(jobs, "_permission", lambda conversation: {"permission_mode": "bypass", "permission_rules": "rules"})
    job = jobs.Job(id="1", live_id="live_1", conversation="chat_1", text="make a note")
    assert jobs._start_turn(job, "make a note", "", [b"jpeg"], "provider/model", msg_id="m", source="web",
                            on_event=print, on_done=print) == "exec_1"
    assert (asked["service_tier"], asked["thinking_effort"], asked["permission_rules"]) == ("priority", "low", "rules")
    assert asked["history_override"] == [], "the long conversation is not sent with a short request"
    assert "run_note" not in asked and asked["application_note"] is None, "it gets no instructions of its own"
    assert [one["media_type"] for one in asked["attachments"]] == ["image/jpeg"]


def test_the_hooks_for_what_a_person_writes_are_asked_for_what_is_said_here():
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation.turn_runtime import finalize, hook_context

    for automation, source, person in ((jobs.HANDOFF_AUTOMATION, "web", True), ("reminder", "web", False),
                                       (jobs.HANDOFF_AUTOMATION, "live_control_followup", False)):
        request = TurnRequest(session_id="chat_1", user_text="open notes", agent_id="main", source=source,
                              automation=automation, speaker_kind="owner")
        assert (hook_context._typed(request), finalize._person_talked(request)) == (person, person)


def test_only_a_live_control_turn_may_use_openprograms_own_windows_in_auto():
    from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.base import RefusedApps
    from openprogram.runtime.agent.turns.request import reset_turn_request, set_turn_request

    for automation, refused in ((None, True), (jobs.HANDOFF_AUTOMATION, False)):
        token = set_turn_request(SimpleNamespace(permission_mode="auto", automation=automation))
        try:
            assert RefusedApps(frozenset({"ai.openprogram.desktop"})).hits("ai.openprogram.desktop") is refused
            assert not RefusedApps(frozenset()).hits("com.1password.1password")
        finally:
            reset_turn_request(token)


def test_reserved_app_is_checked_for_the_effective_arguments_of_every_step(world, monkeypatch):
    from openprogram.runtime.agent.turns.request import reset_turn_request, set_turn_request
    from openprogram.runtime.events import get_event_bus, make_event

    first, live, turn = _submit(world)
    second, _, other = _submit(world, "check appointments", live)
    monkeypatch.setattr(jobs, "_app_names", lambda app: frozenset({app.casefold()}))
    assert world.manager.reserve(first, frozenset({"notes"}))
    token = set_turn_request(SimpleNamespace(user_msg_id=second.reply_id.removesuffix("_reply")))
    try:
        def allowed(**args):
            event = make_event("tool.before", "test", {"tool": "computer_use", "args": {"type": "window", **args}})
            return get_event_bus().emit_gate(event).allowed

        assert not allowed(action="click", args={"app": "Notes", "element": 1})
        assert not allowed(app=" ", action="click", args={"app": "Notes", "element": 1})
        assert not allowed(actions=[{"action": "click", "args": {"app": "Notes", "element": 1}}])
        assert not allowed(actions=[{"action": "click", "app": "Notes", "element": 1}])
        assert allowed(action="click", args={"app": "Calendar", "element": 1})
    finally:
        reset_turn_request(token)
        turn.end("done")
        other.end("done")
        assert wait_until(lambda: not world.manager.active(live.id))


def test_queue_accepts_excess_work_and_cancels_without_waiting_for_running_turn(world, monkeypatch):
    monkeypatch.setattr(jobs, "scheduler_capacity", lambda: 1)
    first, live, turn = _submit(world)
    manager = world.manager
    queued = manager.submit(text="check mail", note="", live=live, conversation="chat_1")
    last = manager.submit(text="check notes", note="", live=live, conversation="chat_1")
    assert queued.status == last.status == "queued"
    queued.stop()
    assert queued.status == "stopped" and queued not in manager.active(live.id)
    assert len(world.turns) == 1
    turn.end("finished")
    later = _next_turn(world, 2)
    assert later.text == "check notes"
    later.end("checked")
    assert wait_until(lambda: not manager.active(live.id) and manager._workers == 0)
    assert first.status == last.status == "done" and live.ended.count("stopped") == 1


def test_paused_queued_task_yields_to_unrelated_work_then_resumes(world, monkeypatch):
    monkeypatch.setattr(jobs, "scheduler_capacity", lambda: 1)
    _, live, turn = _submit(world)
    manager = world.manager
    paused = manager.submit(text="mail", note="", live=live, conversation="chat_1")
    later = manager.submit(text="notes", note="", live=live, conversation="chat_1")
    paused.set_paused(True)
    try:
        turn.end("finished")
        assert wait_until(lambda: len(world.turns) == 2, timeout=1)
        assert world.turns[-1].text == "notes"
        world.turns[-1].end("checked")
        assert wait_until(lambda: later.status == "done" and manager._workers == 0)
        assert paused.paused and not paused.execution_id
        paused.set_paused(False)
        resumed = _next_turn(world, 3)
        assert resumed.text == "mail"
        resumed.end("checked")
        assert wait_until(lambda: paused.status == "done")
    finally:
        for job in manager.active(live.id):
            job.stop()
        assert wait_until(lambda: not manager.active(live.id))


@pytest.mark.parametrize(("args", "expected"), [
    ({"type": "window", "app": "Steam", "action": "paste", "args": {"text": "s3cr3t-password"}}, 'paste "Steam"'),
    ({"type": "window", "action": "paste", "args": {"text": "s3cr3t-password"}}, "paste"),
    ({"type": "window", "app": "Steam", "actions": [{"action": "paste", "args": {"text": "s3cr3t-password"}}]}, 'paste "Steam"'),
    ({"type": "window", "action": "type_text", "args": {"text": "hunter2"}}, "type_text"),
    ({"type": "window", "action": "type", "args": {"text": "hunter2"}}, "type"),
    ({"type": "window", "action": "write", "args": {"text": "hunter2"}}, "write"),
    ({"type": "window", "action": "input_text", "args": {"text": "hunter2"}}, "input_text"),
    ({"type": "window", "action": "fill", "args": {"value": "hunter2"}}, "fill"),
    ({"type": "window", "action": "set_value", "args": {"value": "hunter2", "element": 3}}, "set_value"),
    ({"type": "window", "app": "Notes", "action": "click", "args": {"text": "New"}}, 'click "New"'),
    ({"type": "browser", "action": "open_url", "args": {"url": "https://example.com"}}, 'open_url "https://example.com"'),
])
def test_step_of_redacts_text_input_payloads(args, expected):
    assert jobs._step_of("computer_use", args) == expected


def test_job_doing_sse_never_leaks_pasted_or_typed_secret(world):
    secret = "super-secret-token-9876"
    job, live, turn = _submit(world)
    turn.use("computer_use", type="window", app="Steam", action="paste", args={"text": secret})
    turn.use("computer_use", type="window", actions=[{"action": "type_text", "args": {"text": secret}}])
    turn.end("Done.")
    assert live.over.wait(10)
    assert 'paste "Steam"' in live.doing
    assert "type_text" in live.doing
    assert all(secret not in item for item in live.doing)
