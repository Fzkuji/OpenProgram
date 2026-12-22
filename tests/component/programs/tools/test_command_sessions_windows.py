"""Commands on Windows: no console window, and stdin that reads as closed."""
from __future__ import annotations

import importlib
import os
import re
import subprocess
import sys
import time

import pytest

from openprogram.host._platform.command_shell import host_shell
from tests.component.programs.tools.test_command_sessions import tools  # noqa: F401 - the fixture

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows command sessions")


def test_the_supervisor_has_a_console_without_a_window(monkeypatch, tmp_path):
    import openprogram.host.processes as processes
    from openprogram.host import sandbox

    seen = []

    class Refused(RuntimeError):
        pass

    def popen(*args, **options):
        seen.append(options)
        raise Refused

    monkeypatch.setattr(processes, "current_owner", lambda: ("conversation", None, None))
    monkeypatch.setattr(sandbox, "resolve_policy", lambda *a, **k: None)
    monkeypatch.setattr(processes.subprocess, "Popen", popen)
    with pytest.raises(Refused):
        processes.start("echo hi", store=processes.ProcessStore(tmp_path / "processes.db"))
    [options] = seen
    assert options["creationflags"] & subprocess.CREATE_NO_WINDOW
    # Windows ignores CREATE_NO_WINDOW beside DETACHED_PROCESS, and a console
    # program started by one without a console opens a window of its own.
    assert not options["creationflags"] & subprocess.DETACHED_PROCESS


def test_a_command_that_reads_its_input_ends(tools):  # noqa: F811
    _, call, bash, _, _ = tools
    program = "import sys; print('read', repr(sys.stdin.read()))"
    started = time.monotonic()
    result, text = call(bash, command=f"& '{sys.executable}' -c \"{program}\"" if host_shell().is_powershell
                        else f'"{sys.executable}" -c "{program}"'.replace("\\", "/"), yield_time_ms=20_000)
    assert not result.is_error, text
    assert "Process exited with code 0" in text and "read ''" in text
    assert time.monotonic() - started < 20


def test_typing_into_a_command_is_refused_and_it_still_stops(tools):  # noqa: F811
    _, call, bash, write_stdin, store = tools
    processes = importlib.import_module("openprogram.host.processes")
    _, text = call(bash, command="sleep 30", yield_time_ms=500)
    session_id = re.search(r"Process running with session ID (\w+)", text).group(1)
    result, text = call(write_stdin, session_id=session_id, chars="hello\n")
    assert result.is_error and "stdin is closed" in text
    # A write that reaches the supervisor is answered, not left pending.
    command_id = store.command(session_id, "write", "hello\n")
    record = processes.control(store, session_id, "stop")
    assert record["status"] == "stopped"
    assert store.command_result(command_id) is not None
