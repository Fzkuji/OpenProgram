"""What the code tools, a command left running and the rest of a turn change in the project's files."""
from __future__ import annotations

import asyncio
import importlib
import os
import re
import sys
import time

import pytest

from openprogram.runtime.conversation.rewinds.rewind import plan_rewind
from openprogram.state.store.snapshot import project_snapshots
from openprogram.state.store.snapshot.checkpoint import CheckpointStore, helpers
from tests.component.programs.tools.test_command_sessions import tools  # noqa: F401 - fixture
from tests.component.store.file_history.test_project_snapshots import (  # noqa: F401
    _files, _put, _rewind_all, project,
)
from tests.support.waiting import wait_until
from tests.unit.dag.test_rewind_modes import store  # noqa: F401
from tests.unit.dag.test_rewind_observed import _edit, _rewind, _turn


def _recorded(store, reply):  # noqa: F811
    rows = CheckpointStore(store._session_dir("s")).list_file_history(reply)
    return {os.path.basename(row["path"]): (row["operation"], row["recoverability"]) for row in rows}


@pytest.fixture
def unconfined(monkeypatch, project):  # noqa: F811
    """No sandbox, and the project is where the turn's tools work."""
    from openprogram.host import sandbox
    from openprogram.state.worktree import context

    monkeypatch.setattr(sandbox, "resolve_policy", lambda *_a, **_k: None)
    token = context.set_worktree(str(project))
    yield
    context.reset_worktree(token)


def _execute_code(source):
    from openprogram.programs.tools.code.execute_code import execute

    result = execute(source, timeout=60)
    assert "exit=0" in str(result), result


def _ptc_execute(source):
    tool = importlib.import_module("openprogram.programs.tools.code.ptc_execute")
    result = asyncio.run(tool._ptc_execute_impl(source, tools_override={}, timeout_s=60))
    if result.json_data.get("isolation_mode") != "host":
        pytest.skip("the sandbox keeps the code out of the project")
    assert not result.is_error, result.text


@pytest.mark.parametrize("run", [_execute_code, _ptc_execute])
def test_what_code_does_to_the_files_comes_back(store, project, unconfined, run):  # noqa: F811
    earlier = {"model.bin": os.urandom(700_000), **{f"data/{n}.txt": b"%d\r\n" % n for n in range(80)}}
    _put(project, earlier)
    gone = [str(project / name) for name in earlier if name.startswith("data/")]
    with _turn(store, "u1", "a1", "ROOT"):
        run(f"import os\nfor path in {gone!r}: os.remove(path)\n"
            f"open({str(project / 'model.bin')!r}, 'wb').write(b'x')\nopen({str(project / 'new')!r}, 'wb').close()")
        helpers.finish_turn()
    assert _files(project) == {"model.bin": b"x", "new": b""}
    recorded = _recorded(store, "a1")
    assert len(recorded) == 82 and {kind for _, kind in recorded.values()} == {"observed"}
    _rewind_all()
    assert _files(project) == earlier


@pytest.fixture
def left(tools, tmp_path, monkeypatch, project, unconfined):  # noqa: F811
    """Start a command with ``bash`` that is left running and deletes one file once ``go()`` is called."""
    _, call, bash, write_stdin, processes = tools
    monkeypatch.setattr("openprogram.host.processes.store.ProcessStore", lambda: processes)
    go, script = tmp_path / "go", tmp_path / "later.py"

    def start(path):
        script.write_text(f"import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.05)\n"
                          f"os.remove({str(path)!r})\n", encoding="utf-8")
        shell = importlib.import_module("openprogram.host._platform.command_shell").host_shell()
        argv = [getattr(sys, "_base_executable", sys.executable), str(script)]
        result, text = call(bash, command=shell.program_line(argv), workdir=str(project), yield_time_ms=250)
        assert not result.is_error, text
        return re.search(r"Process running with session ID (\w+)", text).group(1)

    def end(session, seconds=20):
        go.write_bytes(b"")
        wait_until(lambda: processes.get(session)["status"] == "exited", timeout=seconds)

    yield start, end, lambda session: call(write_stdin, session_id=session, yield_time_ms=5000)


