"""A command started through the launcher gets what CPython's own start gives it (macOS)."""
from __future__ import annotations

import asyncio
import ctypes
import errno
import json
import multiprocessing
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from openprogram.host._platform import process_launcher

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="only macOS replaces CPython's start")

#: Prints what a child was given.
REPORT = """
import json, os, resource, signal, stat, sys
def open_fds():
    found = []
    for fd in range(200):
        try: os.fstat(fd)
        except OSError: continue
        found.append(fd)
    return found
fds = open_fds()
print(json.dumps({
    "fds": fds,
    "cwd": os.getcwd(),
    "argv": sys.argv[1:],
    "leads_session": os.getsid(0) == os.getpid(),
    "leads_group": os.getpgid(0) == os.getpid(),
    "in_parents_group": os.getpgid(0) == os.getpgid(os.getppid()),
    "mark": os.environ.get("MARK"),
    "names": sorted(os.environ),
    "umask": os.umask(0),
    "blocked": sorted(int(s) for s in signal.pthread_sigmask(signal.SIG_BLOCK, [])),
    "ignored": sorted(int(s) for s in signal.valid_signals() if signal.getsignal(s) is signal.SIG_IGN),
    "nice": os.getpriority(os.PRIO_PROCESS, 0),
    "files": resource.getrlimit(resource.RLIMIT_NOFILE),
    "stdin": "" if os.isatty(0) else sys.stdin.read(),
}))
"""


@pytest.fixture
def no_fork(monkeypatch):
    def fork(*_arguments):
        raise AssertionError("this process was forked to start a command")

    monkeypatch.setattr(process_launcher, "_fork_exec", fork)


def _both(monkeypatch, start):
    """What ``start()`` returns by the launcher and by CPython's own function."""
    launched = start()
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "_fork_exec", process_launcher._fork_exec)
        forked = start()
    return launched, forked


def _report(**options) -> dict:
    options.setdefault("stdin", subprocess.DEVNULL)
    done = subprocess.run([sys.executable, "-I", "-c", REPORT, "a b", "\u00e9"], stdout=subprocess.PIPE, timeout=60, **options)
    return json.loads(done.stdout)


@pytest.mark.parametrize("options", [
    {},
    {"start_new_session": True},
    {"process_group": 0},
    {"cwd": "/usr"},
    {"cwd": Path("/usr/bin"), "start_new_session": True},
    {"env": {"MARK": "here", "PATH": "/usr/bin"}},
    {"env": {}},
    {"stdin": None, "stderr": subprocess.STDOUT},
    {"restore_signals": False},
    {"close_fds": False},
], ids=lambda options: "+".join(options) or "plain")
def test_a_child_gets_what_cpython_gives_it(monkeypatch, options) -> None:
    monkeypatch.setenv("MARK", "parent")
    kept, other = os.pipe()  # not inheritable, so never in the child
    passed = os.dup(kept)
    os.set_inheritable(passed, True)  # as a native library may open one
    try:
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGUSR2])
        try:
            launched, forked = _both(monkeypatch, lambda: _report(**options))
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
    finally:
        for fd in (kept, other, passed):
            os.close(fd)
    assert launched == forked
    if options.get("close_fds", True):
        assert launched["fds"] == [0, 1, 2]
    else:
        # Other tests of this process can have left inheritable files open.
        assert passed in launched["fds"] and not {kept, other} & set(launched["fds"])


def test_only_the_descriptors_passed_on_purpose_reach_the_child(no_fork) -> None:
    read, write = os.pipe()
    other = os.open("/dev/null", os.O_RDONLY)
    os.set_inheritable(other, True)
    try:
        assert _report(pass_fds=(write,))["fds"] == [0, 1, 2, write]
        assert not os.get_inheritable(write)
    finally:
        for fd in (read, write, other):
            os.close(fd)


