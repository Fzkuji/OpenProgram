"""``find -delete`` deletes what the real one would, and the trash takes the
folder entries only Windows has: names Git Bash makes, and junctions.

The commands run as an agent's do, through the shims.
"""
from __future__ import annotations

import errno
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from openprogram.host._platform import command_shell
from openprogram.host._platform.filesystem import deep_directory, filesystem_path, remove_tree
from openprogram.host.backend.local import LocalBackend
from openprogram.host.sandbox import recoverable_delete as rd
from openprogram.host.sandbox import trash_retention, windows_entries

windows = pytest.mark.skipif(os.name != "nt", reason="entries only Windows has")


@pytest.fixture
def work(tmp_path, monkeypatch):
    if os.name == "nt" and command_shell.host_shell().kind != "git-bash":
        pytest.skip("Git Bash not installed")
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr("openprogram.state.user.config.read_config",
                        lambda: {"sandbox": {"mode": "danger-full-access"}})
    root = tmp_path / "work"
    root.mkdir()
    yield root
    # names pytest's own cleanup of old folders can't remove
    remove_tree(tmp_path, ignore_errors=True)


def _run(work: Path, command: str):
    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        return LocalBackend().run(command, timeout=60, cwd=str(work))


def _make(work: Path, command: str) -> None:
    """Prepare with the real commands, which name files as Git Bash does."""
    done = LocalBackend().run(command, timeout=60, cwd=str(work))
    assert done.exit_code == 0, done.stderr


def _left(folder: Path) -> set[str]:
    """Every entry below ``folder`` as Git Bash prints it, junctions not entered."""
    found, start = set(), str(deep_directory(folder))
    for parent, dirs, files in os.walk(start):
        found |= {windows_entries.shown(os.path.join(parent, name)[len(start) + 1:]).replace("\\", "/")
                  if os.name == "nt" else os.path.join(parent, name)[len(start) + 1:] for name in dirs + files}
        dirs[:] = [name for name in dirs if not windows_entries.is_junction(os.path.join(parent, name))]
    return found


def _restore_all() -> None:
    # The last one deleted goes back first: its folder was deleted after it.
    for entry in rd.list_deleted():
        rd.restore_deleted_anywhere(entry["id"])


# -- find -delete ---------------------------------------------------------------------

@pytest.mark.parametrize("prepare, command, code, left", [
    # a folder left empty by the deletion below it is empty too
    ("mkdir -p a/b/c x; touch x/f", "find . -type d -empty -delete", 0, {"x", "x/f"}),
    ("mkdir -p a/b", "find . -type d -empty -print -delete", 0, set()),
    # and one that was not empty when find started is, when it is asked about
    ("mkdir -p a/b; echo t > a/b/f", "find . -mindepth 1 ! -empty -delete", 1, {"a", "a/b"}),
    ("mkdir d; touch d/empty; echo t > d/full", "find . -type f -empty -delete", 0, {"d", "d/full"}),
    # the folder find runs in stays, and is no error
    ("mkdir -p a/b; touch a/f", "find . -delete", 0, set()),
    ("mkdir -p a/b; touch a/f", "find -delete", 0, set()),
    # a starting point inside another
    ("mkdir -p a/b; touch a/b/f k", "find a/b a -delete", 0, {"k"}),
    ("mkdir -p a/b; touch a/b/f k", "find a a/b -delete", None, {"k"}),
    # arguments spelled like actions
    ("touch -- -delete keep", "find . -name -delete -delete", 0, {"keep"}),
    ("mkdir -p a; touch -- a/-prune keep", "find . -name -prune -delete", 0, {"a", "keep"}),
    # never what "." or ".." is
    ("mkdir -p a/b; touch a/f", "find a/b/.. -delete", 1, {"a"}),
    ("mkdir -p a; touch a/f", "find a/. -delete", 1, {"a"}),
])
def test_find_deletes_what_the_real_one_does(work, prepare, command, code, left):
    _make(work, prepare)
    if sys.platform != "darwin":  # BSD find refuses some of these outright
        real = work.with_name("real")
        real.mkdir()
        _make(real, prepare)
        expected = LocalBackend().run(command, timeout=60, cwd=str(real))
        assert _left(real) == left, "what the real find leaves"
        assert code is None or expected.exit_code == code, expected.stderr
    elif command == "find -delete":
        pytest.skip("BSD find has no default starting point")

    done = _run(work, command)

    assert _left(work) == left
    # Of a second name for a file already deleted the real one says so.
    assert done.exit_code == (0 if code is None else code), done.stderr


def test_what_find_starts_does_not_read_the_answers(work):
    _make(work, "mkdir -p a/b c")
    done = _run(work, "find . -mindepth 1 -type d -exec cat \\; -empty -delete")
    assert done.exit_code == 0, done.stderr
    assert _left(work) == set()


