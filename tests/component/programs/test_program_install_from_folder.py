"""``openprogram programs install`` from a repository on this computer."""
from __future__ import annotations

import subprocess

import pytest

from openprogram.interfaces.cli.commands.capabilities import programs


@pytest.fixture
def root(tmp_path, monkeypatch):
    from openprogram.state import program_directory

    folder = tmp_path / "programs"
    monkeypatch.setattr(program_directory, "programs_root", lambda: folder)
    return folder


@pytest.fixture
def repository(tmp_path):
    source = tmp_path / "work" / "my-program"
    source.mkdir(parents=True)
    (source / "__init__.py").write_text("PROGRAM_ENTRIES = []\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "first"]):
        subprocess.run(["git", "-C", str(source), *args], check=True, capture_output=True)
    return source


def test_the_package_is_named_after_its_folder(root, repository, capsys):
    programs._cmd_install(str(repository))
    assert [entry.name for entry in root.iterdir()] == ["my_program"]
    assert "not a valid Python package name" not in capsys.readouterr().out


@pytest.mark.parametrize("upgrade", [False, True])
def test_installing_again_leaves_no_temporary_clone(root, repository, upgrade):
    programs._cmd_install(str(repository))
    programs._cmd_install(str(repository), upgrade=upgrade)
    assert [entry.name for entry in root.iterdir()] == ["my_program"]


@pytest.mark.parametrize(("url", "name"), [
    ("https://example.com/owner/repo.git", "repo"),
    ("git@example.com:owner/repo.git", "repo"),
    ("git@example.com:repo", "repo"),
])
def test_a_remote_keeps_the_last_part_of_its_address(tmp_path, url, name):
    assert programs._clone_name(url, str(tmp_path)) == name
