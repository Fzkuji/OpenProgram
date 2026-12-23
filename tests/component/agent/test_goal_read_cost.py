"""Reading the Goal is on every model request's path, so it must see
another process's write without re-reading the session's whole history."""
from __future__ import annotations

from tests.component.agent import test_chat_goal as _test_chat_goal

# Shared pytest fixtures, bound at module level so pytest collects them here.
runtime = _test_chat_goal.runtime


def test_goal_read_sees_another_store_without_rebuilding_history(runtime, monkeypatch, tmp_path):
    from openprogram.runtime.context.session_database import SessionDB
    from openprogram.state.store.session.conversation import Conversation
    goals, _chat, _store = runtime
    db = goals._db()
    assert goals.load_goal("goal-chat")["text"] == "finish the task"

    rebuilds = []
    monkeypatch.setattr(Conversation, "_select", lambda self, *_args: rebuilds.append(1) or [])

    for _ in range(5):
        assert goals.load_goal("goal-chat")["text"] == "finish the task"
    assert rebuilds == [], "a Goal read reads no message"

    # Another process (its own store on the same directory) changes the Goal.
    other = SessionDB(tmp_path / "sessions")
    changed = dict(other.get_session("goal-chat")["extra_meta"]["goal"])
    changed["text"] = "ship the fix"
    other.update_session("goal-chat", goal=changed)
    assert goals.load_goal("goal-chat")["text"] == "ship the fix"
    assert rebuilds == []


def test_missing_session_has_no_goal(runtime):
    goals, _chat, _store = runtime
    assert goals.load_goal("no-such-session") is None
    assert goals._db().read_disk_meta("../escape") is None
