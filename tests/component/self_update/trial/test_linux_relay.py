"""Commands that run beside the trial's worker on Linux, through the real relay script.

Bubblewrap itself is left out, so this runs on any POSIX system.
"""
from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import sys
from types import SimpleNamespace

import pytest

from openprogram.host._platform.runtime_layout import Layout
from openprogram.operations.self_update.trial import instance, sandbox

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the relay runs on Linux only and needs Unix sockets")


def _relayed(directory: Path, worker_port: int, code: str, **options) -> list[str]:
    """What bubblewrap would run. Each command has a namespace of its own there, so here a model port of its own."""
    policy = sandbox.TrialPolicy(directory=directory, live_state=directory / "live", readable=(),
                                 worker_port=worker_port, model_port=sandbox.free_port())
    command = sandbox.wrap_command(policy, [sys.executable, "-c", code], profile_path=directory / "unused",
                                   python=sys.executable, **options)
    relay = command[command.index("--") + 1:]
    # Relative, because a test's temporary directory can be too long for a socket's name.
    return ["relay" if part == str(sandbox.relay_directory(directory)) else part for part in relay]


def test_a_second_command_runs_while_the_worker_is_up_and_leaves_it_reachable(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "sys", SimpleNamespace(platform="linux", executable=sys.executable))
    monkeypatch.setattr(sandbox, "isolation_reason", lambda: None)
    monkeypatch.chdir(tmp_path)
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(20)
        port = listener.getsockname()[1]
        worker = subprocess.Popen(
            _relayed(tmp_path, port, "import sys; print('up', flush=True); sys.stdin.read()", serves_worker=True),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            assert worker.stdout.readline() == "up\n"

            beside = subprocess.run(_relayed(tmp_path, port, "print('ran')"), capture_output=True, text=True, timeout=30)

            assert (beside.returncode, beside.stdout) == (0, "ran\n"), beside.stderr
            with socket.socket(socket.AF_UNIX) as controller:
                controller.connect("relay/worker.sock")
                connection, _ = listener.accept()
                connection.close()
        finally:
            worker.communicate(timeout=30)


def test_only_the_worker_claims_the_controllers_socket(tmp_path, monkeypatch):
    claims = []
    monkeypatch.setattr(sandbox, "wrap_command",
                        lambda _policy, argv, *, serves_worker=False, **_: claims.append((argv[-1], serves_worker)) or argv)
    monkeypatch.setattr(sandbox, "needs_host_relay", lambda: False)
    monkeypatch.setattr(instance, "_prepare_fake_root", lambda *_: Layout(tmp_path / "fake"))
    monkeypatch.setattr(instance.subprocess, "Popen", lambda *_args, **_options: None)
    launcher = tmp_path / "launcher"
    launcher.write_text("")
    trial = instance.TrialInstance(instance.Workspace(tmp_path / "trial").create(), Layout(tmp_path / "runtime"), "v1",
                                   "py3.12-216d6c812b107d3c", port=1, model_port=2, live_state=tmp_path / "live",
                                   launcher=launcher)

    trial.start()
    trial.command("-m", "something", "sweep")

    assert claims == [("run", True), ("sweep", False)]
