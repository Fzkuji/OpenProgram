"""How long snapshots and their marks stay: of a stopped turn, a private conversation, a first copy that was cut off."""
from __future__ import annotations

import asyncio
import contextvars
import json
import os
import threading
from types import SimpleNamespace

import pytest

from openprogram.runtime.conversation.rewinds.rewind import plan_rewind
from openprogram.state.store.snapshot import project_snapshots
from openprogram.state.store.snapshot.checkpoint import helpers
from openprogram.state.store.snapshot.project_snapshots import retention
from openprogram.state.store.snapshot.project_snapshots import store as snapshot_store
from tests.component.store.file_history.test_project_snapshots import (  # noqa: F401
    _command, _files, _put, _rewind_all, project,
)
from tests.component.store.file_history.test_snapshot_facts import MCP, _call, at_work  # noqa: F401
from tests.support.waiting import wait_until
from tests.unit.dag.test_rewind_modes import store  # noqa: F401
from tests.unit.dag.test_rewind_observed import _edit, _turn


def _marks():
    return list(project_snapshots.stores_folder().glob("*/running/*.json"))


def _changed(folder, session, change):
    before = project_snapshots.take(folder, session, "t", wait=60)
    change()
    return project_snapshots.record(before, tool="bash")


def _stored(folder):
    """Every content the snapshots of ``folder`` hold, also those that nothing names."""
    return project_snapshots.open_store(folder).stored.run("cat-file", "--batch-all-objects", "--batch").stdout


# --- a turn that was stopped --------------------------------------------------------------

@pytest.fixture
def held(monkeypatch):
    """Snapshots that are taken only once ``go`` is set; ``taking`` says that one is due."""
    held = SimpleNamespace(taking=threading.Event(), go=threading.Event())
    take = snapshot_store.ProjectSnapshots.take

    def late(self, *args, **options):
        held.taking.set()
        assert held.go.wait(30)
        return take(self, *args, **options)
    monkeypatch.setattr(snapshot_store.ProjectSnapshots, "take", late)
    yield held
    held.go.set()


def test_a_snapshot_finished_after_its_turn_was_stopped_leaves_no_mark(store, project, held):  # noqa: F811
    _put(project, {"a.txt": b"a\n"})
    held.go.set()
    project_snapshots.take(project, "s", "earlier", wait=60)
    [path.unlink() for path in _marks()]
    held.go.clear()
    held.taking.clear()
    with _turn(store, "u1", "a1", "ROOT"):
        helpers.begin_turn()
        context = contextvars.copy_context()
        edit = threading.Thread(target=context.run, args=(_edit, project / "a.txt", "b\n"))
        edit.start()
        assert held.taking.wait(30)
        helpers.finish_turn()  # Stop does not wait for the thread.
        held.go.set()
        edit.join(60)
    assert _marks() == []
    [row] = project_snapshots.usage()
    assert project_snapshots.delete(row["id"]) is True


def test_a_snapshot_whose_tool_was_stopped_before_it_ran_leaves_no_mark(store, at_work, tmp_path, held):  # noqa: F811
    from openprogram.state.worktree import context

    other = tmp_path / "other"
    _put(other, {"b.txt": b"b"})
    held.go.set()
    for folder in (at_work, other):
        project_snapshots.take(folder, "s", "earlier", wait=60)
    [path.unlink() for path in _marks()]

    async def stopped():
        call = asyncio.ensure_future(asyncio.to_thread(lambda: None))
        await call
        task = asyncio.ensure_future(_calling())
        assert await asyncio.to_thread(held.taking.wait, 30)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        held.go.set()

    async def _calling():
        from openprogram.runtime.tool_calls import unreported

        async with unreported.recorded(MCP, {}):
            raise AssertionError("the tool ran")

    with _turn(store, "u1", "a1", "ROOT"):
        helpers.begin_turn()
        _call(MCP, lambda: None)
        # The turn holds a snapshot of the other folder, so this one is the tool's own.
        token = context.set_worktree(str(other))
        held.taking.clear()
        held.go.clear()
        asyncio.run(stopped())
        context.reset_worktree(token)
        wait_until(lambda: len(_marks()) <= 1, timeout=30)
        helpers.finish_turn()
    assert _marks() == []


