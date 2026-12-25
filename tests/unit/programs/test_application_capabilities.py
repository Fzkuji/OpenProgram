"""files.project.write: atomic project writes that never leave the project."""
import json
import os

import pytest

from openprogram.programs._host.ui import catalog
from tests.support.links import folder_link


def test_write_replaces_a_project_file_atomically(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    assert catalog.write_project_file(project, "notes/today.md", "first") == {"path": "notes/today.md", "bytes": 5}
    assert catalog.write_project_file(project, "notes/today.md", b"second")["bytes"] == 6
    assert (project / "notes" / "today.md").read_text() == "second"
    assert [p.name for p in (project / "notes").iterdir()] == ["today.md"]


@pytest.mark.parametrize("relative", ["../outside.txt", "/etc/passwd", "a/../../outside.txt",
                                      ".git/config", "sub/../.git/HEAD", ".GIT/config", ".", ""])
def test_write_refuses_paths_outside_the_project_or_into_git(tmp_path, relative):
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    with pytest.raises((ValueError, PermissionError)):
        catalog.write_project_file(project, relative, "x")
    assert not (tmp_path / "outside.txt").exists()
    assert list((project / ".git").iterdir()) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows file names")
@pytest.mark.parametrize("relative", ["a.txt.", "a.txt ", "a.txt:stream", "Notes: today.md", "c:a.txt", "sub./x.txt"])
def test_a_name_windows_would_change_reaches_no_other_file(tmp_path, relative):
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.txt").write_text("mine")
    with pytest.raises(ValueError, match="invalid file name"):
        catalog.write_project_file(tmp_path, relative, "x")
    with pytest.raises(ValueError, match="invalid file name"):
        catalog.contained(tmp_path, relative)
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["a.txt", "sub"]
    assert (tmp_path / "a.txt").read_text() == "mine" and list((tmp_path / "sub").iterdir()) == []


def test_write_refuses_a_symlink_that_leaves_the_project(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    folder_link(outside, project / "link")
    with pytest.raises(ValueError, match="escapes"):
        catalog.write_project_file(project, "link/file.txt", "x")
    (project / ".git").mkdir()
    folder_link(project / ".git", project / "git-link")
    with pytest.raises(PermissionError):
        catalog.write_project_file(project, "git-link/config", "x")
    assert list(outside.iterdir()) == []


def _package(root, **extra):
    root.mkdir()
    (root / "index.html").write_text("<!doctype html>")
    (root / "backend.py").write_text("operations = {}\n")
    (root / "application.json").write_text(json.dumps({
        "id": "test.writer", "title": "Writer", "version": "1",
        "capabilities": ["files.project.write"], **extra}))
    return root


def test_the_write_capability_needs_a_backend_and_trust(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(ValueError, match="requires a Python backend"):
        catalog.manifest(_package(tmp_path / "static"))
    source = _package(tmp_path / "writer", backend={"kind": "python", "entry": "backend:operations"})
    definition = catalog.manifest(source)
    assert catalog.needs_trust(definition)
    with pytest.raises(ValueError, match="files.project.write") as refused:
        catalog.install(str(source))
    assert "trust=true" in str(refused.value)


def test_the_runner_offers_writes_only_with_the_capability():
    import inspect
    from openprogram.programs._host.ui import runner
    source = inspect.getsource(runner.main)
    assert 'self._require("files.project.write")' in source
    assert "write_project_file(project_path, relative, content)" in source
