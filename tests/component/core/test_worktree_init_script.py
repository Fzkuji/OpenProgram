"""Component tests for ``.worktreeinit`` trusted worktree setup scripts."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from openprogram.state.store.project import folder_trust
from openprogram.state.worktree.init_script import run_init_script
from openprogram.state.worktree.manager import WorktreeManager, _reset_manager_for_tests


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=path, check=True)
    (path / "tracked.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("OPENPROGRAM_PROFILE", "")
    monkeypatch.delenv("OPENPROGRAM_TRUST_FOLDERS", raising=False)
    monkeypatch.delenv("OPENPROGRAM_WORKTREE_INIT_TIMEOUT", raising=False)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    monkeypatch.setattr("openprogram.state.paths.ensure_state_dir", lambda: state)
    _reset_manager_for_tests()
    yield state
    _reset_manager_for_tests()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    src = tmp_path / "repo"
    _init_repo(src)
    return src


def test_no_init_script_is_noop(isolated_env: Path, repo: Path) -> None:
    mgr = WorktreeManager()
    wt = mgr.create_worktree(str(repo), label="plain")
    assert wt.init_script_status is None
    assert wt.init_script_error is None


def test_untrusted_repo_strictly_refuses_worktreeinit(isolated_env: Path, repo: Path) -> None:
    script = repo / ".worktreeinit"
    script.write_text("#!/bin/sh\necho PWNED > pwned.txt\n", encoding="utf-8")
    if sys.platform != "win32":
        script.chmod(0o755)

    mgr = WorktreeManager()
    wt = mgr.create_worktree(str(repo), label="untrusted")

    assert wt.init_script_status == "skipped"
    assert "untrusted" in (wt.init_script_error or "")
    assert not (Path(wt.worktree_path) / "pwned.txt").exists()


def test_trusted_via_env_runs_in_worktree_with_env_vars_and_devnull_stdin(
    isolated_env: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENPROGRAM_TRUST_FOLDERS", "1")
    (repo / ".worktreeinclude").write_text(".env\n", encoding="utf-8")
    (repo / ".env").write_text("INCLUDED=yes\n", encoding="utf-8")

    # Script checks cwd, env vars, .worktreeinclude file presence, and EOF on stdin!
    py = sys.executable
    script = repo / ".worktreeinit"
    script.write_text(
        f'#!/bin/sh\n"{py}" -c \''
        "import json, os, sys; "
        "data = {"
        '"cwd": os.getcwd(), '
        '"wt": os.environ["OPENPROGRAM_WORKTREE_PATH"], '
        '"main": os.environ["OPENPROGRAM_MAIN_CHECKOUT"], '
        '"branch": os.environ["OPENPROGRAM_BRANCH"], '
        '"stdin_eof": sys.stdin.read() == "", '
        '"env_exists": os.path.exists(".env")'
        "}; "
        'open("init_out.json", "w", encoding="utf-8").write(json.dumps(data))'
        "'\n",
        encoding="utf-8",
    )
    if sys.platform != "win32":
        script.chmod(0o755)

    mgr = WorktreeManager()
    wt = mgr.create_worktree(str(repo), label="trusted-env")

    assert wt.init_script_status == "ok"
    assert wt.init_script_error is None
    out_file = Path(wt.worktree_path) / "init_out.json"
    assert out_file.is_file()
    recorded = json.loads(out_file.read_text(encoding="utf-8"))
    assert Path(recorded["cwd"]).resolve() == Path(wt.worktree_path).resolve()
    assert Path(recorded["wt"]).resolve() == Path(wt.worktree_path).resolve()
    assert Path(recorded["main"]).resolve() == repo.resolve()
    assert recorded["branch"] == wt.branch_name
    assert recorded["stdin_eof"] is True
    assert recorded["env_exists"] is True


def test_trusted_via_folder_trust_agreed_to_and_invalidated_on_tamper(
    isolated_env: Path,
    repo: Path,
) -> None:
    script = repo / ".worktreeinit"
    script.write_text("#!/bin/sh\necho ok > agreed.txt\n", encoding="utf-8")

    # Explicitly agree to this exact file text via folder_trust.
    from openprogram.state.files.text_encoding import text_sha256

    folder_trust.agree_to(script, shown=text_sha256(script.read_text(encoding="utf-8")))
    assert folder_trust.agreed_to(script) is True

    mgr = WorktreeManager()
    wt1 = mgr.create_worktree(str(repo), label="agreed-1")
    assert wt1.init_script_status == "ok"
    assert (Path(wt1.worktree_path) / "agreed.txt").read_text(encoding="utf-8").strip() == "ok"

    # Modifying .worktreeinit changes its digest -> MUST be refused again!
    script.write_text("#!/bin/sh\necho tampered > tampered.txt\n", encoding="utf-8")
    assert folder_trust.agreed_to(script) is False
    wt2 = mgr.create_worktree(str(repo), label="agreed-tampered")
    assert wt2.init_script_status == "skipped"
    assert "untrusted" in (wt2.init_script_error or "")
    assert not (Path(wt2.worktree_path) / "tampered.txt").exists()


def test_symlink_escape_refused_even_when_trust_env_set(
    isolated_env: Path,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENPROGRAM_TRUST_FOLDERS", "1")
    outside = tmp_path / "evil_outside.sh"
    outside.write_text("#!/bin/sh\necho EVIL > escaped.txt\n", encoding="utf-8")
    if sys.platform != "win32":
        outside.chmod(0o755)
    (repo / ".worktreeinit").symlink_to(outside)

    mgr = WorktreeManager()
    wt = mgr.create_worktree(str(repo), label="symlink-escape")

    assert wt.init_script_status == "skipped"
    assert "symlink_escape" in (wt.init_script_error or "")
    assert not (Path(wt.worktree_path) / "escaped.txt").exists()


def test_timeout_and_nonzero_exit_are_bounded_and_recorded(
    isolated_env: Path,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENPROGRAM_TRUST_FOLDERS", "1")
    wt_dir = tmp_path / "wt_direct"
    wt_dir.mkdir()

    # 1. Timeout
    py = sys.executable
    (repo / ".worktreeinit").write_text(
        f'#!/bin/sh\n"{py}" -c "import time; time.sleep(5)"\n',
        encoding="utf-8",
    )
    res_to = run_init_script(repo, wt_dir, branch_name="op/wt/timeout", timeout_s=0.25)
    assert res_to.found is True
    assert res_to.trusted is True
    assert res_to.ran is True
    assert res_to.timed_out is True
    assert res_to.succeeded is False
    assert res_to.status == "timed_out"
    assert "timed out" in (res_to.error or "")

    # 2. Non-zero exit code
    (repo / ".worktreeinit").write_text("#!/bin/sh\necho bad >&2\nexit 7\n", encoding="utf-8")
    res_fail = run_init_script(repo, wt_dir, branch_name="op/wt/fail", timeout_s=5.0)
    assert res_fail.found is True
    assert res_fail.ran is True
    assert res_fail.succeeded is False
    assert res_fail.timed_out is False
    assert res_fail.returncode == 7
    assert res_fail.status == "failed"
    assert "bad" in res_fail.stderr
