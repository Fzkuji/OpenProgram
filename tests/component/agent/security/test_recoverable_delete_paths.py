"""Recoverable deletion on every path that runs agent commands.

The "SSH host" and the "container" here are shells on this computer with
their own home, so the shims and the trash really run: the prelude, the
POSIX shim under dash, bash, zsh and sh, the Python and Node shims, and
listing and restoring through the backend.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

from openprogram.host._platform.command_shell import msys_path
from openprogram.host.backend.base import RunResult, long_command, run_client
from openprogram.host.backend.docker import DockerBackend
from openprogram.host.backend.local import LocalBackend
from openprogram.host.backend.ssh import SshBackend
from openprogram.host.sandbox import recoverable_delete as rd
from openprogram.host.sandbox import remote_delete

GIT = shutil.which("git")
#: A host reached over SSH has its own Python 3; here it is the one POSIX programs find, which Windows lacks.
POSIX_PYTHON = os.name != "nt"
SHELLS = [shell for shell in ("dash", "bash", "zsh", "sh") if shutil.which(shell)]


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr("openprogram.state.user.config.read_config",
                        lambda: {"sandbox": {"mode": "danger-full-access"}})
    return tmp_path


class _SshHere(SshBackend):
    """An SSH host that is a local shell with its own home."""

    def __init__(self, home: Path, shell: str = "sh") -> None:
        super().__init__("me@devbox")
        self.home, self.shell = home, shell

    def _run(self, command, timeout, cwd):
        proc = run_client(*long_command([self.shell, "-c", self._agent_command(command, cwd)]),
                          timeout=timeout, env={**os.environ, "HOME": str(self.home)})
        return RunResult(proc.returncode, proc.stdout, proc.stderr)


def _tree(root: Path) -> None:
    (root / "d" / "sub").mkdir(parents=True)
    for name in ("a.txt", "b c.txt", "d/sub/f", "t1", "t2"):
        (root / name).write_text(name)
    (root / "empty").mkdir()


DELETIONS = "rm a.txt && rm -rf d 'b c.txt' missing && rmdir empty && find . -name 't*' -delete"
PYTHON_DELETIONS = (
    " && python3 -c \"import os, shutil; open('py', 'w'); os.remove('py'); os.makedirs('pt/x'); shutil.rmtree('pt')\""
)


@pytest.mark.parametrize("shell", SHELLS)
def test_an_ssh_hosts_deletions_go_to_its_own_trash_and_come_back(state, shell):
    home = state / f"home-{shell}"
    work = home / "work"
    _tree(work)
    host = _SshHere(home, shell)

    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        result = host.run(DELETIONS + (PYTHON_DELETIONS if POSIX_PYTHON else ""), timeout=60, cwd=str(work))
    assert result.exit_code == 0, result.stderr
    assert sorted(os.listdir(work)) == []

    records = remote_delete.list_on_machine(host, where="ssh:devbox")
    names = sorted(os.path.basename(record["original_path"]) for record in records)
    assert names == ["a.txt", "b c.txt", "d", "empty", *(["pt", "py"] if POSIX_PYTHON else []), "t1", "t2"]
    assert {record["status"] for record in records} == {"available"}
    assert records[0]["origin"] == {"kind": "turn", "machine": "me@devbox"}

    by_name = {os.path.basename(record["original_path"]): record for record in records}
    assert remote_delete.restore_on_machine(host, by_name["d"]["id"], where="ssh:devbox").endswith("/d")
    assert (work / "d" / "sub" / "f").read_text() == "d/sub/f"
    # Restoring never overwrites: the folder is back, so a second restore is refused.
    with pytest.raises(FileExistsError):
        remote_delete.restore_on_machine(host, by_name["d"]["id"], where="ssh:devbox")
    statuses = {os.path.basename(r["original_path"]): r["status"]
                for r in remote_delete.list_on_machine(host, where="ssh:devbox")}
    assert statuses["d"] == "restored"


#: ``..`` is below the test's own folder in each case.
REFUSED = "mkdir -p x/y; cd x/y; rm -rf . ; echo $?; rm -rf .. ; echo $?; rmdir . ; echo $?; rm -rf '' ; echo $?"


@pytest.mark.parametrize("where", ["here", "ssh"])
def test_the_folder_a_command_runs_in_is_never_deleted(state, where):
    home = state / "home"
    work = home / "work"
    _tree(work)
    host = LocalBackend() if where == "here" else _SshHere(home)
    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        refused = host.run(REFUSED, timeout=60, cwd=str(work))
        assert refused.stdout.split() == ["1", "1", "1", "0"], refused.stderr
        assert (work / "x" / "y").is_dir()
        # the same paths, given to Python
        script = "import shutil\nfor path in ('.', '..'):\n    try: shutil.rmtree(path)\n    except OSError: print('refused')"
        refused = host.run(f"cd x/y; {shlex.quote(sys.executable)} -c {shlex.quote(script)}", timeout=60, cwd=str(work))
        assert refused.stdout.split() == ["refused", "refused"], refused.stderr
        assert (work / "x" / "y").is_dir()
        # find passes over its starting point ".", and says nothing about it
        emptied = host.run("find . -delete", timeout=60, cwd=str(work))
    assert (emptied.exit_code, emptied.stderr) == (0, "")
    assert work.is_dir() and os.listdir(work) == []


def test_an_ssh_host_with_gnu_find_keeps_a_pruned_folder(state, monkeypatch):
    home = state / "home"
    work = home / "work"
    _tree(work)
    system = state / "system"
    system.mkdir()
    (system / "uname").write_text("#!/bin/sh\necho Linux\n")
    (system / "uname").chmod(0o755)
    monkeypatch.setenv("PATH", str(system), prepend=os.pathsep)
    host = _SshHere(home)
    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        done = host.run("find . -path ./d -prune -o -type f -delete", timeout=60, cwd=str(work))
        assert done.exit_code == 1 and "-prune does nothing" in done.stderr
        assert (work / "d" / "sub" / "f").exists() and (work / "a.txt").exists()
        done = host.run("find d -depth -prune -o -type f -delete", timeout=60, cwd=str(work))
        assert done.exit_code == 0, done.stderr


@pytest.mark.skipif(not POSIX_PYTHON, reason="the stand-in for the SSH host has no python3 here")
def test_a_python_program_on_an_ssh_host_removes_an_empty_folder(state):
    home = state / "home"
    work = home / "work"
    _tree(work)
    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        done = _SshHere(home).run("python3 -c \"import os; os.rmdir('empty')\"", timeout=60, cwd=str(work))
    assert done.exit_code == 0, done.stderr
    assert not (work / "empty").exists()


def test_a_python_program_on_a_remote_host_cleans_up_its_temporary_directory(tmp_path):
    # The shell shim is replaced by the system call, so this runs without a POSIX shell too.
    program = (
        "import os, subprocess, sys, tempfile, types\n"
        "def shim(argv, **_options):\n"
        "    sys.modules[os.name].rmdir(argv[-1])\n"
        "    return types.SimpleNamespace(returncode=0, stderr='')\n"
        "subprocess.run = shim\n"
        "tempfile.TemporaryDirectory(dir='.').cleanup()\n"
    )
    env = {name: value for name, value in os.environ.items() if name != "OPENPROGRAM_DELETE_PYTHON"}
    env.update({rd.TRASH_ENV: str(tmp_path / "trash"), rd.SHIMS_ENV: str(tmp_path / "bin"),
                "PYTHONPATH": str(Path(rd.__file__).with_name("shims"))})
    work = tmp_path / "work"
    work.mkdir()
    done = subprocess.run([sys.executable, "-c", program], env=env, cwd=work, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert os.listdir(work) == []


def test_without_agent_work_an_ssh_command_is_left_alone(state):
    home = state / "home"
    (home / "work").mkdir(parents=True)
    (home / "work" / "x").write_text("x")
    host = _SshHere(home)
    assert host.run("rm x", timeout=30, cwd=str(home / "work")).exit_code == 0
    assert not (home / ".openprogram").exists()


@pytest.mark.skipif(GIT is None, reason="git is not installed")
@pytest.mark.parametrize("shell", SHELLS)
def test_git_clean_on_a_remote_host_moves_untracked_files_to_the_trash(state, shell):
    home = state / f"home-{shell}"
    repo = home / "repo"
    repo.mkdir(parents=True)
    host = _SshHere(home, shell)
    assert host.run("git init -q .", timeout=30, cwd=str(repo)).exit_code == 0
    (repo / "u1").write_text("u")
    (repo / "ud").mkdir()
    (repo / "ud" / "f").write_text("f")

    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        cleaned = host.run("git clean -fd && git status --porcelain", timeout=60, cwd=str(repo))
        dry = host.run("touch u2 && git clean -n", timeout=60, cwd=str(repo))
    assert cleaned.exit_code == 0, cleaned.stderr
    assert cleaned.stdout.splitlines() == ["Removing u1", "Removing ud/"]
    assert dry.stdout.strip() == "Would remove u2" and (repo / "u2").exists()
    names = sorted(os.path.basename(r["original_path"]) for r in remote_delete.list_on_machine(host, where="x"))
    assert names == ["u1", "ud"]


@pytest.mark.skipif(os.name == "nt", reason="node of Windows starts no shell script, which a host reached over SSH has as its rm")
@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_node_deletions_on_a_remote_host_go_to_the_trash(state):
    home = state / "home"
    work = home / "work"
    work.mkdir(parents=True)
    host = _SshHere(home)
    script = ("const fs=require('fs'); fs.writeFileSync('n1','1'); fs.rmSync('n1');"
              " fs.mkdirSync('n2/x',{recursive:true}); fs.rmSync('n2',{recursive:true});")
    esm = "import { rmSync, writeFileSync } from 'node:fs'; writeFileSync('n3','1'); rmSync('n3');"
    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        result = host.run(f"node -e {shlex.quote(script)} && node --input-type=module -e {shlex.quote(esm)}",
                          timeout=60, cwd=str(work))
    assert result.exit_code == 0, result.stderr
    names = sorted(os.path.basename(r["original_path"]) for r in remote_delete.list_on_machine(host, where="x"))
    assert names == ["n1", "n2", "n3"]


class _ContainerHere(DockerBackend):
    """A conversation container that is a local shell: the trash folder is
    this computer's, as the real container mounts it. On Windows the shell is
    Git Bash, which finds drive C at ``/c`` where a container has ``/mnt/c``."""

    def _ensure_container(self):
        os.makedirs(self.trash_dir, exist_ok=True)
        return None

    def _exec(self, command, timeout, cwd, *, injected=None):
        # ``injected``: the secrets the container would get as ``-e`` variables.
        env = {**os.environ, **injected} if injected else None
        return run_client(*long_command(["sh", "-c", self._argv(command, cwd)[-1]]), cwd=cwd,
                          timeout=timeout, env=env)


def test_a_containers_trash_lists_here_and_restores_inside_the_container(state, monkeypatch):
    work = state / "work"
    _tree(work)
    monkeypatch.setattr("openprogram.host.backend.docker._container_path", msys_path)
    monkeypatch.setattr(rd, "container_path", msys_path)
    monkeypatch.setattr(remote_delete, "container_path", msys_path)
    container = _ContainerHere("alpine:3", container="openprogram-box-s1", mounts=(str(work),))
    container.machine_id = "box"
    monkeypatch.setattr("openprogram.host.backend.docker._switched_off", lambda machine_id: None)
    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        assert container.run("rm a.txt && rm -r d", timeout=60, cwd=str(work)).exit_code == 0

    records = rd.list_deleted()
    assert sorted((r["where"], os.path.basename(r["original_path"])) for r in records) == [
        ("container:openprogram-box-s1", "a.txt"), ("container:openprogram-box-s1", "d")]
    assert records[0]["origin"]["machine"] == "box"
    assert all(r["run_root"].startswith(str(rd.container_trash_dir("openprogram-box-s1"))) for r in records)

    calls = []
    real_run = subprocess.run

    def docker(argv, **kwargs):
        calls.append(argv[1])
        if argv[1] == "inspect":
            return types.SimpleNamespace(returncode=0, stdout="false\n", stderr="")
        if argv[1] == "exec":
            return real_run(["sh", "-c", argv[-1]], capture_output=True, text=True)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(remote_delete.subprocess, "run", docker)
    target = next(r for r in records if r["original_path"].endswith("a.txt"))
    assert str(rd.restore_deleted_anywhere(target["id"])).endswith("a.txt")
    assert calls == ["inspect", "start", "exec"]
    assert (work / "a.txt").read_text() == "a.txt"

    monkeypatch.setattr(remote_delete.subprocess, "run",
                        lambda argv, **kw: types.SimpleNamespace(returncode=1, stdout="", stderr="No such container"))
    other = next(r for r in records if r["original_path"].endswith("/d"))
    with pytest.raises(OSError, match="no longer exists"):
        rd.restore_deleted_anywhere(other["id"])


def test_a_scheduled_command_deletes_into_its_tasks_trash(state, capsys):
    from openprogram.interfaces.cli.commands.maintenance.trash import _cmd_trash_list
    from openprogram.runtime.scheduler import worker

    work = state / "work"
    _tree(work)
    spec = {"cwd": str(work), "session_id": ""}
    with worker._task_trash({"id": "7", "title": "nightly"}, spec, "run-1"):
        args, shell, env, _ = worker._task_invocation(spec, "rm a.txt && find . -name 't*' -delete", "7")
    done = subprocess.run(args, shell=shell, env=env, cwd=str(work), capture_output=True, text=True)
    assert done.returncode == 0, done.stderr

    records = rd.list_deleted()
    assert sorted(os.path.basename(r["original_path"]) for r in records) == ["a.txt", "t1", "t2"]
    assert records[0]["session"] == "task-7"
    assert records[0]["origin"] == {"kind": "scheduled task", "task_id": "7", "title": "nightly"}
    assert _cmd_trash_list() == 0
    assert "task 7/run-1-" in capsys.readouterr().out


def test_a_background_execution_without_a_turn_gets_a_trash(state):
    from openprogram.runtime.execution.run_control import (
        reset_current_session_id, set_current_session_id,
    )
    from openprogram.runtime.execution.run_control.binding import (
        reset_current_execution_id, set_current_execution_id,
    )

    work = state / "work"
    _tree(work)
    session = set_current_session_id("s-bg")
    execution = set_current_execution_id("exec-bg")
    try:
        result = LocalBackend().run("rm a.txt", timeout=30, cwd=str(work))
    finally:
        reset_current_execution_id(execution)
        reset_current_session_id(session)
    assert result.exit_code == 0, result.stderr
    [record] = rd.list_deleted()
    assert (record["session"], record["turn"], record["origin"]["kind"]) == ("s-bg", "exec-bg", "execution")


@pytest.mark.skipif(GIT is None, reason="git is not installed")
def test_local_find_delete_and_git_clean_go_to_the_trash(state):
    work = state / "work"
    _tree(work)
    subprocess.run([GIT, "init", "-q", str(work)], check=True)
    odd = 'we ird"q' if os.name != "nt" else "we ird'q"  # Windows allows no double quote in a name
    (work / odd).write_text("q")
    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        found = LocalBackend().run("find d -delete && git status --short >/dev/null && git clean -fdq",
                                   timeout=60, cwd=str(work))
    assert found.exit_code == 0, found.stderr
    assert sorted(os.listdir(work)) == [".git"]
    names = sorted(os.path.basename(r["original_path"]) for r in rd.list_deleted())
    assert names == ["a.txt", "b c.txt", "d", "empty", "f", "sub", "t1", "t2", odd]
    restored = next(r for r in rd.list_deleted() if r["original_path"].endswith(odd))
    rd.restore_deleted_anywhere(restored["id"])
    assert (work / odd).read_text() == "q"


def test_trash_list_and_restore_reach_an_ssh_machine(state, monkeypatch, capsys):
    from openprogram.host import machines
    from openprogram.interfaces.cli.commands.maintenance.trash import _cmd_trash_list, _cmd_trash_restore

    # The machine is saved to and read from a real configuration file.
    monkeypatch.undo()
    config = state / "config.json"
    config.write_text("{}", encoding="utf-8")
    os.chmod(config, 0o600)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state / "state")
    monkeypatch.setattr("openprogram.state.paths.get_config_path", lambda: config)
    monkeypatch.setattr("openprogram.state.user.config.get_config_path", lambda: config)
    monkeypatch.setattr(machines, "_remove_instances_later", lambda machine_id: None)
    machines.save_machine({"id": "devbox", "name": "Dev box",
                           "connection": {"kind": "ssh", "target": "me@devbox"}})
    home = state / "home"
    _tree(home / "work")
    host = _SshHere(home)
    monkeypatch.setattr("openprogram.host.backend.backend_for", lambda machine, session_id=None: host)
    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        assert host.run("rm a.txt", timeout=30, cwd=str(home / "work")).exit_code == 0

    assert _cmd_trash_list("devbox") == 0
    out = capsys.readouterr().out
    line = next(row for row in out.splitlines() if row.endswith("/a.txt"))
    assert "ssh:devbox s1/e1" in line
    assert _cmd_trash_list() == 0 and "/a.txt" not in capsys.readouterr().out.split("Covers")[0]
    assert _cmd_trash_restore(line.split()[0], "devbox") == 0
    assert (home / "work" / "a.txt").read_text() == "a.txt"
    assert _cmd_trash_list("nowhere") == 1
    assert json.loads((home / ".openprogram/trash/s1/e1/origin.json").read_text())["kind"] == "turn"
