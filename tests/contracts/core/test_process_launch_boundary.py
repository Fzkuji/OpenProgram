"""Starting a command costs the same whatever this process holds in memory.

Every start in CPython ends in ``_posixsubprocess.fork_exec``, which copies the
process on macOS; ``host/_platform/process_launcher.py`` takes that function
over (docs/reference/design/runtime/operations/process-launcher.html). So
``subprocess``, ``asyncio`` and ``multiprocessing`` may be used anywhere. These
tests keep the three ways past the launcher closed: a process that runs turns
or tools without installing it, a start CPython can only make by ``fork``, and a
start that does not go through CPython's function at all.
"""
from __future__ import annotations

import ast
import asyncio
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

import pytest

from openprogram.host._platform import process_launcher
from scripts.testing.file_facts import scan_files

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "openprogram"
INSTALL = "process_launcher.install()"

#: Options that make CPython run code between ``fork`` and ``exec``.
FORKING_OPTIONS = {"preexec_fn", "user", "group", "extra_groups", "umask"}
#: What takes them. ``popen`` is ``ProcessTreeOwner``'s.
STARTERS = {"Popen", "popen", "run", "call", "check_call", "check_output", "create_subprocess_exec",
            "create_subprocess_shell", "subprocess_exec", "subprocess_shell", "open_process", "run_process"}
#: Calls that start a process, or copy this one, without CPython's ``fork_exec``.
PAST_THE_LAUNCHER = {
    "os.fork", "os.forkpty", "pty.fork", "pty.spawn", "os.system", "os.posix_spawn", "os.posix_spawnp",
    "os.spawnl", "os.spawnle", "os.spawnlp", "os.spawnlpe", "os.spawnv", "os.spawnve", "os.spawnvp", "os.spawnvpe",
}
#: A program of its own that exists to be copied: it is small, runs one thread
#: and forks a supervisor per command, so that the Worker copies nothing. Its
#: ``main`` is the only function that may, once, and only the program runs it.
COMMAND_HOST = "openprogram/host/processes/command_host.py"
#: Only a source with one of these is read as code; the package has thousands.
_MAY_START = re.compile(r"subprocess|popen|preexec_fn|fork\b|forkpty|forkserver|\bpty\b"
                        r"|os\.(?:system|spawn|posix_spawn)|from os import", re.IGNORECASE)


def _sources():
    for path in sorted(PACKAGE.rglob("*.py")):
        if "node_modules" not in path.parts:
            text = path.read_text(encoding="utf-8")
            yield path.relative_to(ROOT).as_posix(), text


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute):
        return f"{_name(node.value)}.{node.attr}"
    return node.id if isinstance(node, ast.Name) else ""


def ways_past(source: str) -> list[tuple[int, str]]:
    """(line, what) for each start in ``source`` the launcher cannot take."""
    if not _MAY_START.search(source):
        return []
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module in {"os", "pty"}:
            found += [(node.lineno, f"{node.module}.{a.name}") for a in node.names
                      if f"{node.module}.{a.name}" in PAST_THE_LAUNCHER]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + [getattr(node, "module", None)]
            found += [(node.lineno, "_posixsubprocess") for name in names if name == "_posixsubprocess"]
        elif isinstance(node, ast.Constant) and node.value == "preexec_fn":
            found.append((node.lineno, "preexec_fn"))
        elif isinstance(node, ast.Call):
            name = _name(node.func)
            # A module imported under another name is still named by its end.
            found += [(node.lineno, known) for known in PAST_THE_LAUNCHER if name.lstrip("_") == known]
            last = name.rpartition(".")[2]
            if last in STARTERS:
                found += [(node.lineno, k.arg) for k in node.keywords if k.arg in FORKING_OPTIONS]
                found += [(node.lineno, "close_fds=False") for k in node.keywords
                          if k.arg == "close_fds" and isinstance(k.value, ast.Constant) and k.value.value is False]
            if last in {"get_context", "set_start_method"} and node.args and isinstance(node.args[0], ast.Constant) \
                    and node.args[0].value in {"fork", "forkserver"}:
                found.append((node.lineno, node.args[0].value))
    return sorted(found)


