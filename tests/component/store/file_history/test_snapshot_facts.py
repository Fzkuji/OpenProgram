"""What Rewind, Review and Settings say about snapshots, and the tools that do not report their files."""
from __future__ import annotations

import asyncio
import importlib
import os
from types import SimpleNamespace

import pytest

from openprogram.extensions.mcp.adapter import may_change_files
from openprogram.runtime.conversation.rewinds.rewind import plan_rewind
from openprogram.runtime.tool_calls import unreported
from openprogram.state.store.snapshot import project_snapshots
from openprogram.state.store.snapshot.checkpoint import CheckpointStore, helpers
from openprogram.state.store.snapshot.project_snapshots import repository
from openprogram.state.store.snapshot.project_snapshots import store as snapshot_store
from tests.component.store.file_history.test_project_snapshots import (  # noqa: F401
    _files, _put, _rewind_all, project,
)
from tests.support.links import folder_link
from tests.unit.dag.test_rewind_modes import Session, store  # noqa: F401
from tests.unit.dag.test_rewind_observed import _turn


def _recorded(store, reply):  # noqa: F811
    rows = CheckpointStore(store._session_dir("s")).list_file_history(reply)
    return {os.path.basename(row["path"]): row["operation"] for row in rows}


@pytest.fixture
def at_work(project):  # noqa: F811
    from openprogram.state.worktree import context

    helpers._turns.clear()  # Turns that other tests did not finish have the same names.
    token = context.set_worktree(str(project))
    yield project
    context.reset_worktree(token)


def _usage(folder):
    root = project_snapshots.open_store(folder).root
    return [row for row in project_snapshots.usage() if row["folder"] == root]


def _command(folder, work):
    state = helpers.prepare_bash_checkpoint(str(folder))
    work()
    helpers.record_bash_mutations(str(folder), state)


# -- tools that report no files -------------------------------------------------

MCP = SimpleNamespace(name="files__save", _may_change_files=True)


def _call(tool, work, result=None):
    async def run():
        async with unreported.recorded(tool, {}) as call:
            work()
            call.result = result
    asyncio.run(run())


def test_the_files_an_mcp_tool_changes_come_back(store, at_work):  # noqa: F811
    earlier = {"a.txt": b"a", "b/c.txt": b"c"}
    _put(at_work, earlier)
    with _turn(store, "u1", "a1", "ROOT"):
        _call(MCP, (at_work / "a.txt").unlink)
        _call(MCP, lambda: (at_work / "b/c.txt").write_bytes(b"other"))
        helpers.finish_turn()
    assert _recorded(store, "a1") == {"a.txt": "delete", "c.txt": "modify"}
    _rewind_all()
    assert _files(at_work) == earlier


def test_a_turn_that_changes_the_worktree_records_both_folders(store, at_work, tmp_path):  # noqa: F811
    from openprogram.state.worktree import context

    other = tmp_path / "other"
    _put(at_work, {"a.txt": b"a"})
    _put(other, {"b.txt": b"b", "c.txt": b"c"})
    with _turn(store, "u1", "a1", "ROOT"):
        _call(MCP, (at_work / "a.txt").unlink)
        token = context.set_worktree(str(other))
        _call(MCP, (other / "b.txt").unlink)
        _call(MCP, lambda: (other / "c.txt").write_bytes(b"new"))
        context.reset_worktree(token)
        helpers.finish_turn()
    assert _recorded(store, "a1") == {"a.txt": "delete", "b.txt": "delete", "c.txt": "modify"}


def test_only_the_first_such_tool_of_a_turn_takes_a_snapshot(store, at_work, monkeypatch):  # noqa: F811
    _put(at_work, {"a.txt": b"a"})
    project_snapshots.take(at_work, "s", "earlier", wait=60)
    taken = []
    take = snapshot_store.ProjectSnapshots.take
    monkeypatch.setattr(snapshot_store.ProjectSnapshots, "take",
                        lambda self, *args, **options: taken.append(1) or take(self, *args, **options))
    with _turn(store, "u1", "a1", "ROOT"):
        for _ in range(3):
            _call(MCP, lambda: None)
        _call(SimpleNamespace(name="files__get", _may_change_files=False), lambda: None)
        assert len(taken) == 1
        helpers.finish_turn()
    assert len(taken) == 2 and _recorded(store, "a1") == {}
    with _turn(store, "u2", "a2", "a1"):
        _call(SimpleNamespace(name="files__get", _may_change_files=False), lambda: None)
        helpers.finish_turn()
    assert len(taken) == 2


