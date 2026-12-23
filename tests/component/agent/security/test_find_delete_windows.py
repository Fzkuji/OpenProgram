"""``find … -delete`` under Git Bash deletes what its expression names.

The helper that turns ``-delete`` into the trash ``rm`` is a native program,
and MSYS expanded wildcards in what a native program passes it: ``! -name
'*.py'`` became the one ``.py`` file of the current folder, so every other
``.py`` file below it was deleted.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

from openprogram.host._platform import command_shell
from openprogram.host.backend.local import LocalBackend
from openprogram.host.sandbox import recoverable_delete as rd

pytestmark = pytest.mark.skipif(os.name != "nt", reason="MSYS command lines")


@pytest.fixture
def work(tmp_path, monkeypatch):
    if command_shell.host_shell().kind != "git-bash":
        pytest.skip("Git Bash not installed")
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr("openprogram.state.user.config.read_config",
                        lambda: {"sandbox": {"mode": "danger-full-access"}})
    root = tmp_path / "work"
    for name in ("a.py", "a.tmp", "sub/b.py", "sub/b.tmp", "sub/c.txt", "with space/d.tmp", "keep/e.tmp"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(name)
    return root


def _left(work: Path) -> set[str]:
    return {path.relative_to(work).as_posix() for path in work.rglob("*") if path.is_file()}


ALL = {"a.py", "a.tmp", "sub/b.py", "sub/b.tmp", "sub/c.txt", "with space/d.tmp", "keep/e.tmp"}


@pytest.mark.parametrize("command, left", [
    # one match in the current folder: the pattern became that file's name
    ("find . -type f ! -name '*.py' -delete", {"a.py", "sub/b.py"}),
    ("find . -name '*.tmp' -delete", {"a.py", "sub/b.py", "sub/c.txt"}),
    ("find . -name '?.tmp' -delete", {"a.py", "sub/b.py", "sub/c.txt"}),
    ("find . -name '[ab].tmp' -delete", ALL - {"a.tmp", "sub/b.tmp"}),
    # several matches: an error before
    ("find . -path './sub/*' -type f -delete", ALL - {"sub/b.py", "sub/b.tmp", "sub/c.txt"}),
    ("find 'with space' -name '*.tmp' -delete", ALL - {"with space/d.tmp"}),
])
def test_a_quoted_pattern_reaches_find_as_written(work, command, left):
    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        done = LocalBackend().run(command, timeout=60, cwd=str(work))
    assert done.exit_code == 0, done.stderr
    assert _left(work) == left
    assert {Path(row["original_path"]).name for row in rd.list_deleted()} == {
        Path(name).name for name in ALL - left}


def test_an_absolute_exclusion_still_matches(work):
    # The start and the exclusion are both POSIX paths; MSYS would rewrite the
    # first to a drive path and leave the second, which then matches nothing.
    command = "here=$(pwd); find \"$here\" -name '*.tmp' ! -path \"$here/keep/*\" -delete"
    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        done = LocalBackend().run(command, timeout=60, cwd=str(work))
    assert done.exit_code == 0, done.stderr
    assert _left(work) == {"a.py", "sub/b.py", "sub/c.txt", "keep/e.tmp"}


NAMES = ("app/[slug]/page.tsx", "it's.txt", "a;b.txt", "~t.x", "space here.txt", "\u4e2d\u6587.txt", "plain.txt")


def _named(work: Path) -> Path:
    root = work / "named"
    for name in NAMES:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x")
    return root


@pytest.mark.parametrize("command", [
    'find "$(pwd)" -type f -delete', 'find . -type f -delete', 'rm -r "$(pwd)"/*',
])
def test_names_msys_does_not_convert_are_deleted_too(work, command):
    root = _named(work)
    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        done = LocalBackend().run(command, timeout=60, cwd=str(root))
    assert done.exit_code == 0, done.stderr
    assert _left(root) == set()


def test_a_full_batch_below_a_mounted_folder_is_deleted(work):
    # /tmp is short and what it is mounted on is long: a batch sized by the
    # first no longer fits a Windows command line spelled with the second.
    folder = tempfile.mkdtemp(prefix="op-find-batch-")
    try:
        for index in range(900):
            Path(folder, f"a-file-with-a-longer-name-{index:04d}.x").touch()
        with rd.bind_trash_scope("s1", "e1", kind="turn"):
            done = LocalBackend().run(f"find \"$(cygpath -u '{folder}')\" -type f -delete", timeout=110,
                                      cwd=str(work))
        assert done.exit_code == 0, done.stderr[:400]
        assert os.listdir(folder) == []
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_a_startup_file_of_bash_does_not_move_a_relative_start(work, monkeypatch, tmp_path):
    startup = tmp_path / "startup.sh"
    startup.write_text(f"cd '{(work / 'keep').as_posix()}'\n")
    monkeypatch.setenv("BASH_ENV", startup.as_posix())
    command = f"cd '{(work / 'sub').as_posix()}'; find . -name '*.tmp' -delete; bash -c 'pwd'"
    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        done = LocalBackend().run(command, timeout=60, cwd=str(work))
    assert done.exit_code == 0, done.stderr
    assert _left(work) == ALL - {"sub/b.tmp"}
    assert done.stdout.strip().endswith("/keep"), "the command's own bash still reads it"


def test_a_pruned_folder_is_not_deleted(work):
    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        done = LocalBackend().run("find . -path ./keep -prune -o -name '*.tmp' -delete", timeout=60, cwd=str(work))
    assert done.exit_code == 1 and "-prune does nothing" in done.stderr
    assert _left(work) == ALL


def test_what_find_starts_keeps_the_users_own_conversion_setting(work):
    script = work / "show.py"
    script.write_text("import sys; print(sys.argv[1])")
    command = (f"export MSYS2_ARG_CONV_EXCL='*'; find keep -maxdepth 0 -exec '{Path(sys.executable).as_posix()}' "
               "show.py /tmp/x \\; -name none -delete")
    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        done = LocalBackend().run(command, timeout=60, cwd=str(work))
    assert done.stdout.split() == ["/tmp/x"], done.stderr


MOUNTS = {"/": "C:/Program Files/Git", "/bin": "C:/Program Files/Git/usr/bin", "/tmp": "C:/Users/me/Temp",
          "/c": "C:", "/d": "D:"}


@pytest.mark.parametrize("path, native", [
    ("/c/a/[x]", "C:/a/[x]"), ("/c", "C:/"), ("/c/", "C:/"), ("/c/a/", "C:/a/"), ("/z/a", "Z:/a"),
    ("/tmp", "C:/Users/me/Temp/"), ("/tmp/[a]/it's/", "C:/Users/me/Temp/[a]/it's/"),
    ("/tmpx/a", "C:/Program Files/Git/tmpx/a"), ("/bin/x", "C:/Program Files/Git/usr/bin/x"),
    ("/usr", "C:/Program Files/Git/usr"), ("///tmp//a", "C:/Users/me/Temp/a"),
    # above /tmp is /, not the folder that holds the mounted one
    ("/tmp/../opt", "C:/Program Files/Git/opt"), ("/tmp/gone/../x", "C:/Users/me/Temp/x"),
    # each of these in its own folder, never in a neighbour's
    ("/tmp/a\r/x", "C:/Users/me/Temp/a\r/x"), ("/tmp/a\nb/x", "C:/Users/me/Temp/a\nb/x"),
    ("/tmp/a\u2028b/x", "C:/Users/me/Temp/a\u2028b/x"),
])
def test_a_posix_path_is_spelled_for_windows(path, native):
    assert rd._native_path(path, MOUNTS) == native


def test_a_letter_is_a_folder_like_others_where_drives_are_elsewhere():
    cygwin = {"/": "C:/cygwin64", "/cygdrive/c": "C:"}
    assert rd._native_path("/cygdrive/c/x", cygwin) == "C:/x"
    assert rd._native_path("/c/x", cygwin) == "C:/cygwin64/c/x"


def test_a_path_without_a_known_root_is_reported_and_nothing_else_deleted(work, monkeypatch, capsys):
    monkeypatch.setattr(rd, "_msys_mounts", lambda: {})
    moved = []
    monkeypatch.setattr(rd, "move_to_trash", lambda path, **kw: moved.append(path))
    assert rd._shell_rm(["-rf", "/tmp/x", "rel/y", "/c/z", "//server/share/f"]) == 1
    assert moved == ["rel/y", "C:/z", "//server/share/f"]
    assert "/tmp/x: no Windows path" in capsys.readouterr().err


def test_the_mounts_are_read_from_msys():
    if rd._real_command("mount") is None:
        pytest.skip("Git Bash tools not on PATH")
    mounts = rd._msys_mounts()
    assert Path(mounts["/"]).is_dir() and Path(mounts["/tmp"]).is_dir()
