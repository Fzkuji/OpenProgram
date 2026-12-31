"""The app backend: the project it reads, the files it shows and the images it hands the page, in plain code."""

import importlib.util
import json
import re
import shutil
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

SPEC = importlib.util.spec_from_file_location("auto_research_app_backend",
                                              Path(__file__).resolve().parents[1] / "app" / "backend.py")
backend = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(backend)


@pytest.fixture
def paper(tmp_path):
    repo = tmp_path / "paper"
    (repo / "workflow" / "plans").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "main.tex").write_text("\\section{Intro}\nOld sentence here.\n\\input{sec}\n")
    (repo / "sec.tex").write_text("\\section{Results}\nWe win.\n")
    (repo / "refs.bib").write_text("@article{a,\n title={x}}\n")
    (repo / "workflow" / "plans" / "intro.md").write_text("Section: Intro\nApproved: no\n")
    (repo / "main.log").write_text("build noise")
    (repo / "drafts").mkdir()
    return repo


class Context:
    def __init__(self, path):
        self.project_path = str(path)


def test_reading_stays_inside_the_project(paper):
    assert backend.read_text({"path": "sec.tex"}, Context(paper))["text"].startswith("\\section{Results}")
    with pytest.raises(ValueError, match="outside"):
        backend.read_text({"path": "/etc/hosts"}, Context(paper))


def test_files_are_shown_by_kind(paper):
    assert [backend.kind_of(Path(n)) for n in ("a.PNG", "p.pdf", "e.csv", "c.md", "s.html", "m.tex", "x.bin")] == \
        ["image", "pdf", "table", "markdown", "html", "text", "other"]


def test_a_folder_lists_its_files_newest_first_without_build_products(paper):
    figures = paper / "workflow" / "figures"
    figures.mkdir()
    (figures / "old.png").write_bytes(b"x")
    (figures / "new.png").write_bytes(b"y")
    (figures / "plot.log").write_text("noise")
    import os
    os.utime(figures / "old.png", (1, 1))
    assert [p.name for p in backend.files_under(figures, 10)] == ["new.png", "old.png"]
    assert backend.files_under(paper / "missing", 10) == []
    assert backend.files_under(paper / "sec.tex", 10) == [paper / "sec.tex"]


def test_only_images_are_read_as_bytes(paper):
    (paper / "fig.png").write_bytes(b"\x89PNG")
    got = backend.read_file({"path": "fig.png"}, Context(paper))
    assert got["mime"] == "image/png" and got["data"] == "iVBORw=="
    with pytest.raises(ValueError, match="not an image"):
        backend.read_file({"path": "sec.tex"}, Context(paper))
    with pytest.raises(ValueError, match="outside"):
        backend.read_file({"path": "/etc/hosts"}, Context(paper))


def test_the_page_can_pick_a_project_other_than_the_bound_one(paper, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    with pytest.raises(ValueError, match="not a Git repository"):
        backend.project(Context(home))
    assert backend.project(Context(home), {"project": str(paper)}) == paper.resolve()
    with pytest.raises(ValueError, match="choose a project"):
        backend.project(Context(""))


def test_the_folder_browser_lists_subfolders_and_marks_repositories(paper, tmp_path):
    (tmp_path / "plain").mkdir()
    (tmp_path / ".hidden").mkdir()
    listed = backend.browse({"path": str(tmp_path)}, Context(""))
    names = {e["name"]: e["is_repo"] for e in listed["entries"]}
    assert names[paper.name] is True and names["plain"] is False and ".hidden" not in names
    assert listed["parent"] == str(tmp_path.resolve().parent)
    with pytest.raises(ValueError, match="not a folder"):
        backend.browse({"path": str(tmp_path / "missing")}, Context(""))


def test_project_distinguishes_missing_folder_from_non_git_and_allows_spaces(tmp_path):
    missing = tmp_path / "missing"
    with pytest.raises(ValueError, match="is not a folder"):
        backend.project(Context(""), {"project": str(missing)})

    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(ValueError, match="not a Git repository"):
        backend.project(Context(""), {"project": str(plain)})

    spaced = tmp_path / "LLM Knowledge"
    spaced.mkdir()
    subprocess.run(["git", "init", "-q", str(spaced)], check=True)
    assert backend.project(Context(""), {"project": str(spaced)}) == spaced.resolve()


def test_pick_folder_passes_start_via_argv_and_handles_cancel_or_missing_chooser(tmp_path, monkeypatch):
    start = tmp_path / 'folder with "quotes" and spaces'
    start.mkdir()
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{start}/\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert backend.pick_folder({"start": str(start)}, Context("")) == {"path": str(start)}
    assert seen[-1][-2:] == ["--", str(start)]
    assert str(start) not in " ".join(seen[-1][:-2])

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="execution error: User canceled. (-128)"),
    )
    assert backend.pick_folder({}, Context("")) == {"cancelled": True}

    def raise_missing(*args, **kwargs):
        raise FileNotFoundError("osascript")

    monkeypatch.setattr(subprocess, "run", raise_missing)
    with pytest.raises(RuntimeError, match="no folder chooser"):
        backend.pick_folder({}, Context(""))


def test_a_project_whose_git_files_are_online_only_is_refused_instead_of_waited_on(paper, monkeypatch):
    assert backend.project(Context(paper)) == paper.resolve()

    class Undelivered:
        """A file as macOS lists it while the cloud drive has not downloaded it."""
        name = "index"

        def stat(self, follow_symlinks):
            return SimpleNamespace(st_mode=stat.S_IFREG, st_flags=0x40000000)

    monkeypatch.setattr(backend.os, "scandir", lambda folder: iter([Undelivered()]))
    with pytest.raises(ValueError, match=r"is in a cloud drive .*online-only \(index\)"):
        backend.project(Context(paper))


