"""execute_code runs its snippet in whichever shell this computer has."""
from __future__ import annotations

import shutil
import sys

import pytest

from openprogram.host import sandbox
from openprogram.host._platform import command_shell
from openprogram.programs.tools.code.execute_code import execute

windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell")


@pytest.fixture
def powershell(monkeypatch):
    shell = shutil.which("powershell.exe")
    assert shell
    monkeypatch.setattr(command_shell, "host_shell", lambda platform=None: command_shell.ShellProfile(
        "powershell51", shell, "system", edition="5.1"))
    monkeypatch.setattr(sandbox, "resolve_policy", lambda **_kw: None)


@windows
def test_a_snippet_runs_where_powershell_is_the_shell(powershell, tmp_path):
    folder = tmp_path / "John O'Brien & 中文"
    folder.mkdir()
    result = execute("import os; print('héllo 中文', os.path.basename(os.getcwd()))", cwd=str(folder), timeout=60)
    assert "exit=0" in result, result
    assert f"héllo 中文 {folder.name}" in result


@windows
def test_a_snippets_exit_code_and_errors_pass_through_powershell(powershell, tmp_path):
    result = execute("import sys; sys.stderr.write('broken\\n'); sys.exit(7)", cwd=str(tmp_path), timeout=60)
    assert result.is_error and "exit=7" in result.text and "broken" in result.text
    assert "CLIXML" not in result.text


def test_a_snippet_with_a_cwd_runs_when_a_missing_sandbox_only_warns(monkeypatch, tmp_path):
    monkeypatch.setattr("openprogram.state.worktree.context.current_worktree_path", lambda: str(tmp_path))
    monkeypatch.setattr(sandbox, "resolve_policy", lambda **_kw: sandbox.SandboxPolicy())
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: "test sandbox unavailable")
    monkeypatch.setattr(sandbox, "unavailable_policy", lambda: "warn")
    monkeypatch.setattr(command_shell, "_sandbox_in_force", lambda policy=None: False)
    result = execute("print('ran')", cwd=str(tmp_path), timeout=60)
    assert "exit=0" in result and "ran\n" in result
    assert "ran WITHOUT a sandbox: test sandbox unavailable" in result
