"""The scans around a shell command: what they cover in a Git checkout, where
a file's earlier content comes from, and what they read again."""
from __future__ import annotations

import itertools
import os
import subprocess
import time

import pytest

from openprogram.runtime.conversation.rewinds.rewind import plan_rewind
from openprogram.state.store.snapshot.checkpoint import helpers, workspace_scan
from tests.unit.dag.test_rewind_modes import Session, store  # noqa: F401
from tests.unit.dag.test_rewind_observed import _observed, _rewind, _turn, work  # noqa: F401


def git(folder, *args):
    return subprocess.run(
        # One pack for all objects, and nothing forced to the disk.
        ["git", "-C", str(folder), "-c", "core.fsync=none", "-c", "core.bigFileThreshold=1", "-c", "core.autocrlf=false",
         "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
        check=True, capture_output=True, text=True).stdout


def _checkout(folder, files, *config):
    git(folder, "init", "-q")
    for name, value in config:
        git(folder, "config", name, value)
    _write(folder, files)
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", "first")


_moments = itertools.count(time.time_ns() - 20_000 * 10**9, 1_000_000_001)


def _write(folder, files):
    """Write files, each in a second of its own long before Git's index is:
    many builds of Git compare whole seconds only."""
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode())
        moment = next(_moments)
        os.utime(path, ns=(moment, moment))


@pytest.fixture(autouse=True)
def no_tick(monkeypatch):
    """Files written just before a scan count as written long before it."""
    monkeypatch.setattr(workspace_scan, "_TICK_NS", 0)


@pytest.fixture
def counted(monkeypatch):
    """How often the scan opens a file, lists a folder and starts a process."""
    counts = {"open": 0, "scandir": 0, "run": 0, "lstat": 0}

    def count(owner, name):
        real = getattr(owner, name)

        def call(*args, **options):
            counts[name] += 1
            return real(*args, **options)

        monkeypatch.setattr(owner, name, call)

    count(os, "open")
    count(os, "scandir")
    count(os, "lstat")
    count(subprocess, "run")
    return counts


def _changed(work, change, **options):
    """``path → (before, after)`` as recorded around ``change``."""
    space = workspace_scan.workspace(work)
    before = space.scan()
    space.keep_contents(before, **options)
    change()
    changes, unsaved = helpers._bash_differences(
        before, space.scan(),
        from_git=lambda files: workspace_scan.contents_from_git(space.root, before.index, files))
    name = lambda path: os.path.relpath(path, space.root).replace(os.sep, "/")
    return {name(path): (old, new) for path, old, new, *_ in changes}, [name(path) for path in unsaved]


@pytest.mark.parametrize("in_git", [False, True])
def test_a_second_command_in_an_unchanged_workspace_reads_nothing(work, counted, in_git):
    files = {f"pkg{number % 7}/{number}.py": f"{number}\n" for number in range(70)}
    if in_git:
        _checkout(work, files)
    else:
        _write(work, files)
    for _ in range(2):
        for name in counted:
            counted[name] = 0
        before = helpers.prepare_bash_checkpoint(str(work)) or _scan_and_keep(work)
        workspace_scan.workspace(work).scan()
    assert len(before.files) == 70 and all(item.content for item in before.files.values())
    assert (counted["open"], counted["scandir"], counted["run"]) == (0, 0, 0)
    # One a file and scan, and a few that resolve the folder's path.
    assert 2 * 70 <= counted["lstat"] < 3 * 70


def _scan_and_keep(work):
    space = workspace_scan.workspace(work)
    scan = space.scan()
    space.keep_contents(scan)
    return scan


def test_many_contents_are_read_at_once_within_the_budget_and_the_time(work):
    files = {f"{number}.txt": bytes([number]) * 100 for number in range(60)}
    for name, content in files.items():
        (work / name).write_bytes(content)
    space = workspace_scan.workspace(work)
    late = space.scan()
    space.keep_contents(late, until=time.monotonic() - 1)
    assert not any(item.content for item in late.files.values())
    # What was too late then is read for the next command.
    scan = _scan_and_keep(work)
    held = {os.path.basename(path): item.content for path, item in scan.files.items()}
    assert {name: held[name] for name in files} == files
    workspace_scan._workspaces.clear()
    space = workspace_scan.workspace(work)
    small = space.scan()
    space.keep_contents(small, 100 * 40)
    assert sum(len(item.content or b"") for item in small.files.values()) <= 100 * 40
    assert sum(item.content is not None for item in small.files.values()) >= 39


