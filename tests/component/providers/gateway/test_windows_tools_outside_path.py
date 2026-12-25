"""An agent's command on Windows that is not on the PATH OpenProgram runs with is found as
Windows starts it, and what it is asked ends at its time limit (``agents/base.py find_tool``)."""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

from openprogram.host._platform import process_ownership, tool_folders
from openprogram.models.gateway.agents import aside, base, codex, dsh, opencode_format

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="programs found by their extension")


@pytest.fixture
def user(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "张 三 é"
    home.mkdir()
    for name, folder in {"HOME": home, "USERPROFILE": home, "APPDATA": home / "AppData" / "Roaming",
                         "LOCALAPPDATA": home / "AppData" / "Local"}.items():
        monkeypatch.setenv(name, str(folder))
    for name in ("BUN_INSTALL", "MISE_DATA_DIR", "XDG_DATA_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", os.path.join(os.environ["SYSTEMROOT"], "System32"))
    return home


def _file(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _same(found: str, path: Path) -> bool:
    return bool(found) and os.path.samefile(found, path)


def test_programs_are_found_where_installers_put_them(user, tmp_path, monkeypatch) -> None:
    assert base.find_tool("claude") == ""
    assert _same(_find_after("claude", user / ".local" / "bin" / "claude.exe"), user / ".local" / "bin" / "claude.exe")
    assert _same(_find_after("zed", user / ".cargo" / "bin" / "zed.exe"), user / ".cargo" / "bin" / "zed.exe")
    # npm writes a shell script beside the batch file, which Windows cannot start
    npm = user / "AppData" / "Roaming" / "npm"
    _file(npm / "codex", "#!/bin/sh\n")
    assert base.find_tool("codex") == ""
    assert _same(_find_after("codex", npm / "codex.cmd"), npm / "codex.cmd")
    # a folder an installer put on the PATH while OpenProgram runs
    monkeypatch.setattr(tool_folders, "registry_path", lambda: [str(tmp_path / "New Tool")])
    assert _same(_find_after("goose", tmp_path / "New Tool" / "goose.exe"), tmp_path / "New Tool" / "goose.exe")


def test_a_search_asks_each_folder_once_and_finds_what_which_finds(tmp_path, monkeypatch) -> None:
    folders = [str(tmp_path / f"f {n}") for n in range(8)]
    for place in ("f 1/tool", "f 2/tool.txt", "f 3/tool.cmd", "f 4/tool.EXE", "f 5/toolbox.exe", "f 6/other.v2.bat", "f 7/x.py"):
        _file(tmp_path / place)
    path = os.pathsep.join([*folders, "", folders[3].upper()])
    monkeypatch.chdir(tmp_path)
    for name in ("tool", "tool.exe", "toolbox", "other.v2", "missing", "x", "t*"):
        assert tool_folders.which_windows(name, path.split(os.pathsep)) == shutil.which(name, path=path), name
    asked = []
    exists = os.path.exists
    monkeypatch.setattr(os.path, "exists", lambda path: asked.append(path) or exists(path))
    assert tool_folders.which_windows("missing", folders) is None and asked == []
    monkeypatch.undo()
    monkeypatch.chdir(tmp_path)
    ahead = iter(folders)       # a program in an early folder is found without a look at the later ones
    assert tool_folders.which_windows("tool", ahead) == shutil.which("tool", path=path) and next(ahead) == folders[4]
    # Whether the current folder counts is up to Windows (``NoDefaultCurrentDirectoryInExePath``).
    _file(tmp_path / "here.cmd")
    assert tool_folders.which_windows("here", folders) == shutil.which("here", path=os.pathsep.join(folders))


def _find_after(name: str, path: Path) -> str:
    _file(path)
    return base.find_tool(name)


def test_an_npm_command_finds_the_node_installed_since(user, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(tool_folders, "registry_path", lambda: [str(tmp_path / "nodejs")])
    _file(tmp_path / "nodejs" / "newnode.cmd", "@echo codex-cli 1.2.3\n")
    command = _file(user / "AppData" / "Roaming" / "npm" / "codex.cmd", "@call newnode\n")
    assert _same(base.find_tool("codex"), command)
    assert codex._cli_version(base.find_tool("codex")) == "1.2.3"


@pytest.mark.parametrize("ask", [lambda path: codex._cli_version(path), lambda path: opencode_format._version_of(path, 0.0),
                                 lambda path: dsh._probe(path, 0, 0.0)], ids=["codex", "opencode", "dsh"])
def test_a_command_that_never_answers_is_left_at_its_limit(user, monkeypatch, ask) -> None:
    script = _file(user / "silent.py", "import time\ntime.sleep(40)\n")
    command = _file(user / "agent.cmd", f'@"{sys.executable}" "%~dp0silent.py"\n')
    assert script.is_file()
    run = process_ownership.run_with_deadline
    monkeypatch.setattr(process_ownership, "run_with_deadline",
                        lambda args, *, timeout, **options: run(args, timeout=1, **options))
    began = time.monotonic()
    assert ask(str(command)) == ""
    assert time.monotonic() - began < 20


def test_the_running_aside_gets_the_whole_expression(user) -> None:
    folder = user / ".local" / "bin"
    _file(folder / "dump.py", "import json, pathlib, sys\n"
                              "pathlib.Path(__file__).with_name('args.json').write_text(json.dumps(sys.argv[1:]))\n"
                              "print(sys.argv[-1])\n")
    _file(folder / "aside.cmd", f'@"{sys.executable}" "%~dp0dump.py" %*\n')
    expression = "const c=a||{};c[\"x\"]='100% & more > less';"
    assert aside.repl(2, expression)
    said = json.loads((folder / "args.json").read_text())
    assert said[:5] == ["repl", "--account", "u2", "--host", "local"] and said[5].startswith(expression)