def _starts(_path: str, source: str) -> list[list]:
    return [list(item) for item in ways_past(source)]


def test_no_start_in_the_product_can_only_be_made_by_a_fork() -> None:
    excluded = {"openprogram/host/_platform/process_launcher.py", COMMAND_HOST}
    sources = ((path, text) for path, text in _sources() if path not in excluded)
    found = [f"{path}:{line}: {what}" for path, starts in scan_files(sources, _starts, checker=__file__)
             for line, what in starts]
    assert not found, (
        "these starts copy the Worker's memory map, or reach the child without the launcher's rules; use subprocess, "
        "asyncio or multiprocessing with cwd, env, start_new_session, process_group and pass_fds:\n" + "\n".join(found))


def test_the_command_host_forks_in_its_own_program_only() -> None:
    source = (ROOT / COMMAND_HOST).read_text(encoding="utf-8")
    body = ast.parse(source).body
    (program,) = [node for node in body if isinstance(node, ast.FunctionDef) and node.name == "main"]
    ((line, what),) = ways_past(source)
    assert what == "os.fork" and program.lineno <= line <= program.end_lineno
    # Run by ``python -m`` and by nothing that imports the module.
    assert source.count("main()") == 2 and ast.unparse(body[-1]) == "if __name__ == '__main__':\n    main()"
    assert not [path for path, text in _sources() if "command_host.main" in text or re.search(
        r"command_host import [^\n]*\bmain\b", text)]


@pytest.mark.parametrize("source, what", [
    ("import subprocess\nsubprocess.Popen(['x'], preexec_fn=print)", "preexec_fn"),
    ("options = {'preexec_fn': print}", "preexec_fn"),
    ("import subprocess as s\ns.run(['x'], umask=0)", "umask"),
    ("import asyncio\nasyncio.create_subprocess_exec('x', user=1)", "user"),
    ("import subprocess\nsubprocess.run(['x'], close_fds=False)", "close_fds=False"),
    ("import os as _os\n_os.fork()", "os.fork"),
    ("from pty import fork", "pty.fork"),
    ("import multiprocessing as mp\nmp.get_context('fork')", "fork"),
    ("from _posixsubprocess import fork_exec", "_posixsubprocess"),
])
def test_the_check_sees_each_way_past(source: str, what: str) -> None:
    assert what in [found for _line, found in ways_past(source)]


def _reaches(module: str, sources: dict[str, str], seen: set[str]) -> bool:
    """Whether running ``module`` installs the launcher, itself or in a module it imports by name as it loads."""
    text = sources.get(module)
    if text is None or module in seen:
        return False
    seen.add(module)
    if INSTALL in text:
        return True
    return any(_reaches(node.module, sources, seen) for node in ast.parse(text).body
               if isinstance(node, ast.ImportFrom) and node.module)


def _module(path: str) -> str:
    return path.removesuffix(".py").replace("/", ".").removesuffix(".__init__")


def _process_targets(_path: str, text: str) -> dict[str, list[str]]:
    tree = ast.parse(text)
    functions = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
    targets = [_name(option.value) for node in ast.walk(tree)
               if isinstance(node, ast.Call) and _name(node.func).rpartition(".")[2] == "Process"
               for option in node.keywords if option.arg == "target"]
    # Extracting a source segment scans the entire text. Only target functions need it.
    installed = [name for name, node in functions.items()
                 if name in targets and INSTALL in ast.get_source_segment(text, node)]
    return {"targets": targets, "installed": installed}


def test_process_targets_keep_repeated_and_unresolved_names() -> None:
    source = """def ready():
    process_launcher.install()
def other():
    pass
mp.Process(target=ready)
Process(target=ready)
Process(target=other)
Process(target=remote.run)
"""
    assert _process_targets("worker.py", source) == {
        "targets": ["ready", "ready", "other", "remote.run"], "installed": ["ready"],
    }


