"""The board's work against real conversations, git worktrees and executions; only the model is a stub."""
from __future__ import annotations

import asyncio
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from openprogram.programs.tools.planning.work_board import runs, service, tasks
from openprogram.programs.tools.planning.work_board.tasks import BoardError
from openprogram.runtime.context.session_database import SessionDB
from openprogram.runtime.conversation import turn_runtime as turns
from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.state.store.project import project_store
from openprogram.state.store.project.work_board import close_work_boards
from tests.component.channels.test_channels_dispatch_inbound import (  # noqa: F401 - fixtures
    make_delta_stream,
    stub_agent_profile,
    stub_model,
    stub_routing,
)


def _git(folder: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True, timeout=60, check=True)
    return done.stdout.strip()


def _until(found, what: str, seconds: float = 40):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if value := found():
            return value
        time.sleep(0.05)
    raise AssertionError(f"not reached: {what}")


class Model:
    """What the stubbed model does in a turn: ``work(folder, text)`` and then its answer."""

    def __init__(self) -> None:
        self.answer = "Done: it works."
        self.gate: threading.Event | None = None
        self.prompts: list[str] = []
        #: What went to the model beside each prompt; the conversation does not show it.
        self.notes: list[str] = []
        self.work = None
        self.error: Exception | None = None


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch):
    state = Model()
    real = turns._run_loop_blocking

    def loop(*, req, history, on_event, cancel_event, **_):
        from openprogram.state.worktree.manager import get_manager

        state.notes.append(req.application_note or "")
        state.prompts.append(req.user_text)
        while state.gate is not None and not state.gate.wait(0.05):
            if cancel_event is not None and cancel_event.is_set():
                break
        if state.error is not None:
            raise state.error
        if state.work is not None:
            worktree = get_manager().find_active_for_session(req.session_id, None)
            state.work(Path(worktree.worktree_path) if worktree else None, req.user_text)
        return real(req=req, history=history, on_event=on_event, cancel_event=cancel_event,
                    stream_fn=make_delta_stream([state.answer]))

    with patch.object(turns, "_run_loop_blocking", loop):
        yield state


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_routing, model):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    db = SessionDB(tmp_path / "sessions.sqlite")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    close_work_boards()
    runs._budgets.clear()
    folder = tmp_path / "code"
    folder.mkdir()
    _git(folder, "init", "-q", "-b", "main")
    _git(folder, "config", "user.email", "t@example.com")
    _git(folder, "config", "user.name", "T")
    (folder / "a.txt").write_text("one\n", encoding="utf-8")
    _git(folder, "add", "-A")
    _git(folder, "commit", "-q", "-m", "first")
    made = project_store.resolve_project(folder)
    yield made
    _until(lambda: not runs.Running().ids, "every run ended")
    _until(lambda: not any(t.name == "project-board" for t in threading.enumerate()), "the board's threads ended")
    close_work_boards()


def _add(project, title: str, **args) -> str:
    return service.act(project.id, "add", {"title": title, **args})["item_id"]


def _row(project, item_id: str) -> dict:
    return next(row for row in service.view(project.id)["items"] if row["id"] == item_id)


def _reach(project, item_id: str, state: str) -> dict:
    try:
        return _until(lambda: (row := _row(project, item_id))["state"] == state and row, f"{item_id} is {state}")
    except AssertionError as late:
        row = _row(project, item_id)
        raise AssertionError(f"{late}; it is {row['state']}: {row['problem_text']}") from None


