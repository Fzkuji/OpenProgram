"""An installation keeps its Python in the state folder, which running code may not read."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import venv

import pytest

from openprogram.runtime.ptc import runner

pytestmark = pytest.mark.skipif(
    not (sys.platform == "darwin" or (sys.platform.startswith("linux") and shutil.which("bwrap"))),
    reason="needs the system's sandbox")

_PROBE = """
import os, sys
def tried(act):
    try:
        act()
    except OSError:
        return "no"
    return "yes"
def opened(path, mode="r"):
    with open(path, mode): pass
for path in sys.argv[1:]:
    look = (lambda: os.listdir(path)) if os.path.isdir(path) else (lambda: opened(path))
    print(os.path.basename(path), "read", tried(look), "write", tried(lambda: opened(path + ".new", "w")))
"""


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    """A home whose state folder holds secrets and the Python this process says it runs on."""
    home = Path(os.path.realpath(tmp_path)) / "home"
    state = home / ".openprogram"
    python = state / "runtime/versions/one/venv"
    venv.EnvBuilder(symlinks=True, with_pip=False).create(python)
    (state / "config.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sys, "executable", str(python / "bin/python"))
    monkeypatch.setattr(sys, "prefix", str(python))
    return state


def _run(cwd: Path, *paths: Path) -> list[str]:
    command, isolation = runner._build_ptc_command(
        str(cwd), isolation_mode="os_sandbox", require_isolation=True, bootstrap=_PROBE)
    assert isolation == "os_sandbox"
    done = subprocess.run([*command, *map(str, paths)], cwd=cwd, capture_output=True, text=True, timeout=60,
                          env={"HOME": os.environ["HOME"], "PATH": "/usr/bin:/bin"})
    assert done.returncode == 0, done.stderr
    return done.stdout.splitlines()


def test_the_code_starts_and_the_state_folder_stays_hidden(state):
    work = state.parent / "project"
    work.mkdir()
    (work / "a.txt").write_text("a")
    assert _run(work, work / "a.txt", state / "config.json", Path(sys.prefix)) == [
        "a.txt read yes write yes", "config.json read no write no", "venv read yes write no"]


def test_a_working_folder_in_the_state_folder_can_be_read(state):
    work, other = state / "projects/mine", state / "projects/other"
    for folder in (work, other):
        folder.mkdir(parents=True)
        (folder / "a.txt").write_text("a")
    assert [line.split()[2] for line in _run(work, work / "a.txt", other / "a.txt")] == ["yes", "no"]


def test_standing_in_the_state_folder_does_not_open_it(state):
    assert runner._seen_inside([str(state)], str(state)) == runner._seen_inside([str(state)], "/")
    assert str(state.parent) not in runner._seen_inside([str(state)], str(state.parent))
