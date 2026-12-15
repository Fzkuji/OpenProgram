"""A later reply that takes up the running step again."""
from __future__ import annotations

from openprogram.programs.tools.planning.todo import shared

from tests.unit.programs.tools.test_task_progress import KEY, _dispatch, _task_tools, _tool
from tests.unit.programs.tools.test_todo import FIVE, _branch, _steps, board, turn  # noqa: F401


def test_a_later_reply_on_the_same_step_gets_its_segment_and_closes_the_task(board):
    tools = [*_task_tools(), _tool("bash")]
    opening = {"task": "Fix it", "steps": FIVE[:2], "step": 1}
    with turn("m1_reply"):
        _dispatch(tools, ("c1", "bash", {"command": "a", KEY: opening}))
        _dispatch(tools, ("c2", "bash", {"command": "b", KEY: {"step": 2}}))
        # The reply stops here: no normal end, the task stays open on step 2.
    with turn("m2_reply"):
        _dispatch(tools, ("c3", "bash", {"command": "c", KEY: {"task": "Fix it", "step": 2}}))
        anchors = [p.get("anchor_id") for p in _branch(board)["plans"]]
        assert "m2_reply" in anchors
        shared.close_at_turn_end("sess1", "m2_reply")
    assert _steps(board) == [("1", "completed"), ("2", "completed")]
    assert _branch(board)["tasks"][0]["status"] == "done"


def test_the_same_reply_repeating_its_step_places_nothing_new(board):
    tools = [*_task_tools(), _tool("bash")]
    with turn("m1_reply"):
        _dispatch(tools, ("c1", "bash", {"command": "a", KEY: {"task": "Fix it", "steps": FIVE[:2], "step": 1}}))
        before = len(_branch(board)["plans"])
        _dispatch(tools, ("c2", "bash", {"command": "a", KEY: {"step": 1}}))
        assert len(_branch(board)["plans"]) == before


def test_a_task_of_a_goal_that_ended_closes_like_any_other(board, monkeypatch):
    from openprogram.programs.tools.planning.goal import state as goal_state
    goal = {"goal_id": "g1", "status": "active"}
    monkeypatch.setattr(goal_state, "load_goal", lambda sid: dict(goal))
    tools = [*_task_tools(), _tool("bash")]
    with turn("m1_reply"):
        _dispatch(tools, ("c1", "bash", {"command": "a", KEY: {"task": "Fix it", "steps": FIVE[:2], "step": 1}}))
    task = _branch(board)["tasks"][0]
    assert shared.goal_task("sess1", {**task, "goal_id": "g1"}) is True
    goal["status"] = "cleared"
    assert shared.goal_task("sess1", {**task, "goal_id": "g1"}) is False
    goal.update(status="active", goal_id="g2")
    assert shared.goal_task("sess1", {**task, "goal_id": "g1"}) is False
    assert shared.goal_task("sess1", task) is False


def test_a_rewind_puts_a_task_away_and_its_undo_brings_it_back(board, monkeypatch):
    tools = [*_task_tools(), _tool("bash")]
    with turn("m1_reply"):
        _dispatch(tools, ("c1", "bash", {"command": "a", KEY: {"task": "Fix it", "steps": FIVE[:3], "step": 1}}))
        _dispatch(tools, ("c2", "bash", {"command": "b", KEY: {"step": 2}}))
    line = {"ids": ["m0", "m1", "m1_reply"]}

    class Db:
        def get_branch(self, sid, head=None):
            return [{"id": i} for i in line["ids"]]

    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: Db())
    assert shared.follow_line("sess1", "main") is False
    line["ids"] = ["m0"]
    assert shared.follow_line("sess1", "main") is True
    assert _branch(board)["tasks"][0]["status"] == shared.REWOUND
    assert shared.open_task(shared.load_tasks("sess1", "main"), "") is None
    line["ids"] = ["m0", "m1", "m1_reply"]
    assert shared.follow_line("sess1", "main") is True
    task = _branch(board)["tasks"][0]
    assert task["status"] == "open"
    assert _steps(board) == [("1", "completed"), ("2", "in_progress"), ("3", "pending")]


def _carried(board):
    tools = [*_task_tools(), _tool("bash")]
    with turn("m1_reply"):
        _dispatch(tools, ("c1", "bash", {"command": "a", KEY: {"task": "Fix it", "steps": FIVE[:4], "step": 1}}))
        _dispatch(tools, ("c2", "bash", {"command": "b", KEY: {"step": 2}}))
        shared.close_at_turn_end("sess1", "m1_reply")
    assert _branch(board)["plans"][-1]["state"] == "carried"


def test_a_reply_that_leaves_a_carried_task_alone_ends_it_where_it_stood(board):
    _carried(board)
    segment = shared.end_left_behind("sess1", "m2_reply")
    assert segment["anchor_id"] == "m1_reply" and segment["state"] == "displaced"
    assert _branch(board)["tasks"][0]["status"] == "displaced"
    assert [s for _, s in _steps(board)] == ["completed", "in_progress", "dropped", "dropped"] or \
        [s for _, s in _steps(board)][2:] == ["dropped", "dropped"]
    assert [p["anchor_id"] for p in _branch(board)["plans"]] == ["m1_reply"]


def test_a_reply_that_worked_on_it_or_a_goal_task_is_left_to_the_turn_end(board, monkeypatch):
    _carried(board)
    tools = [*_task_tools(), _tool("bash")]
    with turn("m2_reply"):
        _dispatch(tools, ("c3", "bash", {"command": "c", KEY: {"task": "Fix it", "step": 3}}))
    assert shared.end_left_behind("sess1", "m2_reply") is None
    assert _branch(board)["tasks"][0]["status"] == "open"


def test_a_running_segment_from_a_stopped_reply_is_not_closed(board):
    tools = [*_task_tools(), _tool("bash")]
    with turn("m1_reply"):
        _dispatch(tools, ("c1", "bash", {"command": "a", KEY: {"task": "Fix it", "steps": FIVE[:3], "step": 1}}))
    assert shared.end_left_behind("sess1", "m2_reply") is None
    assert _branch(board)["tasks"][0]["status"] == "open"
