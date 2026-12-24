"""What must not cost a file: a store that is cut off, damaged, full or in use, and a folder that goes as a whole."""
from __future__ import annotations

import errno
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from openprogram.host._platform.filesystem import filesystem_path, link_directory
from openprogram.runtime.conversation.rewinds.rewind import plan_rewind
from openprogram.state.store.snapshot import project_snapshots as snapshots
from openprogram.state.store.snapshot.checkpoint import helpers
from openprogram.state.store.snapshot.checkpoint.prompt_checkpoints import PromptCheckpoints
from openprogram.state.store.snapshot.project_snapshots import listing, repository, retention
from openprogram.state.store.snapshot.project_snapshots import store as store_module
from openprogram.state.store.snapshot.project_snapshots.repository import Repository
from tests.component.store.file_history.test_project_snapshots import (  # noqa: F401
    _command, _files, _put, _rewind_all, project,
)
from tests.component.store.file_history.test_snapshot_rules import _checkout, _held, _names, _take, git
from tests.unit.dag.test_rewind_modes import store  # noqa: F401
from tests.unit.dag.test_rewind_observed import _observed, _rewind, _turn

windows = pytest.mark.skipif(os.name != "nt", reason="how Windows lists a folder")


def _settled(folder):
    """Make every file old enough that an unchanged listing is trusted."""
    old = time.time() - 60
    for path in folder.rglob("*"):
        if path.is_file():
            os.utime(path, (old, old))


# --- the folder itself ------------------------------------------------------------

def test_a_project_folder_that_goes_as_a_whole_comes_back(store, project):  # noqa: F811
    files = {f"d{n % 5}/{n}.txt": b"%d\n" % n for n in range(100)}
    _put(project, files)
    gone = ["d0", "d1", "d2", "d3", "d4"]

    def delete():
        for name in files:
            (project / name).unlink()
        for name in gone:
            (project / name).rmdir()
        project.rmdir()
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, delete)
    assert not project.exists()
    _rewind_all()
    assert _files(project) == files


def test_a_folder_that_became_a_link_is_not_written_through(store, project, tmp_path):  # noqa: F811
    outside = tmp_path / "outside"
    _put(outside, {"a.txt": b"the other folder's"})
    _put(project, {"src/a.txt": b"mine", "b.txt": b"b"})

    def change():
        (project / "src/a.txt").unlink()
        (project / "src").rmdir()
        link_directory(outside, project / "src")
        (project / "b.txt").write_bytes(b"changed")
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, change)
    plan = plan_rewind("s", "u1")
    _rewind("u1", restore_observed=[row["path"] for row in plan["observed"] if row["action"] == "restore"])
    assert _files(outside) == {"a.txt": b"the other folder's"}
    assert (project / "b.txt").read_bytes() == b"b"


# --- what a listing does not show ---------------------------------------------------

@windows
def test_a_write_into_a_file_that_stays_open_is_seen(store, project):  # noqa: F811
    _put(project, {"app.db": b"a" * 100})
    _settled(project)
    time.sleep(2.1)
    with open(project / "app.db", "r+b") as stream:
        _take(project), _take(project)
        time.sleep(0.05)
        stream.write(b"b" * 100)
        stream.flush()
        assert _held(project, _take(project)) == {"app.db": b"b" * 100}


@windows
def test_a_write_through_another_name_of_the_file_is_seen(store, project, tmp_path):  # noqa: F811
    _put(tmp_path, {"other": b"one"})
    os.link(tmp_path / "other", project / "linked")
    _settled(project)
    time.sleep(2.1)
    _take(project), _take(project)
    (tmp_path / "other").write_bytes(b"two")
    assert _held(project, _take(project)) == {"linked": b"two"}


# --- files that are only no longer covered ---------------------------------------------

