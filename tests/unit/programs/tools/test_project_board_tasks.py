"""The tasks of a project's board: what a task may become, its parts, its order, its limits; and the words of its states."""
from __future__ import annotations

from pathlib import Path

import pytest

from openprogram.programs.tools.planning.work_board import service, tasks
from openprogram.programs.tools.planning.work_board.tasks import BoardError
from openprogram.state.store.project.work_board import ProjectWorkBoard


@pytest.fixture
def board(tmp_path):
    with ProjectWorkBoard(tmp_path / "work_board.sqlite") as made:
        yield made


def _titles(board, status=None):
    return [item.title for item in board.list_items(status=status)]


def _refused(code: str, call, *args):
    with pytest.raises(BoardError) as refusal:
        call(*args)
    assert refusal.value.code == code


def _finish(board, item_id: str) -> None:
    board.transition(item_id, "review", output={"text": f"report of {item_id}"})
    board.transition(item_id, "done")
    tasks.roll_up(board, board.get_item(item_id).parent_id)


def test_a_split_task_is_done_when_its_parts_are_and_open_again_with_them(board):
    before, whole = tasks.add(board, {"title": "Before"}), None
    whole = tasks.add(board, {"title": "Whole", "depends_on": [before.item_id], "agent": "codex"})
    after = tasks.add(board, {"title": "After", "depends_on": [whole.item_id]})
    tasks.split(board, {"item_id": whole.item_id, "parts": ["One", " ", "Two"]})
    # The parts take its place, its agent and what it waited for.
    assert _titles(board) == ["Before", "One", "Two", "Whole", "After"]
    parts = tasks.children(board.list_items(), whole.item_id)
    assert all(part.depends_on == (before.item_id,) and part.metadata["agent"] == "codex" for part in parts)
    _finish(board, before.item_id)
    _finish(board, parts[0].item_id)
    assert board.get_item(whole.item_id).status == "open"
    _finish(board, parts[1].item_id)
    done = board.get_item(whole.item_id)
    assert done.status == "done" and "report of" in tasks.result_text(done)
    assert [item.item_id for item in board.list_ready_items()] == [after.item_id]
    board.transition(parts[0].item_id, "open")
    tasks.roll_up(board, whole.item_id)
    assert board.get_item(whole.item_id).status == "open"


def test_removing_takes_the_unfinished_parts_and_restoring_brings_them_back(board):
    whole = tasks.add(board, {"title": "Whole"})
    tasks.split(board, {"item_id": whole.item_id, "parts": "One\nTwo"})
    one, _two = tasks.children(board.list_items(), whole.item_id)
    _finish(board, one.item_id)
    tasks.remove(board, {"item_id": whole.item_id})
    assert _titles(board, "cancelled") == ["Two", "Whole"]
    tasks.restore(board, {"item_id": whole.item_id})
    assert _titles(board, "cancelled") == [] and board.get_item(whole.item_id).status == "open"
    # A finished task comes back finished, with its report.
    tasks.remove(board, {"item_id": one.item_id})
    restored = tasks.restore(board, {"item_id": one.item_id})
    assert restored.status == "done" and tasks.result_text(restored).startswith("report of")


def test_only_a_removed_task_is_deleted_and_its_cost_still_counts(board):
    item = tasks.add(board, {"title": "Costly"})
    _refused("not_removed", tasks.delete, board, {"item_id": item.item_id})
    board.edit_item(item.item_id, metadata={"run": {"where": "conversation", "cost_usd": 2.5}})
    tasks.remove(board, {"item_id": item.item_id})
    tasks.delete(board, {"item_id": item.item_id})
    assert board.list_items() == [] and board.settings()["other_cost_usd"] == 2.5


