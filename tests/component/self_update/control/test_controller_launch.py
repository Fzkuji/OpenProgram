"""Handing the controller to each platform's service manager."""
from __future__ import annotations

import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from openprogram.operations.self_update import SelfUpdateStore, UpdateRequest
from openprogram.operations.self_update.delivery import controller, launcher, launcher_linux, launcher_windows
from openprogram.operations.worker import subsystems


def _store(tmp_path: Path, **overrides) -> SelfUpdateStore:
    store = SelfUpdateStore(tmp_path / "self-updates")
    store.create(UpdateRequest(
        update_id="su_launch", session_id="s", origin_turn_id="t", origin_assistant_id="t_reply", agent_id="main",
        repo=str(tmp_path / "r"), worktree_id="wt", base_sha="1" * 40, candidate_sha="2" * 40, changed_paths=("a.py",),
        pre_update_evidence=("git-status:clean",), goal="g", assertions=("a",), task="t", kind="change", **overrides,
    ))
    return store


def test_the_controller_runs_from_the_old_versions_venv(tmp_path: Path) -> None:
    argv = controller.command(_store(tmp_path, controller_version="old-one"), "su_launch")

    assert Path(argv[0]).parts[-5:-2] == ("versions", "old-one", "venv") or "old-one" in argv[0]
    assert argv[1:] == ["-I", "-B", "-m", controller.MODULE, "su_launch"]


def test_an_update_without_a_controller_version_is_refused(tmp_path: Path) -> None:
    with pytest.raises(controller.ControllerLaunchError):
        controller.command(_store(tmp_path), "su_launch")


