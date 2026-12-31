"""macOS native folder picker behavior, warm helper, and AppleScript fallback."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from openprogram.interfaces.server.routes.files import workdir


def _darwin(monkeypatch) -> None:
    monkeypatch.setattr(workdir.sys, "platform", "darwin")


class _FakeProc:
    def __init__(self, lines: list[str], *, alive_after_eof: bool = False) -> None:
        self._lines = list(lines)
        self._alive_after_eof = alive_after_eof
        self.written: list[str] = []
        self.terminated = False
        self.killed = False
        self.stdin = self
        self.stdout = self

    def write(self, data: str) -> int:
        self.written.append(data)
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    def readline(self) -> str:
        return self._lines.pop(0) if self._lines else ""

    def poll(self) -> int | None:
        if self._lines or self._alive_after_eof:
            return None
        return 0

    def terminate(self) -> None:
        self.terminated = True
        self._alive_after_eof = False

    def kill(self) -> None:
        self.killed = True
        self._alive_after_eof = False

    def wait(self, timeout: float | None = None) -> int:
        return 0


def test_macos_warm_helper_reuses_one_process_for_pick_root_and_cancel(monkeypatch):
    helper = workdir._MacosPanelHelper()
    chosen = "/Users/fzkuji/pCloud Drive/Archive/3. PhD/Research Assistant Professor"
    proc = _FakeProc([
        json.dumps({"ready": True}) + "\n",
        json.dumps({"path": chosen + "/"}) + "\n",
        json.dumps({"path": "/"}) + "\n",
        json.dumps({"path": None}) + "\n",
    ])
    spawned: list[list[str]] = []

    def fake_popen(cmd, **_kwargs):
        spawned.append(cmd)
        return proc

    monkeypatch.setattr(workdir.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(workdir.select, "select", lambda r, w, x, t: (r, [], []))

    assert helper.pick("") == (chosen, False)
    assert helper.pick("/Users/fzkuji") == ("/", False)
    assert helper.pick("") == (None, False)
    assert len(spawned) == 1, "warm helper stays alive across picks"
    assert [json.loads(line)["start"] for line in proc.written] == ["", "/Users/fzkuji", ""]
    helper.close()
    assert proc.terminated


def test_macos_warm_helper_reports_headless_and_timeout(monkeypatch):
    helper = workdir._MacosPanelHelper()
    headless_proc = _FakeProc([json.dumps({"ready": False, "headless": True}) + "\n"])
    monkeypatch.setattr(workdir.subprocess, "Popen", lambda *_a, **_kw: headless_proc)
    monkeypatch.setattr(workdir.select, "select", lambda r, w, x, t: (r, [], []))
    assert helper.pick("") == (None, True)
    assert headless_proc.terminated

    # Simulate timeout waiting for user choice -> kills helper and treats as cancel.
    stuck_proc = _FakeProc([json.dumps({"ready": True}) + "\n"], alive_after_eof=True)
    monkeypatch.setattr(workdir.subprocess, "Popen", lambda *_a, **_kw: stuck_proc)
    calls = {"n": 0}

    def select_once(r, w, x, t):
        calls["n"] += 1
        return (r, [], []) if calls["n"] == 1 else ([], [], [])

    monkeypatch.setattr(workdir.select, "select", select_once)
    assert helper.pick("", timeout=0.01) == (None, False)
    assert stuck_proc.terminated


def test_macos_picker_falls_back_to_applescript_when_warm_helper_unavailable(monkeypatch):
    _darwin(monkeypatch)
    monkeypatch.setattr(workdir._macos_panel_helper, "pick", lambda _start: None)
    seen: list[tuple[list[str], dict]] = []
    chosen = "/Users/fzkuji/pCloud Drive/Archive/3. PhD/Research Assistant Professor"

    def fake_run(command, **kwargs):
        seen.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout=f"{chosen}/\n", stderr="")

    monkeypatch.setattr(workdir.subprocess, "run", fake_run)

    assert workdir._pick_folder_native("/Users/fzkuji") == (chosen, False)
    assert len(seen) == 1
    cmd, kwargs = seen[0]
    assert cmd[:2] == ["osascript", "-e"]
    assert "with timeout of 600 seconds" in cmd[2]
    assert "end timeout" in cmd[2]
    assert kwargs["timeout"] == 610


def test_macos_applescript_preserves_root_and_handles_cancel_timeout_and_tcc(monkeypatch):
    _darwin(monkeypatch)
    monkeypatch.setattr(workdir._macos_panel_helper, "pick", lambda _start: None)
    monkeypatch.setattr(
        workdir.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, stdout="/\n", stderr=""),
    )
    assert workdir._pick_folder_native("/Users/fzkuji") == ("/", False)

    for stderr in (
        "36:131: execution error: System Events got an error: User canceled. (-128)\n",
        "36:131: execution error: System Events got an error: AppleEvent timed out. (-1712)\n",
        "",
    ):
        monkeypatch.setattr(
            workdir.subprocess,
            "run",
            lambda command, _err=stderr, **_kwargs: subprocess.CompletedProcess(
                command, 1, stdout="", stderr=_err
            ),
        )
        assert workdir._pick_folder_native("/Users/fzkuji") == (None, False)

    monkeypatch.setattr(
        workdir.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command,
            1,
            stdout="",
            stderr="36:131: execution error: Not authorized to send Apple events to System Events. (-1743)\n",
        ),
    )
    assert workdir._pick_folder_native("/Users/fzkuji") == (None, True)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS AppKit helper smoke test")
def test_macos_panel_helper_process_boots_and_answers_ping():
    """Live non-modal smoke test of the ctypes/AppKit helper on macOS."""
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", workdir._MACOS_PANEL_HELPER_CODE],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    try:
        hello = json.loads(proc.stdout.readline())
        assert "ready" in hello
        if hello["ready"]:
            proc.stdin.write(json.dumps({"op": "ping"}) + "\n")
            proc.stdin.flush()
            reply = json.loads(proc.stdout.readline())
            assert reply == {"ok": True}
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=5)
