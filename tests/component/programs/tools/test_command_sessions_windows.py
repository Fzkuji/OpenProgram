"""Commands on Windows: no console window, stdin that reads as closed, no
editor without a terminal, and an end that waits for no detached process."""
from __future__ import annotations

import ctypes
import importlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

import pytest

from openprogram.host._platform.command_shell import host_shell
from openprogram.host._platform.processes import process_alive
from tests.component.programs.tools.test_command_sessions import tools  # noqa: F401 - the fixture
# This file and the write-limit tests can run in different Windows jobs.
from tests.component.security.test_windows_write_limit import sandboxed, windows_sandbox_owner  # noqa: F401
from tests.support.waiting import wait_until

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows command sessions")


def test_the_supervisor_has_a_console_without_a_window(monkeypatch, tmp_path):
    import openprogram.host.processes as processes
    from openprogram.host import sandbox

    seen = []

    def popen(*args, **options):
        seen.append(options)
        raise OSError("refused")

    monkeypatch.setattr(processes, "current_owner", lambda: ("conversation", None, None))
    monkeypatch.setattr(sandbox, "resolve_policy", lambda *a, **k: None)
    monkeypatch.setattr(processes.subprocess, "Popen", popen)
    with pytest.raises(processes.SupervisorNotStarted):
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


def test_a_process_that_detached_does_not_keep_the_command_running(tools, tmp_path):  # noqa: F811
    _, call, bash, _, _ = tools
    # The base interpreter: a virtual environment's python.exe starts a second process.
    python = getattr(sys, "_base_executable", sys.executable)
    pid_file = tmp_path / "pid"
    (tmp_path / "start.py").write_text(
        "import pathlib, subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],\n"
        "    creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,\n"
        "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "print('built')\n"
        "sys.exit(3)\n", encoding="utf-8")
    prefix = "& " if host_shell().is_powershell else ""
    started = time.monotonic()
    result, text = call(bash, command=f"{prefix}'{python}' '{tmp_path / 'start.py'}'", yield_time_ms=25_000)
    try:
        assert "Process exited with code 3" in text, text
        assert "1 detached process it started still runs" in text
        assert text.rstrip().endswith("built")
        assert time.monotonic() - started < 20
        assert process_alive(int(pid_file.read_text()))
    finally:
        os.kill(int(pid_file.read_text()), signal.SIGTERM)


def test_a_window_program_that_kept_the_output_open_holds_nothing_up(monkeypatch, tmp_path):
    import openprogram.host.machines as machines
    import openprogram.host.processes as processes
    from types import SimpleNamespace

    windowed = os.path.join(os.path.dirname(getattr(sys, "_base_executable", sys.executable)), "pythonw.exe")
    if not os.path.isfile(windowed):
        pytest.skip("this Python has no pythonw.exe")
    pid_file = tmp_path / "pid"
    script = tmp_path / "window.py"
    script.write_text("import os, pathlib, time\n"
                      f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
                      "time.sleep(60)\n", encoding="utf-8")
    backend = SimpleNamespace(backend_id="local", machine_id="", spawn_spec=lambda command, cwd=None: {
        "args": ["cmd", "/c", "start", "", windowed, str(script)]})
    monkeypatch.setattr(machines, "get_active_backend", lambda: backend)
    monkeypatch.setattr(processes, "current_owner", lambda: ("conversation", None, None))
    store = processes.ProcessStore(tmp_path / "processes.db")
    record = processes.start("anything", store=store)
    try:
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline and (store.get(record["id"])["status"] != "exited"
                                               or process_alive(record["supervisor_pid"])):
            time.sleep(0.1)
        ended = store.get(record["id"])
        assert (ended["status"], ended["exit_code"], ended["detached"]) == ("exited", 0, 1)
        assert not process_alive(record["supervisor_pid"])
        assert process_alive(int(pid_file.read_text()))
    finally:
        os.kill(int(pid_file.read_text()), signal.SIGTERM)


