"""A persistent Goal: a wall-clock deadline, and rests that cost nothing and end by themselves."""
import time
from types import SimpleNamespace

import pytest

from tests.component.agent import test_chat_goal as _test_chat_goal

# Shared pytest fixtures, bound at module level so pytest collects them here.
runtime = _test_chat_goal.runtime


def _turn(goals, store, monkeypatch, execution_id="turn-1"):
    """The Goal's turn ``execution_id``, completed."""
    from openprogram.runtime.execution.model import ExecutionStatus
    goal = goals.load_goal("goal-chat")
    goal["execution_id"] = execution_id
    goals.save_goal("goal-chat", goal)
    monkeypatch.setattr(store, "get_agent_turn_input", lambda _: {"kind": "chat", "request": {"source": "web"}})
    return SimpleNamespace(execution_id=execution_id, session_id="goal-chat", status=ExecutionStatus.COMPLETED)


def test_durations_read_as_typed():
    from openprogram.programs.tools.planning.goal.command import duration_seconds
    assert duration_seconds("24h") == 86400
    assert duration_seconds("90m") == 5400
    assert duration_seconds("2d") == 172800
    assert duration_seconds("3") == 10800  # a bare number is hours
    assert duration_seconds("soon") is None and duration_seconds("0h") is None


def test_a_deadline_ends_the_goal_whatever_time_it_spent_working(runtime, monkeypatch):
    goals, chat, _ = runtime
    assert goals.budget_exhausted(goals.load_goal("goal-chat")) == ""
    goals.apply_goal_action("goal-chat", "deadline", seconds=3600)
    goal = goals.load_goal("goal-chat")
    assert goal["persistent"] is True and goals.budget_exhausted(goal) == ""
    assert "rest_minutes" in chat.instructions("goal-chat") and "Deadline:" in chat.instructions("goal-chat")
    assert goals.budget_exhausted(goal, now=time.time() + 3601) == "deadline"
    goals.apply_goal_action("goal-chat", "deadline", seconds=None)
    assert "deadline_at" not in goals.load_goal("goal-chat")
    with pytest.raises(ValueError):
        goals.apply_goal_action("goal-chat", "deadline", seconds=40 * 86400)


def test_the_persistent_command_starts_a_goal_with_a_deadline(runtime):
    goals, _, _ = runtime
    goals.apply_goal_action("goal-chat", "cancel")
    result = goals.handle_goal_command("goal-chat", "persistent 2h prove the lemma")
    assert result["starts_goal"] is True and result["send_text"] == "prove the lemma"
    goal = goals.load_goal("goal-chat")
    assert goal["text"] == "prove the lemma"
    assert goal["deadline_at"] - time.time() == pytest.approx(7200, abs=5)
    goals.apply_goal_action("goal-chat", "cancel")
    goals.handle_goal_command("goal-chat", "persistent tidy the repository")  # a day when no time is given
    assert goals.load_goal("goal-chat")["deadline_at"] - time.time() == pytest.approx(86400, abs=5)


def test_a_resting_goal_runs_no_turn_until_its_rest_is_over(runtime, monkeypatch):
    goals, chat, store = runtime
    execution = _turn(goals, store, monkeypatch)
    continuations, wakes = [], []
    monkeypatch.setattr(chat, "start_next", lambda *a, **kw: continuations.append(a))
    monkeypatch.setattr(chat, "wake_after_rest", lambda *a: wakes.append(a) or True)

    plan = chat.rest("goal-chat", 30, "the build takes half an hour", expected=chat.identity(goals.load_goal("goal-chat")))
    assert plan["seconds"] == pytest.approx(1800, abs=1)
    chat.after_terminal(store, execution)
    goal = goals.load_goal("goal-chat")
    assert (goal["status"], goal["phase"]) == ("active", "resting")
    assert goal["rest"]["reason"] == "the build takes half an hour"
    assert not continuations and wakes == [("goal-chat", "turn-1")]

    # Not yet: the rest stands. Once over, the Goal's next turn starts.
    assert chat._end_rest("goal-chat", "another-turn") is None
    assert chat._end_rest("goal-chat", "turn-1") == chat.identity(goal)
    woken = goals.load_goal("goal-chat")
    assert woken["phase"] == "idle" and "rest" not in woken


def test_a_rest_never_outlasts_the_deadline_and_the_deadline_ends_it(runtime, monkeypatch):
    goals, chat, store = runtime
    execution = _turn(goals, store, monkeypatch)
    monkeypatch.setattr(chat, "start_next", lambda *a, **kw: None)
    monkeypatch.setattr(chat, "wake_after_rest", lambda *a: True)
    goals.apply_goal_action("goal-chat", "deadline", seconds=600)
    goal = goals.load_goal("goal-chat")
    plan = chat.rest("goal-chat", 240, expected=chat.identity(goal))
    assert plan["resting_until"] == pytest.approx(goal["deadline_at"])
    chat.after_terminal(store, execution)
    assert goals.load_goal("goal-chat")["phase"] == "resting"

    late = time.time() + 601
    monkeypatch.setattr(time, "time", lambda: late)
    assert chat._end_rest("goal-chat", "turn-1") is None
    ended = goals.load_goal("goal-chat")
    assert (ended["status"], ended["last_reason"]) == ("budget_exhausted", "deadline")


def test_a_turn_that_ran_since_ends_the_rest(runtime, monkeypatch):
    goals, chat, store = runtime
    _turn(goals, store, monkeypatch)
    continuations = []
    monkeypatch.setattr(chat, "start_next", lambda *a, **kw: continuations.append(a))
    chat.rest("goal-chat", 30, expected=chat.identity(goals.load_goal("goal-chat")))
    # The person wrote meanwhile: that turn's end continues the Goal at once.
    chat.after_terminal(store, _turn(goals, store, monkeypatch, "the-persons-turn"))
    goal = goals.load_goal("goal-chat")
    assert goal["phase"] == "idle" and "rest" not in goal and len(continuations) == 1


def test_wake_ends_a_rest_now(runtime, monkeypatch):
    goals, chat, store = runtime
    execution = _turn(goals, store, monkeypatch)
    wakes = []
    monkeypatch.setattr(chat, "wake_after_rest", lambda *a: wakes.append(a) or True)
    with pytest.raises(ValueError):
        goals.apply_goal_action("goal-chat", "wake")  # not resting
    chat.rest("goal-chat", 600, expected=chat.identity(goals.load_goal("goal-chat")))
    chat.after_terminal(store, execution)
    goals.apply_goal_action("goal-chat", "wake")
    assert goals.load_goal("goal-chat")["rest"]["until"] <= time.time()
    assert wakes[-1] == ("goal-chat", "turn-1")