def test_a_turn_that_goes_on_after_a_pause_has_snapshots_again(store, project):  # noqa: F811
    _put(project, {"a.txt": b"a\n", "b.txt": b"b\n"})
    with _turn(store, "u1", "a1", "ROOT"):
        helpers.begin_turn()
        _command(project, (project / "a.txt").unlink)
        helpers.begin_turn()  # A function called in the turn has a loop of its own.
        helpers.finish_turn()
        _edit(project / "c.txt", "c\n")
        assert len(_marks()) == 1
        helpers.finish_turn()
        helpers.begin_turn()
        _edit(project / "d.txt", "d\n")
        (project / "b.txt").unlink()  # By a tool that says nothing about files.
        helpers.finish_turn()
    assert _marks() == []
    assert {os.path.basename(row["path"]) for row in plan_rewind("s", "u1")["observed"]} == {"a.txt", "b.txt"}


# --- a private conversation that ended -------------------------------------------------------

def test_nothing_of_a_private_conversation_stays_in_the_snapshots(store, project):  # noqa: F811
    from openprogram.interfaces.server.server_runtime import private_chats

    _put(project, {"a.txt": b"a", "other.txt": b"earlier"})
    _changed(project, "other", lambda: _put(project, {"other.txt": b"OTHERS-WORK"}))
    _changed(project, "local_p", lambda: _put(project, {"notes.txt": b"SECRET-ONE"}))
    # An edit whose content only an unnamed snapshot holds, between two commands that change nothing.
    _put(project, {"notes.txt": b"SECRET-TWO"})
    project_snapshots.drop(project_snapshots.take(project, "local_p", "t2"))
    _changed(project, "local_p", (project / "notes.txt").unlink)
    left = project_snapshots.take(project, "local_p", "t3")
    _changed(project, "other", (project / "other.txt").unlink)
    assert b"SECRET-ONE" in _stored(project) and b"SECRET-TWO" in _stored(project)

    private_chats.forget_traces("local_p", [])
    said = b"".join(path.read_bytes() for path in project_snapshots.open_store(project).folder.rglob("*.json*"))
    assert b"local_p" not in said and _marks() == []
    held = _stored(project)
    assert b"SECRET" not in held and b"OTHERS-WORK" in held
    # What another conversation recorded is still there, and what still ran for this one records nothing.
    first, last = project_snapshots.history(project)
    assert [len(project_snapshots.changes_of(project, row).files) for row in (first, last)] == [1, 1]
    _put(project, {"notes.txt": b"SECRET-THREE"})
    assert project_snapshots.record(left).files == []
    with pytest.raises(project_snapshots.NoSnapshot):
        project_snapshots.take(project, "local_p", "t4")
    assert len(project_snapshots.history(project)) == 2 and _marks() == []


def test_a_private_conversation_goes_from_the_snapshots_of_a_folder_that_cannot_be_read(store, project, monkeypatch):  # noqa: F811
    _put(project, {"a.txt": b"a"})
    _changed(project, "local_p", lambda: _put(project, {"notes.txt": b"SECRET"}))
    (project / "notes.txt").unlink()

    def refuse(*_args, **_options):
        raise project_snapshots.NoSnapshot("no_folder")
    with monkeypatch.context() as patch:
        patch.setattr(snapshot_store.ProjectSnapshots, "take", refuse)
        project_snapshots.forget("local_p")
    assert b"SECRET" not in _stored(project)
    # The next snapshot reads the folder anew.
    assert [os.path.basename(change.path) for change in _changed(project, "other", (project / "a.txt").unlink).files] == ["a.txt"]


