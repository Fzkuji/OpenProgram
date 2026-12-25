"""A command an agent's launcher starts, which notes how it was started.

On POSIX the launcher replaces its process (``os.execve``), which a test
stands in for. On Windows it starts the program and waits for it, and what a
package manager installs there is a batch file: a real one runs, so the
arguments pass through cmd.exe as they do for a user.
"""
from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path
from typing import Callable

Started = Callable[[], list[tuple[list[str], dict[str, str]]]]

_NOTE = """import json, os, sys
with open(__file__ + ".jsonl", "a", encoding="utf-8") as notes:
    notes.write(json.dumps([sys.argv[1:], dict(os.environ)]) + "\\n")
"""


def command_file(folder: Path, name: str, says: str = "") -> Path:
    """A command ``name`` in ``folder`` that this system finds on PATH; it prints ``says`` and ends."""
    path = folder / (f"{name}.cmd" if os.name == "nt" else name)
    folder.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        path.write_text((f"@echo {says}\r\n" if says else "") + "@exit /b 0\r\n", encoding="utf-8", newline="")
    else:
        path.write_text("#!/bin/sh\n" + (f"echo '{says}'\n" if says else ""), encoding="utf-8")
    path.chmod(0o755)
    return path


def recorded_command(folder: Path, name: str, monkeypatch) -> Started:
    """The command ``name`` in ``folder``; the call gives each start of it so far as ``(argv, environment)``."""
    path = command_file(folder, name)
    if os.name != "nt":
        starts: list[tuple[list[str], dict[str, str]]] = []
        monkeypatch.setattr(os, "execve", lambda _path, argv, env: starts.append((argv, env)))
        return lambda: starts
    script = folder / f"{name}-note.py"
    script.write_text(_NOTE, encoding="utf-8")
    path.write_text(f'@"{sys.executable}" -I "%~dp0{script.name}" {name} %*\r\n', encoding="utf-8", newline="")
    notes = Path(f"{script}.jsonl")
    return lambda: [(argv, env) for argv, env in map(json.loads, notes.read_text("utf-8").splitlines())]


def python_command(folder: Path, name: str, source: str) -> Path:
    """A command ``name`` in ``folder`` that runs the Python ``source``, started as this system starts one."""
    folder.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        path, script = folder / name, folder / f"{name}.py"
        script.write_text(source, encoding="utf-8")
        # Through a shell: the first line of a script cannot name an interpreter with a space in its path.
        path.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} \"$@\"\n", encoding="utf-8")
        path.chmod(0o755)
        return path
    path = folder / f"{name}.cmd"
    (folder / f"{name}.py").write_text(source, encoding="utf-8")
    path.write_text(f'@"{sys.executable}" "%~dp0{name}.py" %*\r\n', encoding="utf-8", newline="")
    return path
