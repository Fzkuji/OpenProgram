"""One host forks the supervisors of a Worker's commands; no command depends
on it once it runs."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import statistics
import subprocess
import sys
import threading
import time

import pytest

import openprogram.host.processes as processes
from openprogram.host import sandbox
from openprogram.host._platform.processes import process_alive, process_table
from openprogram.host.processes import command_host
from openprogram.host.processes.store import ProcessStore
from openprogram.programs.tools.files.bash import session
from tests.support.waiting import wait_until

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Windows starts each supervisor on its own")

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setattr(processes, "current_owner", lambda: ("conversation", None, None))
    monkeypatch.setattr(processes, "_in_systemd_service", lambda: False)
    monkeypatch.setattr(sandbox, "resolve_policy", lambda *a, **k: None)
    monkeypatch.setattr(command_host, "_current", None)
    store = ProcessStore(tmp_path / "processes.db")
    monkeypatch.setattr(session, "ProcessStore", lambda: ProcessStore(tmp_path / "processes.db"))
    yield store
    for record in store.list():
        if record["status"] in {"starting", "running", "stopping"}:
            processes.control(store, record["id"], "stop")
    if command_host._current is not None:
        command_host._current.close()


def _run(command):
    return session.run(command, cwd=None, run_command=command, tty=False, yield_ms=20_000)


def _parent(pid):
    return next((parent for number, parent, _ in process_table() if number == pid), None)


def _ended(pid):
    return wait_until(lambda: not process_alive(pid), timeout=10)


def test_one_host_starts_every_command(store):
    first, second = (processes.start("sleep 60", store=store) for _ in range(2))
    host = command_host._current.pid
    assert first["supervisor_pid"] != second["supervisor_pid"]
    assert {_parent(record["supervisor_pid"]) for record in (first, second)} == {host}
    for record in (first, second):
        # Its own session, as a supervisor started on its own has it.
        assert os.getsid(record["supervisor_pid"]) == record["supervisor_pid"]
        assert processes.control(store, record["id"], "stop")["status"] == "stopped"
        # Nobody waits for it, and it is no zombie.
        assert _ended(record["supervisor_pid"])
    assert process_alive(host)


def test_a_command_costs_little_and_its_supervisor_loads_nothing(store, tmp_path, monkeypatch):
    """What a supervisor imports or opens before its command is paid for each
    command; the host does it once."""
    log = tmp_path / "log"
    program = tmp_path / "counted_host.py"
    program.write_text(f"""
import json, os, resource, sys
sys.path.insert(0, {str(ROOT)!r})
opened = []
sys.addaudithook(lambda event, args: opened.append(1) if event == "sqlite3.connect" else None)
from openprogram.host.processes import command_host
leave, fork, had = os._exit, os.fork, set()

def counted_fork():
    had.update(sys.modules)
    return fork()

def counted_leave(status):
    used = [resource.getrusage(who) for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]
    with open({str(log)!r}, "a") as stream:
        stream.write(json.dumps({{"cpu": sum(item.ru_utime + item.ru_stime for item in used), "status": status,
                                  "loaded": sorted(set(sys.modules) - had), "opened": len(opened)}}) + "\\n")
    leave(status)

os.fork, os._exit = counted_fork, counted_leave
command_host.main()
""")
    popen = subprocess.Popen

    def start(args, **options):
        if "openprogram.host.processes.command_host" in args:
            args = [args[0], "-S", str(program), *args[-2:]]
        return popen(args, **options)

    monkeypatch.setattr(command_host.subprocess, "Popen", start)
    for _ in range(20):
        assert _run("true").record["exit_code"] == 0
    assert wait_until(lambda: log.read_text().count("\n") == 20, timeout=10)
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert {(row["status"], tuple(row["loaded"]), row["opened"]) for row in rows} == {(0, (), 1)}
    # 9 ms here with the shell; an interpreter of its own took 50 to 100.
    assert statistics.median(row["cpu"] for row in rows) < 0.040


def test_a_command_runs_on_when_its_host_is_killed(store):
    record = processes.start("sleep 60", store=store)
    host = command_host._current.pid
    os.kill(host, signal.SIGKILL)
    command_host._current._process.wait()
    assert _run("echo next").output == "next\n"
    assert command_host._current.pid != host
    assert store.get(record["id"])["status"] == "running" and process_alive(record["pid"])
    assert processes.control(store, record["id"], "stop")["status"] == "stopped"


def test_the_host_ends_with_its_worker_and_the_command_does_not(store):
    program = """
