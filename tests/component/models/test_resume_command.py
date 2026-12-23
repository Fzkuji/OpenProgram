"""The command that continues a client's session in its folder
(``harnesses.common.in_folder``)."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys

import pytest

from openprogram.models.gateway.agents import agy as agy_agent
from openprogram.models.gateway.agents import codex_cli, shellfn
from openprogram.models.usage.harnesses import agy, claude_code, codex, common


def test_posix_form(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert claude_code.resume_command("s1", "/a b/c") == "cd '/a b/c' && claude --resume s1"
    assert claude_code.resume_command("s1", None) == "claude --resume s1"


def test_windows_form(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(codex, "homes", lambda: [])
    monkeypatch.setattr(codex_cli, "started_by", lambda: [])
    monkeypatch.setattr(agy_agent, "started_by", lambda: [])
    for reader, run in ((claude_code, "claude --resume s1"), (agy, "agy --conversation s1"), (codex, "codex resume s1")):
        assert reader.resume_command("s1", r"D:\a b\r&d") == rf'cmd /s/c "cd /d D:\a b\r^&d&& {run}"'
        assert reader.resume_command("s1", None) == run
    # a WSL session's folder is no folder of cmd's
    assert common.in_folder("/home/me", "claude") == "cd /home/me && claude"


def test_windows_form_of_a_connected_agent(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(codex, "homes", lambda: [])
    monkeypatch.setattr(codex_cli, "started_by", lambda: [r"C:\it's\python.exe", "start.py"])
    monkeypatch.setattr(agy_agent, "started_by", lambda: [r"C:\a b\python.exe", "agy", "run"])
    assert codex.resume_command("s1", None) == \
        "powershell -NoProfile -Command \"& 'C:\\it''s\\python.exe' 'start.py' resume s1\""
    assert agy.resume_command("s1", "D:/100%") == \
        "powershell -NoProfile -Command \"Set-Location -LiteralPath ('D:\\100'+[char]37) -ErrorAction Stop; " \
        "& 'C:\\a b\\python.exe' 'agy' 'run' --conversation s1\""


def test_a_connected_agent_is_started_by_its_functions_program(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    values: dict = {}
    monkeypatch.setattr(agy_agent, "_values", lambda: values)
    monkeypatch.setattr(shellfn, "cli_program", lambda: [sys.executable, "-I", "-m", "openprogram"])
    monkeypatch.setattr(sys, "platform", "win32")
    assert codex_cli.started_by() == agy_agent.started_by() == []
    (tmp_path / "openprogram-cli").mkdir()
    (tmp_path / "openprogram-cli" / ".active").touch()
    values["model"] = "m"
    # the packaged worker's Python has no console
    for name in ("python.exe", "pythonw.exe"):
        (tmp_path / name).touch()
    monkeypatch.setattr(sys, "executable", str(tmp_path / "pythonw.exe"))
    console = str(tmp_path / "python.exe")
    assert codex_cli.started_by() == codex_cli._program() and codex_cli._program()[0] == console
    assert agy_agent.started_by() == [console, "-I", "-m", "openprogram", "agy", "run"]
    monkeypatch.setattr(sys, "platform", "linux")
    assert codex_cli.started_by() == agy_agent.started_by() == []


SHELLS = pytest.mark.parametrize("shell", ["cmd", "powershell", "bash"])
windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows shells")


def _typed(shell: str, line: str, cwd, env: dict) -> subprocess.CompletedProcess:
    """``line`` run as if it were typed in ``shell``."""
    kept, given = None, None
    if shell == "bash":
        from openprogram.host._platform.command_shell import host_shell
        host = host_shell()
        if host.kind != "git-bash":
            pytest.skip("requires Git Bash")
        # interactive: ! is history expansion there
        kept, given = [host.path, "--noprofile", "--norc", "-i"], f"{line}\nexit\n".encode()
    elif shell == "powershell":
        code = base64.b64encode(line.encode("utf-16-le")).decode()
        kept = ["powershell", "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", code]
    else:
        kept = f'cmd /d /s /c "{line}"'
    return subprocess.run(kept, input=given, env=env, cwd=cwd, capture_output=True, timeout=90)


@windows
@SHELLS
@pytest.mark.parametrize("name", [
    "it's (a) & b, c;d=e ^f [g]", "“十四五”项目", "a”;New-Item INJECTED;“b", "‘x’;New-Item INJECTED;‘y’",
    "b `touch INJECTED` $(touch INJECTED) c", "wow!important", "100%OS% $HOME $PWD",
])
def test_every_windows_shell_runs_it_in_the_folder(shell, name, tmp_path) -> None:
    folder = tmp_path / name
    folder.mkdir()
    bin = tmp_path / "bin"
    bin.mkdir()
    # claude as npm installs it, whose .ps1 the execution policy may forbid
    (bin / "claude.cmd").write_text("@echo args %*>here.txt\n")
    (bin / "claude.ps1").write_text("throw 'not this one'\n")
    env = {**os.environ, "PATH": str(bin) + os.pathsep + os.environ["PATH"]}
    done = _typed(shell, claude_code.resume_command("s1", str(folder)), tmp_path, env)
    assert (folder / "here.txt").is_file(), done.stderr
    assert (folder / "here.txt").read_text().strip() == "args --resume s1"
    assert not list(tmp_path.rglob("INJECTED"))


@windows
@SHELLS
def test_a_folder_that_is_gone_starts_nothing(shell, tmp_path) -> None:
    bin = tmp_path / "bin"
    bin.mkdir()
    (bin / "claude.cmd").write_text(f'@echo started>"{tmp_path}\\started.txt"\n')
    env = {**os.environ, "PATH": str(bin) + os.pathsep + os.environ["PATH"]}
    for name in ("gone", "gone!"):
        _typed(shell, claude_code.resume_command("s1", str(tmp_path / name)), tmp_path, env)
    assert not (tmp_path / "started.txt").exists()


@windows
@SHELLS
def test_a_connected_codex_continues_on_openprograms_settings(shell, tmp_path, monkeypatch) -> None:
    """Though the function ``codex`` is no command of cmd's or Git Bash's."""
    native = tmp_path / "it's $HOME & co"
    private = native / "openprogram-cli"
    private.mkdir(parents=True)
    for name in (".active", ".cli-connected"):
        (private / name).touch()
    (private / "config.toml").write_text(
        'model = "m1"\n[model_providers.openprogram]\nbase_url = "http://127.0.0.1:9/v1"\n'
        'experimental_bearer_token = "k"\n')
    folder = tmp_path / "a b ’c"
    folder.mkdir()
    bin = tmp_path / "bin"
    bin.mkdir()
    dump = tmp_path / "dump.py"
    dump.write_text("import json, os, sys\n"
                    "json.dump([os.getcwd(), sys.argv[1:]], open(sys.argv[0] + '.json', 'w'))\n")
    (bin / "codex.cmd").write_text(f'@"{sys.executable}" "{dump}" %*\n')
    monkeypatch.setenv("CODEX_HOME", str(native))
    env = {**os.environ, "PATH": str(bin) + os.pathsep + os.environ["PATH"]}
    done = _typed(shell, codex.resume_command("s1", str(folder)), tmp_path, env)
    said = tmp_path / "dump.py.json"
    assert said.is_file(), done.stderr
    cwd, args = json.loads(said.read_text())
    assert os.path.samefile(cwd, folder)
    assert args[-2:] == ["resume", "s1"] and 'model_provider="openprogram_cli"' in args