def test_without_snapshots_the_scan_covers_the_tool(store, at_work, monkeypatch):  # noqa: F811
    monkeypatch.setattr(project_snapshots, "mode", lambda: project_snapshots.SCAN)
    _put(at_work, {"a.txt": b"a"})
    with _turn(store, "u1", "a1", "ROOT"):
        _call(MCP, (at_work / "a.txt").unlink)
        assert _recorded(store, "a1") == {"a.txt": "delete"}
        helpers.finish_turn()
    assert plan_rewind("s", "u1")["no_snapshots"] == ["off"]


def test_a_call_that_goes_on_in_the_background_is_recorded_when_it_ends(store, at_work, monkeypatch):  # noqa: F811
    from openprogram.state.facts import host

    running = [True]
    monkeypatch.setattr(host, "command_runs", lambda name: running[0] and name == "bg")
    _put(at_work, {"a.txt": b"a"})
    with _turn(store, "u1", "a1", "ROOT"):
        _call(MCP, lambda: None, SimpleNamespace(details={"background_session": "bg"}))
        helpers.finish_turn()
    assert len(project_snapshots.left_running("s")) == 1
    (at_work / "a.txt").unlink()
    running[0] = False
    assert [os.path.basename(row["path"]) for row in plan_rewind("s", "u1")["observed"]] == ["a.txt"]
    assert project_snapshots.left_running("s") == []


@pytest.mark.parametrize("name, hint, url, changes", [
    ("write_file", None, "", True), ("find_and_replace", None, "", True), ("get_or_create", None, "", True),
    ("query", None, "", True), ("list_issues", None, "", False), ("getFile", None, "", False),
    ("get_file", False, "", True), ("write_file", True, "", False),
    ("write_file", None, "https://mcp.example.com/mcp", False), ("write_file", None, "http://127.0.0.1:9000/mcp", True),
])
def test_which_mcp_tools_may_change_files(name, hint, url, changes):
    tool = SimpleNamespace(name=name, annotations=None if hint is None else SimpleNamespace(readOnlyHint=hint))
    assert may_change_files(tool, SimpleNamespace(type="http" if url else "local", url=url)) is changes


def test_which_other_tools_are_recorded():
    says = lambda **facts: unreported.changes_files(SimpleNamespace(**facts), {})
    assert says(name="convert", _source_module="my_plugin.tools")
    assert says(name="convert", _program_owner="plugin:mine")
    assert says(name="canvas", _source_module="openprogram.programs.tools.interaction.canvas")
    assert not says(name="bash", _source_module="openprogram.programs.tools.files.bash.bash")
    assert not says(name="convert", _source_module="my_plugin.tools", _may_change_files=False)
    assert not says(name="tool_search")


# -- why there is no snapshot ---------------------------------------------------

def test_a_project_above_the_limit_says_so(store, project, monkeypatch):  # noqa: F811
    monkeypatch.setitem(snapshot_store.list_folder.__kwdefaults__, "max_files", 2)
    _put(project, {f"{n}.txt": b"x" for n in range(4)})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, (project / "0.txt").unlink)
    plan = plan_rewind("s", "u1")
    assert plan["no_snapshots"] == ["too_large"]
    assert plan["snapshot_limits"]["files"] == 50_000
    assert [os.path.basename(row["path"]) for row in plan["observed"]] == ["0.txt"]
    [row] = _usage(project)
    assert (row["refused"], row["bytes"]) == ("too_large", 0)


def test_the_plain_terminal_chat_says_the_same():
    from openprogram.interfaces.cli.repl.handlers import _rewind_facts

    assert _rewind_facts({"no_snapshots": [], "beside": [], "observed": [{"path": "a", "reason": "no_backup"}]}) == []
    blocked, large, small, left_out, beside = _rewind_facts({
        "no_snapshots": ["too_large"], "snapshot_limits": {"files": 50_000, "bytes": 2 << 30, "scanned_bytes": 512 << 10},
        "snapshot_left_out": ["refs", "data"], "beside": [{"session_id": "x", "title": "Tidy up"}, {"session_id": None, "title": None}],
        "observed": [{"path": "/p/src/a", "reason": "in_the_way", "blocker": "/p/src", "blocker_kind": "link"}],
    })
    assert blocked == "/p/src/a: a link is now at /p/src. Move or rename it, then rewind again."
    assert "50,000 files or 2 GB" in large and "512 KB" in small
    assert left_out.startswith("Changes in refs, data are not listed")
    assert '"Tidy up", one that is private or deleted' in beside