def test_a_command_that_deletes_after_the_tool_returned_is_recorded_when_its_turn_ends(store, project, left):  # noqa: F811
    start, end, _ = left
    _put(project, {"a.txt": b"a"})
    with _turn(store, "u1", "a1", "ROOT"):
        session = start(project / "a.txt")
        assert _recorded(store, "a1") == {}
        end(session)
        helpers.finish_turn()
    assert _recorded(store, "a1") == {"a.txt": ("delete", "observed")}
    assert project_snapshots.left_running("s") == []
    _rewind_all()
    assert _files(project) == {"a.txt": b"a"}


def test_a_command_that_deletes_after_its_turn_is_recorded_in_it(store, project, left):  # noqa: F811
    start, end, _ = left
    _put(project, {"a.txt": b"a", "b.txt": b"b"})
    with _turn(store, "u1", "a1", "ROOT"):
        session = start(project / "a.txt")
        helpers.finish_turn()
    assert plan_rewind("s", "u1")["observed"] == [] and len(project_snapshots.left_running("s")) == 1
    end(session)
    assert [os.path.basename(row["path"]) for row in plan_rewind("s", "u1")["observed"]] == ["a.txt"]
    # Its end is known, so what the user does from now on is not the command's.
    (project / "b.txt").unlink()
    _rewind_all()
    assert _files(project) == {"a.txt": b"a"}


def test_write_stdin_records_what_the_command_did_in_the_turn_that_looks(store, project, left):  # noqa: F811
    start, end, look = left
    _put(project, {"a.txt": b"a"})
    with _turn(store, "u1", "a1", "ROOT"):
        session = start(project / "a.txt")
        helpers.finish_turn()
    with _turn(store, "u2", "a2", "a1"):
        end(session)
        result, text = look(session)
        assert "Process exited with code 0" in text, text
        assert _recorded(store, "a2") == {"a.txt": ("delete", "observed")}
        helpers.finish_turn()
    assert _recorded(store, "a1") == {} and project_snapshots.left_running("s") == []


def test_what_no_tool_recorded_is_recorded_when_the_turn_ends(store, project):  # noqa: F811
    _put(project, {"edited.txt": b"one\n", "other.txt": b"other\n"})
    project_snapshots.take(project, "s", "earlier", wait=60)
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(project / "edited.txt", "two\n")
        (project / "other.txt").unlink()  # By a tool that says nothing about files.
        helpers.finish_turn()
    assert _recorded(store, "a1") == {"edited.txt": ("modify", "exact"), "other.txt": ("delete", "observed")}
    plan = _rewind("u1")
    assert [os.path.basename(row["path"]) for row in plan["files"]] == ["edited.txt"]
    assert _files(project) == {"edited.txt": b"one\n"}


def test_an_edit_after_one_by_the_user_stays_the_tool_s(store, project):  # noqa: F811
    _put(project, {"first.txt": b"1\n", "shared.txt": b"0\n"})
    project_snapshots.take(project, "s", "earlier", wait=60)
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(project / "first.txt", "2\n")
        (project / "shared.txt").write_bytes(b"the user's\n")
        _edit(project / "shared.txt", "the tool's\n")
        helpers.finish_turn()
    assert set(_recorded(store, "a1").values()) == {("modify", "exact")}


def test_an_edit_does_not_wait_for_the_first_copy(store, project, monkeypatch):  # noqa: F811
    _put(project, {"a.txt": b"a\n"})
    waits = []
    take = project_snapshots.ProjectSnapshots.take
    monkeypatch.setattr(project_snapshots.ProjectSnapshots, "take",
                        lambda self, wait=5.0: waits.append(wait) or take(self, wait))
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(project / "a.txt", "b\n")
        helpers.finish_turn()
    assert waits[0] == 0 and _recorded(store, "a1") == {"a.txt": ("modify", "exact")}
    project_snapshots.open_store(project).first_copy(time.monotonic())  # It ends before the test does.