def test_a_file_that_is_only_no_longer_tracked_is_no_change(store, project, monkeypatch):  # noqa: F811
    monkeypatch.setattr(listing, "MAX_FILE_BYTES", 1000)
    _checkout(project, {"big.bin": b"t" * 2000, "dist/a.js": b"a", "x": b"x"})
    with _turn(store, "u1", "a1", "ROOT"):
        before = snapshots.take(project, "s", "a1", wait=60)
        git(project, "rm", "-q", "--cached", "big.bin", "dist/a.js")
        changes = snapshots.record(before)
        assert changes.files == [] and changes.unsaved == []
        before = snapshots.take(project, "s", "a1", wait=60)
        git(project, "add", "-f", "big.bin", "dist/a.js")
        changes = snapshots.record(before)
        assert changes.files == [] and _names(project, changes.unsaved) in ([], ["dist/a.js"])


def test_a_file_moved_to_the_cloud_is_not_read(store, project, monkeypatch):  # noqa: F811
    _put(project, {"a": b"a", "b": b"b"})
    before = _take(project)
    list_folder = store_module.list_folder

    def away(*args, **options):
        found = list_folder(*args, **options)
        files = {name: value for name, value in found.files.items() if name != "a"}
        return found._replace(files=files, notes=found.notes._replace(left_out={"a": "away"}))
    monkeypatch.setattr(store_module, "list_folder", away)
    after = _take(project)
    monkeypatch.setattr(store_module.ProjectSnapshots, "_present", lambda *_: pytest.fail("this would download the file"))
    changes = snapshots.open_store(project).changes(before, after)
    assert changes.files == [] and changes.unsaved == []


# --- the store ----------------------------------------------------------------------

@pytest.mark.parametrize("damage", ["empty", "zeros", "missing"])
@pytest.mark.parametrize("name", ["folder.json", "snapshots.json"])
def test_a_damaged_list_does_not_cost_the_history(store, project, name, damage):  # noqa: F811
    _put(project, {"a.txt": b"first"})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: (project / "a.txt").unlink())
    path = snapshots.open_store(project).folder / name
    if damage == "missing":
        path.unlink()
    else:
        path.write_bytes(b"" if damage == "empty" else b"\0" * path.stat().st_size)
    store_module._stores.clear()
    with _turn(store, "u2", "a2", "a1"):
        _command(project, lambda: _put(project, {"b.txt": b"b"}))
    retention.expire(snapshots.open_store(project))
    _rewind_all()
    assert _files(project) == {"a.txt": b"first"}


def test_a_line_that_was_cut_off_does_not_cost_the_next_one(store, project):  # noqa: F811
    _put(project, {"a.txt": b"first"})
    before = snapshots.take(project, "s", "a1", wait=60)
    changes = before.mark.parents[1] / "changes.jsonl"
    changes.write_bytes(b'{"id": "cut')
    _put(project, {"a.txt": b"second"})
    snapshots.record(before)
    assert [row["turn"] for row in snapshots.history(project)] == ["a1"]


@pytest.mark.parametrize("where", ["git", "list"])
def test_a_full_disk_after_a_command_is_said_and_costs_nothing(store, project, monkeypatch, where):  # noqa: F811
    _put(project, {"a.txt": b"first", "b.txt": b"b"})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: _put(project, {"a.txt": b"second"}))
    full = OSError(errno.ENOSPC, "No space left on device")
    with _turn(store, "u2", "a2", "a1"):
        before = helpers.prepare_bash_checkpoint(str(project))
        (project / "b.txt").unlink()
        with monkeypatch.context() as patched:
            if where == "git":
                run = Repository.run

                def refuse(self, *args, **options):
                    if args[0] in ("add", "update-index", "write-tree", "fast-import"):
                        raise store_module.GitFailed("fatal: write error: No space left on device")
                    return run(self, *args, **options)
                patched.setattr(Repository, "run", refuse)
            else:
                patched.setattr(store_module, "_write_json", lambda *_: (_ for _ in ()).throw(full))
                patched.setattr(snapshots, "_write_json", lambda *_: (_ for _ in ()).throw(full))
            helpers.record_bash_mutations(str(project), before)
    reasons, _paths = PromptCheckpoints(store._session_dir("s")).shell_gaps(["u2"])
    assert "snapshot_failed" in reasons
    with _turn(store, "u3", "a3", "a2"):
        _command(project, lambda: _put(project, {"a.txt": b"third"}))
    _rewind_all()
    assert _files(project)["a.txt"] == b"first"