def test_a_missing_path_that_was_not_deleted_is_an_error(work, monkeypatch, capsys):
    root = work.with_name("state") / "trash" / "s1" / "e1"
    monkeypatch.setenv(rd.TRASH_ENV, str(root))
    monkeypatch.chdir(work)
    (work / "a").mkdir()
    (work / "a" / "f").write_text("f")
    assert rd._shell_rm([rd._FOUND_OPTION, "--", "a/f", "a/f", "a", "a/f", "."]) == 0
    assert rd._shell_rm([rd._FOUND_OPTION, "--", "never"]) == 1
    assert "never" in capsys.readouterr().err


@pytest.mark.parametrize("operand", [".", "..", "../.", "sub/..", "sub/.", "a./.."])
def test_rm_refuses_the_current_folder_and_the_one_above(work, operand):
    _make(work, "mkdir -p here/sub; touch here/kept")
    done = _run(work, f"cd here && rm -rf {operand} other")
    assert done.exit_code == 1 and "refusing" in done.stderr
    assert _left(work) == {"here", "here/sub", "here/kept"}


# -- names ------------------------------------------------------------------------------

ODD = "'a:b' 'c*d' 'e?f' 'g\"h' 'i<j' 'k|l' 'm>n' $'o\\np' 'c:q'"


@windows
@pytest.mark.parametrize("command", [
    f"rm {ODD}", "rm -f *", "find . -type f -delete", 'rm "$(pwd)"/*', "unlink 'a:b'; rm *",
])
def test_names_windows_forbids_are_deleted_and_restored(work, command):
    _make(work, f"touch {ODD}")
    names = _left(work)
    assert len(names) == 9
    done = _run(work, command)
    assert done.exit_code == 0, done.stderr
    assert _left(work) == set()
    _restore_all()
    assert _left(work) == names


@windows
def test_a_folder_with_such_a_name_is_deleted_whole(work):
    _make(work, "mkdir -p 'x:y/in?'; touch 'x:y/in?/f' keep")
    done = _run(work, "rm -r 'x:y'")
    assert done.exit_code == 0 and _left(work) == {"keep"}, done.stderr
    done = _run(work, "rm 'x:y'")
    assert done.exit_code == 1 and "x:y" in done.stderr, "named as it was typed"


@windows
@pytest.mark.parametrize("command", ["rm {}", "rm -f ./{}", 'rm "$(pwd)"/{}', "find . -name {} -delete"])
@pytest.mark.parametrize("name, neighbour", [("'a.'", "a"), ("'a '", "a"), ("nul", "keep"), ("aux.txt", "keep")])
def test_a_name_win32_reads_as_another_deletes_only_itself(work, command, name, neighbour):
    _make(work, f"echo kept > {neighbour}; echo odd > {name}")
    done = _run(work, command.format(name))
    assert done.exit_code == 0, done.stderr
    assert _left(work) == {neighbour}
    assert (work / neighbour).read_text().strip() == "kept"
    _restore_all()
    assert _left(work) == {neighbour, name.strip("'")}
    assert (work / neighbour).read_text().strip() == "kept"


@windows
def test_a_folder_that_ends_in_a_dot_is_not_its_neighbour(work):
    _make(work, "mkdir d 'd.'; touch d/kept 'd./f'")
    done = _run(work, "rm -r 'd.'")
    assert done.exit_code == 0 and _left(work) == {"d", "d/kept"}, done.stderr
    done = _run(work, "rm -rf 'd.'")
    assert _left(work) == {"d", "d/kept"}


@windows
def test_git_clean_leaves_the_tracked_file_beside_such_a_name(work):
    _make(work, "git init -q . && touch a && git add a && touch 'a.' nul 'b:c' 'zwei ä.txt'")
    done = _run(work, "git clean -fdq")
    assert done.exit_code == 0, done.stderr
    assert {name for name in _left(work) if not name.startswith(".git")} == {"a"}


@windows
@pytest.mark.parametrize("path, native", [
    ("a.", r"\\?\{cwd}\a."), ("x/../d./f", r"\\?\{cwd}\d.\f"), ("C:/a/nul", r"\\?\C:\a\nul"),
    ("//server/share/a ", "\\\\?\\UNC\\server\\share\\a "), ("a:b", "a\uf03ab"), ("C:/a:b", "C:/a\uf03ab"),
    ("../a", "../a"), ("./..", "./.."), ("null.txt", "null.txt"), ("C:/", "C:/"), ("", ""),
])
def test_the_path_of_what_git_bash_calls_a_name(tmp_path, monkeypatch, path, native):
    monkeypatch.chdir(tmp_path)
    assert windows_entries.on_disk(path) == native.replace("{cwd}", os.getcwd())


def test_off_windows_a_path_is_as_given():
    if os.name == "nt":
        pytest.skip("POSIX paths")
    for path in ("a:b", "a.", "nul", ""):
        assert windows_entries.on_disk(path) == windows_entries.named_literally(path) == path
    assert not windows_entries.is_junction("/")


# -- junctions ----------------------------------------------------------------------------

@pytest.fixture
def linked(work):
    """``w/j`` is a junction to ``out``, which holds ``kept``."""
    (work / "out").mkdir()
    (work / "out" / "kept").write_text("kept")
    (work / "w" / "sub").mkdir(parents=True)
    _junction(work / "w" / "j", work / "out")
    return work


def _junction(link: Path, target: Path) -> None:
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