def test_standard_streams_that_were_closed_here_are_put_in_place(tmp_path) -> None:
    """Pipes numbered 0 to 2 must not overwrite each other on their way to the child."""
    script = f"""
import json, os, subprocess, sys
sys.path.insert(0, {str(Path(__file__).resolve().parents[3])!r})
from openprogram.host._platform import process_launcher
process_launcher.install()
def refused(*_): raise AssertionError("forked")
process_launcher._fork_exec = refused
answers = []
for closed in ((0,), (1,), (0, 1), (0, 1, 2), (1, 2)):
    saved = {{fd: os.dup(fd) for fd in closed}}
    for fd in closed: os.close(fd)
    child = subprocess.Popen(["/bin/sh", "-c", "read line; echo out:$line; echo err:$line >&2"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    answers.append([part.decode() for part in child.communicate(b"x\\n")])
    left = subprocess.Popen(["/bin/sh", "-c", "[ -e /dev/fd/2 ] || exit 7"], stdin=subprocess.DEVNULL).wait()
    answers.append(left)
    for fd, copy in saved.items(): os.dup2(copy, fd); os.close(copy)
print(json.dumps(answers))
"""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    answers = json.loads(done.stdout)
    assert answers[::2] == [["out:x\n", "err:x\n"]] * 5
    assert answers[1::2] == [0, 0, 0, 7, 7]


def _program(folder: Path, name: str, text: str, mode: int = 0o755) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(text)
    path.chmod(mode)
    return path


def test_a_program_is_found_as_cpython_finds_it(monkeypatch, tmp_path) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    _program(first, "tool", "#!/bin/sh\necho first\n", mode=0o644)  # found, but may not be run
    _program(second, "tool", "#!/bin/sh\necho second:$0\n")
    path = {"PATH": f"{tmp_path / 'absent'}:{first}:{second}"}

    def found(command, **options):
        return subprocess.run(command, stdout=subprocess.PIPE, text=True, timeout=30, **options).stdout

    for launched, forked in (
        _both(monkeypatch, lambda: found(["tool"], env=path)),
        _both(monkeypatch, lambda: found(["other"], executable=str(second / "tool"))),
        _both(monkeypatch, lambda: found("tool", env=path, shell=True)),
    ):
        assert launched == forked
        assert launched.startswith("second:")
    # Relative to the new working directory; such a script reads its full path as $0.
    for command, cwd in ((["./tool"], second), (["../second/tool"], second), (["second/tool"], tmp_path)):
        launched, forked = _both(monkeypatch, lambda: found(command, cwd=cwd))  # noqa: B023
        assert forked == f"second:{command[0]}\n"
        assert os.path.samefile(launched.strip().removeprefix("second:"), second / "tool")


def test_a_program_starts_although_this_process_lost_its_own_folder(monkeypatch, tmp_path) -> None:
    _program(tmp_path / "bin", "tool", "#!/bin/sh\npwd\n")
    own = tmp_path / "removed"
    own.mkdir()
    monkeypatch.chdir(own)
    own.rmdir()
    for command, options in ((["bin/tool"], {}), (["tool"], {"env": {"PATH": "bin"}})):
        launched, forked = _both(monkeypatch, lambda: subprocess.run(  # noqa: B023
            command, cwd=tmp_path, stdout=subprocess.PIPE, text=True, timeout=30, **options).stdout)  # noqa: B023
        assert launched == forked == f"{tmp_path.resolve()}\n"


