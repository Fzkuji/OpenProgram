"""Git machine output is UTF-8 regardless of the Windows console code page."""
import locale

from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.operations.self_update import candidate_source
from openprogram.state.worktree import manager
from openprogram.state.worktree.manager import _run_git
from openprogram.operations.self_update.candidate_source import git as _git


def test_worktree_and_update_git_preserve_unicode_paths(tmp_path, monkeypatch):
    root = tmp_path / "中文 project"
    root.mkdir()
    monkeypatch.setattr(locale, "getencoding", lambda: "cp1252")

    def checked_run(*args, **kwargs):
        assert kwargs.get("encoding") == "utf-8"
        return run_with_deadline(*args, **kwargs)

    monkeypatch.setattr(manager, "run_with_deadline", checked_run)
    monkeypatch.setattr(candidate_source, "run_with_deadline", checked_run)

    def run(*args):
        code, output, error = _run_git(*args, cwd=str(root))
        assert code == 0, error
        return output

    run("init")
    run("config", "user.name", "Tests")
    run("config", "user.email", "tests@example.invalid")
    run("config", "commit.gpgsign", "false")
    name = "功能 文件.txt"
    (root / name).write_text("contents\n", encoding="utf-8")
    run("add", "--", name)
    run("commit", "-m", "fixture")
    assert run("ls-files", "-z") == name + "\0"
    assert _git(root, "ls-files", "-z") == name + "\0"
    assert _git(root, "rev-parse", "--show-toplevel") == root.resolve().as_posix()