import json, sys
import openprogram.host.processes as processes
from openprogram.host import sandbox
from openprogram.host.processes import command_host
processes.current_owner = lambda: ("conversation", None, None)
processes._in_systemd_service = lambda: False
sandbox.resolve_policy = lambda *a, **k: None
record = processes.start("echo ready; sleep 60", store=processes.ProcessStore(sys.argv[1]))
print(json.dumps({"id": record["id"], "host": command_host._current.pid}), flush=True)
sys.stdin.read()
"""
    worker = subprocess.Popen([sys.executable, "-c", program, str(store.path)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, env={**os.environ, "PYTHONPATH": str(ROOT)})
    try:
        said = json.loads(worker.stdout.readline())
        assert process_alive(said["host"])
    finally:
        worker.kill()
        worker.wait(timeout=10)
        worker.stdin.close()
        worker.stdout.close()
    assert _ended(said["host"])
    record = store.get(said["id"])
    assert record["status"] == "running" and process_alive(record["pid"])
    assert wait_until(lambda: store.output(said["id"]) == "ready\n", timeout=10)
    assert processes.control(store, said["id"], "stop")["status"] == "stopped"


def test_a_host_without_commands_ends_and_the_next_command_starts_another(store, monkeypatch):
    monkeypatch.setattr(command_host, "IDLE_SECONDS", 0.3)
    running = processes.start("sleep 60", store=store)
    host = command_host._current.pid
    assert _ended(host)
    assert command_host._current._timer is None, "nothing wakes the Worker any more"
    assert _run("echo next").output == "next\n"
    assert store.get(running["id"])["status"] == "running"


def test_a_command_starts_without_a_host(store, monkeypatch):
    def refused(self):
        raise BlockingIOError("no more processes")

    monkeypatch.setattr(command_host.CommandHost, "_start", refused)
    assert _run("echo alone").output == "alone\n"


def test_a_refused_fork_starts_the_supervisor_on_its_own(store, monkeypatch):
    monkeypatch.setattr(command_host.CommandHost, "fork_supervisor",
                        lambda self, _id, _launch, ready: os.write(ready, command_host.FORK_FAILED))
    assert _run("echo alone").output == "alone\n"


def test_a_host_that_hangs_holds_up_no_command_for_good(store, monkeypatch):
    monkeypatch.setattr(command_host, "ANSWER_SECONDS", 0.5)
    monkeypatch.setattr(command_host, "END_SECONDS", 0.2)
    _run("true")
    host = command_host._current.pid
    os.kill(host, signal.SIGSTOP)
    # More than the socket holds, so that the send waits for the host.
    monkeypatch.setenv("LONG", "x" * 200_000)
    assert _run("echo next").output == "next\n"
    assert _ended(host) and command_host._current.pid != host


def test_a_supervisor_that_ends_before_its_command_runs_leaves_it_unknown(store, monkeypatch):
    """It may have started the command, so it is not started again."""
    monkeypatch.setattr(command_host.CommandHost, "fork_supervisor", lambda self, _id, _launch, _ready: None)
    assert processes.start("true", store=store)["status"] == "unknown"


def test_commands_started_at_once_keep_their_own_launch_data(store, monkeypatch):
    # Longer than a socket takes at once.
    monkeypatch.setenv("LONG", "x" * 200_000)
    replies = {}

    def run(number):
        replies[number] = _run(f"echo {number} ${{#LONG}}").output

    threads = [threading.Thread(target=run, args=(number,)) for number in range(24)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert replies == {number: f"{number} 200000\n" for number in range(24)}


def test_a_changed_variable_reaches_the_next_command(store, monkeypatch):
    _run("true")
    monkeypatch.setenv("SET_LATER", "yes")
    assert _run("echo $SET_LATER").output == "yes\n"


def test_a_command_that_ends_during_the_check_is_not_reported(store):
    """The doctor reads the processes first and the records after them."""
    from openprogram.host.processes.unlisted import unlisted_commands

    line = f"/usr/bin/python -S -m openprogram.host.processes.command_host {store.path} 7"
    record = store.create(session_id="conversation", execution_id=None, tool_call_id=None,
                          command="true", cwd="/", backend_id="local")
    host, supervisor, shell = 2**22 + 1, 2**22 + 2, 2**22 + 3  # above any PID here
    table = [(host, 1, line), (supervisor, host, line), (shell, supervisor, "/bin/sh -c true")]
    store.update(record["id"], status="exited", ended_at=time.time(), supervisor_pid=supervisor)
    assert unlisted_commands(store, table) == []
    # Without the record it is one, and its host is not.
    store.update(record["id"], ended_at=1.0)
    assert [item.supervisor_pid for item in unlisted_commands(store, table)] == [supervisor]
    # A supervisor that ended and was not reaped yet makes its host look like one.
    assert unlisted_commands(store, [(host, 1, line), (supervisor, host, "(Python)")]) == []


def test_which_commands_the_host_starts(monkeypatch):
    monkeypatch.delenv("OPENPROGRAM_POSTGRES_DSN", raising=False)
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    monkeypatch.setattr(processes, "_in_systemd_service", lambda: False)
    assert processes._forks_supervisors("")
    assert not processes._forks_supervisors("another machine")
    with monkeypatch.context() as patch:
        # Each command has a scope of its own there.
        patch.setattr(processes, "_in_systemd_service", lambda: True)
        assert not processes._forks_supervisors("")
    monkeypatch.setattr(processes, "uses_postgres", lambda: True)
    assert not processes._forks_supervisors("")
