"""A program that keeps running on a machine: its three streams, its files, its end, and one left behind.

The machine is a stand-in for ``ssh`` or ``wsl.exe`` over this computer's POSIX shell, and the program is a
shell script, so the script that starts it and the one that ends it are the real ones.
"""
from __future__ import annotations

import subprocess
import time

import pytest

from openprogram.host.backend import ssh, wsl
from openprogram.host.backend.program import MARK, NO_FOLDER, Program
from tests.component.host.machine_stand_in import DISTRO, KINDS, client, shell_folder

pytestmark = pytest.mark.skipif(shell_folder() is None, reason="needs a POSIX shell")

#: Prints its environment and arguments, then every line it reads, with a command of its own running beside it.
TALKS = """#!/bin/sh
echo "mark=$%s here=$HERE cwd=$(pwd -P) args=$1|$2"
sleep 300 </dev/null >/dev/null 2>&1 &
echo "child=$!"
echo "to stderr" >&2
while IFS= read -r line; do printf 'read:%%s\\n' "$line"; done
echo ended
""" % MARK


@pytest.fixture(params=KINDS)
def machine(request, tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "my app").mkdir(parents=True)
    (home / ".profile").write_text("printf 'no line end'\n", encoding="utf-8")
    monkeypatch.setattr({"wsl": wsl, "ssh": ssh}[request.param], "client", lambda: client(request.param, home))
    monkeypatch.setattr(wsl, "distributions", lambda: [DISTRO])
    backend = wsl.WslBackend(DISTRO) if request.param == "wsl" else ssh.SshBackend("me@devbox")
    script = home / "talks"
    script.write_bytes(TALKS.encode())
    script.chmod(0o755)
    code, out, _err = backend.run_bytes("cd && pwd -P")
    assert code == 0
    backend.home = out.decode().strip()
    return backend


def _alive(machine, pid: str) -> bool:
    return machine.run_bytes(f"kill -0 {pid}")[0] == 0


def _gone(machine, pid: str) -> bool:
    for _ in range(50):
        if not _alive(machine, pid):
            return True
        time.sleep(0.1)
    return False


def _start(machine, **values):
    program = Program(machine, [f"{machine.home}/talks", "a 'b' \"c\" $HOME", "第二"], f"{machine.home}/my app",
                      env={"HERE": "x y\nz"}, chat=values.pop("chat", "c1"), **values)
    process = program.popen()
    assert process.stdout.readline() == b"no line end\n"
    return program, process


def test_its_streams_arguments_and_files(machine):
    kept = f"{machine.home}/.cache/some folder/settings.json"
    program, process = _start(machine, files={kept: '{"key": "it\'s"}\n'})
    first = process.stdout.readline().decode()
    assert first == f"mark={program.mark} here=x y\n"
    assert process.stdout.readline().decode() == f"z cwd={machine.home}/my app args=a 'b' \"c\" $HOME|第二\n"
    child = process.stdout.readline().decode().strip().removeprefix("child=")
    process.stdin.write('{"text": "$HOME 世界"}\r\nlast\n'.encode())
    process.stdin.flush()
    assert process.stdout.readline() == 'read:{"text": "$HOME 世界"}\r\n'.encode()
    assert machine.run_bytes(f"cat '{kept}'")[1] == b'{"key": "it\'s"}\n'
    # The end of its input ends the program; what it started is ended by ``end``.
    process.stdin.close()
    assert process.stdout.read() == b"read:last\nended\n" and process.stderr.read() == b"to stderr\n"
    assert process.wait(20) == 0
    assert _alive(machine, child)
    program.end()
    assert _gone(machine, child)


def test_the_next_program_of_a_conversation_ends_the_one_left_behind(machine):
    def child(process) -> str:
        process.stdout.readline(), process.stdout.readline()
        return process.stdout.readline().decode().strip().removeprefix("child=")

    left, other, beside = _start(machine), _start(machine, chat="c12"), _start(machine)
    children = [child(process) for _program, process in (left, other, beside)]
    assert all(_alive(machine, pid) for pid in children)  # one beside it is not one left behind
    # The Worker and its clients are gone, the commands on the machine are not.
    for _program, process in (left, beside):
        process.stdin.close()
        process.wait(20)
    program, process = _start(machine)
    assert _gone(machine, children[0]) and _gone(machine, children[2])
    assert _alive(machine, children[1])  # another conversation's
    for started, client in ((program, process), other):
        started.end()
        client.stdin.close()
        client.wait(20)
    assert _gone(machine, children[1])