@pytest.mark.skipif(host_shell().kind != "git-bash" if os.name == "nt" else True, reason="Git Bash job")
def test_a_shells_background_job_keeps_the_command_running(tools):  # noqa: F811
    processes = importlib.import_module("openprogram.host.processes")
    _, call, bash, _, store = tools
    _, text = call(bash, command="sleep 30 >/dev/null 2>&1 &", yield_time_ms=4000)
    session_id = re.search(r"Process running with session ID (\w+)", text).group(1)
    assert processes.control(store, session_id, "stop")["status"] == "stopped"


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_git_says_there_is_no_terminal_for_an_editor(tools, tmp_path, monkeypatch):  # noqa: F811
    _, call, bash, _, _ = tools
    for name in ("GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "VISUAL", "EDITOR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for message in ("one", "two"):
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", message], check=True)
    for command in ("commit --allow-empty", "rebase -i HEAD~1"):
        result, text = call(bash, workdir=str(tmp_path), yield_time_ms=20_000,
                            command=f"git -c user.name=t -c user.email=t@example.com {command}")
        assert result.is_error and "Process exited with code" in text, text
        assert "No terminal: an editor cannot open here" in text
    head = subprocess.run([*git, "log", "--format=%s"], check=True, capture_output=True, text=True)
    assert head.stdout.split() == ["two", "one"]


def _running(call, bash, store, tty=False) -> dict:
    _, text = call(bash, tty=tty, command="ping -n 60 127.0.0.1", yield_time_ms=1_000)
    return store.get(re.search(r"Process running with session ID (\w+)", text).group(1))


@pytest.mark.parametrize("tty", [False, True])
def test_a_deleted_record_stops_its_command_and_its_supervisor(tools, tty):  # noqa: F811
    from openprogram.host.processes import channel

    _, call, bash, _, store = tools
    record = _running(call, bash, store, tty)
    with store.connect() as db:
        db.execute("DELETE FROM processes WHERE id=?", (record["id"],))
    channel.poke(record)
    for pid in (record["pid"], record["supervisor_pid"]):
        assert wait_until(lambda pid=pid: not process_alive(pid), timeout=15)


def test_a_record_is_lost_only_with_its_supervisor(tools):  # noqa: F811
    from openprogram.host.processes import channel, record_changes

    _, call, bash, _, store = tools
    record = _running(call, bash, store)
    process_id, supervisor = record["id"], record["supervisor_pid"]
    assert channel.answers(record) is True
    assert channel.answers({**record, "notify_token": "0" * 32}) is False
    # What an earlier version recorded, and then took for the supervisor's end.
    store.update(process_id, supervisor_start=None, supervisor_identity="not a date", status="unknown", lost_at=1.0)
    assert store.prune() == 0 and store.get(process_id)["status"] == "running"
    os.kill(supervisor, signal.SIGTERM)
    assert wait_until(lambda: not process_alive(supervisor), timeout=15)
    assert record_changes.supervisor_gone(store, process_id, supervisor)
    assert store.get(process_id)["status"] == "unknown"
    # Its job ends the command with it.
    assert wait_until(lambda: not process_alive(record["pid"]), timeout=15)


def test_the_records_open_while_an_ended_process_still_maps_their_shared_memory(tmp_path):
    import mmap
    import threading

    from openprogram.host.processes import ProcessStore

    path = tmp_path / "processes.db"
    ProcessStore(path)
    with open(f"{path}-shm", "w+b") as shared:
        shared.write(bytes(32768))
        shared.flush()
        mapped = mmap.mmap(shared.fileno(), 0)
    release = threading.Timer(0.3, mapped.close)
    release.start()
    assert ProcessStore(path).get("none") is None
    release.join()


def test_the_doctor_names_a_command_no_record_lists(tools, monkeypatch):  # noqa: F811
    from types import SimpleNamespace
    from openprogram.operations.diagnostics import checks

    processes = importlib.import_module("openprogram.host.processes")
    _, call, bash, _, store = tools
    _, text = call(bash, command="echo hunter2; ping -n 30 127.0.0.1", yield_time_ms=1500)
    session_id = re.search(r"Process running with session ID (\w+)", text).group(1)
    record = store.get(session_id)
    monkeypatch.setattr(processes, "ProcessStore", lambda: store)
    assert checks._check_background_commands()[0]
    monkeypatch.setattr(processes, "ProcessStore", lambda: SimpleNamespace(path=store.path, get=lambda key: None))
    ok, _, detail = checks._check_background_commands()
    # The supervisor itself, not the virtual environment's python.exe that started it.
    assert not ok and detail.startswith("1 still running"), detail
    end = f"taskkill -F -T -PID {record['supervisor_pid']}"
    assert detail.lower().endswith(f": ping.exe ({end.lower()})"), detail
    # Git Bash rewrites "/F" to a path. No process has this number.
    said = subprocess.run([host_shell().path, "-c", end.replace(str(record["supervisor_pid"]), "4000001")],
                          capture_output=True)
    assert b"4000001" in said.stderr, said.stderr
    assert processes.control(store, session_id, "stop")["status"] == "stopped"


def test_a_script_for_stdin_is_written_and_stdin_closed(monkeypatch, tmp_path):
    """What ``backend.base.long_command`` hands the supervisor."""
    import openprogram.host.machines as machines
    import openprogram.host.processes as processes
    from types import SimpleNamespace

    program = "import sys; data = sys.stdin.buffer.read(); print(len(data), data.count(b'\\r'))"
    script = "line\n" * 60_000
    backend = SimpleNamespace(backend_id="ssh", machine_id="", spawn_spec=lambda command, cwd=None: {
        "args": [sys.executable, "-c", program], "_stdin": script})
    monkeypatch.setattr(machines, "get_active_backend", lambda: backend)
    monkeypatch.setattr(processes, "current_owner", lambda: ("conversation", None, None))
    store = processes.ProcessStore(tmp_path / "processes.db")
    record = processes.start("anything", store=store)
    deadline = time.monotonic() + 20
    while store.get(record["id"])["status"] != "exited" and time.monotonic() < deadline:
        time.sleep(0.1)
    assert store.output(record["id"]).split() == [str(len(script)), "0"]


def test_a_launch_that_fails_says_why(monkeypatch, tmp_path):
    import openprogram.host.machines as machines
    import openprogram.host.processes as processes
    from types import SimpleNamespace

    session = importlib.import_module("openprogram.programs.tools.files.bash.session")
    backend = SimpleNamespace(backend_id="ssh", machine_id="", spawn_spec=lambda command, cwd=None: {
        "args": [sys.executable, "-c", "x" * 40_000]})
    monkeypatch.setattr(machines, "get_active_backend", lambda: backend)
    monkeypatch.setattr(processes, "current_owner", lambda: ("conversation", None, None))
    monkeypatch.setattr(session, "ProcessStore", lambda: processes.ProcessStore(tmp_path / "processes.db"))
    monkeypatch.setattr(session, "scoped_records", lambda store, sid: store.list(sid))
    with pytest.raises(RuntimeError) as failed:
        session.run("anything", cwd=None, run_command="anything", tty=False, yield_ms=250)
    # ERROR_FILENAME_EXCED_RANGE, in the words of the user's language.
    assert ctypes.FormatError(206).strip().rstrip(".") in str(failed.value)


def _python(program: str, tmp_path) -> str:
    script = tmp_path / "program.py"
    script.write_text(program, encoding="utf-8")
    return ("& " if host_shell().is_powershell else "") + f"'{sys.executable}' '{script}'"


def _follow(call, write_stdin, session_id: str, word: str, text: str, chars: str = "") -> str:
    """Write ``chars`` and collect output until ``word`` appears."""
    end = time.monotonic() + 60
    while time.monotonic() < end:
        result, more = call(write_stdin, session_id=session_id, chars=chars, yield_time_ms=1_000)
        assert not result.is_error or "exited" in more, more
        text, chars = text + more, ""
        if word in text:
            return text
    raise AssertionError(text)


def test_a_command_with_a_terminal_can_be_typed_into(tools, tmp_path):  # noqa: F811
    _, call, bash, write_stdin, store = tools
    processes = importlib.import_module("openprogram.host.processes")
    result, text = call(bash, tty=True, yield_time_ms=500, command=_python(
        "import os, sys\nprint('tty', sys.stdin.isatty(), sys.stdout.isatty(), *os.get_terminal_size(), flush=True)\n"
        "a = input('one? ')\nb = input('two? ')\nprint('got', a, b, *os.get_terminal_size())\nraise SystemExit(4)\n",
        tmp_path))
    assert not result.is_error, text
    session_id = re.search(r"Process running with session ID (\w+)", text).group(1)
    text = _follow(call, write_stdin, session_id, "one?", text)
    assert "tty True True 120 30" in text
    processes.resize(store, session_id, 20, 90)
    text = _follow(call, write_stdin, session_id, "two?", text, "x y\n")
    text = _follow(call, write_stdin, session_id, "Process exited with code 4", text, "\u5b57\n")
    assert "got x y \u5b57 90 20" in text


def test_ctrl_c_interrupts_a_command_with_a_terminal(tools, tmp_path):  # noqa: F811
    _, call, bash, write_stdin, _ = tools
    _, text = call(bash, tty=True, yield_time_ms=500, command=_python(
        "import time\ntry:\n    print('ready', flush=True)\n    time.sleep(60)\n"
        "except KeyboardInterrupt:\n    print('interrupted', flush=True)\n", tmp_path))
    session_id = re.search(r"Process running with session ID (\w+)", text).group(1)
    text = _follow(call, write_stdin, session_id, "ready", text)
    _follow(call, write_stdin, session_id, "interrupted", text, "\x03")


def test_stopping_a_command_with_a_terminal_ends_all_it_started(tools, tmp_path):  # noqa: F811
    _, call, bash, write_stdin, store = tools
    processes = importlib.import_module("openprogram.host.processes")
    _, text = call(bash, tty=True, yield_time_ms=500, command=_python(
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], creationflags=8)\n"
        "print('pid', child.pid, flush=True)\ntime.sleep(60)\n", tmp_path))
    session_id = re.search(r"Process running with session ID (\w+)", text).group(1)
    text = _follow(call, write_stdin, session_id, "pid ", text)
    pid = int(re.search(r"pid (\d+)", text)[1])
    assert process_alive(pid)
    record = processes.control(store, session_id, "stop")
    assert record["status"] == "stopped" and not process_alive(pid)