def test_a_started_task_works_in_its_own_worktree_and_is_merged_when_it_is_accepted(project, model):
    first, second = _add(project, "Write b", description="Put two into b.txt."), None
    second = _add(project, "Write c", depends_on=[first])
    assert _row(project, second)["state"] == "waiting"
    with pytest.raises(BoardError) as waits:
        service.act(project.id, "start", {"item_id": second})
    assert waits.value.code == "waits"

    model.work = lambda folder, text: (folder / "b.txt").write_text("two\n", encoding="utf-8")
    started = service.act(project.id, "start", {"item_id": first})
    assert started["session_id"]
    row = _reach(project, first, "review")
    assert row["result"] == "Done: it works." and row["changes"]["names"] == ["b.txt"]
    # The conversation shows the task as it was written; how to work on it goes beside the message.
    assert model.prompts[0] == "Write b\n\nPut two into b.txt." and "Do not merge it" in model.notes[0]
    assert not (Path(project.path) / "b.txt").exists()

    service.act(project.id, "accept", {"item_id": first})
    assert (Path(project.path) / "b.txt").read_text(encoding="utf-8") == "two\n"
    done = _row(project, first)
    assert done["state"] == "done" and done["changes"]["worktree_status"] == "merged"
    assert _row(project, second)["state"] == "ready"
    service.act(project.id, "start", {"item_id": second})
    _reach(project, second, "review")
    # The next task is told what the one it builds on reported.
    assert "Write b: Done: it works." in model.notes[1]


def test_an_accepted_task_names_the_results_git_ignores(project, model):
    folder = Path(project.path)
    (folder / ".gitignore").write_text("runs/\n", encoding="utf-8")
    _git(folder, "add", "-A")
    _git(folder, "commit", "-q", "-m", "ignore")

    def work(worktree, _text):
        (worktree / "runs").mkdir()
        (worktree / "runs" / "loss.txt").write_text("0.1", encoding="utf-8")
        (worktree / "b.txt").write_text("two\n", encoding="utf-8")

    model.work = work
    item = _add(project, "Train")
    service.act(project.id, "start", {"item_id": item})
    _reach(project, item, "review")
    service.act(project.id, "accept", {"item_id": item})
    changes = _row(project, item)["changes"]
    assert changes["worktree_status"] == "merged" and changes["names"] == ["b.txt"]
    assert changes["results"] == ["runs"] and changes["results_at"] == "trash"
    assert not Path(changes["path"]).exists() and not (folder / "runs").exists()


def test_the_worktree_of_a_task_is_prepared_for_its_conversation(project, model, monkeypatch):
    from openprogram.host import project_commands
    from openprogram.state.facts.execution import current_session_id

    prepared = []
    monkeypatch.setattr(project_commands, "prepare_new", lambda folder: prepared.append((folder, current_session_id())))
    task = _add(project, "Write b")
    session_id = service.act(project.id, "start", {"item_id": task})["session_id"]
    _reach(project, task, "review")
    [(folder, owner)] = prepared
    assert (Path(folder) / "a.txt").is_file() and folder != project.path and owner == session_id


def test_what_does_not_fit_is_queued_and_starts_when_a_place_is_free(project, model):
    service.act(project.id, "settings", {"max_parallel": 1})
    model.gate = threading.Event()
    one, two = _add(project, "One"), _add(project, "Two")
    service.act(project.id, "start", {"item_id": one})
    service.act(project.id, "start", {"item_id": two})
    view = service.view(project.id)
    assert [row["state"] for row in view["items"]] == ["working", "queued"] and view["held"] == "parallel"
    model.gate.set()
    _reach(project, one, "review")
    _reach(project, two, "review")


def test_a_stopped_task_goes_on_in_its_conversation(project, model):
    model.gate = threading.Event()
    item = _add(project, "Long")
    session = service.act(project.id, "start", {"item_id": item})["session_id"]
    _until(lambda: model.prompts, "the turn runs")
    service.act(project.id, "stop", {"item_id": item})
    assert _reach(project, item, "stopped")["group"] == "attention"
    model.gate.set()
    _until(lambda: not runs.Running().ids, "the stopped run has ended")
    assert service.act(project.id, "continue", {"item_id": item})["session_id"] == session
    _reach(project, item, "review")
    service.act(project.id, "send_back", {"item_id": item, "note": "Also write the tests."})
    _reach(project, item, "review")
    assert model.prompts[-1] == "Also write the tests."