def test_a_start_that_fails_raises_what_cpython_raises(monkeypatch, tmp_path) -> None:
    data = _program(tmp_path, "data", "echo no interpreter named\n")
    locked = _program(tmp_path, "locked", "#!/bin/sh\n", mode=0o644)
    stale = _program(tmp_path, "stale", "#!/no/such/interpreter\n")

    def failure(command, **options):
        try:
            subprocess.run(command, capture_output=True, timeout=30, **options)
        except Exception as error:  # noqa: BLE001 - compared below
            return type(error), getattr(error, "errno", None), getattr(error, "filename", None), str(error)
        return None

    cases = [
        (["no-such-program"], {}, FileNotFoundError),
        (["no-such-program"], {"env": {"PATH": str(tmp_path)}}, FileNotFoundError),
        (["/no/such/program"], {}, FileNotFoundError),
        (["locked"], {"env": {"PATH": f"{tmp_path}:/usr/bin"}}, PermissionError),
        ([str(locked)], {}, PermissionError),
        ([str(stale)], {}, FileNotFoundError),
        ([str(data)], {}, OSError),
        ([str(tmp_path)], {}, PermissionError),
        (["/usr/bin/true"], {"cwd": "/no/such/folder"}, FileNotFoundError),
        (["/usr/bin/true"], {"cwd": str(data)}, NotADirectoryError),
        (["/usr/bin/true"], {"cwd": ""}, FileNotFoundError),
        (["/usr/bin/true", "a\0b"], {}, ValueError),
        (["/usr/bin/true"], {"env": {"A": "a\0b"}}, ValueError),
        (["/usr/bin/true"], {"env": {"A=B": "c"}}, ValueError),
        (["/usr/bin/true", 1], {}, TypeError),
    ]
    before = len(os.listdir("/dev/fd"))
    for command, options, kind in cases:
        launched, forked = _both(monkeypatch, lambda: failure(command, **options))  # noqa: B023
        assert launched == forked, (command, options)
        assert launched is not None and issubclass(launched[0], kind)
    assert failure([str(data)])[1] == errno.ENOEXEC
    assert len(os.listdir("/dev/fd")) == before


def test_options_that_need_code_between_fork_and_exec_still_work() -> None:
    assert _report(umask=0o077)["umask"] == 0o077
    assert _report(preexec_fn=lambda: os.environ.update(MARK="x"))["leads_session"] is False


def _responsible(pid: int) -> int:
    find = ctypes.CDLL(None).responsibility_get_pid_responsible_for_pid
    return find(ctypes.c_int(pid))


def test_the_child_answers_to_the_same_application_for_privacy_grants(no_fork, tmp_path) -> None:
    from openprogram.host._platform import own_responsibility

    child = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
    with open(tmp_path / "log", "wb") as log:
        apart = own_responsibility.spawn(["/bin/sleep", "30"], output=log.fileno(), cwd="/")
    try:
        assert _responsible(child.pid) == _responsible(os.getpid())
        assert _responsible(apart.pid) == apart.pid
    finally:
        for pid in (child.pid, apart.pid):
            os.kill(pid, signal.SIGKILL)
        child.wait()
        os.waitpid(apart.pid, 0)


def test_asyncio_and_multiprocessing_start_their_children_with_it(no_fork, tmp_path) -> None:
    async def run() -> tuple[bytes, int]:
        process = await asyncio.create_subprocess_exec(
            "sh", "-c", "read x; pwd; echo $x", cwd=tmp_path, start_new_session=True,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        out, _ = await process.communicate(b"typed\n")
        return out, process.returncode

    assert asyncio.run(run()) == (f"{tmp_path.resolve()}\ntyped\n".encode(), 0)

    child = multiprocessing.get_context("spawn").Process(target=os._exit, args=(5,))
    child.start()
    child.join(60)
    assert child.exitcode == 5


def test_a_terminal_is_given_to_its_command(no_fork) -> None:
    from openprogram.host._platform.terminal import InteractivePty

    terminal = InteractivePty(["/bin/sh", "-c", "tty; stty size; ps -o sess= -p $$ >/dev/null; echo done"], rows=33, cols=77)
    seen = ""
    try:
        for _ in range(100):
            seen += terminal.read_nonblocking(0.1)
            if "done" in seen:
                break
    finally:
        terminal.close()
    assert "/dev/ttys" in seen and "33 77" in seen
