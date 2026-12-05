"""A detached macOS worker answers for its own privacy grants."""
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS responsibility")


def test_spawned_process_writes_to_the_log_and_is_reaped(tmp_path):
    from openprogram.host._platform import own_responsibility

    log = tmp_path / "worker.log"
    with open(log, "a", encoding="utf-8") as stream:
        process = own_responsibility.spawn(
            ["/bin/sh", "-c", 'pwd; echo "$MARK"; echo err >&2; exit 3'],
            output=stream.fileno(), cwd=str(tmp_path), environment={"MARK": "here"})
    deadline = time.monotonic() + 10
    while process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert process.returncode == 3
    assert log.read_text().split() == [str(tmp_path.resolve()), "here", "err"]


def test_detached_worker_is_started_as_its_own_responsible_process(tmp_path, monkeypatch):
    import plistlib
    from openprogram.host._platform import own_responsibility
    from openprogram.host.system_access import macos_identity
    from openprogram.operations.worker import lifecycle

    started = []

    class Process:
        pid = 4545

        @staticmethod
        def poll():
            return None

    def spawn(command, *, output, cwd, environment):
        started.append((command, cwd, environment))
        return Process()

    calls = iter([None, 4545, None, 4545])
    monkeypatch.setattr(macos_identity, "desktop_app_bundle", lambda *a, **kw: None)
    monkeypatch.setattr(lifecycle, "current_worker_pid", lambda: next(calls))
    monkeypatch.setattr(lifecycle, "read_worker_port", lambda: 18100)
    monkeypatch.setattr(lifecycle.paths, "log_path", lambda: tmp_path / "worker.log")
    monkeypatch.setattr(lifecycle, "_detached_worker_command", lambda: ["/runtime/OpenProgram", "worker", "run"])
    monkeypatch.setattr(own_responsibility, "spawn", spawn)
    monkeypatch.setattr(lifecycle.subprocess, "Popen", lambda *a, **k: pytest.fail("Popen keeps the caller responsible"))
    monkeypatch.setattr(lifecycle.time, "sleep", lambda _seconds: None)
    assert lifecycle.spawn_detached(prefer_service=False) == 0
    assert started and started[0][0] == ["/runtime/OpenProgram", "worker", "run"]

    # When a desktop App bundle exists, detached spawn wraps through its Node host.
    started.clear()
    fake_app = tmp_path / "OpenProgram.app"
    (fake_app / "Contents" / "MacOS").mkdir(parents=True)
    desktop_exe = fake_app / "Contents" / "MacOS" / "OpenProgram"
    desktop_exe.write_text("")
    (fake_app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleIdentifier": "ai.openprogram.desktop", "CFBundleName": "OpenProgram"})
    )
    monkeypatch.setattr(macos_identity, "desktop_app_bundle", lambda *a, **kw: fake_app)
    monkeypatch.setattr(lifecycle.os, "getpgid", lambda pid: 4545)
    assert lifecycle.spawn_detached(prefer_service=False) == 0
    assert started and started[0][0][0] == str(desktop_exe)
    assert started[0][0][-3:] == ["/runtime/OpenProgram", "worker", "run"]
    assert started[0][2]["ELECTRON_RUN_AS_NODE"] == "1"
    assert started[0][2]["OPENPROGRAM_RESPONSIBLE_APP"] == str(fake_app)