@pytest.fixture
def other_volume(monkeypatch, tmp_path):
    rename, state = os.rename, str(tmp_path / "state")

    def across(source, destination):
        if (state in os.fspath(source)) != (state in os.fspath(destination)):
            raise OSError(errno.EXDEV, "cross-device link", source)
        rename(source, destination)

    monkeypatch.setattr(rd, "_rename", across)
    root = tmp_path / "state" / "trash" / "s1" / "e1"
    monkeypatch.setenv(rd.TRASH_ENV, str(root))
    return root


@windows
@pytest.mark.parametrize("command, left", [
    ("rm w/j", {"w", "w/sub"}), ("rm -r w/j", {"w", "w/sub"}), ("rm -rf w", set()),
    ("find . -type l -delete", {"w", "w/sub"}), ("find w -delete", set()), ("unlink w/j", {"w", "w/sub"}),
    ('"$OPENPROGRAM_DELETE_PYTHON" -c "import os; os.unlink(\'w/j\')"', {"w", "w/sub"}),
    ('"$OPENPROGRAM_DELETE_PYTHON" -c "import os; os.rmdir(\'w/j\')"', {"w", "w/sub"}),
])
def test_a_junction_is_deleted_and_comes_back_as_one(linked, command, left):
    done = _run(linked, command)
    assert done.exit_code == 0, done.stderr
    assert _left(linked) == left | {"out", "out/kept"}
    _restore_all()
    assert os.readlink(linked / "w" / "j").endswith(str(linked / "out"))
    assert (linked / "w" / "j" / "kept").read_text() == "kept"


@windows
@pytest.mark.parametrize("command", [
    "rmdir w/j", '"$OPENPROGRAM_DELETE_PYTHON" -c "import shutil; shutil.rmtree(\'w/j\')"',
])
def test_what_refuses_a_link_refuses_a_junction(linked, command):
    assert _run(linked, command).exit_code != 0
    assert _left(linked) == {"w", "w/sub", "w/j", "out", "out/kept"}


@windows
@pytest.mark.parametrize("target", ["w/j", "w"])
@pytest.mark.parametrize("dangling", [False, True])
def test_a_junction_reaches_another_volume_and_comes_back(linked, other_volume, target, dangling):
    if dangling:
        os.rename(linked / "out", linked / "gone")
    entry = rd.move_to_trash(linked / target)

    assert entry["kind"] == ("junction" if target == "w/j" else "directory")
    assert not (linked / target).exists() and not os.path.lexists(linked / target)
    moved = Path(entry["trash_path"]) if target == "w/j" else Path(entry["trash_path"]) / "j"
    assert windows_entries.is_junction(str(moved)), "a link, not a copy of what it points to"
    assert (linked / ("gone" if dangling else "out") / "kept").read_text() == "kept"

    rd.restore_deleted(entry["id"], trash_root=other_volume)
    assert os.readlink(linked / "w" / "j").endswith(str(linked / "out"))
    assert (linked / ("gone" if dangling else "out") / "kept").read_text() == "kept"


@windows
def test_a_junction_deleted_before_it_was_recorded_as_one_comes_back(linked, monkeypatch):
    # recorded as a folder, and then refused for where it points
    root = linked.with_name("state") / "trash" / "s1" / "e1"
    entry = rd.move_to_trash(linked / "w" / "j", trash_root=root)
    manifest = root / "manifest.jsonl"
    manifest.write_text(manifest.read_text().replace('"junction"', '"directory"'))
    rd.restore_deleted(entry["id"], trash_root=root)
    assert windows_entries.is_junction(str(linked / "w" / "j"))


@windows
def test_pruning_neither_counts_nor_removes_what_a_junction_points_to(linked):
    base = linked.with_name("state") / "trash"
    (linked / "out" / "large").write_bytes(b"x" * 5000)
    _junction(linked / "w" / "loop", linked / "w")
    rd.move_to_trash(linked / "w", trash_root=base / "s1" / "old")
    run = base / "s1" / "old"
    assert trash_retention._size(run) == (run / "manifest.jsonl").stat().st_size
    old = time.time() - 40 * 86400
    for path in (run / "manifest.jsonl", run):
        os.utime(path, (old, old))
    assert trash_retention.prune(base, trash_retention.Policy(30, 0)) == [run]
    assert not os.path.lexists(run) and _left(linked) == {"out", "out/kept", "out/large"}


# -- the file panel -------------------------------------------------------------------------

@windows
def test_an_entry_past_the_limit_goes_to_the_file_panels_trash(work):
    folder = work
    while len(str(folder)) < 270:
        folder = folder / "folder-name"
    deep_directory(folder).mkdir(parents=True)
    target = folder / "note.txt"
    Path(filesystem_path(target)).write_text("kept")
    root = work.with_name("state") / "trash" / "files" / "p1"
    for path in (target, folder):
        entry = rd.move_to_trash(str(path), trash_root=root)
        assert not os.path.lexists(filesystem_path(path))
        rd.restore_deleted(entry["id"], trash_root=root)
        assert Path(filesystem_path(target)).read_text() == "kept"
