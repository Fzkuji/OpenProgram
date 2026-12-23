"""A comment on an artifact's page reaches an agent npm or another installer put on Windows as a
batch file, whole and only as text (``artifacts/comments.py run_agent``)."""
from __future__ import annotations

import json
import os
import shutil
import sys
import venv
from pathlib import Path

import pytest

from openprogram.host._platform import tool_folders
from openprogram.models.gateway.artifacts import comments, store

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="batch files")

#: What npm's cmd-shim writes for a script Node runs.
NPM_SHIM = r"""@ECHO off
GOTO start
:find_dp0
SET dp0=%~dp0
EXIT /b
:start
SETLOCAL
CALL :find_dp0

IF EXIST "%dp0%\node.exe" (
  SET "_prog=%dp0%\node.exe"
) ELSE (
  SET "_prog=node"
  SET PATHEXT=%PATHEXT:;.JS;=;%
)

endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  "%dp0%\cli.js" %*
"""
#: The agent: it notes its arguments and answers as OpenCode does.
AGENT = """import json, pathlib, sys
pathlib.Path(__file__).with_name("args.json").write_text(json.dumps(sys.argv[1:]))
print(json.dumps({"type": "text", "part": {"type": "text", "text": "Done."}}))
"""
TEXT = "Make the title blue\nand 100% & %OS% \"bigger\""


@pytest.fixture
def npm(tmp_path, monkeypatch) -> Path:
    """npm's folder, which is not on this process's PATH."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PATH", os.path.join(os.environ["SYSTEMROOT"], "System32"))
    folder = home / "AppData" / "Roaming" / "npm"
    folder.mkdir(parents=True)
    (folder / "cli.js").write_text(AGENT, encoding="utf-8")
    return folder


def _thread(tmp_path) -> tuple[store.Artifact, dict]:
    title = f'Q & echo hi> "{tmp_path / "injected.txt"}" & A'
    page = f"<!doctype html><html><head><title>{title}</title></head><body>hi</body></html>"
    art = store.publish(page=page.encode(), title=title, capabilities={"comments": {}}, agent="opencode",
                        cwd=str(tmp_path))
    return art, comments.start(art.id, anchor=None, label="a & b", detail="", quote="", version=1, author="u", text=TEXT)


@pytest.mark.parametrize("agent", ["opencode", "pi"])
def test_an_npm_agent_gets_the_whole_comment(npm, tmp_path, monkeypatch, agent) -> None:
    # Node was installed after this process started: only the registry's PATH names it.
    # A Python stands in for it.
    venv.EnvBuilder(symlinks=False).create(tmp_path / "node")
    nodejs = tmp_path / "node" / "Scripts"
    shutil.copy(nodejs / "python.exe", nodejs / "node.exe")
    monkeypatch.setattr(tool_folders, "registry_path", lambda: [str(nodejs)])
    (npm / f"{agent}.cmd").write_text(NPM_SHIM, encoding="utf-8")
    art, thread = _thread(tmp_path)
    assert "Done." in comments.run_agent(art, thread, agent, "k")
    prompt = json.loads((npm / "args.json").read_text())[-1]
    assert prompt == comments.prompt_of(art, thread) and TEXT in prompt
    assert not (tmp_path / "injected.txt").exists()


def test_a_batch_file_that_cannot_take_the_comment_is_not_started(npm, tmp_path) -> None:
    (npm / "opencode.cmd").write_text(f'@"{sys.executable}" "%~dp0cli.js" %*\n', encoding="utf-8")
    art, thread = _thread(tmp_path)
    with pytest.raises(RuntimeError, match="install the agent with npm"):
        comments.run_agent(art, thread, "opencode", "k")
    assert not (npm / "args.json").exists() and not (tmp_path / "injected.txt").exists()