@pytest.mark.parametrize("readers", [1, 8])
def test_contents_read_at_once_are_those_read_one_after_another(work, monkeypatch, readers):
    monkeypatch.setattr(workspace_scan, "_READERS", readers)
    _checkout(work, {**{f"{number}.py": f"{number}\n" * 50 for number in range(40)}, "large.py": "x" * 3000})
    _write(work, {f"new{number}.txt": f"n{number}\n" * 50 for number in range(40)})
    space = workspace_scan.workspace(work)
    scan = space.scan()
    space.keep_contents(scan, 2000)
    held = {os.path.basename(path): item.content for path, item in scan.files.items() if item.content is not None}
    # The last modified first, 200 bytes each: ten in the budget of all files, ten in that of those Git does not track.
    assert held == {f"new{number}.txt": f"n{number}\n".encode() * 50 for number in range(20, 40)}
    space = workspace_scan.Workspace(space.root)
    scan = space.scan()
    space.keep_contents(scan, until=time.monotonic() - 1)
    assert not any(item.content for item in scan.files.values())


def test_a_file_that_is_written_after_the_scan_does_not_count_as_its_earlier_content(work):
    _write(work, {"a.py": "earlier\n", "b.py": "b\n"})
    space = workspace_scan.workspace(work)
    scan = space.scan()
    (work / "a.py").write_bytes(b"later, by the user\n")
    space.keep_contents(scan)
    assert {os.path.basename(path): item.content for path, item in scan.files.items()} == {"a.py": None, "b.py": b"b\n"}


def test_after_a_change_only_the_changed_file_is_read(work, counted):
    _write(work, {f"{number}.py": f"{number}\n" for number in range(50)})
    _scan_and_keep(work)
    (work / "7.py").write_bytes(b"changed\n")
    counted["open"] = 0
    scan = _scan_and_keep(work)
    assert counted["open"] == 1
    assert scan.files[str(work.resolve() / "7.py")].content == b"changed\n"


def test_a_file_read_in_the_tick_it_was_written_is_read_again(work, counted, monkeypatch):
    """Another write in that tick would leave the same stat."""
    monkeypatch.setattr(workspace_scan, "_TICK_NS", 10**12)
    _write(work, {"a.py": "v0\n"})
    _scan_and_keep(work)
    counted["open"] = 0
    _scan_and_keep(work)
    assert counted["open"] == 1


def test_files_are_read_for_their_digest_up_to_a_budget(work, monkeypatch):
    """However many files have the size of one the conversation wrote; those Git has come last, and a later command reads none again."""
    _checkout(work, {f"tracked/{number}": f"{number:03d}\n" * 25 for number in range(10)})
    _write(work, {f"new/{number}": f"{number + 100}\n" * 25 for number in range(10)} | {"other": "x"})
    read = []
    real = workspace_scan.digest_seen
    monkeypatch.setattr(workspace_scan, "digest_seen", lambda path, item: read.append(os.path.basename(
        os.path.dirname(path))) or real(path, item))
    space = workspace_scan.workspace(work)
    for _command in range(2):
        scan = space.scan()
        space.keep_contents(scan, max_total_bytes=0)
        space.name_contents(scan, {100}, 1250)
    assert read == ["new"] * 10 + ["tracked"] * 2
    assert sum(item.digest is not None for item in scan.files.values()) == 12