def test_every_process_that_runs_turns_or_tools_installs_it() -> None:
    files = {_module(path): (path, text) for path, text in _sources()}
    sources = {module: text for module, (_, text) in files.items()}
    missing = []
    # The application runner is started by its module name (programs/_host/ui/service.py).
    for module in [name for name in sources if name.endswith((".__main__", ".ui.runner"))]:
        if not _reaches(module, sources, set()):
            missing.append(f"python -m {module.removesuffix('.__main__')}")
    # A child of ``multiprocessing`` is a new interpreter: its target installs it.
    targets = 0
    candidates = ((path, text) for path, text in files.values() if "rocess(" in text)
    for path, facts in scan_files(candidates, _process_targets, checker=__file__):
        for target in facts["targets"]:
            targets += 1
            if target not in facts["installed"]:
                missing.append(f"{_module(path)}: {target}")
    assert targets >= 2, "the children of multiprocessing were not found"
    assert not missing, f"these processes start commands by copying their memory map; call {INSTALL} first: {missing}"


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_windows_and_linux_keep_their_own_start(platform: str, monkeypatch) -> None:
    before = getattr(subprocess, "_fork_exec", None)
    monkeypatch.setattr(process_launcher, "_fork_exec", None)
    monkeypatch.setattr(process_launcher.sys, "platform", platform)
    process_launcher.install()
    assert not process_launcher.installed()
    assert getattr(subprocess, "_fork_exec", None) is before


# --- the paths a turn takes ----------------------------------------------------

macos = pytest.mark.skipif(sys.platform != "darwin", reason="only macOS replaces CPython's start")


@pytest.fixture
def forks(monkeypatch):
    """Refuses every copy of this process and counts the starts made without one."""
    started: list[int] = []
    spawn = process_launcher.spawn

    def fork(*_arguments):
        raise AssertionError("this process was copied to start a command")

    def counted(*args, **options):
        started.append(1)
        return spawn(*args, **options)

    monkeypatch.setattr(process_launcher, "_fork_exec", fork)
    monkeypatch.setattr(os, "fork", fork)
    monkeypatch.setattr(process_launcher, "spawn", counted)
    return started


@macos
def test_a_tool_command_is_started_by_the_launcher(forks, tmp_path, monkeypatch) -> None:
    from openprogram.host import sandbox
    from openprogram.host.backend.local import LocalBackend

    monkeypatch.setattr(sandbox, "resolve_policy", lambda *a, **k: None)
    result = LocalBackend().run("pwd", timeout=30, cwd=str(tmp_path))
    assert result.stdout.strip() == str(tmp_path.resolve())
    assert forks == [1]


@macos
def test_a_managed_command_and_its_terminal_are_started_by_the_launcher(forks, tmp_path, monkeypatch) -> None:
    import openprogram.host.processes as processes
    from openprogram.host import sandbox
    from openprogram.host.processes.store import ProcessStore
    from openprogram.programs.tools.files.bash import session

    monkeypatch.setattr(processes, "current_owner", lambda: ("conversation", None, None))
    monkeypatch.setattr(sandbox, "resolve_policy", lambda *a, **k: None)
    store = ProcessStore(tmp_path / "processes.db")
    for tty, expected in ((False, "no\n"), (True, "yes\n")):
        record = processes.start("[ -t 1 ] && echo yes || echo no", store=store, tty=tty)
        assert session.collect(store, record["id"], 20_000, time.monotonic()).output == expected
    # The host of both commands; it forks their supervisors.
    assert len(forks) == 1


@macos
def test_a_sandboxed_hook_is_started_by_the_launcher_inside_its_profile(forks, tmp_path) -> None:
    from openprogram.runtime.events import shell_hooks

    asks = "import ctypes, os, sys; print(sys.stdin.read(), ctypes.CDLL(None).sandbox_check(os.getpid(), None, 0))"
    command = shlex.join([sys.executable, "-I", "-c", asks])
    for sandbox, answer in (("required", "typed 1"), ("off", "typed 0")):
        done = shell_hooks._run_hook(command, "typed", 30, sandbox=sandbox, cwd=str(tmp_path))
        assert done.stdout.strip() == answer, done.stderr
    assert len(forks) == 2