def test_the_choice_to_scan_is_not_called_switched_off():
    from openprogram.interfaces.cli.repl.handlers import _rewind_facts

    chosen, _small = _rewind_facts({"no_snapshots": ["off"], "snapshot_limits": {"files": 1, "bytes": 1 << 30, "scanned_bytes": 512 << 10}})
    assert chosen.startswith("Small files are scanned instead of taking snapshots") and "switched off" not in chosen


def test_a_computer_without_git_says_so(store, project, monkeypatch):  # noqa: F811
    def no_git(*_args, **_options):
        raise FileNotFoundError(2, "git")

    monkeypatch.setattr(repository, "run_with_deadline", no_git)
    monkeypatch.setattr(repository.shutil, "which", lambda _name: None)
    _put(project, {"a.txt": b"a"})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, (project / "a.txt").unlink)
    assert plan_rewind("s", "u1")["no_snapshots"] == ["no_git"]


def test_a_conversation_without_a_project_says_so(store, tmp_path):  # noqa: F811
    folder = tmp_path / "loose"
    folder.mkdir()
    Session(store, "s")
    with _turn(store, "u1", "a1", "ROOT"):
        _command(folder, (folder / "new.txt").touch)
    assert plan_rewind("s", "u1")["no_snapshots"] == ["home"]


def test_a_project_with_snapshots_says_nothing(store, project):  # noqa: F811
    _put(project, {"a.txt": b"a"})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, (project / "a.txt").unlink)
    plan = plan_rewind("s", "u1")
    assert (plan["no_snapshots"], plan["beside"]) == ([], [])


# -- another conversation, and what is in the way -------------------------------

def test_rewind_and_review_name_the_other_conversation(store, project):  # noqa: F811
    from openprogram.interfaces.server.websocket_actions.turn_files.scope import _turn_scope

    _put(project, {"a.txt": b"a", "b.txt": b"b"})
    project_snapshots.take(project, "s", "earlier", wait=60)
    store.create_session("other", "main", title="Tidy up")
    with _turn(store, "u1", "a1", "ROOT"):
        state = helpers.prepare_bash_checkpoint(str(project))
        beside = project_snapshots.take(project, "other", "x1")
        gone = project_snapshots.take(project, "deleted", "x2")
        (project / "a.txt").unlink()
        project_snapshots.record(beside)
        project_snapshots.record(gone)
        helpers.record_bash_mutations(str(project), state)
    named = [{"session_id": None, "title": None}, {"session_id": "other", "title": "Tidy up"}]
    assert plan_rewind("s", "u1")["beside"] == named
    scope = _turn_scope("s", "a1")
    assert (scope["beside"], scope["no_snapshots"]) == (named, [])


@pytest.mark.parametrize("kind", ["file", "link"])
def test_what_took_the_place_of_a_folder_is_named(store, project, tmp_path, kind):  # noqa: F811
    _put(project, {"src/a.txt": b"a"})
    with _turn(store, "u1", "a1", "ROOT"):
        def replace():
            (project / "src/a.txt").unlink()
            (project / "src").rmdir()
            if kind == "file":
                (project / "src").write_bytes(b"now a file")
            else:
                (tmp_path / "elsewhere").mkdir()
                folder_link(tmp_path / "elsewhere", project / "src")
        _command(project, replace)
    plan = plan_rewind("s", "u1")
    row = next(row for row in plan["observed"] if row["path"].endswith("a.txt"))
    assert (row["action"], row["reason"], row["blocker"], row["blocker_kind"]) == (
        "skip", "in_the_way", str(project / "src"), kind)
    # Once it is moved away the file can come back.
    os.rename(project / "src", project / "moved")
    row = next(row for row in plan_rewind("s", "u1")["observed"] if row["path"].endswith("a.txt"))
    assert row["action"] == "restore"


# -- Docker ----------------------------------------------------------------------

