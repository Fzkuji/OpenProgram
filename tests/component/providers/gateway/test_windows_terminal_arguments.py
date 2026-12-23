"""What a user types after ``codex`` or ``dima`` in PowerShell reaches the
program whole, though npm installs a batch file whose arguments cmd.exe reads."""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from openprogram.models.gateway.agents import codex_cli, codex_cli_launch, shellfn

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows batch files")

SAID = ["exec", "first line\nsecond line", "100%PATHEXT%", "https://x/?a=1&echo=2", 'a 6" screen & echo INJECTED', "--"]
NPM_CMD = """@ECHO off
GOTO start
:find_dp0
SET dp0=%~dp0
EXIT /b
:start
SETLOCAL
CALL :find_dp0

IF EXIST "%dp0%\\node.exe" (
  SET "_prog=%dp0%\\node.exe"
) ELSE (
  SET "_prog=node"
  SET PATHEXT=%PATHEXT:;.JS;=;%
)

endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  "%dp0%\\node_modules\\codex\\codex.js" %*
"""


@pytest.fixture
def folder(tmp_path, monkeypatch) -> Path:
    bin = tmp_path / "npm folder"
    bin.mkdir()
    monkeypatch.setenv("PATH", str(bin) + os.pathsep + os.environ["PATH"])
    return bin


@pytest.fixture
def npm_codex(folder) -> Path:
    if not shutil.which("node.exe"):
        pytest.skip("requires Node.js")
    script = folder / "node_modules" / "codex" / "codex.js"
    script.parent.mkdir(parents=True)
    script.write_text("console.log(JSON.stringify(process.argv.slice(2)))\n")
    (folder / "codex.cmd").write_text(NPM_CMD)
    return folder


def _launch(native: Path, *args: str) -> subprocess.CompletedProcess:
    code = f"import sys; sys.path[:0] = {[str(Path(codex_cli_launch.__file__).parents[4])]!r}; " \
           f"import runpy; sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')"
    return subprocess.run([sys.executable, "-c", code, codex_cli_launch.__file__, str(native), *args],
                          capture_output=True, text=True, encoding="utf-8", timeout=60)


def _powershell(script: str) -> str:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    return subprocess.run(["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                           "-EncodedCommand", encoded], capture_output=True, text=True, timeout=60).stdout


def test_codex_from_npm_gets_the_prompt_as_it_was_typed(npm_codex, tmp_path) -> None:
    done = _launch(tmp_path / "codex", *SAID)
    assert json.loads(done.stdout) == SAID, done.stderr


def test_another_batch_file_takes_everything_but_a_line_break(folder, tmp_path) -> None:
    dump = tmp_path / "dump.py"
    dump.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n")
    (folder / "codex.cmd").write_text(f'@"{sys.executable}" "{dump}" %*\n')
    said = [arg for arg in SAID if "\n" not in arg]
    assert json.loads(_launch(tmp_path / "codex", *said).stdout) == said
    # said, never cut
    done = _launch(tmp_path / "codex", *SAID)
    assert done.returncode and done.stdout == "" and "line break" in done.stderr


def test_the_powershell_function_codex(npm_codex, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(codex_cli.codex, "home", lambda: tmp_path / "codex")
    out = _powershell(codex_cli._function("powershell", []) + "\ncodex exec \"first`nsecond\" 'x?a=1&echo=2' '%PATHEXT%'")
    assert json.loads(out) == ["exec", "first\nsecond", "x?a=1&echo=2", "%PATHEXT%"]


def test_dimas_function_runs_what_its_name_does_in_powershell(folder) -> None:
    (folder / "dima.cmd").write_text("@echo cmd %*\n")
    (folder / "dima.ps1").write_text("foreach ($a in $args) { $a }\n")
    function = shellfn.launch_function("powershell", [str(folder / "gone.exe")], "dim", {"bin": "dima", "env": {}})
    assert _powershell(function + "\ndima \"first`nsecond\" 'a&b'").split() == ["first", "second", "a&b"]