def test_a_failed_run_says_why_and_can_start_again(project, model):
    model.error = RuntimeError("the provider is away")
    item = _add(project, "Fails")
    service.act(project.id, "start", {"item_id": item})
    row = _reach(project, item, "failed")
    assert row["problem_text"]
    model.error = None
    service.act(project.id, "start", {"item_id": item})
    _reach(project, item, "review")


def test_an_end_that_nobody_was_told_about_is_found_when_the_board_is_read(project, model, monkeypatch):
    # A Worker that is stopping settles nothing: the next one finds the end.
    monkeypatch.setattr(runs, "execution_ended", lambda *_: None)
    item = _add(project, "Cut off")
    session = service.act(project.id, "start", {"item_id": item})["session_id"]
    _until(lambda: not runs.Running().sessions.get(session), "the run has ended")
    assert (row := _row(project, item))["state"] == "review", row["problem_text"]

    class Gone:
        status, execution_id, terminal_at, reason_code = ExecutionStatus.INTERRUPTED, "x", 1.0, "worker_restart"
        session_id, parent_execution_id = session, None

    board = tasks.board_of(project.id)
    board.begin_run(item, from_statuses=("review",), owner_id=tasks.RUN_OWNER, limit=None)
    monkeypatch.setattr(runs, "_last_execution", lambda _item: Gone)
    assert _row(project, item)["state"] == "interrupted"


def test_a_deleted_conversation_leaves_the_task_to_start_again(project, model):
    from openprogram.runtime.context.session_database import default_db

    model.error = RuntimeError("no")
    item = _add(project, "Lost")
    session = service.act(project.id, "start", {"item_id": item})["session_id"]
    _reach(project, item, "failed")
    default_db().delete_session(session)
    row = _row(project, item)
    assert row["state"] == "conversation_deleted" and row["session_id"] is None
    model.error = None
    again = service.act(project.id, "start", {"item_id": item})["session_id"]
    assert again and again != session
    _reach(project, item, "review")


def test_a_conflict_is_said_and_the_task_stays_in_review(project, model):
    model.work = lambda folder, text: (folder / "a.txt").write_text("theirs\n", encoding="utf-8")
    item = _add(project, "Change a")
    service.act(project.id, "start", {"item_id": item})
    _reach(project, item, "review")
    (Path(project.path) / "a.txt").write_text("mine\n", encoding="utf-8")
    _git(Path(project.path), "commit", "-qam", "mine")
    with pytest.raises(BoardError) as conflict:
        service.act(project.id, "accept", {"item_id": item})
    assert conflict.value.code == "merge_conflict"
    assert (row := _row(project, item))["state"] == "review", row["problem_text"]
    assert (Path(project.path) / "a.txt").read_text(encoding="utf-8") == "mine\n"
    # Kept as a branch instead: the task is done and nothing is lost.
    service.act(project.id, "accept", {"item_id": item, "merge": False})
    assert _row(project, item)["changes"]["worktree_status"] == "kept"


def test_ready_tasks_start_by_themselves_until_the_cost_limit(project, model, monkeypatch):
    monkeypatch.setattr(runs, "run_cost", lambda item: 1.0 if item.session_id else 0.0)
    service.act(project.id, "settings", {"auto_start": True, "budget_usd": 1.0, "max_parallel": 1})
    one = _add(project, "One")
    _reach(project, one, "review")
    two = _add(project, "Two")
    _until(lambda: not any(t.name == "project-board" for t in threading.enumerate()), "the board looked")
    view = service.view(project.id)
    assert view["held"] == "budget" and _row(project, two)["state"] == "ready"
    with pytest.raises(BoardError) as over:
        service.act(project.id, "start", {"item_id": two})
    assert over.value.code == "budget"
    service.act(project.id, "settings", {"budget_usd": None})
    _reach(project, two, "review")