def test_file_5000_of_a_checkout_goes_back(store, work):
    Session(store, "s")
    text = {f"src/{number // 100:02d}/{number:04d}.txt": f"{number:04d}\n" + "x" * 1000 for number in range(5100)}
    _checkout(work, text)
    names = ["src/49/4999.txt", "src/00/0001.txt", "src/00/0002.txt"]
    with _turn(store, "u1", "a1", "ROOT"):
        before = helpers.prepare_bash_checkpoint(str(work))
        held = sum(len(item.content or b"") for item in before["scan"].files.values())
        assert not before["scan"].truncated and held <= workspace_scan.MAX_CONTENT_BYTES < 5100 * 1000
        (work / names[0]).write_text("changed\n")
        (work / names[1]).write_text("changed\n")
        (work / names[2]).unlink()
        helpers.record_bash_mutations(str(work), before)
    assert plan_rewind("s", "u1")["shell_gaps"] == []
    plan = _rewind("u1", restore_observed=[str(work.resolve() / name) for name in names])
    assert sorted(_observed(plan)) == ["0001.txt", "0002.txt", "4999.txt"]
    assert all((work / name).read_text() == text[name] for name in names)


def test_what_a_command_commits_or_checks_out_has_its_earlier_content(work):
    """The index of the command's end no longer names the earlier object."""
    _checkout(work, {"a.txt": "one\n", "b.txt": "kept\n"})

    def command():
        _write(work, {"a.txt": "two\n"})
        git(work, "commit", "-q", "-am", "second")
        git(work, "gc", "-q")

    assert _changed(work, command, max_total_bytes=0) == ({"a.txt": (b"one\n", b"two\n")}, [])
    assert _changed(work, lambda: git(work, "checkout", "-q", "HEAD~1"), max_total_bytes=0) == (
        {"a.txt": (b"two\n", b"one\n")}, [])


def test_git_answers_only_for_the_content_the_file_really_had(work):
    _checkout(work, {
        ".gitattributes": "*.bin filter=kept\n*.crlf text eol=crlf\n",
        "crlf.crlf": "one\r\ntwo\r\n", "filtered.bin": "aaaa\n", "edited.txt": "one\n", "copied.txt": "one\n",
    })
    (work / "edited.txt").write_text("two\n")
    os.utime(work / "copied.txt", (1, 1))  # as after a copy of the folder

    def command():
        for name in ("crlf.crlf", "filtered.bin", "edited.txt", "copied.txt"):
            (work / name).write_bytes(b"changed\n")

    assert _changed(work, command, max_total_bytes=0) == (
        {"crlf.crlf": (b"one\r\ntwo\r\n", b"changed\n")}, ["copied.txt", "edited.txt", "filtered.bin"])


def test_new_files_count_although_ignored_output_is_cut_off(work):
    _checkout(work, {"src/a.py": "v0\n", ".gitignore": "out/\n"})
    _write(work, {f"out/{number}.o": "x" for number in range(30)} | {"notes/deep/n.md": "v0\n"})
    space = workspace_scan.workspace(work)
    before = space.scan(8)
    names = {os.path.relpath(path, space.root).replace(os.sep, "/") for path in before.files}
    assert before.truncated and {"src/a.py", ".gitignore", "notes/deep/n.md"} <= names
    _write(work, {"src/b.py": "new\n", "src/new/c.py": "new\n", "out/later.o": "new\n"})
    changes, _ = helpers._bash_differences(before, space.scan(8))
    assert sorted(os.path.basename(path) for path, *_ in changes) == ["b.py", "c.py"]


def test_ignored_files_and_tracked_files_in_a_skipped_folder_are_covered(work):
    _checkout(work, {"build/run.sh": "v0\n", ".gitignore": ".env\ndata/\n", "node_modules/x.js": "v0\n"})
    _write(work, {".env": "KEY=0\n", "data/set.csv": "v0\n", "build/output.o": "v0\n"})

    def command():
        _write(work, {".env": "KEY=1\n", "data/set.csv": "v1\n", "build/run.sh": "v1\n", "build/output.o": "v1\n"})

    changes, unsaved = _changed(work, command)
    assert sorted(changes) == [".env", "build/run.sh", "data/set.csv"] and unsaved == []