def test_a_command_in_a_container_is_recorded_like_a_local_one(store, at_work, monkeypatch):  # noqa: F811
    from openprogram.host.backend.base import RunResult
    from openprogram.host.backend.docker import DockerBackend

    earlier = {"a.txt": b"a", "sub/b.txt": b"b"}
    _put(at_work, earlier)
    backend = DockerBackend(container="c", mounts=(str(at_work),))
    bash = importlib.import_module("openprogram.programs.tools.files.bash.bash")

    def run(*_args, **_options):
        (at_work / "a.txt").unlink()
        return RunResult(exit_code=0, stdout="done", stderr="")

    monkeypatch.setattr(backend, "run", run)
    monkeypatch.setattr(bash, "get_active_backend", lambda: backend)
    with _turn(store, "u1", "a1", "ROOT"):
        result = asyncio.run(bash.bash.execute("call", {"command": "rm a.txt"}, None, None))
        assert not result.is_error, result.content
        assert _recorded(store, "a1") == {"a.txt": "delete"}
        helpers.finish_turn()
    assert _recorded(store, "a1") == {"a.txt": "delete"}
    _rewind_all()
    assert _files(at_work) == earlier


def test_the_folder_a_container_command_works_in(tmp_path):
    from openprogram.host._platform.filesystem import container_path
    from openprogram.host.backend.docker import DockerBackend
    from openprogram.host.backend.ssh import SshBackend

    first, second = tmp_path / "first", tmp_path / "second"
    (second / "src").mkdir(parents=True)
    first.mkdir()
    backend = DockerBackend(container="c", mounts=(str(first), str(second)))
    assert backend.host_folder(None) == str(first) == backend.host_folder("/opt")
    assert backend.host_folder(container_path(str(second)) + "/src") == str(second / "src")
    assert backend.host_folder(str(second)) == str(second)
    assert DockerBackend(mounts=(str(first),)).host_folder(None) is None
    assert SshBackend(target="host").host_folder("/work") is None


# -- Settings ---------------------------------------------------------------------

def test_the_snapshots_of_a_project_are_listed_and_deleted(store, project):  # noqa: F811
    _put(project, {"a.txt": b"a"})
    with _turn(store, "u1", "a1", "ROOT"):
        state = helpers.prepare_bash_checkpoint(str(project))
        [row] = _usage(project)
        assert row["bytes"] > 0 and row["refused"] is None and row["last"]
        assert project_snapshots.delete(row["id"]) is False  # The command still runs.
        (project / "a.txt").unlink()
        helpers.record_bash_mutations(str(project), state)
        helpers.finish_turn()
    [row] = _usage(project)
    assert row["turns"] == 1
    assert project_snapshots.delete(row["id"]) is True
    assert _usage(project) == []
    [left] = plan_rewind("s", "u1")["observed"]
    assert (left["action"], left["reason"]) == ("skip", "no_backup")
    with pytest.raises(KeyError):
        project_snapshots.delete(row["id"])
    # The next command makes a new first copy.
    (project / "b.txt").write_bytes(b"b")
    with _turn(store, "u2", "a2", "a1"):
        _command(project, (project / "b.txt").unlink)
        helpers.finish_turn()
    assert _recorded(store, "a2") == {"b.txt": "delete"}


def test_the_settings_page_lists_and_deletes_for_the_owner_alone(store, project, monkeypatch):  # noqa: F811
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from openprogram.interfaces.server.routes.settings import backups, project_snapshots as routes

    app = FastAPI()
    routes.register(app)
    client = TestClient(app)
    assert client.get("/api/project-snapshots").status_code == 403
    assert client.delete("/api/project-snapshots/a").status_code == 403
    monkeypatch.setattr(backups, "require_owner", lambda _request: None)

    _put(project, {"a.txt": b"a"})
    point = project_snapshots.take(project, "s", "u1", wait=60)
    page = client.get("/api/project-snapshots").json()
    [row] = [row for row in page["projects"] if row["folder"] == project_snapshots.open_store(project).root]
    assert (page["mode"], page["limits"]["files"]) == ("snapshots", 50_000)
    assert page["bytes"] >= row["bytes"] > 0
    busy = client.delete(f"/api/project-snapshots/{row['id']}")
    assert (busy.status_code, busy.json()["code"]) == (409, "busy")
    project_snapshots.drop(point)
    assert client.delete(f"/api/project-snapshots/{row['id']}").status_code == 200
    gone = client.delete(f"/api/project-snapshots/{row['id']}")
    assert (gone.status_code, gone.json()["code"]) == (404, "not_found")
