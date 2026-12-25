"""A Goal in a conversation that runs in an outside agent (Claude Code, Codex)."""
import time
from types import SimpleNamespace

import pytest

import openprogram.programs.tools.planning.goal as goals
from openprogram.programs.tools.planning.goal import chat


@pytest.mark.parametrize("reply,expected", [
    ("Done.\n\nGOAL: complete", ("complete", None, "")),
    ("still failing\nGOAL: blocked no access to the registry", ("blocked", None, "no access to the registry")),
    ("CI started.\nGOAL: rest 30 the CI run", ("rest", 30.0, "the CI run")),
    ("ok\n`GOAL: rest 5`\n\n", ("rest", 5.0, "")),
    ("goal: Complete", ("complete", None, "")),
])
def test_the_last_line_of_a_reply_reports_on_the_goal(reply, expected):
    assert chat.outside_signal(reply) == expected


@pytest.mark.parametrize("reply", [
    "", "All good", "GOAL: complete\nbut one more thing", "GOAL: rest", "The GOAL: complete line goes last",
])
def test_a_reply_that_does_not_end_with_a_report_reports_nothing(reply):
    assert chat.outside_signal(reply) is None


def test_the_note_tells_the_agent_the_objective_and_how_to_report(monkeypatch):
    goal = {"text": "ship the release", "status": "active", "deadline_at": time.time() + 3600}
    monkeypatch.setattr(chat, "_active_goal", lambda sid, branch: goal)
    note = chat.outside_note("s1")
    assert "ship the release" in note and "GOAL: complete" in note and "GOAL: rest <minutes>" in note
    monkeypatch.setattr(chat, "_active_goal", lambda sid, branch: None)
    assert chat.outside_note("s1") == ""


def test_a_reported_rest_is_the_rest_the_tool_would_have_set():
    goal = {"status": "active", "deadline_at": time.time() + 120}
    chat._apply_outside_signal("s1", goal, ("rest", 30.0, "the CI run"), "exec-1")
    assert goal["rest"]["reason"] == "the CI run" and goal["rest"]["execution_id"] == "exec-1"
    assert goal["rest"]["until"] <= goal["deadline_at"]  # never past the deadline
    assert chat._resting(goal, "exec-1")


def test_reported_complete_pauses_for_the_person_to_check(monkeypatch):
    notices = []
    monkeypatch.setattr(goals, "_emit_goal_notice", lambda sid, *texts: notices.append(texts))
    goal = {"status": "active"}
    chat._apply_outside_signal("s1", goal, ("complete", None, ""), "exec-1")
    assert goal["status"] == "paused_recoverable" and goal["pause_reason"] == "completion_reported"
    assert goal["last_reason"] == chat.OUTSIDE_COMPLETE_REASON and notices


def test_blocked_needs_three_turns_as_it_does_for_the_tool():
    early = {"status": "active", "run_turns": 1}
    chat._apply_outside_signal("s1", early, ("blocked", None, "no key"), "exec-1")
    assert early["status"] == "active"
    late = {"status": "active", "run_turns": 3}
    chat._apply_outside_signal("s1", late, ("blocked", None, "no key"), "exec-1")
    assert late["status"] == "blocked" and late["last_reason"] == "no key"


def test_an_outside_agents_message_carries_the_notes(monkeypatch):
    from openprogram.runtime.conversation import turn_hooks
    from openprogram.runtime.harnesses import handoff

    monkeypatch.setattr(turn_hooks, "handlers", lambda moment: [lambda req: "<goal>x</goal>", lambda req: ""])
    assert handoff.with_outside_notes(SimpleNamespace(), "hello") == "hello\n\n<goal>x</goal>"
    # A helper beside the conversation is not the Goal's turn.
    assert handoff.with_outside_notes(SimpleNamespace(advance_head=False), "hello") == "hello"
