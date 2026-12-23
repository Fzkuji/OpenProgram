"""Clones of references, plugins, Programs and Forge repositories: files past
Windows' 260-character limit, and what a removed or failed clone leaves."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from openprogram.host._platform.filesystem import filesystem_path
from openprogram.state import directory_references as references

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
# Longer than the limit below any folder.
_DEEP = "/".join([c * 80 for c in "abc"] + ["file.txt"])
_URL = "https://example.invalid/team/deep"


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(root))
    config = tmp_path / "gitconfig"  # No core.longpaths from the user or the system.
    config.write_text("[user]\n\tname = t\n\temail = t@example.invalid\n[init]\n\tdefaultBranch = main\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return root


def _git(folder: Path, *arguments: str, text: str | None = None) -> str:
    done = subprocess.run(["git", *arguments], cwd=folder, input=text, capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture
def repository(tmp_path) -> Path:
    """A repository with a deep file, which its own checkout never held."""
    folder = tmp_path / "deep"
    folder.mkdir()
    _git(folder, "init", "-q")
    blob = _git(folder, "hash-object", "-w", "--stdin", text="deep\n")
    _git(folder, "update-index", "--add", "--cacheinfo", f"100644,{blob},{_DEEP}")
    _git(folder, "commit", "-q", "-m", "deep")
    return folder


@pytest.fixture
def remote(repository, monkeypatch):
    """``_URL`` answers from ``repository``: without the network, and past the rule that only it is used."""
    run = references.run_with_deadline
    monkeypatch.setattr(references, "run_with_deadline", lambda command, **options: run(
        [word.replace("protocol.file.allow=never", "protocol.file.allow=always") for word in command], **options))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{repository.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", _URL)


def _is_complete(clone) -> bool:
    """The deep file is there, and a plain git command finds the checkout unchanged."""
    with open(filesystem_path(Path(clone, *_DEEP.split("/"))), encoding="utf-8") as stream:
        assert stream.read() == "deep\n"
    return _git(Path(clone), "status", "--porcelain") == ""


def test_a_reference_is_cloned_refreshed_removed_and_cloned_again(remote, repository):
    added = references.add_reference("deep", _URL)
    assert _is_complete(added.path)
    (repository / "new.txt").write_text("new\n")
    _git(repository, "add", "new.txt")
    _git(repository, "commit", "-q", "-m", "new")
    references.refresh_reference("deep")
    assert Path(added.path, "new.txt").is_file()
    references.remove_reference("deep")
    assert not os.path.lexists(added.path)
    assert _is_complete(references.add_reference("deep", _URL).path)
    references.refresh_reference("deep")


def test_what_an_incomplete_clone_left_is_replaced(remote):
    folder = references.clone_path(_URL)
    objects = folder / ".git" / "objects" / "ab"
    objects.mkdir(parents=True)
    (objects / "cd").write_text("x")
    (objects / "cd").chmod(0o444)
    assert _is_complete(references.add_reference("deep", _URL).path)


def test_a_failed_clone_leaves_nothing(remote, monkeypatch):
    run = references.run_with_deadline

    def ended(command, **options):
        run(command, **options)
        raise subprocess.TimeoutExpired(command, options["timeout"])

    monkeypatch.setattr(references, "run_with_deadline", ended)
    with pytest.raises(references.ReferenceError, match="took longer"):
        references.add_reference("deep", _URL)
    assert not references.clone_path(_URL).exists()
    assert references.list_references() == []


def _in_a_process_that_ends(statement: str) -> None:
    """Run ``statement``; its clone has written ``.git`` and no files when the process ends."""
    script = f"""
import os, subprocess
from openprogram.host._platform import process_ownership
def ended(command, **options):
    subprocess.run(["git", "init", "-q", command[-1]], check=True)
    os._exit(7)
process_ownership.run_with_deadline = ended
{statement}
"""
    done = subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).parents[3], capture_output=True, text=True)
    assert done.returncode == 7, done.stderr


def test_a_process_ended_while_it_clones_a_reference(remote):
    _in_a_process_that_ends(
        f"from openprogram.state import directory_references as d; d.add_reference('deep', {_URL!r})")
    folder = references.clone_path(_URL)
    assert [item for item in folder.parent.iterdir()], "the clone had begun"
    added = references.add_reference("deep", _URL)
    assert _is_complete(added.path)
    assert list(folder.parent.iterdir()) == [folder]


def test_an_interrupted_clone_leaves_nothing(remote, monkeypatch):
    def interrupted(command, **options):
        _git(Path(command[-1]).parent, "init", "-q", command[-1])
        raise KeyboardInterrupt

    monkeypatch.setattr(references, "run_with_deadline", interrupted)
    with pytest.raises(KeyboardInterrupt):
        references.add_reference("deep", _URL)
    assert list(references.clone_path(_URL).parent.iterdir()) == []


def test_a_process_ended_while_it_clones_a_plugin(repository):
    from openprogram.extensions.plugins import installer, loader, paths

    url = str(repository).replace(os.sep, "/")
    _in_a_process_that_ends(f"from openprogram.extensions.plugins import installer; installer.install('git', {url!r})")
    assert list(paths.plugins_dir().iterdir()) == [] and loader._scan_local() == []
    result = installer.install("git", url)
    assert result["success"], result["log"]
    assert _is_complete(paths.plugins_dir() / "deep")


@pytest.mark.skipif(os.name != "nt", reason="an open file is only kept on Windows")
def test_a_clone_in_use_stays_whole(remote):
    added = references.add_reference("deep", _URL)
    with open(Path(added.path, ".git", "HEAD"), encoding="utf-8"):
        with pytest.raises(references.ReferenceError, match="could not be deleted"):
            references.remove_reference("deep")
    assert references.list_references() == []
    assert _is_complete(references.add_reference("deep", _URL).path)


def test_a_plugin_with_deep_folders_is_installed(repository):
    from openprogram.extensions.plugins import installer, paths

    result = installer.install("git", str(repository).replace(os.sep, "/"))
    assert result["success"], result["log"]
    assert _is_complete(paths.plugins_dir() / "deep")


def test_a_program_with_deep_folders_is_installed(repository, tmp_path, monkeypatch):
    from openprogram.interfaces.cli.commands.capabilities import programs

    root = tmp_path / "programs"
    monkeypatch.setattr("openprogram.state.program_directory.programs_root", lambda: root)
    monkeypatch.setattr(programs, "_normalize_git_ref", lambda ref: ref)
    programs._install_git(str(repository))
    assert _is_complete(root / "deep")


def test_a_forge_clone_with_deep_folders_is_complete(repository, tmp_path):
    from openprogram.operations.forge.git_ops import ephemeral_git_clone

    destination = tmp_path / "checkout"
    done = ephemeral_git_clone({"workspace_id": "default"}, "team/deep", destination, local_remote_path=repository)
    assert done["ok"] and _is_complete(destination)
