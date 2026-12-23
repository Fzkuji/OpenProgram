"""A .cmd or .bat file receives exactly the arguments it is started with."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from openprogram.host._platform import terminal

windows = pytest.mark.skipif(sys.platform != "win32", reason="native cmd.exe parsing")

ECHO = "import json,sys; print(json.dumps(sys.argv[1:]))"
HARD_ARGUMENTS = [
    "plain", "a b", "", "%PATH%", "%OPENPROGRAM_TEST_VALUE%", "100% & 50%", "a&b", "a|b<c>d^e",
    '{"key": "a b", "n": "%PATH%"}', 'one"quote', 'back\\"slash', "ends\\", "ends blank\\",
    '" & echo injected & "', "!OPENPROGRAM_TEST_VALUE!", "(x)", "x=1,2;3", "é 中文", "@file", "~*?",
]

# What npm's cmd-shim writes, with the program it starts as {target}.
NPM_SHIM = """@ECHO off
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

endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  "%dp0%\\{target}" %*
"""


@pytest.fixture
def folder(tmp_path):
    folder = tmp_path / "John Doe & 50% (x)"
    folder.mkdir()
    return folder


@pytest.fixture
def script(folder):
    """A batch file that is no npm shim and hands all its arguments to Python."""
    (folder / "echo.py").write_text(ECHO, encoding="utf-8")
    script = folder / "echo.cmd"
    script.write_text(f'@"{sys.executable}" "%~dp0echo.py" %*\r\n', encoding="utf-8")
    return script


def run(argv, **options):
    env = {**os.environ, "OPENPROGRAM_TEST_VALUE": "expanded", "PYTHONUTF8": "1"}
    return subprocess.run(argv, env=env, capture_output=True, text=True, encoding="utf-8",
                          timeout=60, **options)


@windows
@pytest.mark.parametrize("argument", HARD_ARGUMENTS)
def test_a_batch_file_receives_one_argument_as_given(script, argument):
    done = run(terminal.cmd_script_arguments(str(script), [argument]))
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [argument]


@windows
def test_executable_cmd_starts_a_batch_file_below_a_folder_with_blanks(script):
    done = run(terminal.executable_cmd([str(script), *HARD_ARGUMENTS]))
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == HARD_ARGUMENTS


@windows
def test_asyncio_starts_a_batch_file_with_the_same_arguments(script):
    async def start():
        child = await asyncio.create_subprocess_exec(
            *terminal.executable_cmd([str(script), *HARD_ARGUMENTS]),
            stdout=asyncio.subprocess.PIPE, env={**os.environ, "PYTHONUTF8": "1"})
        return (await child.communicate())[0]

    loop = asyncio.ProactorEventLoop()
    try:
        output = loop.run_until_complete(start())
    finally:
        loop.close()
    assert json.loads(output) == HARD_ARGUMENTS


@windows
def test_a_script_reads_its_own_arguments_and_returns_its_exit_code(folder):
    script = folder / "code.bat"
    script.write_text('@if "%1"=="install" if "%~2"=="a b" exit /b 7\r\n', encoding="utf-8")
    assert run(terminal.cmd_script_arguments(str(script), ["install", "a b"])).returncode == 7


@pytest.mark.parametrize("argument", ["first\nsecond", "first\rsecond"])
def test_a_line_break_is_refused_for_a_plain_batch_file(script, argument):
    with pytest.raises(ValueError, match="line break"):
        terminal.cmd_script_arguments(str(script), [argument])


@windows
def test_an_npm_shim_starts_its_script_with_node_and_keeps_line_breaks(folder):
    node = folder / "node.exe"
    node.write_bytes(b"")
    (folder / "tool.cmd").write_text(NPM_SHIM.replace("{target}", "node_modules\\tool\\cli.js"),
                                     encoding="utf-8")
    arguments = ["first\nsecond", *HARD_ARGUMENTS]
    argv = terminal.cmd_script_arguments(str(folder / "tool.cmd"), arguments)
    assert argv == [str(node), str(folder / "node_modules" / "tool" / "cli.js"), *arguments]


@windows
def test_an_npm_shim_without_a_node_beside_it_uses_the_childs_path(folder, tmp_path):
    (folder / "tool.cmd").write_text(NPM_SHIM.replace("{target}", "cli.js"), encoding="utf-8")
    elsewhere = tmp_path / "nodejs"
    elsewhere.mkdir()
    (elsewhere / "node.exe").write_bytes(b"")
    argv = terminal.cmd_script_arguments(str(folder / "tool.cmd"), ["x"], {"Path": str(elsewhere)})
    assert [Path(argv[0]), *argv[1:]] == [elsewhere / "node.exe", str(folder / "cli.js"), "x"]


@windows
def test_an_npm_shim_for_a_native_program_starts_that_program(folder):
    shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "where.exe", folder / "tool.exe")
    (folder / "tool.cmd").write_text(
        NPM_SHIM.partition("IF EXIST")[0] + '"%dp0%\\tool.exe"   %*\n', encoding="utf-8")
    argv = terminal.cmd_script_arguments(str(folder / "tool.cmd"), ["a\nb"])
    assert argv == [str(folder / "tool.exe"), "a\nb"]


@windows
def test_a_shim_with_a_setting_of_its_own_runs_in_cmd(folder):
    text = NPM_SHIM.replace("{target}", "cli.js").replace("SETLOCAL\n", "SETLOCAL\n@SET NODE_ENV=x\n")
    (folder / "node.exe").write_bytes(b"")
    (folder / "tool.cmd").write_text(text, encoding="utf-8")
    argv = terminal.cmd_script_arguments(str(folder / "tool.cmd"), ["x"])
    assert argv[1:6] == ["/d", "/e:on", "/v:off", "/s", "/c"]


@windows
def test_a_pseudo_terminal_starts_a_batch_file_with_the_same_arguments(script):
    if not terminal.interactive_pty_available():
        pytest.skip("this Windows has no pseudo console")
    out = script.parent / "seen.json"
    (script.parent / "echo.py").write_text(
        "import json,sys; open(sys.argv[1],'w',encoding='utf-8').write(json.dumps(sys.argv[2:]))",
        encoding="utf-8")
    arguments = ["%PATH%", 'say "hi" & bye']
    pty = terminal.InteractivePty(terminal.executable_cmd([str(script), str(out), *arguments]),
                                  env=dict(os.environ))
    try:
        assert pty.wait(timeout=30) == 0
    finally:
        pty.close()
    assert json.loads(out.read_text(encoding="utf-8")) == arguments