def test_tasks_do_not_wait_for_each_other_and_a_running_one_is_not_changed(board):
    a, b = tasks.add(board, {"title": "A"}), None
    b = tasks.add(board, {"title": "B", "depends_on": [a.item_id]})
    _refused("cycle", tasks.edit, board, {"item_id": a.item_id, "depends_on": [b.item_id]})
    assert board.get_item(a.item_id).depends_on == ()
    _refused("title_missing", tasks.add, board, {"title": "  "})
    _refused("task_missing", tasks.add, board, {"title": "C", "depends_on": ["wi_none"]})
    assert board.begin_run(a.item_id, from_statuses=("open",), owner_id=tasks.RUN_OWNER, limit=1) is not None
    _refused("running", tasks.edit, board, {"item_id": a.item_id, "title": "Other"})
    _refused("running", tasks.remove, board, {"item_id": a.item_id})
    # One place, one winner: the second start of the same task, and one more task.
    assert board.begin_run(a.item_id, from_statuses=("open",), owner_id=tasks.RUN_OWNER, limit=None) is None
    c = tasks.add(board, {"title": "C"})
    assert board.begin_run(c.item_id, from_statuses=("open",), owner_id=tasks.RUN_OWNER, limit=1) is None
    _refused("waits", tasks.complete, board, {"item_id": b.item_id})


def test_the_order_and_the_short_ids(board):
    ids = [tasks.add(board, {"title": title}).item_id for title in ("A", "B", "C")]
    tasks.move(board, {"item_id": ids[2], "before_id": ids[0].removeprefix("wi_")[:8]})
    assert _titles(board) == ["C", "A", "B"]
    tasks.move(board, {"item_id": ids[2]})
    assert _titles(board) == ["A", "B", "C"]
    _refused("task_missing", tasks.item_of, board, "wi_")  # the beginning of more than one


def test_limits_are_checked_and_can_be_taken_away(board):
    assert tasks.limits(board.settings()) == {"max_parallel": 3, "budget_usd": None, "auto_start": False, "agent_accepts": False}
    for wrong in ({"max_parallel": 0}, {"max_parallel": 21}, {"max_parallel": True}, {"budget_usd": -1}, {"budget_usd": 0.001}, {"budget_usd": float("nan")}, {"budget_usd": "5"}, {"auto_start": 1}):
        _refused("invalid", tasks.checked_settings, wrong)
    board.save_settings(tasks.checked_settings({"budget_usd": 5, "auto_start": True}))
    board.save_settings(tasks.checked_settings({"budget_usd": 0}))
    assert tasks.limits(board.settings())["budget_usd"] is None and tasks.limits(board.settings())["auto_start"] is True


def test_an_agent_cannot_fill_the_board(board, monkeypatch):
    monkeypatch.setattr(tasks, "AGENT_TASKS_MAX", 2)
    for title in "ab":
        tasks.add(board, {"title": title}, made_by="local_1")
    with pytest.raises(BoardError, match="unfinished tasks"):
        tasks.add(board, {"title": "c"}, made_by="local_1")
    assert tasks.add(board, {"title": "by a person"}).title == "by a person"


def test_an_agent_cannot_fill_the_board_by_splitting(board, monkeypatch):
    monkeypatch.setattr(tasks, "AGENT_TASKS_MAX", 3)
    item = tasks.add(board, {"title": "Whole"}, made_by="local_1")
    _refused("too_many_tasks", tasks.split, board, {"item_id": item.item_id, "parts": ["a", "b", "c"], "made_by": "local_1"})
    tasks.split(board, {"item_id": item.item_id, "parts": ["a", "b"], "made_by": "local_1"})
    _refused("invalid", tasks.split, board, {"item_id": item.item_id, "parts": ["x"] * (tasks.PARTS_MAX + 1)})


def test_a_part_does_not_wait_for_what_waits_for_the_whole(board):
    whole = tasks.add(board, {"title": "Whole"})
    after = tasks.add(board, {"title": "After", "depends_on": [whole.item_id]})
    tasks.split(board, {"item_id": whole.item_id, "parts": ["One", "Two"]})
    one, two = tasks.children(board.list_items(), whole.item_id)
    # One waits for After, After for Whole, and Whole is done with its parts: none would ever start.
    _refused("cycle", tasks.edit, board, {"item_id": one.item_id, "depends_on": [after.item_id]})
    _refused("cycle", tasks.edit, board, {"item_id": one.item_id, "depends_on": [whole.item_id]})
    _refused("cycle", tasks.add, board, {"title": "Three", "parent_id": whole.item_id, "depends_on": [after.item_id]})
    assert tasks.edit(board, {"item_id": one.item_id, "depends_on": [two.item_id]}).depends_on == (two.item_id,)


