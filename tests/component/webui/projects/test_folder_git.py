"""Per-folder git pills: status, branch switch, worktree, PR guard rails."""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from openprogram.state.worktree import folder_git


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
    ).stdout


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    (root / "a.txt").write_text("one\ntwo\n")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "init")
    return root


def test_non_repo_folder_reports_not_a_repo(tmp_path: Path) -> None:
    assert folder_git.folder_status(str(tmp_path))["is_repo"] is False
    assert folder_git.folder_status("relative/path")["is_repo"] is False


def test_status_counts_tracked_lines_and_untracked_files(repo: Path) -> None:
    (repo / "a.txt").write_text("one\nTWO\nthree\n")
    (repo / "new.txt").write_text("x\n")
    (repo / "blob.bin").write_bytes(b"\0\1\2")
    status = folder_git.folder_status(str(repo), include_branches=True)
    assert status["branch"] == "main"
    assert status["changes"] == {
        "files": 3, "untracked": 2, "conflicts": 0, "insertions": 3, "deletions": 1, "outside": 0,
    }
    assert status["branches"] == ["main"]
    assert status["is_worktree"] is False
    assert status["has_remote"] is False


def test_subfolder_reports_its_repository(repo: Path) -> None:
    sub = repo / "pkg"
    sub.mkdir()
    status = folder_git.folder_status(str(sub))
    assert status["root"] == str(repo.resolve()) or Path(status["root"]).resolve() == repo.resolve()


