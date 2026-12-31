"""Deleting, restoring and pruning past Windows' 260 characters, and from a
project on another volume than the state folder.

``rm -f`` reported success and left the file, ``rm -rf`` failed on the longer
path of its copy, and pruning took a run's manifest and left its content.
"""
from __future__ import annotations

import errno
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from openprogram.host._platform.filesystem import deep_directory, filesystem_path, remove_tree
from openprogram.host.sandbox import recoverable_delete as rd
from openprogram.host.sandbox import trash_retention

windows = pytest.mark.skipif(os.name != "nt", reason="Windows file rules")
ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
def trash(tmp_path, monkeypatch):
    root = tmp_path / "state" / "trash" / "s1" / "t1"
    monkeypatch.setenv(rd.TRASH_ENV, str(root))
    yield root
    # pytest's own cleanup of old folders does not reach the long paths
    remove_tree(tmp_path, ignore_errors=True)


@pytest.fixture
def other_volume(tmp_path, monkeypatch):
    """The project and the state folder on two volumes: no rename between them."""
    state = str(tmp_path / "state")
    rename = os.rename

    def across(source, destination):
        if (state in os.fspath(source)) != (state in os.fspath(destination)):
            raise OSError(errno.EXDEV, "cross-device link", source)
        rename(source, destination)

    monkeypatch.setattr(rd, "_rename", across)


def _long_file(root: Path, text: str = "kept", length: int = 270) -> Path:
    folder = root
    while len(str(folder)) < length:
        folder = folder / "folder-name"
    deep_directory(folder).mkdir(parents=True, exist_ok=True)
    path = folder / "note.txt"
    Path(filesystem_path(path)).write_text(text)
    return path


def _there(path) -> bool:
    return os.path.lexists(filesystem_path(path))


def _read(path) -> str:
    return Path(filesystem_path(path)).read_text()


def _shell(*args: str) -> int:
    return rd._main(["shell", *args])


# -- one file ---------------------------------------------------------------------

@pytest.mark.parametrize("command", [("rm", "-f"), ("rm",), ("unlink",)])
def test_a_long_file_goes_to_the_trash_and_comes_back(tmp_path, trash, command):
    target = _long_file(tmp_path / "work")

    assert _shell(*command, str(target)) == 0

    assert not _there(target)
    [entry] = rd.list_deleted(trash_base=trash.parents[1])
    assert (entry["original_path"], entry["kind"], entry["status"]) == (str(target), "file", "available")
    assert rd.restore_deleted(entry["id"], trash_root=trash) == target
    assert _read(target) == "kept"


def test_a_long_folder_is_deleted_only_as_a_folder(tmp_path, trash, capsys):
    folder = _long_file(tmp_path / "work").parent

    assert _shell("rm", "-f", str(folder)) == 1  # needs -r
    assert _shell("rmdir", str(folder)) == 1     # not empty
    assert _there(folder / "note.txt")

    assert _shell("rm", "-rf", str(folder)) == 0
    assert not _there(folder)
    [entry] = rd.list_deleted(trash_base=trash.parents[1])
    assert entry["kind"] == "directory" and _read(Path(entry["trash_path"]) / "note.txt") == "kept"


@pytest.mark.parametrize("operand", ["", " ", "missing/", "missing/ "])
def test_an_empty_operand_is_not_the_current_folder(tmp_path, trash, monkeypatch, capsys, operand):
    # Made absolute, "" is the current folder, and Windows drops the blank of " ".
    here = tmp_path / "here"
    here.mkdir()
    (here / "kept").write_text("kept")
    monkeypatch.chdir(here)
    _shell("rm", "-rf", operand)
    assert (here / "kept").read_text() == "kept"
    assert not rd._operand_is_directory(operand)


def test_a_missing_long_file_is_still_reported(tmp_path, trash, capsys):
    missing = _long_file(tmp_path / "work").with_name("absent.txt")
    assert _shell("rm", str(missing)) == 1
    assert _shell("rm", "-f", str(missing)) == 0


@windows
def test_the_trash_is_not_deleted_into_itself_by_its_extended_name(trash):
    (trash / "items").mkdir(parents=True)
    with pytest.raises(OSError, match="its own trash"):
        rd.move_to_trash("\\\\?\\" + str(trash.parent))


def test_a_restore_that_leaves_the_trash_is_refused(tmp_path, trash):
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    (trash / "items").mkdir(parents=True)
    with pytest.raises(ValueError, match="escapes items root"):
        rd._validate_restore_paths(trash, str(outside), str(tmp_path / "back.txt"))


# -- another volume -----------------------------------------------------------------

def test_a_tree_goes_to_another_volume_where_its_paths_are_longer(tmp_path, trash, other_volume):
    # Inside the limit in the project, past it in the trash.
    folder = tmp_path / "work" / "tree"
    target = _long_file(folder, length=225)
    assert len(str(target)) < 260

    assert _shell("rm", "-rf", str(folder)) == 0

    assert os.listdir(tmp_path / "work") == []
    [entry] = rd.list_deleted(trash_base=trash.parents[1])
    copy = Path(entry["trash_path"]) / target.relative_to(folder)
    assert len(str(copy)) > 260 and _read(copy) == "kept"
    assert "source_cleanup_status" not in entry
    rd.restore_deleted(entry["id"], trash_root=trash)
    assert _read(target) == "kept" and not _there(copy)