def test_the_only_copy_of_a_project_stays_while_a_command_runs(store, project):  # noqa: F811
    _put(project, {"a.txt": os.urandom(5000)})
    content = _files(project)
    with _turn(store, "u1", "a1", "ROOT"):
        before = helpers.prepare_bash_checkpoint(str(project))
        retention.bound_total(snapshots.open_store(project).folder.parent, max_bytes=100)
        (project / "a.txt").unlink()
        helpers.record_bash_mutations(str(project), before)
    _rewind_all()
    assert _files(project) == content


def test_a_store_that_grows_is_bounded_before_the_day_is_over(store, project, monkeypatch):  # noqa: F811
    ran = []
    monkeypatch.setattr(retention, "expire_all", ran.append)
    monkeypatch.setattr(retention, "GROWTH_BYTES", 10_000, raising=False)
    _put(project, {"a": b"a"})
    snapshots.record(snapshots.take(project, "s", "a1", wait=60))
    _waited(ran, 1)
    before = snapshots.take(project, "s", "a1", wait=60)
    _put(project, {"b": os.urandom(20_000)})
    snapshots.record(before)
    _waited(ran, 2)


def _waited(ran, count):
    until = time.monotonic() + 5
    while (len(ran) < count or retention._running.locked()) and time.monotonic() < until:
        time.sleep(0.02)
    assert len(ran) == count


def test_snapshots_expire_after_they_were_switched_off(store, project, monkeypatch):  # noqa: F811
    _put(project, {"a": b"a"})
    _take(project)
    ran = []
    monkeypatch.setattr(retention, "expire_all", ran.append)
    monkeypatch.setattr(snapshots, "mode", lambda: snapshots.SCAN)
    helpers.record_left_running("s")
    _waited(ran, 1)


# --- from before there were snapshots --------------------------------------------------

def test_a_conversation_from_before_snapshots_goes_back_over_both(store, project, monkeypatch):  # noqa: F811
    first = {"both": b"1", "old": b"old", "new": b"new"}
    _put(project, first)
    with monkeypatch.context() as patched:
        patched.setattr(snapshots, "mode", lambda: snapshots.SCAN)
        with _turn(store, "u1", "a1", "ROOT"):
            _command(project, lambda: (_put(project, {"both": b"2"}), (project / "old").unlink()))
    with _turn(store, "u2", "a2", "a1"):
        _command(project, lambda: (_put(project, {"both": b"3"}), (project / "new").unlink()))
    assert set(_observed(plan_rewind("s", "u2"))) == {"both", "new"}
    _rewind_all("u2")
    assert _files(project) == {"both": b"2", "new": b"new"}
    _rewind_all("u1")
    assert _files(project) == first


def test_no_git_starts_in_the_project_s_folder(store, project, monkeypatch):  # noqa: F811
    """One that a killed process left behind would keep Windows from renaming or deleting the folder."""
    started = []
    run = repository.run_with_deadline
    monkeypatch.setattr(repository, "run_with_deadline", lambda *a, **k: started.append(k.get("cwd")) or run(*a, **k))
    _put(project, {"a": b"a", "d/b": b"b"})
    assert _held(project, _take(project)) == {"a": b"a", "d/b": b"b"}
    assert started and not [cwd for cwd in started if cwd and Path(cwd).is_relative_to(project)]


# --- git in the project ----------------------------------------------------------------