def test_a_file_only_git_took_up_or_let_go_did_not_change(work):
    """Undo would delete the first as a new file. Neither was written."""
    _checkout(work, {"dist/kept.js": "v0\n", "a.txt": "v0\n"})
    _write(work, {"dist/own.js": "never tracked\n"})
    assert _changed(work, lambda: git(work, "add", "-f", "dist/own.js")) == ({}, [])
    assert _changed(work, lambda: git(work, "rm", "-q", "--cached", "dist/kept.js")) == ({}, [])

    def command():
        git(work, "rm", "-q", "--cached", "dist/own.js")
        _write(work, {"dist/own.js": "v1\n"})

    assert _changed(work, command) == ({"dist/own.js": (b"never tracked\n", b"v1\n")}, [])


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions and links")
def test_what_the_first_scan_could_not_see_is_not_a_new_file(work):
    _write(work, {"closed/a.txt": "v0\n", "target.txt": "v0\n"})
    (work / "link.txt").symlink_to("target.txt")
    (work / "closed").chmod(0)

    def command():
        (work / "closed").chmod(0o755)
        (work / "link.txt").unlink()  # as ``sed -i`` does with a link
        _write(work, {"link.txt": "v1\n", "new.txt": "v1\n"})

    try:
        # Undo would delete the link's place; it is named as not saved.
        assert _changed(work, command) == ({"new.txt": (None, b"v1\n")}, ["link.txt"])
    finally:
        (work / "closed").chmod(0o755)


def test_a_later_write_is_not_kept_for_the_command_that_made_it(work):
    """Two commands at once: one scans before the other writes, and reads after it."""
    _write(work, {"a.txt": "one\n"})
    space = workspace_scan.workspace(work)
    first = space.scan()
    second = space.scan()  # the other command's, with the same entries
    path = str(work.resolve() / "a.txt")
    _write(work, {"a.txt": "two\n"})
    space.learn(path, first.files[path], workspace_scan.read_seen(path, first.files[path]))
    assert second.files[path].content is None
    assert helpers._bash_differences(second, space.scan()) == ([], [path])


def test_a_checkout_in_the_home_folder_leaves_program_folders_closed(work, monkeypatch):
    monkeypatch.setenv("HOME", str(work))
    monkeypatch.setenv("USERPROFILE", str(work))
    _checkout(work, {".config/app/secret": "v0\n", ".config/dist/secret": "v0\n", ".zshrc": "v0\n", "notes/a.md": "v0\n"})
    seen, _ = helpers._scan_bash_workdir(work)
    names = {os.path.relpath(path, work.resolve()).replace(os.sep, "/") for path in seen}
    assert names == {".zshrc", "notes/a.md"}


@pytest.mark.skipif(os.name == "nt", reason="a shell script as the monitor")
def test_the_repositorys_own_programs_are_not_started(work, tmp_path):
    ran = tmp_path / "ran"
    monitor = tmp_path / "monitor"
    monitor.write_text(f"#!/bin/sh\necho x >> '{ran}'\n")
    monitor.chmod(0o755)
    _checkout(work, {"a.txt": "one\n"})
    git(work, "config", "core.fsmonitor", str(monitor))
    _write(work, {"new/b.txt": "one\n"})
    assert _changed(work, lambda: (work / "a.txt").write_text("two\n"), max_total_bytes=0)[0] == {
        "a.txt": (b"one\n", b"two\n")}
    assert not ran.exists() and not (work / ".git/index.lock").exists()


def test_the_worker_keeps_the_workspaces_used_last(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_scan, "_workspaces", type(workspace_scan._workspaces)())
    roots = []
    for name in "abc":
        folder = tmp_path / name
        _write(folder, {"f.txt": "x" * 1000})
        _scan_and_keep(folder)
        roots.append(os.path.realpath(folder))
    cost = workspace_scan.workspace(roots[0]).cost
    assert 1000 <= cost < 5000
    monkeypatch.setattr(workspace_scan, "MAX_KEPT_BYTES", 2 * cost)
    workspace_scan.bound_kept()
    assert list(workspace_scan._workspaces) == [roots[2], roots[0]]
