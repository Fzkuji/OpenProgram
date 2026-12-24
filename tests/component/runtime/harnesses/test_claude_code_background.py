"""Work Claude Code left in the background when it answered: the turn waits for it and takes the
answer that follows, and names what it had to stop."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from tests.component.runtime.harnesses import test_claude_code_engine as shared

claude = shared.claude
BUILD = {"task_id": "b1", "task_type": "local_bash", "description": "make all"}
AGENT = {"task_id": "a1", "task_type": "local_agent", "description": "review the change"}


def _system(subtype, **fields):
    return {"send": {"type": "system", "subtype": subtype, **fields}}


def _live(*tasks):
    return _system("background_tasks_changed", tasks=list(tasks))


def _ended(task):
    return _system("task_notification", task_id=task["task_id"], status="completed", summary="done")


def _started(task, **fields):
    return {"background": {"type": "system", "subtype": "task_started", **task, **fields}}


def _says(message_id, text):
    return [shared._start(message_id), shared._delta("text_delta", text),
            shared._assistant(f"u-{message_id}", message_id, [{"type": "text", "text": text}])]


def _result(**fields):
    return {"send": {"type": "result", "subtype": "success", "is_error": False, "result": "", "num_turns": 1,
                     "session_id": "$SESSION", **fields}}


NOTIFIED = {"kind": "task-notification"}
INIT = _system("init", session_id="$SESSION")
FIRST = [*_says("msg_1", "The build runs."), _result()]


@pytest.fixture
def grace(claude, monkeypatch):
    """A shorter grace for a closing process, so a test's delay outlasts it."""
    from openprogram.runtime.harnesses.claude_code import client
    monkeypatch.setattr(client, "TURN_END_GRACE_SECONDS", 0.5)
    yield claude
    claude.pool.wait_closed("s1:main")


def _exits(claude):
    """Wait for the turn's process to close; whether it ended by itself."""
    claude.pool.wait_closed("s1:main")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not any("exit" in row for row in claude.log()):
        time.sleep(0.05)
        if not claude.pool._closing:
            break
    return any("exit" in row for row in claude.log())


def _alive(pid):
    from openprogram.host._platform.processes import process_alive
    return process_alive(pid)


def _no_background_left(claude):
    pids = [row["background"] for row in claude.log() if "background" in row]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and any(_alive(pid) for pid in pids):
        time.sleep(0.05)
    return bool(pids) and not any(_alive(pid) for pid in pids)


@pytest.mark.parametrize("lists", [True, False], ids=["with the whole set", "with single events"])
def test_the_answer_to_background_work_belongs_to_the_reply(grace, lists):
    grace.script([[
        _started(BUILD, is_backgrounded=True), *([_live(BUILD)] if lists else []), *FIRST,
        {"sleep": 1.5}, {"background_ends": True}, _ended(BUILD), *([_live()] if lists else []),
        INIT, *_says("msg_2", "The build passed."), _result(origin=NOTIFIED)]])

    (text, _usage, _calls), _frames, _blocks = shared._run(shared._request())

    assert text == "The build runs.\n\nThe build passed."
    assert _exits(grace), "the process was ended instead of closing by itself"


def test_a_turn_without_background_work_ends_at_its_result(grace):
    grace.script([[*FIRST, {"sleep": 30}]])
    started = time.monotonic()
    (text, _usage, _calls), _frames, _blocks = shared._run(shared._request())
    assert text == "The build runs."
    assert time.monotonic() - started < 15


def test_empty_results_of_completions_answered_together_keep_the_turn_going(claude):
    claude.script([[
        _started(BUILD, is_backgrounded=True), _started(AGENT, is_backgrounded=True), _live(BUILD, AGENT), *FIRST, {"sleep": 0.3},
        {"background_ends": True}, {"background_ends": True},
        _ended(BUILD), _live(AGENT), _ended(AGENT), _live(),
        INIT, _result(origin=NOTIFIED, num_turns=0), {"sleep": 0.5},
        *_says("msg_2", "Both are done."), _result(origin=NOTIFIED)]])
    started = time.monotonic()
    (text, _usage, _calls), _frames, _blocks = shared._run(shared._request())
    assert text == "The build runs.\n\nBoth are done."
    assert time.monotonic() - started < 15, "the last completion's answer ends the wait"


def test_stop_ends_the_wait_and_names_what_it_stopped(claude):
    claude.script([[_started(BUILD, is_backgrounded=True), _live(BUILD), *FIRST, {"sleep": 30}]])
    cancel = threading.Event()
    started = time.monotonic()

    def stop_while_waiting():
        while not any("background" in row for row in claude.log()) and time.monotonic() - started < 20:
            time.sleep(0.05)
        time.sleep(1)  # its result is out, and the turn waits
        cancel.set()

    threading.Thread(target=stop_while_waiting, daemon=True).start()
    (text, _usage, _calls), _frames, _blocks = shared._run(shared._request(), cancel=cancel)
    claude.pool.wait_closed("s1:main")
    assert cancel.is_set() and time.monotonic() - started < 15
    assert text.startswith("The build runs.\n\n") and "make all" in text
    assert _no_background_left(claude)