def test_no_checkout_in_the_project_is_touched_by_snapshots_and_a_rewind(store, project):  # noqa: F811
    _checkout(project, {"a.txt": b"a", "local.conf": b"committed", "in/x": b"x", "out/y": b"y"})
    git(project, "update-index", "--assume-unchanged", "local.conf")
    (project / "lib").mkdir()
    _checkout(project / "lib", {"src/n.py": b"n"})
    git(project, "worktree", "add", "-q", str(project / "tree"))
    _put(project, {"local.conf": b"the user's own", "lib/src/n.py": b"n2"})
    earlier = _files(project)

    def own():
        found = {}
        for folder, _folders, names in os.walk(project):
            for name in names:
                path = os.path.join(folder, name)
                if ".git" in os.path.relpath(path, project).split(os.sep):
                    info = os.stat(path)
                    with open(path, "rb") as stream:
                        found[path] = info.st_mtime_ns, info.st_mode, stream.read()
        return found
    before = own()
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: _put(project, {
            "a.txt": b"2", "local.conf": b"lost", "lib/src/n.py": b"lost", "tree/a.txt": b"lost"}))
        helpers.finish_turn()
    _rewind_all()
    assert _files(project) == earlier
    assert own() == before


def test_only_the_first_command_waits_for_the_first_copy(store, project, monkeypatch):  # noqa: F811
    _put(project, {"a": b"a"})
    monkeypatch.setattr(snapshots, "FIRST_SECONDS", 1.0)
    begin = store_module.ProjectSnapshots._start_from_checkout
    monkeypatch.setattr(store_module.ProjectSnapshots, "_start_from_checkout", lambda self: time.sleep(4) or begin(self))
    took = []
    with _turn(store, "u1", "a1", "ROOT"):
        for name in ("b", "c"):
            began = time.monotonic()
            _command(project, lambda name=name: _put(project, {name: b"x"}))
            took.append(time.monotonic() - began)
    assert took[0] > 1 > took[1]
    assert _observed(plan_rewind("s", "u1")) == {"b": "delete", "c": "delete"}


# --- processes that end, and paths that are long ------------------------------------------

def test_what_ran_when_its_process_was_killed_is_recorded_by_the_next_one(store, project):  # noqa: F811
    _put(project, {"a.txt": b"first"})
    _take(project)
    source = ("import sys, time\nfrom openprogram.state.store.snapshot import project_snapshots\n"
              "project_snapshots.take(sys.argv[1], 's', 'a1', tool='codex', wait=60)\nprint('taken', flush=True)\ntime.sleep(60)")
    running = subprocess.Popen(
        [sys.executable, "-c", source, str(project)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        env={**os.environ, "OPENPROGRAM_DATA_DIR": str(snapshots.stores_folder().parent)})
    try:
        assert running.stdout.readline().strip() == b"taken"
        _put(project, {"a.txt": b"second"})
        with _turn(store, "u1", "a1", "ROOT"):
            pass
        assert helpers.record_left_running("s", last=True) == []  # It runs.
    finally:
        running.kill()
        running.communicate()
    assert helpers.record_left_running("s", last=True) == ["a1"]
    _rewind_all()
    assert _files(project) == {"a.txt": b"first"}


def test_files_at_long_paths_come_back(store, project):  # noqa: F811
    folder = "/".join(["a folder with a long name " + "x" * 30] * 6)
    path = filesystem_path(project.joinpath(*folder.split("/"), "a.txt"))
    assert len(str(project / folder)) > 260
    os.makedirs(os.path.dirname(path))
    with open(path, "wb") as stream:
        stream.write(b"first")
    os.utime(path, (time.time() - 60,) * 2)
    time.sleep(2.1)
    _take(project)
    assert _take(project) == _take(project)
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: os.unlink(path))
    _rewind_all()
    with open(path, "rb") as stream:
        assert stream.read() == b"first"