def test_the_environment_carries_no_secrets(monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-passed")
    monkeypatch.setenv("OPENPROGRAM_PROFILE", "dev")

    env = controller.environment()

    assert "ANTHROPIC_API_KEY" not in env and env["OPENPROGRAM_PROFILE"] == "dev"


def test_the_environment_names_what_starts_a_batch_file_on_windows(monkeypatch) -> None:
    given = {"SYSTEMDRIVE": "C:", "COMSPEC": r"C:\Windows\System32\cmd.exe", "PATHEXT": ".EXE;.CMD"}
    for name, value in given.items():
        monkeypatch.setenv(name, value)

    env = controller.environment()

    assert {name: env.get(name) for name in given} == given


def test_launchd_restarts_only_on_abnormal_exit(tmp_path: Path, monkeypatch) -> None:
    calls: list[tuple] = []

    def launchctl(*args):
        calls.append(args)
        return (1, "") if args[0] == "print" else (0, "")

    monkeypatch.setattr(launcher, "_launchctl", launchctl)
    monkeypatch.setattr(launcher.os, "getuid", lambda: 501, raising=False)
    launcher.submit_controller("ai.test", ["/py", "-m", "x"], {"HOME": "/h"}, tmp_path / "supervisor.log")

    definition = plistlib.loads((tmp_path / "controller.plist").read_bytes())
    assert definition["KeepAlive"] == {"SuccessfulExit": False} and definition["RunAtLoad"] is True
    assert definition["ProgramArguments"] == ["/py", "-m", "x"]
    assert calls[-1][0] == "bootstrap"


def test_a_relaunch_kicks_the_existing_launchd_job(tmp_path: Path, monkeypatch) -> None:
    calls: list[tuple] = []

    def launchctl(*args):
        calls.append(args)
        return 0, ""

    monkeypatch.setattr(launcher, "_launchctl", launchctl)
    monkeypatch.setattr(launcher.os, "getuid", lambda: 501, raising=False)
    launcher.submit_controller("ai.test", ["/py"], {}, tmp_path / "supervisor.log")

    assert calls[-1][0] == "kickstart"


def test_linux_uses_a_transient_user_service(tmp_path: Path, monkeypatch) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(launcher_linux.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(launcher_linux.subprocess, "run",
                        lambda argv, **_: seen.append(argv) or SimpleNamespace(returncode=0, stderr=""))

    launcher_linux.submit_controller("ai.test", ["/py", "-m", "x"], {"HOME": "/h"}, tmp_path / "supervisor.log")

    assert seen[0][:2] == ["/usr/bin/systemd-run", "--user"]
    assert "--property=Restart=on-failure" in seen[0] and "--setenv=HOME=/h" in seen[0]
    assert seen[0][-3:] == ["/py", "-m", "x"]


def test_linux_without_systemd_starts_it_detached(tmp_path: Path, monkeypatch) -> None:
    spawned: list[list[str]] = []
    monkeypatch.setattr(launcher_linux.shutil, "which", lambda name: None)
    monkeypatch.setattr(controller, "spawn_detached", lambda argv, env, log: spawned.append(argv))

    launcher_linux.submit_controller("ai.test", ["/py"], {}, tmp_path / "supervisor.log")

    assert spawned == [["/py"]]


def _windows_submission(tmp_path: Path, monkeypatch, env: dict[str, str], argv=(r"C:\py.exe", "-m", "x")):
    """What a submission writes and asks of ``schtasks``, which does not run."""
    seen: list[list[str]] = []
    monkeypatch.setattr(launcher_windows.subprocess, "run",
                        lambda argv, **_: seen.append(argv) or SimpleNamespace(returncode=0, stdout="", stderr=""))
    launcher_windows.submit_controller("ai.test", list(argv), env, tmp_path / "supervisor.log")
    return (tmp_path / "controller-task.xml").read_text(encoding="utf-16"), tmp_path / "controller-task.cmd", seen


def test_windows_creates_a_task_that_restarts_on_failure(tmp_path: Path, monkeypatch) -> None:
    xml, script, seen = _windows_submission(tmp_path, monkeypatch, {"HOME": "C:\\h"})

    assert [argv[1] for argv in seen] == ["/Create", "/Run"]
    assert "<RestartOnFailure>" in xml
    lines = script.read_text(encoding="utf-8").splitlines()
    assert "for /l %%? in (0,1,10) do (" in lines
    assert any(line.strip().startswith(r"C:\py.exe -m x >> ") for line in lines)


def test_a_windows_relaunch_reaches_a_launcher_that_waits_to_retry(tmp_path: Path, monkeypatch) -> None:
    # Task Scheduler ignores /Run while the waiting instance exists, and still reports success.
    retry_now = tmp_path / "controller-task.retry"
    _xml, script, _seen = _windows_submission(tmp_path, monkeypatch, {})

    assert retry_now.is_file()
    lines = [line.strip() for line in script.read_text(encoding="utf-8").splitlines()]
    assert [line for line in lines if line.startswith("for /l ") and f"if not exist {retry_now} " in line.replace('"', "")]


def test_the_windows_task_has_no_window_and_runs_at_normal_priority(tmp_path: Path, monkeypatch) -> None:
    from xml.etree import ElementTree

    xml, script, _seen = _windows_submission(tmp_path, monkeypatch, {})
    task = ElementTree.fromstring(xml.partition("?>")[2])
    name = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"

    assert task.findtext(f"{name}Settings/{name}Priority") == "4"
    action = task.find(f"{name}Actions/{name}Exec")
    assert action.findtext(f"{name}Command") == r"%SystemRoot%\System32\conhost.exe"
    arguments = action.findtext(f"{name}Arguments")
    assert arguments.startswith("--headless cmd.exe ") and f'"{script} "' in arguments


@pytest.mark.skipif(sys.platform != "win32", reason="runs cmd.exe")
@pytest.mark.parametrize("code_page", ["437", "936"])
def test_the_windows_controller_finds_a_non_ascii_profile(tmp_path: Path, monkeypatch, code_page) -> None:
    home = tmp_path / "\u7528\u6237\u5f20\u4e09"
    home.mkdir()
    program = tmp_path / "controller.py"
    program.write_text("import os, pathlib\n"
                       "pathlib.Path(__file__).with_name('found').write_text(\n"
                       "    str(os.path.isdir(os.environ['USERPROFILE'])) + os.environ['PATH'])\n", encoding="utf-8")
    with monkeypatch.context() as patched:
        _xml, script, _seen = _windows_submission(
            home, patched, {"USERPROFILE": str(home), "PATH": r'C:\one;"C:\two three";%SystemRoot%\four'},
            [sys.executable, "-I", str(program)])

    # The console code page is the caller's, as it is the system's for a task.
    caller = tmp_path / "caller.cmd"
    caller.write_text(f'@chcp {code_page} >nul\r\n@call "%TASK_SCRIPT%"\r\n', encoding="ascii")
    subprocess.run(["cmd.exe", "/d", "/c", str(caller)], env={**os.environ, "TASK_SCRIPT": str(script)},
                   stdin=subprocess.DEVNULL, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)

    assert (tmp_path / "found").read_text() == r"TrueC:\one;C:\two three;%SystemRoot%\four"


def test_windows_controller_launch_falls_back_to_spawn_detached_when_schtasks_refuses(
    tmp_path: Path, monkeypatch,
) -> None:
    store = _store(tmp_path, controller_version="old-one")
    seen: list[tuple] = []

    monkeypatch.setattr(controller.sys, "platform", "win32")
    monkeypatch.setattr(
        controller,
        "_adapter",
        lambda: SimpleNamespace(
            submit_controller=lambda *_a, **_kw: (_ for _ in ()).throw(controller.ControllerLaunchError("拒绝访问")),
        ),
    )
    monkeypatch.setattr(controller, "spawn_detached", lambda argv, env, log: seen.append((argv, env, log)))

    controller.launch_controller("su_launch", store=store)

    assert len(seen) == 1
    assert "su_launch" in seen[0][0]
    assert seen[0][2] == store.root / "su_launch" / "supervisor.log"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows opens a window for a console program without a console")
def test_a_controller_without_task_scheduler_has_a_console_its_children_share(tmp_path: Path, monkeypatch) -> None:
    start = subprocess.Popen

    def popen(*args, **kwargs):
        # Checked before anything starts: with DETACHED_PROCESS a window would open here.
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
        assert not kwargs["creationflags"] & subprocess.DETACHED_PROCESS
        return start(*args, **kwargs)

    monkeypatch.setattr(controller.subprocess, "Popen", popen)
    report = (
        "import ctypes, subprocess, sys\n"
        "kernel, user = ctypes.windll.kernel32, ctypes.windll.user32\n"
        "console = kernel.GetConsoleCP() != 0\n"
        "print(sys.argv[1], console, bool(user.IsWindowVisible(kernel.GetConsoleWindow())), flush=True)\n"
        "if sys.argv[1] == 'controller' and console:\n"
        "    sys.exit(subprocess.call([sys.executable, '-I', sys.argv[0], 'child']))\n"
    )
    script, log = tmp_path / "report.py", tmp_path / "supervisor.log"
    script.write_text(report)

    controller.spawn_detached([sys.executable, "-I", str(script), "controller"], dict(os.environ), log)

    _until(lambda: "child" in log.read_text() or "controller False" in log.read_text())
    assert log.read_text().split() == ["controller", "True", "False", "child", "True", "False"]


def _until(done) -> None:
    deadline = time.monotonic() + 60
    while not done() and time.monotonic() < deadline:
        time.sleep(0.05)


def test_a_detached_controller_outlives_the_whole_tree_of_the_worker(tmp_path: Path) -> None:
    """A switch ends a worker that does not stop, with every process below it."""
    from openprogram.host._platform.process_ownership import process_tree_popen_kwargs
    from openprogram.host._platform.processes import kill_process_tree

    log, script = tmp_path / "supervisor.log", tmp_path / "part.py"
    script.write_text(
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "if sys.argv[1] == 'worker':\n"
        "    from openprogram.operations.self_update.delivery.controller import spawn_detached\n"
        "    spawn_detached([sys.executable, __file__, 'controller', str(os.getpid())], dict(os.environ),\n"
        "                   Path(__file__).with_name('supervisor.log'))\n"
        "    time.sleep(120)\n"
        "else:\n"
        "    from openprogram.host._platform.processes import kill_process_tree\n"
        "    print('kills', kill_process_tree(int(sys.argv[2])), flush=True)\n"
        "    print('goes on', flush=True)\n", encoding="utf-8")
    root = str(Path(__file__).resolve().parents[4])
    worker = subprocess.Popen([sys.executable, str(script), "worker"], stdin=subprocess.DEVNULL,
                              env={**os.environ, "PYTHONPATH": root}, **process_tree_popen_kwargs())
    try:
        worker.wait(timeout=90)
        _until(lambda: "goes on" in log.read_text())
    finally:
        kill_process_tree(worker.pid)

    assert log.read_text().split("\n")[:2] == ["kills True", "goes on"]


@pytest.mark.skipif(sys.platform != "win32", reason="another process starts the controller on Windows only")
def test_a_controller_that_cannot_start_is_reported(tmp_path: Path) -> None:
    with pytest.raises(controller.ControllerLaunchError):
        controller.spawn_detached([str(tmp_path / "missing.exe")], dict(os.environ), tmp_path / "supervisor.log")


def test_subsystems_report_what_started() -> None:
    subsystems.clear()
    subsystems.record("scheduler", subsystems.RUNNING)
    subsystems.record("channel:wechat", subsystems.FAILED, "no token")

    assert subsystems.snapshot() == {
        "scheduler": {"status": "running"}, "channel:wechat": {"status": "failed", "error": "no token"},
    }
    subsystems.clear()


def test_a_subsystem_that_stopped_is_a_regression() -> None:
    from openprogram.operations.self_update.control.switch import Failed, LiveHost

    reference = {"subsystems": {"scheduler": {"status": "running"}, "channel:x": {"status": "failed"}}}
    LiveHost.compare_subsystems(reference, {"scheduler": {"status": "running"}})
    # Channel subsystems connect to external networks asynchronously and do not count as regressions.
    LiveHost.compare_subsystems(
        {"subsystems": {"scheduler": {"status": "running"}, "channel:wechat": {"status": "running"}}},
        {"scheduler": {"status": "running"}, "channel:wechat": {"status": "failed"}},
    )
    with pytest.raises(Failed):
        LiveHost.compare_subsystems(reference, {"scheduler": {"status": "failed"}})