def test_powershell_asks_its_questions_in_a_terminal(tools, monkeypatch):  # noqa: F811
    from openprogram.host._platform import command_shell

    monkeypatch.setattr(command_shell, "host_shell", lambda platform=None: command_shell.windows_powershell())
    _, call, bash, write_stdin, _ = tools
    _, text = call(bash, tty=True, yield_time_ms=500, command="$n = Read-Host 'name'; Write-Output \"hello $n!\"")
    session_id = re.search(r"Process running with session ID (\w+)", text).group(1)
    text = _follow(call, write_stdin, session_id, "name:", text)
    text = _follow(call, write_stdin, session_id, "Process exited with code 0", text, "Ada\n")
    assert "hello Ada!" in text


@pytest.mark.parametrize("shell", ["the sandbox's", "powershell51"])
def test_a_command_in_the_windows_sandbox_has_its_streams_and_what_windows_needs(sandboxed, monkeypatch, tmp_path, shell):  # noqa: F811
    from openprogram.host import sandbox
    from openprogram.host._platform import command_shell
    from openprogram.host._platform.process_ownership import ProcessTreeOwner

    if shell == "powershell51":
        # The sandbox prefers PowerShell 7 where it is installed.
        monkeypatch.setattr(command_shell, "_windows_sandbox_shell", lambda host: command_shell.ShellProfile(
            "powershell51", shutil.which("powershell.exe"), "sandbox", edition="5.1", sandboxed=True, host=host))
    policy = sandbox.SandboxPolicy()
    command = f"""& '{sys.executable}' -c "import socket, sys; socket.socket(); print(sys.stdin.read().upper()); print('no', file=sys.stderr); sys.exit(5)" """
    arguments, variables = sandbox.limit_writes(command, str(tmp_path), policy)
    # Inside a job and with the environment of a sandboxed command, as the command tool starts it.
    tree = ProcessTreeOwner()
    process = tree.popen(arguments, env={**sandbox.child_env(policy), **variables}, cwd=str(tmp_path),
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        output, errors = process.communicate("given", timeout=60)
    finally:
        tree.terminate()
    assert (process.returncode, output.strip()) == (5, "GIVEN") and "no" in errors, errors