@macos
def test_git_and_process_reads_are_started_by_the_launcher(forks, tmp_path) -> None:
    from openprogram.host._platform import processes
    from openprogram.state.worktree import folder_git

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=60)
    assert folder_git.folder_status(str(tmp_path))["is_repo"]
    assert processes.process_command_line(os.getpid())
    assert len(forks) >= 3


@macos
def test_an_mcp_server_is_started_by_the_launcher(forks, tmp_path) -> None:
    from mcp.client.stdio import StdioServerParameters, stdio_client

    server = ("import json, os, sys\n"
              "message = json.loads(sys.stdin.readline())\n"
              "print(json.dumps({'jsonrpc': '2.0', 'id': message['id'], 'result': {'cwd': os.getcwd()}}), flush=True)\n"
              "sys.stdin.read()\n")

    async def ask() -> dict:
        from mcp.shared.message import SessionMessage
        from mcp.types import JSONRPCMessage

        parameters = StdioServerParameters(command=sys.executable, args=["-c", server], cwd=tmp_path)
        async with stdio_client(parameters) as (read, write):
            await write.send(SessionMessage(JSONRPCMessage.model_validate({"jsonrpc": "2.0", "id": 1, "method": "ping"})))
            answer = await asyncio.wait_for(read.receive(), 30)
        return answer.message.model_dump()

    assert asyncio.run(ask())["result"] == {"cwd": str(tmp_path.resolve())}
    assert forks == [1]


@macos
def test_an_ended_tree_leaves_no_grandchild(forks, tmp_path) -> None:
    from openprogram.host._platform.process_ownership import ProcessTreeOwner
    from openprogram.host._platform.processes import process_alive
    from tests.support.waiting import wait_until

    tree = ProcessTreeOwner()
    leader = tree.popen("sleep 60 & echo $!; exec sleep 60", shell=True, cwd=tmp_path, stdout=subprocess.PIPE, text=True)
    grandchild = int(leader.stdout.readline())
    assert os.getsid(leader.pid) == os.getpgid(grandchild) == leader.pid
    assert tree.terminate()
    assert leader.wait(10) == -9
    leader.stdout.close()
    wait_until(lambda: not process_alive(grandchild))
    assert forks == [1]


# --- the cost ------------------------------------------------------------------

#: Processor time of one start in a process that uses ``MB`` of small objects,
#: with that of touching them again: a fork leaves every page to be mapped anew.
_COST = """
import json, os, statistics, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
from openprogram.host._platform import process_launcher
process_launcher.install()
held = [bytes(200) + str(i).encode() for i in range(int(sys.argv[2]) * 4000)]
def touch():
    for one in held[::40]: pass
costs = []
for _ in range(12):
    touch()
    began = time.thread_time()
    child = subprocess.Popen(["/usr/bin/true"], cwd="/", start_new_session=True, stdout=subprocess.PIPE)
    started = time.thread_time()
    touch()
    touched = time.thread_time()
    touch()
    costs.append((started - began) + max(0.0, (touched - started) - (time.thread_time() - touched)))
    child.communicate()
print(json.dumps(statistics.median(costs) * 1000))
"""


@macos
def test_a_start_costs_the_same_in_a_large_process(tmp_path) -> None:
    def cost(megabytes: int) -> float:
        done = subprocess.run([sys.executable, "-c", _COST, str(ROOT), str(megabytes)], capture_output=True, text=True,
                              timeout=120, check=True)
        return float(json.loads(done.stdout))

    small, large = cost(5), cost(400)
    # A fork takes 25 ms or more here. The room above the measured 0.7 ms is for a busy machine.
    assert large <= 1.5 * small + 2.0, (small, large)
