"""A command longer than Windows' command line, read by a remote POSIX shell from its input."""
from __future__ import annotations

import shutil
import subprocess
import types

import pytest

from openprogram.host.backend import base

LONG = "printf '%s\\n' \"" + "x" * 5000 + "\"\ncat\nprintf done"


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX shell")
def test_the_remote_shell_runs_the_script_and_leaves_the_rest_as_input(monkeypatch):
    monkeypatch.setattr(base, "os", types.SimpleNamespace(name="nt"))
    argv, script = base.long_command([shutil.which("sh"), "-c", LONG])
    monkeypatch.undo()
    done = subprocess.run(argv, input=script + b"own input ", capture_output=True, timeout=30)
    assert done.stdout.decode() == "x" * 5000 + "\nown input done", done.stderr