def test_a_stop_ends_a_command_on_its_machine(machine, tmp_path):
    """The end of ``ssh`` or ``wsl.exe`` leaves the command running there; the launch beside it ends it."""
    (tmp_path / "home" / ".profile").write_text("", encoding="utf-8")

    def started(command: str):
        run, end = machine.marked(command)
        process = machine.spawn(run, cwd=f"{machine.home}/my app")
        return process, end, process.stdout.readline().strip()

    long = "x" * 9000
    process, end, said = started(f": {long}\nsleep 300 </dev/null >/dev/null 2>&1 & echo \"$! $(pwd -P)\"; wait")
    child, folder = said.split(" ", 1)
    other, _end, other_said = started("sleep 300 </dev/null >/dev/null 2>&1 & echo $!; wait")
    assert folder == f"{machine.home}/my app" and _alive(machine, child)
    script = end.pop("_stdin", "")
    assert subprocess.run(**end, input=script.encode(), timeout=60).returncode == 0
    assert _gone(machine, child) and process.wait(30) is not None
    assert _alive(machine, other_said), "another command's processes stay"
    machine.run_bytes(f"kill {other_said}")
    other.wait(30)


def test_a_stopped_command_is_ended_there_by_its_supervisor(machine, monkeypatch, tmp_path):
    import json

    from openprogram.host import machines, processes

    monkeypatch.setattr(machines, "get_active_backend", lambda: machine)
    monkeypatch.setattr(processes, "current_owner", lambda: ("conversation", None, None))
    store = processes.ProcessStore(tmp_path / "processes.db")
    record = processes.start("sleep 300", store=store)
    assert record["command"] == "sleep 300", "the mark is not part of what is shown"
    assert processes.control(store, record["id"], "stop")["status"] == "stopped"

    def ended() -> bool:
        calls = [json.loads(line)["args"] for line in (tmp_path / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
        return any("op_end commands c" in args[-1] for args in calls)

    deadline = time.monotonic() + 30
    while not ended() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert ended()


@pytest.mark.parametrize("answers", [True, False])
def test_code_that_runs_into_its_limit_is_ended_there(machine, monkeypatch, tmp_path, answers):
    from openprogram.host import machines
    from openprogram.host.processes import supervisor
    from openprogram.programs.tools.code import execute_code

    (tmp_path / "home" / ".profile").write_text("", encoding="utf-8")
    python = tmp_path / "home" / "python3"
    python.write_bytes(b"#!/bin/sh\ncat >/dev/null\necho $$ > \"$HOME/pid\"\necho started\nexec sleep 300\n")
    python.chmod(0o755)
    monkeypatch.setattr(machines, "get_active_backend", lambda: machine)
    end = supervisor.end_on_machine
    monkeypatch.setattr(supervisor, "end_on_machine", lambda launch: end(launch) and answers)
    result = execute_code.execute("print(1)", timeout=5, python=f"{machine.home}/python3")
    assert result.is_error and "timed out" in result.text
    assert ("may still be running" in result.text) is not answers
    pid = machine.run_bytes("cat \"$HOME/pid\"")[1].decode().strip()
    assert pid and _gone(machine, pid)


def test_an_empty_trash_there_is_listed(machine):
    from openprogram.host.sandbox import remote_delete
    assert remote_delete.list_on_machine(machine, where="machine box") == []


def test_a_folder_that_is_not_there(machine):
    program = Program(machine, [f"{machine.home}/talks"], f"{machine.home}/it's gone", chat="c1")
    process = program.popen(creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    _out, err = process.communicate(timeout=30)
    assert process.returncode == NO_FOLDER and b"it's gone is not there." in err
