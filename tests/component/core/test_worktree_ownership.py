"""Which worktree a lookup without a branch finds, and whose worktrees the agent's tools act on.

Every test drives a real temporary git repository.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.programs.tools.files.worktree import (
    worktree_create,
    worktree_discard,
    worktree_keep,
    worktree_list,
    worktree_merge,
)
from openprogram.runtime.execution.run_control.binding import (
    reset_current_session_id,
    set_current_session_id,
)
from openprogram.state.worktree.manager import WorktreeManager
from openprogram.state.worktree.types import WorktreeStatus
from tests.component.core.test_worktree_branch_e2e import (  # noqa: F401 - fixtures
    _git,
    _tool_text,
    repo,
    state,
)

ACTIONS = {
    "worktree_merge": (worktree_merge, {}, WorktreeStatus.MERGED),
    "worktree_discard": (worktree_discard, {"force": True}, WorktreeStatus.DISCARDED),
    "worktree_keep": (worktree_keep, {}, WorktreeStatus.KEPT),
}


@pytest.fixture
def on_branch(state, monkeypatch):  # noqa: F811
    """Conversation ``s1``, whose running turn is on branch ``b1``."""
    monkeypatch.setattr("openprogram.state.worktree.store.current_branch_for",
                        lambda sid: "b1" if sid == "s1" else None)
    token = set_current_session_id("s1")
    yield WorktreeManager()
    reset_current_session_id(token)


def _started_by(monkeypatch, **children: str) -> None:
    """``children``: a conversation and the one whose agent started it."""
    database = SimpleNamespace(
        get_session_meta=lambda sid: {"spawned_from_session": children[sid]} if sid in children else {},
        get_session=lambda _sid: {})
    monkeypatch.setattr("openprogram.programs.tools.planning.work_board.tasks.project_store.project_for_session",
                        lambda _sid: None)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: database)


# --- the branch a lookup is for ----------------------------------------------


def test_a_lookup_without_a_branch_is_for_the_current_one(on_branch, repo):  # noqa: F811
    own = on_branch.create_worktree(str(repo), label="own", parent_session="s1", parent_branch="b1")
    assert on_branch.find_active_for_session("s1").id == own.id
    assert on_branch.find_active_for_session("s1", None) is None

    shared = on_branch.create_worktree(str(repo), label="all", parent_session="s1")
    assert on_branch.find_active_for_session("s1").id == own.id
    # ``None`` says that there is no branch: only a conversation-wide worktree serves it.
    assert on_branch.find_active_for_session("s1", None).id == shared.id


def test_worktree_create_refuses_a_second_one_for_the_branch(on_branch, repo):  # noqa: F811
    own = on_branch.create_worktree(str(repo), label="own", parent_session="s1", parent_branch="b1")
    answer = _tool_text(worktree_create, {"source_repo": str(repo), "label": "again"})
    assert "already_active" in answer and own.id in answer
    assert [wt.id for wt in on_branch.list_worktrees()] == [own.id]


def test_worktree_create_serves_a_branch_beside_another_ones_worktree(on_branch, repo):  # noqa: F811
    on_branch.create_worktree(str(repo), label="other", parent_session="s1", parent_branch="b2")
    answer = _tool_text(worktree_create, {"source_repo": str(repo), "label": "mine"})
    made = on_branch.find_active_for_session("s1", "b1")
    assert made is not None and made.id in answer


@pytest.mark.parametrize(("branch_id", "label"), [(None, "own"), ("b1", "own"), ("b2", "beside")])
def test_a_turn_works_in_the_worktree_of_its_branch(on_branch, repo, branch_id, label):  # noqa: F811
    from openprogram.runtime.conversation.turn_runtime.turn_context import worktree_for_turn

    made = {
        "own": on_branch.create_worktree(str(repo), label="own", parent_session="s1", parent_branch="b1"),
        "beside": on_branch.create_worktree(str(repo), label="beside", parent_session="s1", parent_branch="b2"),
    }
    assert worktree_for_turn(SimpleNamespace(session_id="s1", branch_id=branch_id)).id == made[label].id


@pytest.mark.parametrize(("sent_on", "label"), [({}, "own"), ({"branch_id": "b2"}, "beside")])
def test_commit_message_reads_the_worktree_of_the_branch(on_branch, repo, sent_on, label):  # noqa: F811
    from openprogram.runtime.commands.commit_message import _working_directory

    made = {
        "own": on_branch.create_worktree(str(repo), label="own", parent_session="s1", parent_branch="b1"),
        "beside": on_branch.create_worktree(str(repo), label="beside", parent_session="s1", parent_branch="b2"),
    }
    context = {"session_id": "s1", "cwd": str(repo), **sent_on}
    assert _working_directory(context) == Path(made[label].worktree_path)


@pytest.mark.parametrize(("branch", "commits"), [({}, False), ({"branch_id": "b1"}, False), ({"branch_id": "b2"}, True)])
def test_project_commits_leave_a_branch_in_its_worktree_alone(
    on_branch, repo, monkeypatch, branch, commits,  # noqa: F811
):
    from openprogram.state import project_commit

    monkeypatch.setattr(project_commit, "is_enabled", lambda: True)
    monkeypatch.setattr(project_commit, "_project_for", lambda _sid: SimpleNamespace(id="p", path=str(repo)))
    on_branch.create_worktree(str(repo), label="own", parent_session="s1", parent_branch="b1")
    head = _git(repo, "rev-parse", "HEAD")

    assert (project_commit.snapshot_baseline("s1", **branch) is not None) is commits
    (repo / "by-hand.txt").write_text("the person's\n")
    sha = project_commit.commit_turn_changes("s1", "edit", set(), **branch)
    assert (sha is not None) is commits
    assert (_git(repo, "rev-parse", "HEAD") != head) is commits


# --- where the rest of the turn works -----------------------------------------


def _turn(folder, *steps) -> list[str]:
    """What the steps answer in one turn that starts in ``folder``.

    A step is a tool call, run the way the agent loop runs it: every call in a context of its own."""
    from openprogram.state.worktree.context import current_worktree_path, set_worktree

    async def turn() -> list[str]:
        set_worktree(str(folder))
        answers = []
        for step in steps:
            tool, args = step(answers)
            result = await tool.execute("c", args, None, None)
            answers.append("".join(getattr(block, "text", "") for block in result.content))
        return [*answers, current_worktree_path()]

    return asyncio.run(turn())


def _write(name: str):
    from openprogram.programs.tools.files.write import write

    return lambda _answers: (write, {"file_path": name, "content": "x\n"})


def _end(tool, wt_id=None, **args):
    return lambda answers: (tool, {"worktree_id": wt_id or re.search(r"id=(wt_\w+)", answers[0]).group(1), **args})


@pytest.mark.parametrize("name", ["worktree_discard", "worktree_keep"])
def test_the_rest_of_the_turn_follows_the_worktree(on_branch, repo, monkeypatch, name):  # noqa: F811
    monkeypatch.setattr("openprogram.runtime.conversation.session_settings.workdir.project_workdir_for",
                        lambda _sid: repo)
    tool, args, _ = ACTIONS[name]
    *answers, folder = _turn(
        repo, lambda _answers: (worktree_create, {"source_repo": str(repo)}), _write("inside.txt"),
        _end(tool, **args), _write("after.txt"))
    assert not [answer for answer in answers if "error" in answer.lower()], answers
    assert not (repo / "inside.txt").exists()
    assert (repo / "after.txt").exists() and folder == str(repo)


def test_ending_a_helpers_worktree_leaves_the_turn_where_it_works(on_branch, repo, monkeypatch):  # noqa: F811
    _started_by(monkeypatch)
    helper = on_branch.create_worktree(str(repo), label="helper", parent_session="s1", parent_job="job_done")
    # The branch has no worktree: it works in the project folder before and after.
    answer, folder = _turn(repo, _end(worktree_merge, helper.id))
    assert "merged_into" in answer and folder == str(repo)


# --- whose worktree a tool acts on --------------------------------------------


@pytest.mark.parametrize("name", ACTIONS)
def test_a_tool_refuses_another_conversations_worktree(on_branch, repo, monkeypatch, name):  # noqa: F811
    _started_by(monkeypatch)
    tool, args, _ = ACTIONS[name]
    others = on_branch.create_worktree(str(repo), label="theirs", parent_session="s2")
    nobodys = on_branch.create_worktree(str(repo), label="by-command")
    for wt in (others, nobodys):
        answer = _tool_text(tool, {"worktree_id": wt.id, **args})
        assert answer.startswith(f"[{name} error] not_yours")
        assert on_branch.get_worktree(wt.id).status == WorktreeStatus.ACTIVE
        assert Path(wt.worktree_path).is_dir()


@pytest.mark.parametrize("name", ACTIONS)
@pytest.mark.parametrize("owner", ["s1", "child"])
def test_a_tool_acts_on_the_conversations_own_and_on_what_it_started(
    on_branch, repo, monkeypatch, name, owner,  # noqa: F811
):
    _started_by(monkeypatch, child="s1")
    tool, args, status = ACTIONS[name]
    # A sub-agent's worktree belongs to the conversation that started it, whichever branch that was on.
    wt = on_branch.create_worktree(str(repo), label="helper", parent_session=owner, parent_job="job_done",
                                   parent_branch="b2")
    answer = _tool_text(tool, {"worktree_id": wt.id, **args})
    assert "error" not in answer
    assert on_branch.get_worktree(wt.id).status == status


def test_the_owners_orchestrator_acts_on_any_worktree(on_branch, repo, monkeypatch):  # noqa: F811
    database = SimpleNamespace(get_session_meta=lambda _sid: {"agent_id": "session-manager"},
                               get_session=lambda _sid: {})
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: database)
    wt = on_branch.create_worktree(str(repo), label="theirs", parent_session="s2")
    assert "error" not in _tool_text(worktree_keep, {"worktree_id": wt.id})


def test_an_unknown_worktree_is_still_called_unknown(on_branch, monkeypatch):
    _started_by(monkeypatch)
    for name, (tool, args, _) in ACTIONS.items():
        assert "unknown worktree" in _tool_text(tool, {"worktree_id": "wt_none", **args}), name


def test_listing_all_worktrees_marks_those_of_other_conversations(on_branch, repo, monkeypatch):  # noqa: F811
    _started_by(monkeypatch)
    own = on_branch.create_worktree(str(repo), label="own", parent_session="s1", parent_branch="b1")
    others = on_branch.create_worktree(str(repo), label="theirs", parent_session="s2")

    assert others.id not in _tool_text(worktree_list, {})
    lines = _tool_text(worktree_list, {"scope": "all"}).splitlines()
    marked = {wt.id: "another conversation's" in next(line for line in lines if line.startswith(wt.id))
              for wt in (own, others)}
    assert marked == {own.id: False, others.id: True}
    # A word that is no scope does not widen the list.
    assert others.id not in _tool_text(worktree_list, {"scope": "session "})
    assert "unknown scope" in _tool_text(worktree_list, {"scope": "everything"})