def test_changes_are_counted_for_the_folder_as_review_lists_them(repo: Path, monkeypatch) -> None:
    from openprogram.interfaces.server.websocket_actions import turn_files

    pkg = repo / "pkg"
    for name in ("pkg/b.txt", "pkg/goes.txt", "comes.txt", "pkg2/c.txt"):
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text(f"{name}\ntwo\nthree\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "more files")
    (pkg / "b.txt").write_text("TWO\n")
    (pkg / "new" / "deep").mkdir(parents=True)
    (pkg / "new" / "1.txt").write_text("x\ny\n")
    (pkg / "new" / "deep" / "2.txt").write_text("x\n")
    (repo / "a.txt").write_text("outside\n")
    (repo / "pkg2" / "c.txt").write_text("a name that only begins like the folder's\n")
    (repo / "untracked.txt").write_text("outside\n")

    def counts() -> dict:
        return folder_git.folder_status(str(pkg))["changes"]

    assert counts() == {
        "files": 3, "untracked": 2, "conflicts": 0, "insertions": 4, "deletions": 3, "outside": 3,
    }
    monkeypatch.setattr(turn_files, "_project_root", lambda _session_id: pkg)
    listed = turn_files._workspace_scope("session", segment="unstaged")
    assert (counts()["files"], counts()["insertions"], counts()["deletions"]) == (
        listed["file_count"], listed["added"], listed["removed"],
    )

    # A file moved over the folder's edge is one change on each side of it.
    _git(repo, "mv", "pkg/goes.txt", "gone.txt")
    assert (counts()["files"], counts()["outside"]) == (4, 4)
    _git(repo, "mv", "comes.txt", "pkg/come.txt")
    assert (counts()["files"], counts()["outside"]) == (5, 5)
    # Both sides of a move inside the folder are its own.
    _git(repo, "mv", "pkg/come.txt", "pkg/come again.txt")
    _git(repo, "commit", "-q", "-m", "moved")
    _git(repo, "mv", "pkg/come again.txt", "pkg/come.txt")
    assert (counts()["files"], counts()["outside"]) == (4, 3)


def test_switch_branch_creates_and_switches(repo: Path) -> None:
    status = folder_git.switch_branch(str(repo), "feature/x", create=True)
    assert status["branch"] == "feature/x"
    status = folder_git.switch_branch(str(repo), "main")
    assert status["branch"] == "main"
    with pytest.raises(folder_git.FolderGitError):
        folder_git.switch_branch(str(repo), "does-not-exist")
    with pytest.raises(folder_git.FolderGitError):
        folder_git.switch_branch(str(repo), "-bad", create=True)


def _diverge(repo: Path) -> None:
    """main and feature/x disagree on a.txt; the working tree edits it too."""
    _git(repo, "switch", "-q", "-c", "feature/x")
    (repo / "a.txt").write_text("ONE\ntwo\n")
    _git(repo, "commit", "-q", "-am", "feature edit")
    (repo / "a.txt").write_text("ONE\ntwo\nlocal\n")
    (repo / "notes.txt").write_text("untracked\n")


def test_switch_refusal_lists_the_files_it_would_overwrite(repo: Path) -> None:
    _diverge(repo)
    with pytest.raises(folder_git.FolderGitError) as info:
        folder_git.switch_branch(str(repo), "main")
    err = info.value
    assert err.code == "overwrite"
    assert err.files == ["a.txt"]
    assert "would be overwritten" in (err.detail or "")
    assert err.as_dict()["files"] == ["a.txt"]
    # nothing moved: still on the feature branch with the edit in place
    assert folder_git.folder_status(str(repo))["branch"] == "feature/x"
    assert (repo / "a.txt").read_text().endswith("local\n")


def test_switch_with_carry_moves_the_changes_over(repo: Path) -> None:
    _diverge(repo)
    status = folder_git.switch_branch(str(repo), "main", carry=True)
    assert status["branch"] == "main"
    # a three-way merge: main's first line, plus the carried last line
    assert (repo / "a.txt").read_text() == "one\ntwo\nlocal\n"
    assert (repo / "notes.txt").read_text() == "untracked\n"
    assert _git(repo, "stash", "list") == ""


def test_switch_with_carry_keeps_the_stash_on_conflict(repo: Path) -> None:
    _diverge(repo)
    _git(repo, "stash", "push", "-q", "--include-untracked")
    _git(repo, "switch", "-q", "main")
    (repo / "a.txt").write_text("one\ntwo\nmain-local\n")
    _git(repo, "commit", "-q", "-am", "main edit")
    _git(repo, "switch", "-q", "feature/x")
    _git(repo, "stash", "pop", "-q")
    # a.txt now conflicts between the carried edit and main's commit
    with pytest.raises(folder_git.FolderGitError) as info:
        folder_git.switch_branch(str(repo), "main", carry=True)
    assert info.value.code == "stash_conflict"
    assert "stash@{0}" in str(info.value)
    assert folder_git.folder_status(str(repo))["branch"] == "main"
    assert "carry to main" in _git(repo, "stash", "list")


def test_create_worktree_lands_beside_the_repo(repo: Path) -> None:
    (repo / "a.txt").write_text("dirty\n")
    wt = folder_git.create_worktree(str(repo), "feat/wt")
    target = Path(wt["path"])
    assert target.parent == repo.parent / "proj-worktrees"
    assert wt["branch"] == "feat/wt"
    assert wt["is_worktree"] is True
    # The source checkout keeps its uncommitted change; the worktree is clean.
    assert (repo / "a.txt").read_text() == "dirty\n"
    assert (target / "a.txt").read_text() == "one\ntwo\n"
    with pytest.raises(folder_git.FolderGitError, match="already checked out"):
        folder_git.create_worktree(str(repo), "feat/wt")


def test_create_worktree_copies_the_files_the_include_list_names(repo: Path) -> None:
    (repo / ".worktreeinclude").write_text(".env\n")
    (repo / ".env").write_text("KEY=1\n")
    (repo / "other.log").write_text("x\n")
    target = Path(folder_git.create_worktree(str(repo), "feat/env")["path"])
    assert (target / ".env").read_text() == "KEY=1\n" and not (target / "other.log").exists()


def test_create_worktree_checks_out_files_past_the_windows_path_limit(repo: Path) -> None:
    from openprogram.host._platform.filesystem import deep_directory

    name = "/".join(["directory-of-thirty-six-characters-x"] * 5 + ["file.txt"])
    # Put in the index alone: the folder of this test run may itself be long.
    blob = _git(repo, "rev-parse", "HEAD:a.txt").strip()
    _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
    _git(repo, "commit", "-q", "-m", "long")
    status = folder_git.create_worktree(str(repo), "feature/" + "w" * 60)
    file = deep_directory(status["path"]) / Path(name)
    assert len(str(Path(status["path"]) / name)) > 260 and file.read_text().splitlines() == ["one", "two"]
    assert status["changes"]["files"] == 0

    # A command typed there, without the option, reaches the file as well.
    file.write_text("changed\n")
    _git(Path(status["path"]), "commit", "-q", "-a", "-m", "change")
    assert folder_git.folder_status(status["path"])["changes"]["files"] == 0


def test_git_and_gh_have_a_time_limit_and_open_no_console_window(repo: Path, monkeypatch) -> None:
    """Both are properties of ``run_with_deadline``, through which every command goes."""
    programs = []

    def recorded(argv, *, timeout, **_options):
        programs.append((argv[0], timeout))
        place = f"{repo}\n{repo}/.git\n{repo}/.git\n\n"
        return subprocess.CompletedProcess(
            argv, 0, place if "rev-parse" in argv else "https://example.test/pull/7\n", "")

    monkeypatch.setattr(folder_git, "folder_status", lambda path, **_options: {
        "branch": "feature", "has_remote": True, "default_branch": "main"})
    monkeypatch.setattr(folder_git.shutil, "which", lambda name: name)
    monkeypatch.setattr(folder_git, "run_with_deadline", recorded)
    monkeypatch.setattr(folder_git.subprocess, "run", lambda *_a, **_k: pytest.fail("a command without the runner"))
    assert folder_git.create_pull_request(str(repo))["number"] == 7
    folder_git._open_pr(str(repo), "feature")
    assert {name for name, _limit in programs} == {"git", "gh"}
    assert all(limit > 0 for _name, limit in programs)


def test_a_folder_inside_the_repository_opens_as_that_folder_in_another_checkout(repo: Path) -> None:
    app = repo / "pkg" / "my app"
    app.mkdir(parents=True)
    (app / "b.txt").write_text("b\n")
    _git(repo, "branch", "before-app")
    _git(repo, "add", "pkg")
    _git(repo, "commit", "-q", "-m", "add the app")

    made = folder_git.create_worktree(str(app), "feat/app")
    top = repo.parent / "proj-worktrees" / "feat-app"
    assert (Path(made["path"]), Path(made["root"])) == (top / "pkg" / "my app", top)
    assert (Path(made["path"]) / "b.txt").read_text() == "b\n"

    def opens(folder: Path) -> dict:
        rows = folder_git.folder_status(str(folder))["worktrees"]
        return {row["branch"]: Path(row["folder"]) for row in rows}

    # Each checkout's branch leads to the same folder there, and back.
    assert opens(app)["feat/app"] == top / "pkg" / "my app"
    assert opens(top / "pkg" / "my app")["main"] == app
    # From the repository's top folder they lead to the top folder.
    assert opens(repo)["feat/app"] == top

    # A branch without the folder opens at the top of its checkout.
    made = folder_git.create_worktree(str(app), "before-app")
    assert Path(made["path"]) == Path(made["root"]) == repo.parent / "proj-worktrees" / "before-app"
    assert opens(app)["before-app"] == Path(made["root"])


def test_create_pr_refuses_without_remote_or_on_base(repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(folder_git.shutil, "which", lambda name: None)
    monkeypatch.setattr(folder_git, "_GH_PLACES", ())
    with pytest.raises(folder_git.FolderGitError, match="GitHub CLI") as missing:
        folder_git.create_pull_request(str(repo))
    assert missing.value.code == "gh_missing"
    monkeypatch.setattr(folder_git.shutil, "which", lambda name: "/usr/bin/false")
    with pytest.raises(folder_git.FolderGitError, match="origin"):
        folder_git.create_pull_request(str(repo))


@pytest.fixture()
def pushed(repo: Path, tmp_path: Path, monkeypatch):
    """The repository with an ``origin`` of its own, a branch with one commit, and a recorded ``gh``."""
    origin = tmp_path / "me" / "proj.git"
    origin.mkdir(parents=True)
    _git(origin, "init", "-q", "--bare")
    _git(repo, "remote", "add", "origin", str(origin).replace("\\", "/"))
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "switch", "-q", "-c", "feat/new-thing")
    (repo / "b.txt").write_text("b\n")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-q", "-m", "Add b", "-m", "Because of a.")
    asked: list[tuple[list[str], str | None]] = []
    real = folder_git.run_with_deadline
    answers = {"view": (1, "", 'no pull requests found for branch "feat/new-thing"'),
               "create": (0, "https://github.com/up/proj/pull/7\n", "")}

    def run(argv, *, input=None, **options):
        if argv[0] != "gh":
            return real(argv, input=input, **options)
        asked.append((argv[1:], input))
        code, out, err = answers[argv[2]]
        return subprocess.CompletedProcess(argv, code, out, err)

    monkeypatch.setattr(folder_git, "_which_gh", lambda: "gh")
    monkeypatch.setattr(folder_git, "run_with_deadline", run)
    folder_git._pr_cache.clear()
    return type("Pushed", (), {"path": str(repo), "origin": origin, "asked": asked, "answers": answers})


def test_a_pull_request_starts_from_the_commits_of_its_branch(pushed) -> None:
    from openprogram.state.worktree import pull_requests

    draft = pull_requests.prepare(pushed.path)
    assert (draft["branch"], draft["base"], draft["title"], draft["body"]) == (
        "feat/new-thing", "main", "Add b", "Because of a.")
    assert (draft["commits"], draft["uncommitted"], draft["existing"], draft["problem"]) == (1, 0, None, None)
    repo = Path(pushed.path)
    (repo / "c.txt").write_text("c\n")
    _git(repo, "add", "c.txt")
    _git(repo, "commit", "-q", "-m", "Add c")
    (repo / "d.txt").write_text("d\n")
    draft = pull_requests.prepare(pushed.path)
    assert (draft["title"], draft["body"], draft["uncommitted"]) == ("New thing", "- Add b\n- Add c", 1)
    (repo / ".github").mkdir()
    (repo / ".github" / "pull_request_template.md").write_text("## What changed\n")
    assert pull_requests.prepare(pushed.path)["body"] == "## What changed"


def test_what_keeps_github_from_answering_is_not_read_as_no_pull_request(pushed) -> None:
    from openprogram.state.worktree import pull_requests

    pushed.answers["view"] = (4, "", "To get started with GitHub CLI, please run:  gh auth login")
    draft = pull_requests.prepare(pushed.path)
    assert draft["existing"] is None and draft["problem"]["code"] == "gh_signed_out"
    with pytest.raises(folder_git.FolderGitError) as refused:
        folder_git.open_pull_request(pushed.path, "feat/new-thing")
    assert refused.value.code == "gh_signed_out"
    assert folder_git.folder_status(pushed.path, include_pr=True)["pr"] is None


def test_a_pull_request_is_created_with_its_title_text_base_and_as_a_draft(pushed) -> None:
    made = folder_git.create_pull_request(
        pushed.path, title="Add  b\nnow", body="long text", base="main", draft=True, repository_owner="up")
    assert made == {"url": "https://github.com/up/proj/pull/7", "number": 7, "existing": False}
    argv, text = pushed.asked[-1]
    assert argv == ["pr", "create", "--title", "Add b now", "--body-file", "-",
                    "--head", "me:feat/new-thing", "--base", "main", "--draft"]
    assert text == "long text"
    assert "feat/new-thing" in _git(pushed.origin, "branch"), "the branch was pushed first"
    folder_git.create_pull_request(pushed.path, title="b", repository_owner="Me")
    assert "feat/new-thing" in pushed.asked[-1][0], "origin is that repository: the branch has no owner"
    for title in ("", "  ", 3):
        with pytest.raises(folder_git.FolderGitError, match="title"):
            folder_git.create_pull_request(pushed.path, title=title)
    pushed.answers["create"] = (1, "", "GraphQL: must have push access to repository (createPullRequest)")
    with pytest.raises(folder_git.FolderGitError) as refused:
        folder_git.create_pull_request(pushed.path, title="b")
    assert refused.value.code == "gh_forbidden"


class _WS:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.frames.append(json.loads(text))


def test_ws_actions_echo_path_and_report_errors(repo: Path) -> None:
    from openprogram.interfaces.server.websocket_actions import folder_git as actions

    ws = _WS()
    asyncio.run(actions.handle_git_folder_status(ws, {"path": str(repo)}))
    asyncio.run(actions.handle_git_switch_branch(ws, {"path": str(repo), "branch": "nope"}))
    status, switch = ws.frames
    assert status["type"] == "git_folder_status"
    assert status["data"]["path"] == str(repo)
    assert status["data"]["status"]["branch"] == "main"
    assert switch["type"] == "git_switch_branch_result"
    assert switch["data"]["ok"] is False and switch["data"]["error"]


def test_pr_checks_summary_counts_runs_and_statuses() -> None:
    rollup = [
        {"__typename": "CheckRun", "name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": "u1"},
        {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "FAILURE", "detailsUrl": "u2"},
        {"__typename": "CheckRun", "name": "e2e", "status": "IN_PROGRESS", "conclusion": "", "detailsUrl": "u3"},
        {"__typename": "CheckRun", "name": "docs", "status": "COMPLETED", "conclusion": "SKIPPED"},
        {"__typename": "StatusContext", "context": "ci/legacy", "state": "ERROR", "targetUrl": "u4"},
        {"__typename": "StatusContext", "context": "ci/queued", "state": "PENDING"},
    ]
    assert folder_git._checks_summary(rollup) == {
        "total": 6, "passed": 2, "pending": 2, "failed_count": 2,
        "failed": [{"name": "lint", "url": "u2"}, {"name": "ci/legacy", "url": "u4"}],
    }
    assert folder_git._checks_summary([]) is None
    assert folder_git._checks_summary(None) is None


def test_open_pr_reports_checks_from_gh(repo: Path, monkeypatch) -> None:
    import types
    payload = {"number": 7, "url": "https://example.test/pr/7", "state": "OPEN", "title": "T", "isDraft": False,
               "statusCheckRollup": [{"__typename": "CheckRun", "name": "unit", "status": "COMPLETED", "conclusion": "FAILURE"}]}
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(folder_git.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(folder_git, "run_with_deadline", fake_run)
    pr = folder_git._open_pr(str(repo), "feature")
    assert "statusCheckRollup" in seen["argv"][-1]
    assert pr["number"] == 7 and pr["checks"]["failed"] == [{"name": "unit", "url": None}]


SAID = """fatal: detected dubious ownership in repository at '//nas/work/app'
'//nas/work/app' is owned by:
\t'S-1-5-21-1'
but the current user is:
\t'S-1-5-21-2'
To add an exception for this directory, call:

\tgit config --global --add safe.directory '%(prefix)///nas/work/app'"""


def test_a_repository_of_another_user_names_the_reason_and_what_allows_it(repo: Path, monkeypatch) -> None:
    from openprogram.state.worktree import pull_requests

    settings = repo.parent / "gitconfig"
    settings.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    status = folder_git.folder_status(str(repo))
    assert (status["is_repo"], status["code"]) == (True, "dubious_ownership")
    assert "dubious ownership" in status["detail"]
    assert status["command"].startswith("git config --global --add safe.directory ") and "proj" in status["command"]
    assert folder_git.checkout_root(str(repo)) is None
    with pytest.raises(folder_git.FolderGitError) as refused:
        pull_requests.list_open(str(repo))
    assert refused.value.as_dict()["command"] == status["command"]
    assert settings.read_text(encoding="utf-8") == "", "the person allows it, not OpenProgram"

    # The command does what it says.
    subprocess.run(status["command"], shell=True, check=True, cwd=repo.parent)
    assert folder_git.folder_status(str(repo))["branch"] == "main"


@pytest.mark.parametrize("platform, folder, shown", [
    ("win32", "'%(prefix)///nas/work/my app'", '"%(prefix)///nas/work/my app"'),
    ("win32", "'%(prefix)///nas/C$/app'", "'%(prefix)///nas/C$/app'"),
    ("win32", "D:/app", "D:/app"),
    ("linux", "'/mnt/nas/my app'", "'/mnt/nas/my app'"),
])
def test_the_command_holds_for_every_windows_shell(monkeypatch, platform, folder, shown) -> None:
    monkeypatch.setattr(folder_git.sys, "platform", platform)
    said = SAID.replace("'%(prefix)///nas/work/app'", folder)
    assert folder_git._allow_command(said) == f"git config --global --add safe.directory {shown}"
    assert folder_git._allow_command("fatal: something else") is None