def test_what_the_whole_waits_for_holds_for_its_parts(board):
    first, second, whole = (tasks.add(board, {"title": title}) for title in ("First", "Second", "Whole"))
    tasks.split(board, {"item_id": whole.item_id, "parts": ["One"]})
    tasks.edit(board, {"item_id": whole.item_id, "depends_on": [first.item_id]})
    [one] = tasks.children(board.list_items(), whole.item_id)
    assert one.depends_on == (first.item_id,)
    two = tasks.add(board, {"title": "Two", "parent_id": whole.item_id, "depends_on": [one.item_id]})
    assert set(two.depends_on) == {one.item_id, first.item_id}
    tasks.edit(board, {"item_id": whole.item_id, "depends_on": [second.item_id]})
    assert set(board.get_item(two.item_id).depends_on) == {one.item_id, second.item_id}


def test_a_worker_with_a_lease_gets_no_split_task_and_changes_no_run_of_the_board(board):
    whole = tasks.add(board, {"title": "Whole"})
    tasks.split(board, {"item_id": whole.item_id, "parts": ["One"]})
    assert [item.title for item in board.list_ready_items()] == ["One"]
    assert board.claim(whole.item_id, "worker") is None
    [one] = tasks.children(board.list_items(), whole.item_id)
    board.begin_run(one.item_id, from_statuses=("open",), owner_id=tasks.RUN_OWNER, limit=None)
    assert "started from the board" in tasks.lease_refusal(board, one.item_id)


def test_a_failed_task_that_was_split_is_in_parts(board):
    item = tasks.add(board, {"title": "Whole"})
    board.transition(item.item_id, "blocked")
    board.edit_item(item.item_id, metadata={"run": {"where": "conversation", "problem": "failed", "problem_text": "no"}})
    split = tasks.split(board, {"item_id": item.item_id, "parts": ["One"]})
    assert service._state(split, [], None, False) == "split"


def test_a_board_of_the_released_version_keeps_its_tasks(tmp_path):
    from openprogram.state.relational import open_relational_store
    from openprogram.state.store.project.work_board import _WORK_BOARD_MIGRATIONS

    path = tmp_path / "work_board.sqlite"
    old = open_relational_store("work_board", path)
    old.apply_migrations("work_board", _WORK_BOARD_MIGRATIONS[:1])
    for item_id, status, priority, created, metadata in (
            ("s1:a", "open", 0, 2.0, '{"swarm_id": "s1", "role": "coder"}'), ("s1:b", "open", 5, 3.0, "{}"),
            ("wi_1", "in_progress", 0, 1.0, "{}"), ("wi_2", "review", 0, 1.5, "{}")):
        old.execute("INSERT INTO work_items (item_id, title, status, priority, owner_id, metadata_json, lease_expires_at, created_at, "
                    "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (item_id, item_id, status, priority, "w" if status == "in_progress" else None, metadata,
                     9e12 if status == "in_progress" else None, created, created))
    old.close()
    with ProjectWorkBoard(path) as board:
        assert _titles(board) == ["s1:b", "wi_1", "wi_2", "s1:a"]
        assert [service._state(item, [], None, False) for item in board.list_items()] == ["ready", "claimed", "review", "ready"]
        assert tasks.limits(board.settings())["auto_start"] is False
        tasks.move(board, {"item_id": "s1:a", "before_id": "wi_1"})
        assert _titles(board) == ["s1:b", "s1:a", "wi_1", "wi_2"]


def test_every_refusal_is_said_in_both_languages():
    import re

    folder = Path(tasks.__file__).parent
    for name in ("tasks.py", "service.py"):
        source = (folder / name).read_text(encoding="utf-8")
        for raised in re.finditer(r"raise BoardError\(", source):
            sentence = source[raised.start():raised.start() + 700].split("\n\n")[0]
            if 'BoardError("invalid", str(exc))' in sentence:
                continue
            following = sentence.split("raise BoardError(", 2)[1]
            assert re.search(r"[\u4e00-\u9fff]", following), following[:120]


def test_every_state_has_its_words_in_each_client():
    root = Path(__file__).resolve().parents[4]
    web = (root / "apps/web/lib/projects/project-board.ts").read_text(encoding="utf-8")
    from openprogram.interfaces.cli.commands.conversations.board import STATE_WORDS

    for state in service.STATES:
        assert f'case "{state}": return text(' in web, state
        assert state in STATE_WORDS, state
    assert set(service._GROUP_OF.values()) == {*service.GROUPS, "removed"}