def test_a_command_that_does_not_end_is_stopped_at_the_limit_and_named(claude, monkeypatch):
    from openprogram.runtime.harnesses.claude_code import engine
    monkeypatch.setattr(engine, "_BACKGROUND_COMMAND_SECONDS", 1.0, raising=False)
    claude.script([[
        _started(BUILD, is_backgrounded=True), _started(AGENT, is_backgrounded=True), _live(BUILD, AGENT), *FIRST, {"sleep": 1.5},
        {"background_ends": True}, _ended(AGENT), _live(BUILD),
        INIT, *_says("msg_2", "The review is done."), _result(origin=NOTIFIED), {"sleep": 30}]])
    started = time.monotonic()
    (text, _usage, _calls), _frames, _blocks = shared._run(shared._request())
    assert time.monotonic() - started < 15
    # The subagent is waited for past the command's limit; only the command is named.
    assert "The review is done." in text and text.endswith("stopped with it: make all")
    assert _no_background_left(claude)


def test_work_nobody_waits_for_does_not_hold_the_turn(grace):
    grace.script([[
        _live({**BUILD, "ambient": True}, {**BUILD, "task_id": "b2", "parent_task_id": "a1"}),
        *FIRST, {"sleep": 30}]])
    started = time.monotonic()
    (text, _usage, _calls), _frames, _blocks = shared._run(shared._request())
    assert text == "The build runs." and time.monotonic() - started < 15


def test_a_failed_turn_does_not_wait(claude):
    from openprogram.models.providers.failures.errors import LLMError
    claude.script([[_started(BUILD, is_backgrounded=True), _live(BUILD), {"fail": "overloaded"}]])
    started = time.monotonic()
    with pytest.raises(LLMError, match="overloaded"):
        shared._run(shared._request())
    assert time.monotonic() - started < 15
    assert _no_background_left(claude)


@pytest.mark.parametrize("said", [{"is_backgrounded": False}, {"tool_use_id": "t1"}], ids=["said", "from its call"])
def test_a_command_a_tool_call_waited_for_does_not_hold_the_turn(grace, said):
    grace.script([[
        shared._assistant("u0", "msg_0", [{"type": "tool_use", "id": "t1", "name": "Bash",
                                           "input": {"command": "make all"}}]),
        _system("task_started", **BUILD, **said), *FIRST, {"sleep": 30}]])
    started = time.monotonic()
    (text, _usage, _calls), _frames, _blocks = shared._run(shared._request())
    assert text == "The build runs." and time.monotonic() - started < 15


def test_a_command_that_moves_to_the_background_is_waited_for(claude):
    claude.script([[
        _started(BUILD, is_backgrounded=False), _system("task_updated", task_id="b1", patch={"is_backgrounded": True}),
        *FIRST, {"sleep": 0.5}, {"background_ends": True}, _ended(BUILD),
        INIT, *_says("msg_2", "The build passed."), _result(origin=NOTIFIED)]])
    (text, _usage, _calls), _frames, _blocks = shared._run(shared._request())
    assert text == "The build runs.\n\nThe build passed."


def test_a_message_sent_during_the_wait_is_answered_and_the_wait_goes_on(claude, monkeypatch):
    from openprogram.runtime.conversation.turn_runtime import loop_runner
    from openprogram.runtime.harnesses.claude_code import engine
    monkeypatch.setattr(engine, "_STEER_QUIET_SECONDS", 0.5)
    waiting: list[dict] = []
    asked = []

    def take_open_steers():
        if not asked and any("background" in row for row in claude.log()):
            asked.append(True)
            waiting.append({"command_id": "c1"})

    def source(_req, **_kwargs):
        delivered = {}

        async def take():
            waiting.clear()
            delivered["steer1"] = {"type": "user_message", "msg_id": "steer1", "content": "how far is it?",
                                   "timestamp": 1.0, "command_id": "c1", "steering": True}
            return [SimpleNamespace(recorded_as="steer1")]
        return take, delivered

    monkeypatch.setattr(loop_runner, "_steering_source", source)
    claude.script([
        [_started(BUILD, is_backgrounded=True), _live(BUILD), *FIRST],
        [INIT, *_says("msg_2", "Half way."), _result(), {"sleep": 1}, {"background_ends": True}, _ended(BUILD), _live(),
         INIT, *_says("msg_3", "The build passed."), _result(origin=NOTIFIED)]])
    (text, _usage, _calls), _frames, blocks = shared._run(shared._request(), context={
        "safe_point_hook": SimpleNamespace(take_open_steers=take_open_steers), "steer_inputs": waiting})
    assert [block["type"] for block in blocks] == ["text", "steering", "text"]
    assert blocks[2]["text"] == "Half way.\n\nThe build passed."
