"""The batch file and the windowless console a Windows scheduled task runs."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from openprogram.host._platform import scheduled_task

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="runs cmd.exe")


def test_every_special_character_stays_inside_quotes() -> None:
    lines = scheduled_task.batch_file(
        [r"C:\Users\a&b\python.exe", "-m", "openprogram"], r"C:\Users\a&b\worker.log",
        environment={"STATE": r"D:\State & Data\100%"}, directory=r"C:\Users\a&b", retries=3,
    ).split("\r\n")

    assert r'set "STATE=D:\State & Data\100%%"' in lines
    assert r'cd /d "C:\Users\a&b"' in lines
    assert r'  "C:\Users\a&b\python.exe" -m openprogram >> "C:\Users\a&b\worker.log" 2>&1 && exit /b 0' in lines


@pytest.mark.parametrize("value", ['a"b', "a\nb"])
def test_a_value_cmd_cannot_hold_is_refused(value) -> None:
    with pytest.raises(ValueError, match="NAME"):
        scheduled_task.batch_file(["x"], "log", environment={"NAME": value}, retries=0)


def test_a_file_with_non_ascii_text_switches_cmd_to_utf8_first() -> None:
    def first_lines(value):
        return scheduled_task.batch_file(["x"], "log", environment={"NAME": value}, retries=0).split("\r\n")[:2]

    assert first_lines("\u5f20\u4e09") == ["@echo off", "chcp 65001 >nul"]
    assert "chcp 65001 >nul" not in first_lines("plain")


def _run(script: Path, **options) -> subprocess.CompletedProcess:
    return subprocess.run(
        f'cmd.exe {scheduled_task.console_arguments(script).split("cmd.exe ", 1)[1]}',
        stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
        creationflags=subprocess.CREATE_NO_WINDOW, **options,
    )


def _console_host(script: Path) -> None:
    # As Task Scheduler starts it: no console to inherit, no redirected handles.
    subprocess.Popen(
        f"{os.path.expandvars(scheduled_task.CONSOLE_HOST)} {scheduled_task.console_arguments(script)}",
        creationflags=subprocess.DETACHED_PROCESS,
    ).wait(60)


@windows_only
@pytest.mark.parametrize("code_page", ["437", "936"])
def test_the_command_receives_a_non_ascii_path_in_any_console_code_page(tmp_path, code_page) -> None:
    home = tmp_path / "\u7528\u6237 \u5f20\u4e09"
    home.mkdir()
    program = home / "show.py"
    program.write_text(
        "import os, pathlib, sys\n"
        "home = pathlib.Path(os.environ['TASK_HOME'])\n"
        "(home / 'seen').write_text(f\"{home.is_dir()} {pathlib.Path.cwd() == home} {os.environ['PERCENT']}\")\n",
        encoding="utf-8")
    script = home / "task.cmd"
    script.write_text(scheduled_task.batch_file(
        [sys.executable, "-I", str(program)], home / "log.txt",
        environment={"TASK_HOME": str(home), "PERCENT": "100%PATH%"}, directory=home, retries=0,
    ), encoding="utf-8", newline="")

    # The console is this shell's: the batch file starts in the code page set here.
    caller = tmp_path / "caller.cmd"
    caller.write_text(f"@chcp {code_page} >nul\r\n@call \"%TASK_SCRIPT%\"\r\n", encoding="ascii")
    assert _run(caller, env={**os.environ, "TASK_SCRIPT": str(script)}).returncode == 0
    assert (home / "seen").read_text() == "True True 100%PATH%"


@windows_only
def test_a_failed_run_is_repeated_and_a_large_log_moves_away_before_each_run(tmp_path) -> None:
    program = tmp_path / "count.py"
    script = tmp_path / "task.cmd"
    log = tmp_path / "out & log.txt"
    log.write_text("from before the task\n")
    program.write_text(
        "import os, pathlib, sys\n"
        "counter = pathlib.Path(sys.argv[1])\n"
        "run = int(counter.read_text()) if counter.exists() else 0\n"
        "counter.write_text(str(run + 1))\n"
        "print('run', run, 'x' * 40, flush=True)\n"
        # An update may write the file again while cmd is still running it.
        "pathlib.Path(sys.argv[2]).write_text('@exit /b 99\\n' * 40)\n"
        # An access violation and an ordinary error are both failures.
        "os._exit([0xC0000005 - 2**32, 1, 0][run])\n")
    script.write_text(scheduled_task.batch_file(
        [sys.executable, "-I", str(program), str(tmp_path / "count"), str(script)], log,
        environment={}, retries=5, retry_seconds=0, log_limit_bytes=16, log_generations=2,
    ), encoding="utf-8", newline="")

    assert _run(script).returncode == 0
    assert (tmp_path / "count").read_text() == "3"
    assert log.read_text().startswith("run 2 ")
    assert Path(f"{log}.1").read_text().startswith("run 1 ")
    assert Path(f"{log}.2").read_text().startswith("run 0 ")
    assert not Path(f"{log}.3").exists() and not Path(f"{log}.0").exists()


@windows_only
@pytest.mark.parametrize("folder", ["100%Apple", "50%Files", "%~f0 %0"])
def test_a_percent_sign_in_a_path_stays_as_it_is(tmp_path, folder) -> None:
    home = tmp_path / folder
    home.mkdir()
    program = home / "count.py"
    program.write_text(
        "import pathlib, sys\n"
        "counter = pathlib.Path(sys.argv[1])\n"
        "run = int(counter.read_text()) if counter.exists() else 0\n"
        "counter.write_text(str(run + 1))\n"
        "print('run', run, 'x' * 40)\n"
        "sys.exit(run == 0)\n")
    script = home / "task.cmd"
    log = home / "worker.log"
    script.write_text(scheduled_task.batch_file(
        [sys.executable, "-I", str(program), str(home / "count")], log, environment={}, directory=home,
        retries=1, retry_seconds=0, retry_now=home / "again", log_limit_bytes=16, log_generations=1,
    ), encoding="utf-8", newline="")

    assert _run(script).returncode == 0
    assert (home / "count").read_text() == "2"
    assert log.read_text().startswith("run 1 ")
    assert Path(f"{log}.1").read_text().startswith("run 0 ")


@windows_only
def test_a_waiting_launcher_tries_again_at_once_when_it_is_asked(tmp_path) -> None:
    program = tmp_path / "count.py"
    counter = tmp_path / "count"
    again = tmp_path / "again"
    program.write_text(
        "import pathlib, sys\n"
        "counter = pathlib.Path(sys.argv[1])\n"
        "run = int(counter.read_text()) if counter.exists() else 0\n"
        "counter.write_text(str(run + 1))\n"
        "sys.exit(run == 0)\n")
    script = tmp_path / "task.cmd"
    script.write_text(scheduled_task.batch_file(
        [sys.executable, "-I", str(program), str(counter)], tmp_path / "log.txt",
        environment={}, retries=1, retry_seconds=600, retry_now=again,
    ), encoding="utf-8", newline="")
    again.touch()  # Left by an earlier request: the first run takes it away.

    launcher = subprocess.Popen(["cmd.exe", "/d", "/c", str(script)], stdin=subprocess.DEVNULL,
                                creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        deadline = time.monotonic() + 30
        while not (counter.exists() and counter.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        with pytest.raises(subprocess.TimeoutExpired):
            launcher.wait(3)
        assert counter.read_text() == "1" and not again.exists()

        again.touch()
        assert launcher.wait(30) == 0
    finally:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(launcher.pid)], capture_output=True)
    assert counter.read_text() == "2" and not again.exists()


@windows_only
def test_the_retries_end(tmp_path) -> None:
    script = tmp_path / "task.cmd"
    log = tmp_path / "log.txt"
    script.write_text(scheduled_task.batch_file(
        [sys.executable, "-I", "-c", "print('again'); raise SystemExit(5)"], log,
        environment={}, retries=1, retry_seconds=0,
    ), encoding="utf-8", newline="")

    assert _run(script).returncode == 1
    assert log.read_text().split() == ["again", "again"]


@windows_only
@pytest.mark.parametrize("folder", ["plain", "a b", "a (1)", "a&b", "a(1),x;y=z", "a^b", "a^b c", "a'!b",
                                    "\u7528\u6237 \u5f20\u4e09"])
def test_the_console_host_runs_a_batch_file_in_any_folder(tmp_path, folder) -> None:
    script = tmp_path / folder / "task.cmd"
    script.parent.mkdir()
    program = tmp_path / "write.py"
    program.write_text("import pathlib, sys; pathlib.Path(sys.argv[1], 'ran').write_text('yes')\n")
    script.write_text(scheduled_task.batch_file(
        [sys.executable, "-I", str(program), str(script.parent)], script.parent / "log.txt",
        environment={}, retries=0,
    ), encoding="utf-8", newline="")

    _console_host(script)

    assert (script.parent / "ran").read_text() == "yes"


@windows_only
def test_the_task_has_a_console_without_a_window(tmp_path) -> None:
    program = tmp_path / "console.py"
    program.write_text(
        "import ctypes\n"
        "kernel32 = ctypes.windll.kernel32\n"
        "kernel32.GetConsoleWindow.restype = ctypes.c_void_p\n"
        "window = kernel32.GetConsoleWindow()\n"
        "visible = bool(window) and bool(ctypes.windll.user32.IsWindowVisible(ctypes.c_void_p(window)))\n"
        "print('console', kernel32.GetConsoleCP() != 0, 'visible window', visible)\n")
    script = tmp_path / "task.cmd"
    log = tmp_path / "log.txt"
    script.write_text(scheduled_task.batch_file(
        [sys.executable, "-I", str(program)], log, environment={}, retries=0,
    ), encoding="utf-8", newline="")

    _console_host(script)

    assert log.read_text().strip() == "console True visible window False"