def test_a_long_file_goes_to_another_volume(tmp_path, trash, other_volume):
    target = _long_file(tmp_path / "work")
    assert _shell("rm", "-f", str(target)) == 0
    assert os.listdir(filesystem_path(target.parent)) == []
    [entry] = rd.list_deleted(trash_base=trash.parents[1])
    assert _read(entry["trash_path"]) == "kept"


@windows
def test_read_only_files_and_folders_go_to_another_volume(tmp_path, trash, other_volume):
    # Every object of a Git repository is read-only.
    folder = tmp_path / "work" / "repo"
    (folder / "objects").mkdir(parents=True)
    (folder / "objects" / "ab").write_text("object")
    (tmp_path / "work" / "single").write_text("single")
    for path in (folder / "objects" / "ab", folder / "objects", tmp_path / "work" / "single"):
        subprocess.run(["attrib", "+R", str(path)], check=True)

    assert _shell("rm", "-rf", str(folder), str(tmp_path / "work" / "single")) == 0

    assert os.listdir(tmp_path / "work") == []
    assert {_read(Path(entry["trash_path"]) / "objects" / "ab") if entry["kind"] == "directory"
            else _read(entry["trash_path"]) for entry in rd.list_deleted(trash_base=trash.parents[1])
            } == {"object", "single"}


@windows
def test_removing_the_source_does_not_follow_a_junction(tmp_path, trash, other_volume):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept").write_text("kept")
    folder = tmp_path / "work" / "tree"
    folder.mkdir(parents=True)
    subprocess.run(["cmd", "/c", "mklink", "/J", str(folder / "link"), str(outside)],
                   check=True, capture_output=True)
    assert _shell("rm", "-rf", str(folder)) == 0
    assert not folder.exists() and (outside / "kept").read_text() == "kept"


def test_a_python_childs_rmtree_reaches_another_volume(tmp_path, trash):
    # Inside the child os.unlink is the shim: removing the source with it
    # put every file of the tree into the trash a second time.
    folder = tmp_path / "work" / "tree"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "a.txt").write_text("a")
    code = (
        "import errno, os, shutil, sys\n"
        "from openprogram.host.sandbox import recoverable_delete as rd\n"
        "rename, state = os.rename, sys.argv[1]\n"
        "def across(a, b):\n"
        "    if (state in os.fspath(a)) != (state in os.fspath(b)):\n"
        "        raise OSError(errno.EXDEV, 'cross-device link')\n"
        "    rename(a, b)\n"
        "rd._rename = across\n"
        "assert shutil.rmtree.__module__ == rd.__name__\n"
        "shutil.rmtree(sys.argv[2])\n"
    )
    env = {**os.environ, "OPENPROGRAM_DELETE_PYTHON": sys.executable,
           "PYTHONPATH": os.pathsep.join([str(Path(rd.__file__).with_name("shims")), str(ROOT)])}
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path / "state"), str(folder)],
                          env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert os.listdir(tmp_path / "work") == []
    [entry] = rd.list_deleted(trash_base=trash.parents[1])
    assert (Path(entry["trash_path"]) / "sub" / "a.txt").read_text() == "a"


# -- retention ------------------------------------------------------------------------

def _run_with(base: Path, name: str, *, age_days: float, text: str = "x") -> tuple[Path, Path]:
    run = base / "s1" / name
    blob = _long_file(run / "items", text, length=300)
    (run / "manifest.jsonl").write_bytes(b"{}\n")
    stamp = time.time() - age_days * 86400
    for path in (run / "manifest.jsonl", run):
        os.utime(path, (stamp, stamp))
    return run, blob


def test_an_old_run_goes_with_its_long_files(tmp_path, trash):
    base = trash.parents[1]
    run, blob = _run_with(base, "old", age_days=40)
    assert trash_retention.prune(base, trash_retention.Policy(30, 0)) == [run]
    assert not _there(blob) and not _there(run)


def test_long_files_count_towards_the_size_limit(tmp_path, trash):
    base = trash.parents[1]
    oldest, _ = _run_with(base, "a", age_days=2, text="x" * 600)
    newest, _ = _run_with(base, "b", age_days=1.5, text="x" * 600)
    current, _ = _run_with(base, "c", age_days=0, text="x" * 600)
    assert trash_retention._size(oldest) == 603
    assert trash_retention.prune(base, trash_retention.Policy(0, 700), keep=current) == [oldest]
    assert _there(newest) and _there(current)


@windows
def test_a_run_holding_read_only_files_goes(tmp_path, trash):
    base = trash.parents[1]
    run, blob = _run_with(base, "old", age_days=40)
    os.chmod(filesystem_path(blob), 0o444)
    assert trash_retention.prune(base, trash_retention.Policy(30, 0)) == [run]
    assert not _there(run)
