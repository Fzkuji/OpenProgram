"""The worktree a speculative repair works in holds files past Windows' 260-character path limit, and any bytes."""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from openprogram.host._platform.filesystem import deep_directory
from openprogram.models.providers.streaming import background_llm
from openprogram.runtime import lower_layers

NAME = "/".join(["directory-of-thirty-six-characters-x"] * 5 + ["file.txt"])
PATCH = f"--- a/{NAME}\n+++ b/{NAME}\n@@ -1 +1 @@\n-one\n+caf\u00e9\n"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, encoding="utf-8").stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    _git(root, "config", "core.autocrlf", "false")
    (root / "a.txt").write_bytes(b"one\n")
    _git(root, "add", "a.txt")
    # Put in the index alone: the folder of this test run may itself be long.
    blob = _git(root, "hash-object", "a.txt").strip()
    _git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{NAME}")
    _git(root, "commit", "-q", "-m", "init")
    return root


def test_a_patch_reaches_a_file_past_the_limit(repo, monkeypatch):
    monkeypatch.setattr(background_llm, "background_model", lambda: ("provider", "model"))
    monkeypatch.chdir(repo)
    executor = lower_layers._make_speculative_repair_executor([NAME], "")
    sandbox = "s" * 60
    started = executor.sandbox_exec_fn(sandbox, "git --version", "w")
    assert started["exit_code"] == 0, started
    worktree = repo / ".git" / "op_spec_repair" / sandbox
    assert len(str(worktree / NAME)) > 260
    file = deep_directory(worktree) / Path(NAME)
    assert file.read_bytes() == b"one\n"

    applied = executor.sandbox_patch_fn(sandbox, PATCH, False, "w")
    if applied is None:  # on POSIX the sandbox's shell applies it
        file.write_text("caf\u00e9\n", encoding="utf-8")
    else:
        assert applied["exit_code"] == 0, applied
    assert file.read_text(encoding="utf-8") == "caf\u00e9\n"
    diff = executor.sandbox_diff_fn(sandbox, "w")
    assert (diff["files_changed"], diff["lines_changed"]) == (1, 2) and "+caf\u00e9" in diff["diff_text"]

    asyncio.run(executor.cleanup_sandbox(sandbox))
    assert not worktree.exists()
    assert "op_spec_repair" not in _git(repo, "worktree", "list")


@pytest.mark.parametrize("before, after", [
    (b"one\r\ntwo\r\n", b"one\r\n2\r\n"),
    (b"caf\xe9\ntwo\n", b"caf\xe9\n\xfc\n"),
], ids=["crlf", "latin-1"])
def test_the_winning_change_reaches_the_project_byte_for_byte(repo, monkeypatch, before, after):
    if os.name != "nt" and shutil.which("python3") is None:
        pytest.skip("the sandbox's shell applies the patch with python3")
    monkeypatch.setattr(background_llm, "background_model", lambda: ("provider", "model"))
    monkeypatch.chdir(repo)
    file = repo / "a.txt"
    file.write_bytes(before)
    _git(repo, "commit", "-q", "-m", "bytes", "a.txt")
    executor = lower_layers._make_speculative_repair_executor([], "")
    executor.model_caller = lambda *_args: {"output_text": "The test command made the change."}
    executor.test_command = "git --version"
    assert executor.sandbox_exec_fn("s", "git --version", "w")["exit_code"] == 0
    (repo / ".git" / "op_spec_repair" / "s" / "a.txt").write_bytes(after)

    async def repair():
        result = await executor({"sandbox_id": "s", "prompt": "fix"})
        branch = {"verifier_report": {"metadata": result.metadata}, "taint_violations": result.taint_violations}
        return await executor.winner_promoter({"config": {"base_sandbox_id": "s"}, "workspace_id": "w"}, branch)

    assert asyncio.run(repair())["mode"] == "git_apply"
    assert file.read_bytes() == after
