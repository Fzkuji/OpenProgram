"""What runs of Codex and the Codex app is found on Windows, and a
process that would not end says why."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from openprogram.models.gateway.agents import running


@pytest.fixture
def named_child(tmp_path):
    """A process whose command line holds characters of no single code page."""
    child = subprocess.Popen([sys.executable, "-c", "import sys; print(1, flush=True); sys.stdin.read()",
                              "C:\\Users\\René 张三\\x.exe"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    child.stdout.readline()
    yield child
    child.communicate()


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 process list")
def test_codex_processes_keep_a_non_ascii_command_line(named_child, monkeypatch) -> None:
    from openprogram.models.gateway.agents import winproc
    from openprogram.models.gateway.codex import app as codex_app
    asked: list[str] = []

    def only_the_child(*names):
        asked.extend(names)
        return [(named_child.pid, os.getpid(), names[0])]

    monkeypatch.setattr(winproc, "windows_processes", only_the_child, raising=False)
    [(pid, args)] = codex_app.processes()
    assert pid == named_child.pid and "René 张三" in args
    assert asked == ["codex.exe"]


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 process list")
def test_the_processes_under_a_codex_server_are_found(named_child) -> None:
    from openprogram.models.gateway.codex import app as codex_app
    assert named_child.pid in codex_app._windows_children(os.getpid())
    assert os.getpid() not in codex_app._windows_children(named_child.pid)


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 process list")
def test_a_list_that_fails_is_not_a_list_with_nothing_running(monkeypatch) -> None:
    from openprogram.models.gateway.agents import winproc
    from openprogram.models.gateway.codex import app as codex_app

    def refused(*_names):
        raise OSError("no list")

    monkeypatch.setattr(winproc, "windows_processes", refused, raising=False)
    with pytest.raises(OSError):
        codex_app.app_servers(Path("x"))
    assert codex_app.app_open() == (False, False)


def test_the_codex_app_is_told_by_its_package(monkeypatch) -> None:
    from openprogram.models.gateway.agents import winproc
    from openprogram.models.gateway.codex import app as codex_app
    store = "C:\\Program Files\\WindowsApps\\" + codex_app.WINDOWS_PACKAGE.split("_")[0]
    monkeypatch.setattr(winproc, "listed", lambda *exes: [
        running.WinProc(7, 1, store + "_26.1.0.0_x64__2p2nqsd0c76g0\\app\\ChatGPT.exe"),
        running.WinProc(8, 1, "C:\\Apps\\ChatGPT.exe")] if exes == ("ChatGPT.exe",) else [], raising=False)
    assert codex_app._windows_app_pids() == [7]


def test_a_refused_end_says_why_in_the_console_code_page(monkeypatch) -> None:
    from openprogram.host._platform import processes
    from openprogram.models.gateway.agents import winproc
    said = "错误: 没有找到进程"

    def taskkill(argv, **options):
        # text mode leaves None where the strict decode fails
        output = None if options.get("text") else said.encode("cp936")
        return subprocess.CompletedProcess(argv, 128, output, b"" if output else None)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(processes, "_oem_codec", lambda: "cp936")
    monkeypatch.setattr(winproc.subprocess, "run", taskkill)
    with pytest.raises(OSError, match="没有找到进程"):
        winproc.end(4)
