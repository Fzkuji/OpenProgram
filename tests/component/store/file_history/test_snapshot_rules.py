"""What a snapshot of a project holds, what it leaves out, and how long it stays."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.host._platform.filesystem import link_directory
from openprogram.runtime.conversation.rewinds.rewind import plan_rewind
from openprogram.state.store.snapshot import project_snapshots as snapshots
from openprogram.state.store.snapshot.checkpoint import helpers
from openprogram.state.store.snapshot.project_snapshots import contents, listing, retention
from openprogram.state.store.snapshot.project_snapshots import store as store_module
from openprogram.state.store.snapshot.project_snapshots.repository import GitFailed, Repository
from tests.component.store.file_history.test_project_snapshots import (  # noqa: F401
    _command, _files, _put, _rewind_all, project,
)
from tests.unit.dag.test_rewind_modes import store  # noqa: F401
from tests.unit.dag.test_rewind_observed import _edit, _observed, _rewind, _turn

windows = pytest.mark.skipif(os.name != "nt", reason="Windows names")


def git(folder, *args, **options):
    return subprocess.run(
        ["git", "-C", str(folder), "-c", "core.fsync=none", "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
        check=True, capture_output=True, stdin=subprocess.DEVNULL, **options).stdout


def _checkout(folder, files, *config):
    git(folder, "init", "-q", "-b", "main")
    for name, value in (("core.autocrlf", "false"), *config):
        git(folder, "config", name, value)
    _put(folder, files)
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", "first")


def _take(folder):
    return snapshots.take(folder, "s", "a1", wait=60).snapshot


def _held(folder, snapshot):
    """Every file of a snapshot with its content."""
    opened = snapshots.open_store(folder)
    empty = snapshot._replace(id="", tree=store_module._EMPTY_TREE, notes=listing.Notes({}, (), (), "0644", {}))
    states = {change.path: change.after for change in opened.changes(empty, snapshot).files}
    read = contents.read(states.values(), max_bytes=1 << 30)
    return {os.path.relpath(path, opened.root).replace(os.sep, "/"): read[state["digest"]] for path, state in states.items()}


def _names(folder, paths):
    return sorted(os.path.relpath(path, folder).replace(os.sep, "/") for path in paths)


# --- a project above the limits, and files that are not on this computer ------------------

@pytest.fixture
def ten_files(monkeypatch):
    """A snapshot covers at most ten files."""
    monkeypatch.setattr(store_module, "MAX_FILES", 10)
    monkeypatch.setitem(listing.list_folder.__kwdefaults__, "max_files", 10)


def _large(folder):
    """A checkout with results Git ignores, and an ignored folder that alone is above the limit."""
    _checkout(folder, {".gitignore": b"refs/\nresults/\nhalf/\n", "a": b"a"})
    _put(folder, {"results/best": b"1", **{f"refs/{n}/f": b"%d" % n for n in range(20)},
                  **{f"half/{n}": b"%d" % n for n in range(7)}})


def test_large_ignored_folders_are_left_out_of_a_large_project(store, project, ten_files):  # noqa: F811
    _large(project)
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: ((project / "results/best").unlink(), (project / "refs/3/f").write_bytes(b"new")))
    plan = plan_rewind("s", "u1")
    # The ignored results are covered, because they still fit.
    assert list(_observed(plan)) == ["best"]
    assert (plan["snapshot_left_out"], plan["no_snapshots"]) == (["half", "refs"], [])
    [row] = [row for row in snapshots.usage() if row["folder"] == str(project)]
    assert (row["left_out"], row["refused"]) == (["half", "refs"], None)
    # Also for a Worker that starts later: two snapshots always cover the same folders.
    later = store_module.ProjectSnapshots(str(project))
    assert later.take().notes.left_out["refs"] == "ignored"
    # Once Git no longer ignores it, a folder that fits is covered.
    shutil.rmtree(project / "refs")
    _put(project, {".gitignore": b"half/\n", "refs/mine": b"m"})
    later._left_out_asked = float("-inf")
    assert set(_held(project, later.take())) == {".gitignore", "a", "refs/mine"}


def test_a_folder_left_out_while_a_command_runs_is_no_change(store, project, ten_files, monkeypatch):  # noqa: F811
    _checkout(project, {".gitignore": b"refs/\n", "a": b"a"})
    _put(project, {f"refs/{n}": b"%d" % n for n in range(7)})
    before = _take(project)
    (project / "refs/3").unlink()
    _put(project, {"a": b"b", **{f"new{n}": b"n" for n in range(3)}})
    monkeypatch.setattr(store_module.ProjectSnapshots, "_present", staticmethod(
        lambda path: pytest.fail(f"read {path}") if os.path.exists(path) else {"kind": "absent"}))
    opened = snapshots.open_store(project)
    changes = opened.changes(before, opened.take(after=True))
    assert _names(project, [change.path for change in changes.files]) == ["a", "new0", "new1", "new2", "refs/3"]


def test_what_is_only_online_is_left_out(store, project, monkeypatch):  # noqa: F811
    _put(project, {"here": b"h", "online": b"o", "folder/below": b"b"})
    online = {(project / name).stat().st_ino for name in ("online", "folder")}
    monkeypatch.setattr(listing, "content_is_away", lambda info: info.st_ino in online)
    before = _take(project)
    assert _held(project, before) == {"here": b"h"}
    assert before.notes.left_out == {"folder": "away", "online": "away"}
    # One whose content is moved off the computer later is no change, and is not read to see that.
    online.add((project / "here").stat().st_ino)
    monkeypatch.setattr(store_module.ProjectSnapshots, "_present", staticmethod(lambda path: pytest.fail(f"read {path}")))
    assert snapshots.open_store(project).changes(before, _take(project)).files == []


# --- contents -----------------------------------------------------------------

def test_contents_are_stored_byte_for_byte(store, project):  # noqa: F811
    files = {
        ".gitattributes": b"*.txt text eol=crlf\n*.id ident\n*.low filter=lower\n*.u working-tree-encoding=UTF-16\n",
        "crlf.txt": b"one\r\ntwo\r\n", "lf.txt": b"one\ntwo\n", "mixed.txt": b"one\r\ntwo\n", "a.id": b"$Id: mine $\n",
        "b.low": b"Lower\n", "c.u": "text\n".encode("utf-16"), "zero": b"", "\u00e9\u4e2d.md": b"\0binary\xff",
    }
    _checkout(project, files, ("core.autocrlf", "true"), ("filter.lower.clean", "tr A-Z a-z"),
              ("filter.lower.smudge", "tr a-z A-Z"))
    assert _held(project, _take(project)) == files


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_a_file_git_is_told_to_ignore_changes_of_is_read_from_the_disk(store, project, flag):  # noqa: F811
    _checkout(project, {"local.conf": b"committed\n", "other": b"o"})
    git(project, "update-index", flag, "local.conf")
    _put(project, {"local.conf": b"the user's own\n"})
    before = _take(project)
    assert _held(project, before)["local.conf"] == b"the user's own\n"
    (project / "local.conf").unlink()
    assert _names(project, [c.path for c in snapshots.open_store(project).changes(before, _take(project)).files]) == ["local.conf"]


@pytest.mark.parametrize("kind", ["split", "sparse", "worktree", "conflict", "intent"])
def test_every_kind_of_checkout_is_a_start(store, project, tmp_path, kind):  # noqa: F811
    folder = project
    _checkout(project, {"in/a.txt": b"a", "out/b.txt": b"b", "c.txt": b"base\n"})
    if kind == "split":
        git(project, "update-index", "--split-index")
    elif kind == "sparse":
        git(project, "sparse-checkout", "set", "--cone", "--sparse-index", "in")
        _put(project, {"out/b.txt": b"written again by the user"})
    elif kind == "worktree":
        folder = tmp_path / "tree"
        git(project, "worktree", "add", "-q", str(folder))
    elif kind == "conflict":
        git(project, "checkout", "-q", "-b", "other")
        _put(project, {"c.txt": b"other\n"})
        git(project, "commit", "-qam", "2")
        git(project, "checkout", "-q", "main")
        _put(project, {"c.txt": b"mine\n"})
        git(project, "commit", "-qam", "3")
        with pytest.raises(subprocess.CalledProcessError):
            git(project, "merge", "other")
    else:
        _put(project, {"new.txt": b"not empty"})
        git(project, "add", "-N", "new.txt")
    _put(folder, {"in/a.txt": b"changed"})
    assert _held(folder, _take(folder)) == _files(folder)


def test_the_project_s_own_repository_is_only_read(store, project):  # noqa: F811
    _checkout(project, {"a.txt": b"a", "b/c.txt": b"c"})
    own = lambda: {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in (project / ".git").rglob("*") if path.is_file()}
    before = own()
    _take(project)
    _put(project, {"a.txt": b"2"})
    _take(project)
    assert own() == before


def test_contents_stay_when_the_project_s_repository_loses_them(store, project):  # noqa: F811
    _checkout(project, {"a.txt": b"first"})
    snapshot = _take(project)
    _put(project, {"a.txt": b"second"})
    git(project, "add", "-A")
    git(project, "commit", "-q", "--amend", "-m", "x")
    git(project, "reflog", "expire", "--expire=now", "--all")
    git(project, "gc", "-q", "--prune=now")
    assert _held(project, snapshot) == {"a.txt": b"first"}


@pytest.mark.parametrize("same_process", [True, False])
def test_a_file_replaced_by_one_of_the_same_size_and_second_is_not_missed(store, project, same_process):  # noqa: F811
    second = (int(time.time()) - 100) * 10**9
    for name, content, moment in (("a", b"AAAA", second + 10**8), ("b", b"BBBB", second + 7 * 10**8)):
        _put(project, {name: content})
        os.utime(project / name, ns=(moment, moment))
    _take(project)
    # Age the private Git index so the next snapshot sees it as older than now without waiting 1.1s.
    index = snapshots.open_store(project).repository.folder / "index"
    old = time.time() - 2
    os.utime(index, (old, old))
    before = _take(project)
    os.replace(project / "a", project / "b")
    if not same_process:
        store_module._stores.clear()
    after = _take(project)
    assert _held(project, before) == {"a": b"AAAA", "b": b"BBBB"} and _held(project, after) == {"b": b"AAAA"}


def test_an_unchanged_project_starts_no_git_and_a_recent_write_is_still_looked_at(store, project, monkeypatch):  # noqa: F811
    _put(project, {"a": b"one"})
    _take(project)
    ran = []
    run = Repository.run
    monkeypatch.setattr(Repository, "run", lambda self, *args, **options: ran.append(args[0]) or run(self, *args, **options))
    _take(project)
    assert ran  # Written within the last two seconds: the same times need not mean the same content.
    old = time.time() - 60
    os.utime(project / "a", (old, old))
    created = os.stat(project / "a").st_ctime
    monkeypatch.setattr(store_module, "_TIMES_SETTLE_NS", -1 if created > old else store_module._TIMES_SETTLE_NS)
    first = _take(project)
    ran.clear()
    assert _take(project) == first and ran == []
    (project / "a").write_bytes(b"two")
    assert _held(project, _take(project)) == {"a": b"two"}


def test_ignored_files_are_held_and_folders_of_programs_are_not(store, project):  # noqa: F811
    _put(project, {".gitignore": b".env\n*.log\n", ".env": b"SECRET", "x.log": b"log", "node_modules/m/i.js": b"m",
                   "src/build/out.o": b"o", "src/a.c": b"c"})
    snapshot = _take(project)
    assert set(_held(project, snapshot)) == {".gitignore", ".env", "x.log", "src/a.c"}
    assert not snapshot.notes.knows("node_modules/m/i.js") and not snapshot.notes.knows("src/build/new")
    assert snapshot.notes.knows("src/never.c")


def test_a_tracked_file_in_a_folder_of_programs_is_held(store, project):  # noqa: F811
    _checkout(project, {"dist/tracked.js": b"t", "a": b"a"})
    _put(project, {"dist/other.js": b"o", "dist/tracked.js": b"changed"})
    assert _held(project, _take(project)) == {"dist/tracked.js": b"changed", "a": b"a"}
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, (project / "dist/tracked.js").unlink)
    _rewind_all()
    assert (project / "dist/tracked.js").read_bytes() == b"changed"


# --- what is left out is never taken for something that was not there ------------

def test_a_large_file_is_held_only_when_git_tracks_it_and_named_otherwise(store, project, monkeypatch):  # noqa: F811
    monkeypatch.setattr(listing, "MAX_FILE_BYTES", 1000)
    tracked, other = b"t" * 2000, b"o" * 2000
    _checkout(project, {"tracked.bin": tracked})
    _put(project, {"other.bin": other, "gone.bin": other, "same.bin": other, "small.bin": b"small"})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: (_put(project, {"tracked.bin": b"x", "other.bin": b"y", "small.bin": other}),
                                   (project / "gone.bin").unlink()))
    plan = plan_rewind("s", "u1")
    assert _observed(plan) == {"tracked.bin": "restore", "small.bin": "restore", "gone.bin": "skip", "other.bin": "skip"}
    _rewind("u1", restore_observed=[row["path"] for row in plan["observed"] if row["action"] == "restore"])
    assert _files(project) == {"tracked.bin": tracked, "other.bin": b"y", "same.bin": other, "small.bin": b"small"}


def test_a_link_is_not_followed_and_what_it_leads_to_is_not_held(store, project, tmp_path):  # noqa: F811
    outside = tmp_path / "outside"
    _put(outside, {"private.txt": b"p"})
    _put(project, {"src/a.txt": b"a", "keep": b"k"})
    link_directory(outside, project / "link")
    with _turn(store, "u1", "a1", "ROOT"):
        assert "link" in _take(project).notes.left_out

        def change():
            (project / "src/a.txt").unlink()
            (project / "src").rmdir()
            link_directory(outside, project / "src")
        _command(project, change)
    plan = plan_rewind("s", "u1")
    assert {row["path"]: row["reason"] for row in plan["observed"]} == {str(project / "src/a.txt"): "in_the_way"}
    assert _files(outside) == {"private.txt": b"p"}


def test_a_nested_checkout_is_held_and_its_history_is_named(store, project):  # noqa: F811
    _put(project, {"top.txt": b"t"})
    (project / "lib").mkdir()
    _checkout(project / "lib", {"src/a.py": b"a"})
    (project / "unborn").mkdir()
    git(project / "unborn", "init", "-q")
    _put(project, {"unborn/n.txt": b"n"})
    snapshot = _take(project)
    assert _held(project, snapshot) == {"top.txt": b"t", "lib/src/a.py": b"a", "unborn/n.txt": b"n"}
    assert snapshot.notes.left_out["lib/.git"] == "folder"


@windows
def test_names_git_refuses_do_not_stop_the_snapshot(store, project):  # noqa: F811
    _put(project, {"a.txt": b"first", "sub/z": b"z"})
    _take(project)
    long = "\\\\?\\" + str(project)
    odd = [long + "\\nul", long + "\\sub\\end.", long + "\\aux.c"]
    for path in odd:
        with open(path, "wb") as stream:
            stream.write(b"x")
    try:
        _put(project, {"a.txt": b"second"})
        snapshot = _take(project)
        assert _held(project, snapshot) == {"a.txt": b"second", "sub/z": b"z"}
        assert {name for name, reason in snapshot.notes.left_out.items() if reason == "name"} == {"nul", "sub/end.", "aux.c"}
    finally:
        for path in odd:
            os.unlink(path)


@windows
def test_a_file_another_program_holds_is_not_taken_for_missing(store, project):  # noqa: F811
    import ctypes
    from ctypes import wintypes

    _put(project, {"held.db": b"first", "new.db": b"n", "a.txt": b"a"})
    _take(project)
    _put(project, {"held.db": b"second", "a.txt": b"b", "later.db": b"l"})
    create = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
    create.restype = wintypes.HANDLE
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                       wintypes.HANDLE]
    handles = [create(str(project / name), 0x80000000, 0, None, 3, 0, None) for name in ("held.db", "later.db")]
    try:
        held = _take(project)
    finally:
        for handle in handles:
            ctypes.WinDLL("kernel32").CloseHandle(wintypes.HANDLE(handle))
    assert held.notes.unread == ("held.db", "later.db") and not held.notes.knows("later.db")
    changes = snapshots.open_store(project).changes(held, _take(project))
    assert changes.files == [] and _names(project, changes.unsaved) == ["held.db", "later.db"]


def test_a_file_that_appears_where_nothing_is_known_is_not_offered_for_deletion(store, project, monkeypatch):  # noqa: F811
    monkeypatch.setattr(listing, "MAX_FILE_BYTES", 1000)
    _put(project, {"log.txt": b"l" * 2000})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: _put(project, {"log.txt": b"cut"}))
    assert _observed(plan_rewind("s", "u1")) == {"log.txt": "skip"}


def test_openprogram_s_own_data_is_left_out(store, project, monkeypatch):  # noqa: F811
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: project / "data" / "state")
    _put(project, {"a.txt": b"a", "data/state/config.json": b"{}"})
    assert _held(project, _take(project)) == {"a.txt": b"a"}


# --- names, permissions, empty folders ------------------------------------------------

def test_a_moved_file_goes_back_and_a_new_one_goes_away_only_when_asked(store, project):  # noqa: F811
    text = "".join(f"line {n}\n" for n in range(50)).encode()
    _put(project, {"old/a.txt": b"moved", "old/b.txt": text})

    def change():
        (project / "new").mkdir()
        (project / "old/a.txt").rename(project / "new/a.txt")
        (project / "old/b.txt").unlink()
        _put(project, {"new/b.txt": text + b"and more\n", "made.txt": b"made"})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, change)
    rows = {_names(project, [row["path"]])[0]: row for row in plan_rewind("s", "u1")["observed"]}
    assert rows["new/a.txt"]["restores"] == str(project / "old/a.txt")
    assert rows["new/b.txt"]["restores"] == str(project / "old/b.txt")
    _rewind("u1", restore_observed=[str(project / "new/a.txt")])
    assert _files(project) == {"old/a.txt": b"moved", "new/b.txt": text + b"and more\n", "made.txt": b"made"}


def test_a_file_from_elsewhere_stays_and_one_made_again_does_not(store, project, tmp_path):  # noqa: F811
    _put(project, {"keep": b"k", "again": b"first\n", "original": b"original\n"})
    _put(tmp_path, {"outside": b"the only copy\n"})
    for path in (tmp_path / "outside", project / "original"):
        os.utime(path, (1_600_000_000, 1_600_000_000))
    time.sleep(0.1)

    def bring():
        os.rename(tmp_path / "outside", project / "brought")
        shutil.copy2(project / "original", project / "copy")
        _put(project, {"again": b"second\n", "made": b"made\n"})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, (project / "again").unlink)
        _command(project, bring)
    observed = {os.path.basename(row["path"]): (row["action"], row.get("reason")) for row in plan_rewind("s", "u1")["observed"]}
    assert observed == {"brought": ("skip", "only_copy"), "copy": ("delete", None), "made": ("delete", None),
                        "again": ("restore", None)}


@pytest.mark.skipif(os.name == "nt", reason="a folder has access bits on POSIX only")
def test_folders_come_back_with_their_access_rights(store, project):  # noqa: F811
    _put(project, {"open/shared/a": b"a", "open/private/b": b"b"})
    (project / "open/shared/empty").mkdir()
    rights = {"open": 0o755, "open/shared": 0o775, "open/private": 0o700, "open/shared/empty": 0o750}
    for name, mode in rights.items():
        os.chmod(project / name, mode)
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: shutil.rmtree(project / "open"))
    _rewind_all()
    assert {name: stat.S_IMODE(os.stat(project / name).st_mode) for name in rights} == rights


def test_a_name_changed_only_in_case_is_the_same_file(store, project, monkeypatch):  # noqa: F811
    from openprogram.state.store.snapshot.project_snapshots.store import ProjectSnapshots
    _put(project, {"Read.me": b"one", "Same.txt": b"same"})
    if not (project / "read.ME").exists():
        pytest.skip("the disk tells names apart by case")
    pair, compared, gone_through = ProjectSnapshots._same_files, [], []

    class Pairs(dict):
        def values(self):
            gone_through.append(1)
            return super().values()
    monkeypatch.setattr(ProjectSnapshots, "_same_files",
                        lambda *a: compared.append(1) or Pairs(pair(*a)))
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: (os.rename(project / "Read.me", project / "READ.me"),
                                   os.rename(project / "Same.txt", project / "SAME.txt"),
                                   _put(project, {"READ.me": b"two"})))
    assert _observed(plan_rewind("s", "u1")) == {"READ.me": "restore"}
    # Once a comparison, not once a file: a renamed folder can hold thousands.
    assert compared and len(gone_through) == len(compared)


def test_the_read_only_mark_and_empty_folders_come_back(store, project):  # noqa: F811
    _put(project, {"d/ro.txt": b"r", "d/plain.txt": b"p"})
    (project / "d/empty/deeper").mkdir(parents=True)
    os.chmod(project / "d/ro.txt", stat.S_IREAD)
    mode = os.stat(project / "d/ro.txt").st_mode

    def change():
        os.chmod(project / "d/ro.txt", stat.S_IWRITE)
        for name in ("ro.txt", "plain.txt"):
            (project / "d" / name).unlink()
        for name in ("d/empty/deeper", "d/empty", "d"):
            (project / name).rmdir()
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, change)
    _rewind_all()
    assert _files(project) == {"d/ro.txt": b"r", "d/plain.txt": b"p"}
    assert os.stat(project / "d/ro.txt").st_mode == mode
    assert (project / "d/empty/deeper").is_dir()
    os.chmod(project / "d/ro.txt", stat.S_IWRITE)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_permissions_come_back(store, project):  # noqa: F811
    _put(project, {".env": b"secret", "run.sh": b"#!/bin/sh\n"})
    os.chmod(project / ".env", 0o600)
    os.chmod(project / "run.sh", 0o750)
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: [(project / name).unlink() for name in (".env", "run.sh")])
    _rewind_all()
    assert [stat.S_IMODE(os.stat(project / name).st_mode) for name in (".env", "run.sh")] == [0o600, 0o750]


# --- edits, commands and conversations together ---------------------------------------

def test_a_command_after_an_edit_and_an_edit_after_a_command(store, project):  # noqa: F811
    _put(project, {"a": b"a0\n", "b": b"b0\n", "c": b"c0\n"})
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(project / "a", "a1\n")
        _command(project, lambda: _put(project, {"a": b"a2\n", "b": b"b1\n", "c": b"c1\n"}))
        _edit(project / "b", "b2\n")
        _command(project, lambda: (project / "c").unlink())
    with _turn(store, "u2", "a2", "a1"):
        _command(project, lambda: _put(project, {"c": b"c3\n"}))
    rows = plan_rewind("s", "u1")["observed"]
    assert {os.path.basename(row["path"]): (row["action"], row["additions"], row["deletions"]) for row in rows} == {
        name: ("restore", 1, 1) for name in "abc"}
    _rewind_all()
    assert _files(project) == {"a": b"a0\n", "b": b"b0\n", "c": b"c0\n"}


def test_a_file_the_user_edited_afterwards_is_left_alone(store, project):  # noqa: F811
    _put(project, {"a": b"a", "b": b"b"})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: _put(project, {"a": b"a1", "b": b"b1"}))
    _put(project, {"a": b"the user's"})
    assert {os.path.basename(row["path"]): row["reason"] for row in plan_rewind("s", "u1")["observed"]} == {
        "a": "changed_since_edit", "b": None}


def test_a_command_in_a_folder_of_the_project_covers_all_of_it(store, project):  # noqa: F811
    _put(project, {"sub/x": b"x", "other/y": b"y"})
    with _turn(store, "u1", "a1", "ROOT"):
        before = helpers.prepare_bash_checkpoint(str(project / "sub"))
        assert "scan" not in before
        (project / "other/y").unlink()
        helpers.record_bash_mutations(str(project / "sub"), before)
    assert _observed(plan_rewind("s", "u1")) == {"y": "restore"}


def test_a_command_in_another_folder_has_the_scan_there(store, project, tmp_path):  # noqa: F811
    other = tmp_path / "other"
    _put(other, {"o": b"o"})
    _put(project, {"p": b"p"})
    with _turn(store, "u1", "a1", "ROOT"):
        before = helpers.prepare_bash_checkpoint(str(other))
        _put(other, {"o": b"1"})
        _put(project, {"p": b"1"})
        helpers.record_bash_mutations(str(other), before)
    _rewind_all()
    assert _files(other) == {"o": b"o"} and _files(project) == {"p": b"p"}


def test_two_conversations_at_once_both_have_the_change(store, project):  # noqa: F811
    _put(project, {"a": b"a"})
    first = snapshots.take(project, "one", "t1", wait=60)
    second = snapshots.take(project, "two", "t2")
    (project / "a").unlink()
    changes = [snapshots.record(point, tool="bash") for point in (first, second)]
    assert [(_names(project, [c.path for c in each.files]), each.beside) for each in changes] == [
        (["a"], ("two",)), (["a"], ("one",))]
    assert [(row["session"], row["beside"]) for row in snapshots.history(project)] == [("one", ["two"]), ("two", ["one"])]
    assert snapshots.changes_of(project, snapshots.history(project)[0]).files == changes[0].files


def test_snapshots_at_the_same_time_do_not_disturb_each_other(store, project):  # noqa: F811
    _put(project, {f"f{n}": str(n).encode() for n in range(40)})
    _take(project)
    found, errors = [], []

    def work(number):
        try:
            for turn in range(3):
                _put(project, {f"by{number}": f"{turn}".encode() * 9})
                found.append((number, turn, _take(project)))
        except Exception as error:  # noqa: BLE001
            errors.append(error)
    threads = [threading.Thread(target=work, args=(number,)) for number in range(3)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert not errors
    for number, turn, snapshot in found:
        assert _held(project, snapshot)[f"by{number}"] == f"{turn}".encode() * 9


# --- failures -----------------------------------------------------------------------------

def test_the_lock_of_a_killed_git_does_not_stop_later_snapshots(store, project, monkeypatch):  # noqa: F811
    _put(project, {"a": b"1"})
    _take(project)
    clock = iter(range(0, 1000, 3))
    monkeypatch.setattr("openprogram.state.store.snapshot.project_snapshots.repository.time",
                        type("T", (), {"monotonic": lambda: next(clock), "sleep": lambda _s: None}))
    (snapshots.open_store(project).repository.folder / "index.lock").touch()
    _put(project, {"a": b"2"})
    assert _held(project, _take(project)) == {"a": b"2"}


def test_a_process_killed_during_a_snapshot_leaves_the_store_usable(store, project):  # noqa: F811
    code = (
        "import itertools, pathlib, sys\n"
        "from openprogram.host._platform.process_ownership import end_descendants_with_this_process\n"
        "end_descendants_with_this_process()\n"  # Also a Git that was made and did not start yet.
        "from openprogram.state.store.snapshot import project_snapshots as snapshots\n"
        "folder = pathlib.Path(sys.argv[1])\n"
        "for number in itertools.count():\n"
        "    for name in range(30):\n"
        "        (folder / f'k{name}').write_text(f'{number} {name}')\n"
        "    snapshots.take(folder, 's', 't', wait=60)\n"
        "    print(number, flush=True)\n"
    )
    _put(project, {"a": b"a"})
    first = _take(project)
    for moment in (0.0, 0.05, 0.1, 0.15):
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(project)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            env={**os.environ, "OPENPROGRAM_DATA_DIR": str(store_module.stores_folder().parent),
                 "PYTHONPATH": str(Path(__file__).resolve().parents[4])})
        try:
            assert child.stdout.readline().strip() == b"0"
            time.sleep(moment)
        finally:
            child.kill()
            child.wait(10)
            child.stdout.close()
        assert _held(project, _take(project)) == _files(project)
        assert _held(project, first) == {"a": b"a"}


def test_the_history_of_a_folder_that_is_gone_can_be_read_and_expires(store, project):  # noqa: F811
    _put(project, {"a": b"0"})
    _changed(project, b"1")
    (row,) = snapshots.history(project)
    (project / "a").unlink()
    project.rmdir()
    (change,) = snapshots.changes_of(project, row).files
    assert contents.read([change.before], max_bytes=100) == {change.before["digest"]: b"0"}
    opened = snapshots.open_store(project)
    assert retention.expire(opened, now=time.time() + 40 * 86400, turn_is_kept=lambda *_turn: False)
    assert snapshots.history(project) == [] and not contents.is_kept(change.before)


def test_an_index_git_cannot_read_is_built_anew(store, project):  # noqa: F811
    _put(project, {"a": b"1", "b": b"b"})
    before = _take(project)
    (snapshots.open_store(project).repository.folder / "index").write_bytes(b"DIRC cut off")
    _put(project, {"a": b"2"})
    after = _take(project)
    assert _held(project, before) == {"a": b"1", "b": b"b"} and _held(project, after) == {"a": b"2", "b": b"b"}


@pytest.mark.parametrize("why", ["no_git", "too_large", "disk_full", "off", "first_copy"])
def test_without_a_snapshot_the_scan_covers_the_command(store, project, monkeypatch, why):  # noqa: F811
    release = threading.Event()
    if why == "no_git":
        monkeypatch.setattr(Repository, "_command", lambda _self, args: ["no-such-git", *args])
        monkeypatch.setattr(Repository, "create", lambda self: self.run("init"))
    elif why == "too_large":
        monkeypatch.setattr(store_module, "list_folder", lambda *a, **k: listing.list_folder(*a, **k, max_files=1))
    elif why == "disk_full":
        monkeypatch.setattr(store_module.shutil, "disk_usage", lambda _path: type("U", (), {"free": 3}))
    elif why == "off":
        monkeypatch.setattr(snapshots, "mode", lambda: snapshots.SCAN)
    else:
        monkeypatch.setattr(snapshots, "FIRST_SECONDS", 0)
        monkeypatch.setattr(store_module.ProjectSnapshots, "_copy_first", lambda _self: release.wait(5))
    _put(project, {"a": b"a", "b": b"b"})
    try:
        with _turn(store, "u1", "a1", "ROOT"):
            before = helpers.prepare_bash_checkpoint(str(project))
            assert "scan" in before
            release.set()
            (project / "a").unlink()
            helpers.record_bash_mutations(str(project), before)
    finally:
        release.set()
    _rewind_all()
    assert _files(project) == {"a": b"a", "b": b"b"}


@pytest.mark.skipif(os.name != "nt", reason="elsewhere reading a file for the first time costs no more than again")
def test_the_first_command_in_a_checkout_reads_no_content(store, project, monkeypatch):  # noqa: F811
    monkeypatch.setattr(snapshots, "FIRST_SECONDS", 60)
    _checkout(project, {f"{n}.txt": b"%d" % n for n in range(20)})
    read = []
    monkeypatch.setattr(helpers.workspace_scan.Workspace, "_read", lambda _self, path, _item: read.append(path))
    with _turn(store, "u1", "a1", "ROOT"):
        before = helpers.prepare_bash_checkpoint(str(project))
        assert "scan" not in before and read == []
        (project / "3.txt").unlink()
        helpers.record_bash_mutations(str(project), before)
    _rewind_all()
    assert _files(project)["3.txt"] == b"3"


def test_how_often_a_snapshot_starts_git(store, project, monkeypatch):  # noqa: F811
    _put(project, {f"{n}.txt": b"%d\n" % n for n in range(5)})
    _take(project)
    own = snapshots.open_store(project)
    ran = []
    run = Repository.run
    monkeypatch.setattr(Repository, "run", lambda self, *args, **named: ran.append(args[0]) or run(self, *args, **named))

    def git_for(change):
        change()
        ran.clear()
        point = _take(project)
        started = list(ran)
        # What is kept in memory is what Git says, and the snapshot is what a new look at the store gives.
        assert own._names == own.repository.names() == _files(project).keys()
        assert own._tree == own.repository.run("write-tree").stdout.decode().strip()
        own._index_state = own._index_file()    # that command may have written the index
        assert _held(project, point) == _files(project)
        return started
    assert git_for(lambda: _put(project, {"1.txt": b"changed"})) == ["add", "write-tree", "fast-import"]
    assert git_for(lambda: None) in (["add"], [])       # the times of a file just written prove nothing yet
    assert git_for(lambda: _put(project, {"new/add 'x'.txt": b"n"})) == ["add", "update-index", "write-tree", "fast-import"]
    assert git_for(lambda: (project / "2.txt").unlink()) == ["add", "write-tree", "ls-files", "fast-import"]
    assert git_for(lambda: (project / "3.txt").rename(project / "3b.txt"))[-2:] == ["ls-files", "fast-import"]
    assert git_for(lambda: (project / "4.txt").rename(project / "4.TXT"))[-1] == "fast-import"
    assert git_for(lambda: os.utime(project / "1.txt", (1, 1))) == ["add"]


def test_a_snapshot_that_fails_afterwards_is_not_read_as_no_change(store, project, monkeypatch):  # noqa: F811
    _put(project, {"a": b"a"})
    with _turn(store, "u1", "a1", "ROOT"):
        before = helpers.prepare_bash_checkpoint(str(project))
        (project / "a").unlink()

        def fails(*_args, **_options):
            raise GitFailed("disk error")
        monkeypatch.setattr(store_module.ProjectSnapshots, "_take", fails)
        helpers.record_bash_mutations(str(project), before)
    assert plan_rewind("s", "u1")["shell_gaps"] == ["snapshot_failed"]
    assert snapshots.history(project)[-1]["after"] is None


def test_the_home_folder_has_no_snapshots(store, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    for folder in (tmp_path / "home", tmp_path):
        with pytest.raises(snapshots.NoSnapshot) as refusal:
            snapshots.take(folder, "s", "t")
        assert refusal.value.reason == "home"


def test_what_only_the_scan_finds_is_logged_when_both_run(store, project, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr(snapshots, "mode", lambda: snapshots.COMPARE)
    _put(project, {"a": b"a", "b": b"b"})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: _put(project, {"a": b"1"}))
        assert not [row for row in caplog.records if "differ" in row.message]
        monkeypatch.setattr(store_module.ProjectSnapshots, "_differences", lambda *_args: ({}, {}))
        _command(project, lambda: _put(project, {"b": b"1"}))
    assert [row.message for row in caplog.records if "differ" in row.message] == [
        f"snapshots and scan differ in {project / 'b'}: missed"]


# --- how long ------------------------------------------------------------------------------

def _changed(folder, content, session="s", turn="a1"):
    before = snapshots.take(folder, session, turn, wait=60)
    _put(folder, {"a": content})
    snapshots.record(before, tool="bash")


def test_a_change_expires_after_thirty_days_unless_a_rewind_needs_it(store, project):  # noqa: F811
    _put(project, {"a": b"0"})
    _changed(project, b"1", turn="needed")
    _changed(project, b"2", turn="old")
    _changed(project, b"3", turn="new")
    opened = snapshots.open_store(project)
    states = [snapshots.changes_of(project, row).files[0].before for row in snapshots.history(project)]
    rows = snapshots.history(project)
    for row in rows[:2]:
        row["ended"] -= 31 * 86400
    retention._write_lines(opened.folder / "changes.jsonl", rows)
    store_module._write_json(opened.folder / "snapshots.json", {id: 0 for id in opened.taken()})
    assert retention.expire(opened, turn_is_kept=lambda _session, turn: turn == "needed")
    assert [row["turn"] for row in snapshots.history(project)] == ["needed", "new"]
    assert not retention.expire(opened, turn_is_kept=lambda _session, turn: turn == "needed")
    assert len(contents.available(states)) == 3  # Every state is the end of a change that stays, or its beginning.
    assert [contents.is_kept(state) for state in states] == [True, True, True]
    _changed(project, b"4")
    assert _held(project, _take(project)) == {"a": b"4"}


def test_the_largest_store_gives_way_first(store, project, tmp_path):  # noqa: F811
    small = tmp_path / "small"
    _put(small, {"a": b"0"})
    _changed(small, b"1")
    _put(project, {"a": b"0"})
    for _turn_number in range(4):
        _changed(project, os.urandom(300_000))
    opened = snapshots.open_store(project)
    first = snapshots.changes_of(project, snapshots.history(project)[1]).files[0].before
    limit = opened.repository.size() + snapshots.open_store(small).repository.size() - 200_000
    retention.bound_total(store_module.stores_folder(), limit)
    assert len(snapshots.history(small)) == 1 and 0 < len(snapshots.history(project)) < 4
    assert opened.repository.size() < limit
    assert not contents.is_kept(first) or first["digest"] in contents.available([first])
    assert _held(project, _take(project)) == _files(project)


def test_the_store_of_a_removed_worktree_goes_before_those_of_projects(store, project, tmp_path, monkeypatch):  # noqa: F811
    base = store_module.stores_folder()
    worktree, moved = base.parent / "worktrees" / "wt_1", tmp_path / "moved"
    for folder in (project, worktree, moved):
        _put(folder, {"a": b"0"})
        _changed(folder, os.urandom(300_000 if folder is project else 100_000))
    stores = {folder: snapshots.open_store(folder) for folder in (project, worktree, moved)}
    retention.expire_all(base)
    assert len(retention.stores(base)) == 3
    for folder in (worktree, moved):
        shutil.rmtree(folder)
    retention.expire_all(base)
    assert {each.root for each in retention.stores(base)} == {stores[project].root, stores[moved].root}

    limit = stores[project].stored.size() + 1000
    monkeypatch.setattr(retention, "_GONE_DAYS", 0)
    retention.bound_total(base, limit)
    assert not stores[moved].complete() and len(snapshots.history(project)) == 1


def test_what_a_running_command_started_from_stays(store, project):  # noqa: F811
    _put(project, {"a": b"0"})
    running = snapshots.take(project, "s", "a1", wait=60)
    for content in (b"1", b"2"):
        _changed(project, content, session="other")
    assert retention.expire(snapshots.open_store(project), drop=2)
    assert snapshots.history(project) == []
    (change,) = snapshots.record(running, tool="bash").files
    assert contents.read([change.before], max_bytes=9) == {change.before["digest"]: b"0"}


def test_every_store_is_gone_over_once_a_day(store, project, monkeypatch):  # noqa: F811
    _put(project, {"a": b"0"})
    stamp = store_module.stores_folder() / retention.STAMP
    seen = []
    monkeypatch.setattr(retention, "expire_all", seen.append)
    monkeypatch.setattr(retention, "threading", SimpleNamespace(
        Thread=lambda target, args, **_options: SimpleNamespace(start=lambda: target(*args))))
    _changed(project, b"1")
    _changed(project, b"2")
    assert seen == [stamp.parent]
    os.utime(stamp, (time.time() - 90000,) * 2)
    _changed(project, b"3")
    assert len(seen) == 2


def test_a_file_whose_snapshot_expired_is_named_and_not_deleted(store, project):  # noqa: F811
    _put(project, {"a": b"0", "b": b"b"})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: (_put(project, {"a": b"1"}), (project / "b").unlink()))
    store_module._write_json(snapshots.open_store(project).folder / "snapshots.json", {})
    plan = plan_rewind("s", "u1")
    assert {os.path.basename(row["path"]): row["reason"] for row in plan["observed"]} == {"a": "no_backup", "b": "no_backup"}


def test_the_page_shows_the_lines_of_a_stored_change(store, project):  # noqa: F811
    from openprogram.interfaces.server.websocket_actions.turn_files.diff_shared import _state_bytes

    _put(project, {"a": b"one\n"})
    with _turn(store, "u1", "a1", "ROOT") as session_dir:
        _command(project, lambda: _put(project, {"a": b"one\ntwo\n"}))
    (row,) = helpers.CheckpointStore(session_dir).list_file_history("a1")
    assert row["stats"] == {"added": 1, "removed": 0, "binary": False} and row["recoverability"] == "observed"
    assert _state_bytes(session_dir, "a1", row["before"]) == (b"one\n", "available")
    assert _state_bytes(session_dir, "a1", row["after"]) == (b"one\ntwo\n", "available")
