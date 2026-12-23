"""The functions agy and dima in Windows PowerShell for a user whose name is outside ASCII:
PowerShell reads what a program prints in the console's code page, and a profile without a
byte order mark in the system's."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from openprogram.models.gateway.agents import shellfn

NAME = "张三 é 100%"


def test_what_a_powershell_profile_holds_is_ascii() -> None:
    prog = [f"C:\\Users\\{NAME}\\O'Neil\\python.exe", "-I", "-m", "openprogram"]
    text = shellfn.launch_function("powershell", prog, "agy", {"bin": "agy", "env": {"K": ""}})
    assert text.isascii()
    assert shellfn.ps_literal("C:\\it's") == "'C:\\it''s'"
    lines = shellfn.launch_env_lines(
        {"model": "openprogram/m", "env": {"K": "v"}, "args": ["--settings", f"C:\\{NAME}\\a.json"]}, escaped=True)
    assert "\n".join(lines).isascii() and lines[0] == "K=v" and lines[2] == "model=openprogram/m"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell")
def test_the_start_arrives_as_openprogram_gave_it(tmp_path, monkeypatch) -> None:
    start = {"bin": "agy", "flag": "--model", "plain": [], "model": "openprogram/m",
             "env": {"GEMINI_API_KEY": f"key {NAME}"}, "args": ["--settings", f"C:\\Users\\{NAME}\\agy.json"]}
    folder = tmp_path / NAME
    folder.mkdir()
    # the program: what `openprogram agy env` prints, in UTF-8
    lines = {"plain": shellfn.launch_env_lines(start), "escaped": shellfn.launch_env_lines(start, escaped=True)}
    program = folder / "openprogram.py"
    program.write_text("import json, sys\nsys.stdout.reconfigure(encoding='utf-8')\n"
                       "lines = json.loads(" + repr(json.dumps(lines)) + ")\n"
                       "print('\\n'.join(lines['escaped' if '--escaped' in sys.argv else 'plain']))\n", encoding="utf-8")
    commands = tmp_path / "bin"
    commands.mkdir()
    (commands / "agy.ps1").write_text(
        "[IO.File]::WriteAllText($env:SAID, (@($args) + $env:GEMINI_API_KEY) -join \"`n\")\n", encoding="utf-8")
    profile = tmp_path / "profile.ps1"
    profile.write_text(shellfn.launch_function("powershell", [sys.executable, str(program)], "agy", start),
                       encoding="utf-8")
    monkeypatch.setenv("SAID", str(tmp_path / "said.txt"))
    monkeypatch.setenv("PROFILE_FILE", str(profile))
    monkeypatch.setenv("PATH", str(commands) + os.pathsep + os.environ["PATH"])
    done = subprocess.run(["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                           "-Command", ". $env:PROFILE_FILE; agy hello"], capture_output=True, timeout=120,
                          creationflags=subprocess.CREATE_NO_WINDOW)
    assert (tmp_path / "said.txt").is_file(), done.stderr
    assert (tmp_path / "said.txt").read_text(encoding="utf-8").split("\n") == [
        "--settings", f"C:\\Users\\{NAME}\\agy.json", "--model", "openprogram/m", "hello", f"key {NAME}"]
