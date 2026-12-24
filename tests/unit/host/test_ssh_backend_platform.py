"""The ssh client on Windows: no shared connection, no console, UTF-8 text."""
from __future__ import annotations

import json
import shlex
import types

import pytest

from openprogram.host.backend import base, ssh
from openprogram.host.backend.docker import DockerBackend


@pytest.fixture
def launched(monkeypatch):
    calls: list[dict] = []

    def run(args, **kwargs):
        calls.append({"args": args, **kwargs})
        out = b"" if "text" not in kwargs else ""
        return types.SimpleNamespace(returncode=0, stdout=out, stderr=out)

    monkeypatch.setattr(ssh.subprocess, "run", run)
    monkeypatch.setattr(ssh, "no_window_creation_flags", lambda: 0x08000000)
    return calls


def test_remote_text_is_utf8_and_no_console_opens(launched):
    backend = ssh.SshBackend("me@devbox")
    backend.run("cat 说明.txt", timeout=5)
    backend.run_bytes("cat file", timeout=5)
    text, raw = launched
    assert (text["encoding"], text["errors"]) == ("utf-8", "replace")
    assert text["creationflags"] == 0x08000000 and raw["creationflags"] == 0x08000000
    assert "encoding" not in raw
    assert backend.spawn_spec("tail -f log")["creationflags"] == 0x08000000


def test_windows_client_gets_no_connection_sharing(monkeypatch, tmp_path):
    monkeypatch.setattr(ssh, "_control_dir", lambda: str(tmp_path))
    monkeypatch.setattr(ssh.os, "name", "nt")
    assert not any("Control" in item for item in ssh.SshBackend("h")._options())
    monkeypatch.setattr(ssh.os, "name", "posix")
    assert f"ControlPath={tmp_path}/%C" in ssh.SshBackend("h")._options()


LONG = "printf '%s\\n' \"" + "x" * 5000 + "\"\ncat\nprintf done"


def test_a_long_command_travels_on_stdin_on_windows(launched, monkeypatch):
    monkeypatch.setattr(base, "os", types.SimpleNamespace(name="nt"))
    backend = ssh.SshBackend("h")
    count = len(LONG.encode())
    argument = f'eval "$(dd bs=1 count={count} 2>/dev/null)"'
    backend.run(LONG, timeout=5)
    backend.run_bytes(LONG, data=b"the command's own input", timeout=5)
    text, raw = launched
    assert text["args"][-1] == argument
    assert raw["args"][-1] == f"exec sh -c {shlex.quote(argument)}", "a script of OpenProgram's own runs in sh"
    assert text["input"] == LONG.encode()
    assert raw["input"] == LONG.encode() + b"the command's own input"
    spec = backend.spawn_spec(LONG)
    assert spec["args"][-1] == argument and spec["_stdin"] == LONG
    assert json.loads(json.dumps(spec)) == spec, "the supervisor gets it as JSON"
    assert "_stdin" not in backend.spawn_spec("ls")
    assert DockerBackend("alpine:3").spawn_spec(LONG)["_stdin"] == LONG


def test_elsewhere_the_command_stays_the_argument(launched, monkeypatch):
    monkeypatch.setattr(base, "os", types.SimpleNamespace(name="posix"))
    monkeypatch.setattr(ssh, "_control_dir", lambda: None)
    backend = ssh.SshBackend("h")
    backend.run(LONG, timeout=5)
    assert launched[0]["args"][-1] == LONG and "input" not in launched[0]
    assert backend.spawn_spec(LONG)["args"][-1] == LONG
