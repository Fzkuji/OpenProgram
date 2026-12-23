"""The search path of the tests' commands, without Apple's stand-ins for the developer tools.

``/usr/bin/git`` on macOS is a small program that asks where the developer
tools are and then starts the git found there. That takes 10 ms, twice what git
itself takes for a short command, and the tests start git tens of thousands of
times. The folder with the tools goes right before ``/usr/bin``, so the same
programs run, and whatever came before them still does.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

_STAND_INS = "/usr/bin"


def install() -> None:
    """Change this process's ``PATH``; its children, and theirs, inherit it."""
    if sys.platform != "darwin" or shutil.which("git") != f"{_STAND_INS}/git":
        return
    found = subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True, text=True)
    tools = os.path.join(found.stdout.strip(), "usr", "bin")
    if found.returncode or not os.access(os.path.join(tools, "git"), os.X_OK):
        return
    folders = os.environ["PATH"].split(os.pathsep)
    folders.insert(folders.index(_STAND_INS), tools)
    os.environ["PATH"] = os.pathsep.join(folders)