def test_what_could_not_be_removed_of_a_private_conversation_goes_later(store, project, monkeypatch):  # noqa: F811
    _put(project, {"a.txt": b"a"})
    _changed(project, "local_p", lambda: _put(project, {"notes.txt": b"SECRET"}))
    (project / "notes.txt").unlink()
    run = snapshot_store.Repository.run

    def refuse(self, *args, **options):
        if "gc" in args:
            raise snapshot_store.GitFailed("ended")
        return run(self, *args, **options)
    monkeypatch.setattr(snapshot_store.Repository, "run", refuse)
    project_snapshots.forget("local_p")
    monkeypatch.setattr(snapshot_store.Repository, "run", run)
    folder = project_snapshots.open_store(project).folder
    assert [path.name for path in (folder / "forget").iterdir()] == ["local_p"] and b"SECRET" in _stored(project)
    retention.expire_all(folder.parent)
    assert list((folder / "forget").iterdir()) == [] and b"SECRET" not in _stored(project)


# --- a first copy that did not end -------------------------------------------------------------

def test_a_first_copy_that_was_cut_off_is_shown_and_removed(store, project, monkeypatch):  # noqa: F811
    _put(project, {"a.txt": b"a"})
    snapshots = project_snapshots.open_store(project)
    with snapshots.locked():  # As a process leaves it that is ended while it copies.
        snapshots._write_folder(complete=False)
        snapshots.repository.create()
    [row] = project_snapshots.usage()
    assert (row["folder"], row["turns"], row["last"]) == (str(project), 0, None) and row["bytes"] > 0
    assert project_snapshots.delete(row["id"]) is True and project_snapshots.usage() == []
    with snapshots.locked():
        snapshots._write_folder(complete=False)
        snapshots.repository.create()
        going_on = threading.Thread(target=retention.expire_all, args=(snapshots.folder.parent,))
        going_on.start()
        going_on.join(30)
        assert snapshots.repository.folder.is_dir()  # The copy goes on: the store is in use.
    retention.expire_all(snapshots.folder.parent)
    assert not snapshots.repository.folder.exists() and project_snapshots.usage() == []


def test_a_first_copy_says_whose_it_is_from_the_start_and_leaves_nothing_when_it_fails(store, project, monkeypatch):  # noqa: F811
    _put(project, {"a.txt": b"a"})
    seen = []

    def fail(self, *_args):
        seen.append(json.loads((self.folder / "folder.json").read_text()))
        raise snapshot_store.GitFailed("the disk is full")
    monkeypatch.setattr(snapshot_store.ProjectSnapshots, "_take", fail)
    with pytest.raises(project_snapshots.NoSnapshot):
        project_snapshots.take(project, "s", "t", wait=60)
    snapshots = project_snapshots.open_store(project)
    assert (seen[0]["root"], seen[0]["complete"]) == (str(project), False)
    assert not snapshots.repository.folder.exists() and not (snapshots.folder / "folder.json").exists()


# --- a command that was left running ----------------------------------------------------------

@pytest.mark.parametrize("reason, kept", [("failed", True), ("no_git", True), ("expired", False)])
def test_a_command_left_running_is_looked_at_again_when_git_did_not_answer(
        store, project, monkeypatch, reason, kept):  # noqa: F811
    _put(project, {"a.txt": b"a", "b.txt": b"b"})
    with _turn(store, "u1", "a1", "ROOT"):
        before = helpers.prepare_bash_checkpoint(str(project))
        helpers.record_bash_mutations(str(project), before, still_running=True)
        helpers.finish_turn()
    (project / "a.txt").unlink()
    load = snapshot_store.ProjectSnapshots.load

    def refuse(*_args):
        raise project_snapshots.NoSnapshot(reason, "git rev-parse: timed out")
    monkeypatch.setattr(snapshot_store.ProjectSnapshots, "load", refuse)
    assert project_snapshots.left_running("s") == [] and len(_marks()) == kept
    monkeypatch.setattr(snapshot_store.ProjectSnapshots, "load", load)
    assert [os.path.basename(row["path"]) for row in plan_rewind("s", "u1")["observed"]] == ["a.txt"] * kept