def test_a_git_reading_that_does_not_answer_is_an_error_and_a_commit_is_waited_for(paper, monkeypatch):
    from auto_research import progress, repository, results

    def stuck(command, *, timeout):
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(repository, "run_with_deadline", stuck)
    monkeypatch.setattr(repository.subprocess, "run", lambda command, *, capture_output, timeout=None:
                        subprocess.CompletedProcess(command, 0 if timeout is None else 1, b"", b""))
    for read in (lambda: progress.changed_since(paper, {}), lambda: results.changes(paper)):
        with pytest.raises(ValueError, match="Git did not answer in 30s"):
            read()
    assert repository.git(paper, "commit", "-q", "-m", "x").returncode == 0


def test_the_limit_ends_what_git_started_as_well(paper, monkeypatch):
    """The program that keeps Git's output open is not the one that was started: a child of git,
    or on Windows the git.exe behind the launcher of that name."""
    import time

    from auto_research import repository

    monkeypatch.setattr(repository, "TIMEOUT", 2)
    started = time.monotonic()
    with pytest.raises(ValueError, match="Git did not answer in 2s"):
        repository.git(paper, "-c", "alias.wait=!sleep 20", "wait")
    assert time.monotonic() - started < 12


def test_the_page_tells_a_git_timeout_from_an_online_only_repository(paper, monkeypatch):
    """Both messages name a cloud drive, and the page shows its first pattern that matches."""
    from auto_research import repository

    app = (Path(backend.__file__).parent / "web" / "src" / "App.tsx").read_text(encoding="utf-8")
    explain = app.split("export function explain", 1)[1].split("\n}", 1)[0]
    patterns = re.findall(r"(?:match|if) ?\(/(.+?)/i?[.)]", explain)

    def shown(read):
        with pytest.raises(ValueError) as error:
            read()
        return next(pattern for pattern in patterns if re.search(pattern, str(error.value)))

    def stuck(command, *, timeout):
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(repository, "run_with_deadline", stuck)
    assert "Git did not answer" in shown(lambda: repository.output(paper, "status"))
    monkeypatch.setattr(backend, "cloud_only", lambda git_dir: "index")
    assert shown(lambda: backend.project(Context(paper))).endswith("is in a cloud drive")


def test_init_repo_creates_git_repo_and_initial_commit_without_touching_existing_files(tmp_path):
    folder = tmp_path / "LLM Agent Memory"
    folder.mkdir()
    notes = folder / "notes.md"
    notes.write_text("# Notes\n", encoding="utf-8")

    created = backend.init_repo({"path": str(folder)}, Context(""))
    assert created["project"] == str(folder.resolve())
    assert created["already_repo"] is False
    assert created["created_gitignore"] is True
    assert created["head"]
    assert (folder / ".git").is_dir()
    assert (folder / ".gitignore").is_file()
    # Existing files stay untouched in working tree, not silently committed.
    assert notes.read_text(encoding="utf-8") == "# Notes\n"
    tracked = subprocess.run(["git", "-C", str(folder), "ls-files"], capture_output=True, text=True, check=True)
    assert tracked.stdout.splitlines() == [".gitignore"]
    assert backend.project(Context(""), {"project": str(folder)}) == folder.resolve()

    # Calling init_repo again is idempotent and preserves existing files/gitignore.
    (folder / ".gitignore").write_text("custom\n", encoding="utf-8")
    again = backend.init_repo({"path": str(folder)}, Context(""))
    assert again["already_repo"] is True
    assert again["created_gitignore"] is False
    assert (folder / ".gitignore").read_text(encoding="utf-8") == "custom\n"


def test_init_repo_preserves_preexisting_gitignore_with_empty_root_commit(tmp_path):
    folder = tmp_path / "Paper Draft"
    folder.mkdir()
    (folder / ".gitignore").write_text("keep-me\n", encoding="utf-8")

    created = backend.init_repo({"path": str(folder)}, Context(""))
    assert created["created_gitignore"] is False
    assert created["head"]
    assert (folder / ".gitignore").read_text(encoding="utf-8") == "keep-me\n"
    tracked = subprocess.run(["git", "-C", str(folder), "ls-files"], capture_output=True, text=True, check=True)
    assert tracked.stdout.strip() == ""


def test_init_repo_refuses_protected_nested_and_parent_of_repos(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    downloads = fake_home / "Downloads"
    downloads.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    with pytest.raises(ValueError, match="protected folder"):
        backend.init_repo({"path": str(fake_home)}, Context(""))
    with pytest.raises(ValueError, match="protected folder"):
        backend.init_repo({"path": str(downloads)}, Context(""))

    outer = tmp_path / "outer-repo"
    inner = outer / "sub"
    inner.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(outer)], check=True)
    with pytest.raises(ValueError, match="inside an existing Git repository"):
        backend.init_repo({"path": str(inner)}, Context(""))

    collection = tmp_path / "workspace"
    child_repo = collection / "proj-a"
    child_repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(child_repo)], check=True)
    with pytest.raises(ValueError, match="contains existing Git repositories"):
        backend.init_repo({"path": str(collection)}, Context(""))


def test_explain_preserves_spaces_and_translates_init_repo_guards():
    app = (Path(backend.__file__).parent / "web" / "src" / "App.tsx").read_text(encoding="utf-8")
    assert r"(.+?) is not a Git repository" in app
    assert r"is a protected folder and cannot be initialized as a Git repository" in app
    assert r"is inside an existing Git repository" in app
    assert r"contains existing Git repositories" in app

