"""A desktop app that writes its settings back while it runs is seen running
on Windows too, by its executable, and a change it would undo is refused."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from openprogram.models.gateway.agents import liveagent, newmax, openmausbot, openpencil, running


@pytest.mark.parametrize("exe,asked", [
    ("LiveAgent.exe", liveagent.is_running), ("k-brain.exe", liveagent.is_running), ("NewMax.exe", newmax._running),
    ("openpencil-desktop.exe", openpencil.running), ("OpenMausBot.exe", openmausbot.running),
])
def test_an_app_is_running_while_its_executable_is(monkeypatch, exe, asked) -> None:
    here: list[str] = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(running, "win_procs", lambda name: [
        running.WinProc(40 + i, 1, "C:\\Apps\\" + image) for i, image in enumerate(here) if image.lower() == name.lower()])
    assert not asked()
    here.append("notepad.exe")
    assert not asked()
    here.append(exe)
    assert asked()
    if asked is liveagent.is_running:
        # what LiveAgent had is told by its processes
        assert liveagent.pids() == "41"


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 process list")
def test_win_pids_lists_this_process() -> None:
    import ctypes
    image = ctypes.create_unicode_buffer(32768)
    ctypes.windll.kernel32.GetModuleFileNameW(None, image, len(image))
    assert os.getpid() in running.win_pids(Path(image.value).name.upper())
    assert running.win_pids("no-such-program-here.exe") == []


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
def test_agy_and_codex_processes_keep_a_non_ascii_command_line(named_child, monkeypatch) -> None:
    from openprogram.models.gateway.agents import agy_pick, winproc
    from openprogram.models.gateway.codex import app as codex_app
    asked: list[str] = []

    def only_the_child(*names):
        asked.extend(names)
        return [(named_child.pid, os.getpid(), names[0])]

    monkeypatch.setattr(winproc, "windows_processes", only_the_child, raising=False)
    [proc] = agy_pick.family()
    assert (proc.pid, proc.ppid) == (named_child.pid, os.getpid()) and "René 张三" in proc.args
    [(pid, args)] = codex_app.processes()
    assert pid == named_child.pid and "René 张三" in args
    assert asked == ["agy.exe", "Antigravity.exe", "codex.exe"]


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 process list")
def test_the_processes_under_a_codex_server_are_found(named_child) -> None:
    from openprogram.models.gateway.codex import app as codex_app
    assert named_child.pid in codex_app._windows_children(os.getpid())
    assert os.getpid() not in codex_app._windows_children(named_child.pid)


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 process list")
def test_a_list_that_fails_is_not_a_list_with_nothing_running(monkeypatch) -> None:
    from openprogram.models.gateway.agents import agy_pick, winproc
    from openprogram.models.gateway.codex import app as codex_app

    def refused(*_names):
        raise OSError("no list")

    monkeypatch.setattr(winproc, "windows_processes", refused, raising=False)
    with pytest.raises(agy_pick.Unlisted):
        agy_pick.quit_first()
    with pytest.raises(OSError):
        codex_app.app_servers(Path("x"))
    assert codex_app.app_open() == (False, False)
    assert running.win_pids("codex.exe") == []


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