def test_the_coordinator_is_told_what_it_can_start(project, model):
    item = _add(project, "First")
    second = _add(project, "Second", depends_on=[item])
    session = service.act(project.id, "plan", {"goal": "Build the thing"})["session_id"]
    assert "Build the thing" in _until(lambda: model.prompts, "the coordinator's turn")[0]
    _until(lambda: not runs.Running().ids, "the coordinator's turn ended")
    assert service.view(project.id)["coordinator"]["session_id"] == session
    service.act(project.id, "start", {"item_id": item})
    _reach(project, item, "review")
    service.act(project.id, "accept", {"item_id": item})
    told = _until(lambda: [p for p in model.prompts if "accepted task" in p], "the coordinator is told")
    assert second in told[0]
    _until(lambda: not runs.Running().ids, "its turn ended")
    service.act(project.id, "stop_all", {})
    assert service.view(project.id)["coordinator"] is None


def test_reading_a_project_without_a_board_makes_none(project):
    view = service.view(project.id)
    assert view["items"] == [] and view["project"]["worktrees"] is True
    assert not tasks.exists(project.id)


def _from_a_turn(project, model, call) -> dict:
    """Run ``call`` inside a turn of a conversation in the project, as a tool call runs; what it gave."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.turn_admission.owner_turn import start_owner_turn

    default_db().create_session("local_caller", "main", title="Caller", project_id=project.id)
    found: dict = {}

    def work(_folder, text: str) -> None:
        if text == "caller":
            found["value"] = call()

    model.work = work
    start_owner_turn("local_caller", "main", "caller")
    return _until(lambda: found, "the caller's turn")["value"]


def test_an_agent_starts_a_task_as_its_own_sub_agent(project, model, monkeypatch):
    from openprogram.programs.tools.planning.work_board.work_board import _work_board_impl
    from openprogram.runtime.jobs.runner import shutdown_runner

    shutdown_runner(wait=True)
    # The runner of Jobs belongs to a Worker, which this process stands for.
    monkeypatch.setattr("openprogram.host.worker.lock.is_held_by", lambda _pid: True)
    item = _add(project, "By an agent", worktree=False)
    try:
        answer = _from_a_turn(project, model, lambda: _work_board_impl("start", item_id=item))
        assert not answer.is_error, answer.text
        row = _reach(project, item, "review")
        assert row["where"] == "sub_agent" and row["session_id"] == "local_caller" and row["result"] == "Done: it works."
        # The person accepts, unless the board lets the coordinator do it.
        refused = _work_board_impl("accept", project_id=project.id, item_id=item)
        assert refused.is_error and "person accepts" in refused.text
        assert "result is accepted" in _work_board_impl(
            "transition", project_id=project.id, item_id=item, status="done").text
        service.act(project.id, "settings", {"agent_accepts": True})
        assert not _work_board_impl("send_back", project_id=project.id, item_id=item, note="Once more").is_error
        assert _row(project, item)["state"] == "sent_back"
        _until(lambda: not runs.Running().ids, "every run ended")
    finally:
        shutdown_runner(wait=True)


def test_an_agent_that_accepts_tasks_merges_only_what_waits_to_be_accepted(project, model):
    from openprogram.programs.tools.files.worktree import worktree_discard, worktree_merge
    from openprogram.programs.tools.planning.work_board.work_board import _work_board_impl
    from openprogram.state.worktree.manager import get_manager

    model.work = lambda folder, text: folder and (folder / "b.txt").write_text("two\n", encoding="utf-8")
    item = _add(project, "Write b")
    service.act(project.id, "start", {"item_id": item})
    _reach(project, item, "review")
    worktree = runs._worktree(tasks.item_of(tasks.board_of(project.id), item))
    _git(Path(worktree.worktree_path), "add", "-A")
    _git(Path(worktree.worktree_path), "commit", "-q", "-m", "two")

    def run(tool, **args) -> str:
        return asyncio.run(tool.execute("c", {"worktree_id": worktree.id, **args}, None, None)).content[0].text

    def call():
        refused = run(worktree_merge)
        service.act(project.id, "settings", {"agent_accepts": True})
        discard = run(worktree_discard, force=True)
        merged = run(worktree_merge)
        return refused, discard, merged, _work_board_impl("accept", item_id=item)

    refused, discard, merged, accepted = _from_a_turn(project, model, call)
    assert "not_yours" in refused and "not_yours" in discard
    assert get_manager().get_worktree(worktree.id).status.value == "merged", merged
    assert (Path(project.path) / "b.txt").read_text(encoding="utf-8") == "two\n"
    assert not accepted.is_error and _row(project, item)["state"] == "done"


def test_an_agent_takes_a_task_itself_and_reports(project, model):
    from openprogram.programs.tools.planning.work_board.work_board import _work_board_impl

    item = _add(project, "Mine")

    def call():
        taken = _work_board_impl("take", item_id=item)
        seen = _row(project, item)["state"]
        return taken, seen, _work_board_impl("report", item_id=item, note="I did it.")

    taken, seen, reported = _from_a_turn(project, model, call)
    assert not taken.is_error and seen == "working" and not reported.is_error
    row = _row(project, item)
    assert row["state"] == "review" and row["result"] == "I did it."
    assert "Mine" in _work_board_impl("board", project_id=project.id).text


def test_what_a_limited_callers_agent_writes_waits_for_a_person(project, monkeypatch):
    from openprogram.programs.tools.planning.work_board.work_board import _work_board_impl
    from openprogram.runtime.agent.turns import request

    started: list[str] = []
    monkeypatch.setattr(runs, "start", lambda _project, item: started.append(tasks.board_of(project.id).get_item(item).title))
    monkeypatch.setattr(runs, "pump_soon", lambda _project: None)
    service.act(project.id, "settings", {"auto_start": True, "max_parallel": 8})
    tiers = {"The owner's agent": "owner", "A key's agent": "paired"}
    for title, tier in tiers.items():
        monkeypatch.setattr(request, "get_turn_request", lambda tier=tier: SimpleNamespace(authority_tier=tier))
        for action in ("add", "create"):
            assert not _work_board_impl(action, project_id=project.id, title=f"{title}: {action}").is_error
    runs.pump(project.id)
    assert started == ["The owner's agent: add", "The owner's agent: create"]


# ── what must not be lost, and what happens in between ───────────────


def _commit_in_worktree(folder: Path, text: str) -> None:
    (folder / "b.txt").write_text("two\n", encoding="utf-8")
    _git(folder, "add", "-A")
    _git(folder, "commit", "-q", "-m", "b")


def _reviewed(project, model, work=_commit_in_worktree) -> tuple[str, object]:
    """A task whose agent did ``work``, and its worktree."""
    from openprogram.state.worktree.manager import get_manager

    model.work = work
    item = _add(project, "Write b")
    service.act(project.id, "start", {"item_id": item})
    _reach(project, item, "review")
    model.work = None
    run = tasks.run_of(tasks.board_of(project.id).get_item(item))
    return item, get_manager().get_worktree(run["worktree_id"])


def test_work_that_waits_for_days_is_not_cleaned_up(project, model):
    from openprogram.state.worktree.manager import get_manager
    from openprogram.state.worktree.types import WorktreeStatus

    item, worktree = _reviewed(project, model)
    empty = get_manager().create_worktree(project.path, label="nothing in it")
    later = time.time() + 10 * 86_400
    assert get_manager().gc_abandoned_worktrees(now=later) == [empty.id]
    assert get_manager().get_worktree(worktree.id).status == WorktreeStatus.ACTIVE
    service.act(project.id, "accept", {"item_id": item})
    assert (Path(project.path) / "b.txt").read_text(encoding="utf-8") == "two\n"


def test_a_worktree_whose_folder_was_deleted_keeps_its_commits(project, model):
    item, worktree = _reviewed(project, model)
    shutil.rmtree(worktree.worktree_path)
    assert _row(project, item)["changes"]["names"] == ["b.txt"]
    with pytest.raises(BoardError, match="branch") as gone:
        service.act(project.id, "accept", {"item_id": item})
    assert gone.value.code == "merge_failed" and gone.value.zh
    service.act(project.id, "accept", {"item_id": item, "merge": False})
    assert _row(project, item)["state"] == "done"
    assert _git(Path(project.path), "show", f"{worktree.branch_name}:b.txt") == "two"


def test_work_on_another_branch_of_the_worktree_is_not_reported_as_merged(project, model):
    def elsewhere(folder: Path, text: str) -> None:
        _git(folder, "switch", "-q", "-c", "feature")
        _commit_in_worktree(folder, text)

    item, _worktree = _reviewed(project, model, elsewhere)
    with pytest.raises(BoardError, match="feature"):
        service.act(project.id, "accept", {"item_id": item})
    assert _row(project, item)["state"] == "review"


def test_a_merge_the_person_has_begun_is_left_alone(project, model):
    item, _worktree = _reviewed(project, model)
    folder = Path(project.path)
    _git(folder, "switch", "-q", "-c", "other")
    (folder / "a.txt").write_text("other\n", encoding="utf-8")
    _git(folder, "commit", "-qam", "other")
    _git(folder, "switch", "-q", "main")
    (folder / "a.txt").write_text("mine\n", encoding="utf-8")
    _git(folder, "commit", "-qam", "mine")
    subprocess.run(["git", "merge", "other"], cwd=folder, capture_output=True, timeout=60)
    begun = _git(folder, "rev-parse", "MERGE_HEAD")
    with pytest.raises(BoardError, match="merge is not finished"):
        service.act(project.id, "accept", {"item_id": item})
    assert _git(folder, "rev-parse", "MERGE_HEAD") == begun and _row(project, item)["state"] == "review"


def test_a_merge_works_where_git_knows_no_name(project, model, monkeypatch, tmp_path):
    folder = Path(project.path)
    item, _worktree = _reviewed(project, model, lambda work, text: (work / "b.txt").write_text("two\n", encoding="utf-8"))
    (folder / "c.txt").write_text("three\n", encoding="utf-8")
    _git(folder, "add", "-A")
    _git(folder, "commit", "-q", "-m", "c")
    for name in ("user.name", "user.email"):
        _git(folder, "config", "--unset", name)
    _git(folder, "config", "user.useConfigOnly", "true")
    nothing = tmp_path / "none"
    nothing.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(nothing))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    service.act(project.id, "accept", {"item_id": item})
    assert (folder / "b.txt").exists() and (folder / "c.txt").exists()


def test_a_merge_that_ended_with_its_process_can_be_made_again(project, model):
    from openprogram.state.worktree.store import save_worktree
    from openprogram.state.worktree.types import WorktreeStatus

    item, worktree = _reviewed(project, model)
    worktree.status = WorktreeStatus.COMMITTING
    save_worktree(worktree)
    service.act(project.id, "accept", {"item_id": item})
    assert (Path(project.path) / "b.txt").exists()


def test_a_task_stopped_while_its_conversation_is_opened_does_not_run(project, model, monkeypatch):
    from openprogram.host import project_commands

    item = _add(project, "Slow to open")
    monkeypatch.setattr(project_commands, "prepare_new",
                        lambda _folder: service.act(project.id, "stop", {"item_id": item}) and None)
    service.act(project.id, "start", {"item_id": item})
    row = _row(project, item)
    assert row["state"] == "stopped" and not row["problem_text"] and model.prompts == []
    monkeypatch.setattr(project_commands, "prepare_new", lambda _folder: None)
    service.act(project.id, "start", {"item_id": item})
    _reach(project, item, "review")


def test_a_start_that_a_restart_cut_off_is_interrupted_and_can_go_on(project, model):
    item = _add(project, "Cut off early")
    # The Worker ended between taking the task and opening its conversation.
    tasks.board_of(project.id).begin_run(item, from_statuses=("open",), owner_id=tasks.RUN_OWNER, limit=None)
    row = _row(project, item)
    assert row["state"] == "interrupted" and "before the work began" in row["problem_text"] and row["problem_text_zh"]
    service.act(project.id, "continue", {"item_id": item})
    _reach(project, item, "review")


def test_opening_the_board_after_a_restart_goes_on_with_the_queue(project, model):
    item = _add(project, "Queued before")
    tasks.board_of(project.id).edit_item(item, metadata={"queued": {"at": 1.0}})
    assert _row(project, item)["state"] in ("queued", "starting", "working", "review")
    _reach(project, item, "review")


def test_a_repository_without_a_commit_works_in_its_folder(project, model, tmp_path):
    folder = tmp_path / "fresh"
    folder.mkdir()
    _git(folder, "init", "-q")
    fresh = project_store.resolve_project(folder)
    item = _add(fresh, "First file")
    service.act(fresh.id, "start", {"item_id": item})
    assert _reach(fresh, item, "review")["changes"] is None


def test_a_project_whose_folder_is_gone_says_so(project, model, tmp_path):
    folder = tmp_path / "away"
    folder.mkdir()
    away = project_store.resolve_project(folder)
    item = _add(away, "Nowhere to work")
    shutil.rmtree(folder)
    service.act(away.id, "start", {"item_id": item})
    row = _row(away, item)
    assert row["state"] == "not_started" and str(away.path) in row["problem_text"] and row["session_id"] is None
    with pytest.raises(BoardError) as refused:
        service.act(away.id, "plan", {"goal": "x"})
    assert refused.value.code == "folder_missing"


def test_a_reopened_task_keeps_its_report_and_the_next_run_is_told(project, model):
    item, _worktree = _reviewed(project, model)
    service.act(project.id, "accept", {"item_id": item})
    service.act(project.id, "reopen", {"item_id": item})
    assert _row(project, item)["result"] == "Done: it works."
    service.act(project.id, "start", {"item_id": item})
    _reach(project, item, "review")
    assert "An earlier run of this task reported:\nDone: it works." in model.notes[-1]


def test_two_windows_start_a_task_once(project, model):
    item = _add(project, "Once")
    said: list = []

    def start():
        try:
            said.append(service.act(project.id, "start", {"item_id": item})["session_id"])
        except BoardError as refused:
            said.append(refused.code)

    windows = [threading.Thread(target=start) for _ in range(2)]
    for window in windows:
        window.start()
    for window in windows:
        window.join(60)
    _reach(project, item, "review")
    assert len(model.prompts) == 1 and len([one for one in said if str(one).startswith("local_")]) == 1


def test_the_coordinator_is_not_opened_twice(project, model):
    model.gate = threading.Event()
    first = service.act(project.id, "plan", {"goal": "Build it"})["session_id"]
    with pytest.raises(BoardError) as busy:
        service.act(project.id, "plan", {"goal": "Build it", "agent": "main"})
    assert busy.value.code == "busy"
    assert service.view(project.id)["coordinator"]["session_id"] == first
    model.gate.set()
    _until(lambda: not runs.Running().ids, "its turn ended")


def test_a_worker_that_is_gone_gives_its_place_back(project):
    board = tasks.board_of(project.id)
    item = _add(project, "Leased")
    board.claim(item, "worker-1", lease_seconds=1)
    assert _row(project, item)["state"] == "claimed"
    board._store.execute("UPDATE work_items SET lease_expires_at = 1 WHERE item_id = ?", (item,))
    view = service.view(project.id)
    assert view["running"] == 0 and view["items"][0]["state"] == "ready"
