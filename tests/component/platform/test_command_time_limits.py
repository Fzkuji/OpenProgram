"""A command's time limit ends the command, also where a launcher or a shell
stands between OpenProgram and the program that does the work."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from openprogram.host._platform.process_ownership import run_with_deadline
from tests.support.copies import copy_folder, prepared

# How long each command below would run, and what the time limits must stay under.
_LONG = 6
_SOON = 5
_needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _program(folder: Path, name: str, body: str) -> Path:
    """A command-line program written in Python, in the form npm and vendors ship them."""
    script = folder / f"{name}-program.py"
    script.write_text(body, encoding="utf-8")
    if os.name == "nt":
        program = folder / f"{name}.cmd"
        program.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        program = folder / name
        program.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        program.chmod(0o755)
    return program


def _launcher(seconds: float) -> list[str]:
    child = [sys.executable, "-c", f"import time; print('working', flush=True); time.sleep({seconds})"]
    return [sys.executable, "-c", f"import subprocess; subprocess.run({child!r})"]


def test_the_limit_ends_a_program_behind_a_launcher():
    began = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        run_with_deadline(_launcher(_LONG), timeout=0.6, text=True)
    assert time.monotonic() - began < _SOON
    if os.name == "nt":  # What the command had written so far.
        assert raised.value.output.strip() == "working"


def test_it_behaves_as_subprocess_run_does():
    done = run_with_deadline([sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"],
                             input="é\nb\n", text=True, encoding="utf-8", timeout=60)
    assert (done.returncode, done.stdout) == (0, "é\nb\n")
    raw = run_with_deadline([sys.executable, "-c", "import sys; print(repr(sys.stdin.buffer.read()))"],
                            input="a\nb\n", text=True, encoding="utf-8", timeout=60)
    assert raw.stdout.strip() == repr(b"a\nb\n")
    with pytest.raises(subprocess.CalledProcessError) as raised:
        run_with_deadline([sys.executable, "-c", "import sys; sys.exit('no')"], check=True, timeout=60)
    assert b"no" in raised.value.stderr
    merged = run_with_deadline([sys.executable, "-c", "import sys; print('out', file=sys.stderr)"],
                               stderr=subprocess.STDOUT, timeout=60)
    assert merged.stdout.strip() == b"out" and merged.stderr is None


@pytest.mark.skipif(os.name != "nt", reason="Windows opens a console window for a console program")
def test_it_opens_no_console_window():
    done = run_with_deadline(
        [sys.executable, "-c", "import ctypes; print(ctypes.windll.kernel32.GetConsoleWindow())"], timeout=60)
    assert done.stdout.strip() == b"0"


# ── git ────────────────────────────────────────────────────────────────────

@_needs_git
def test_the_limit_of_a_git_command_ends_git(tmp_path):
    from openprogram.state.worktree import folder_git, manager, merge_train

    waiting = ("-c", f"alias.wait=!sleep {_LONG}", "wait")
    began = time.monotonic()
    code, _out, error = folder_git._git(str(tmp_path), *waiting, timeout=0.4)
    assert code == 1 and "timed out" in error
    with pytest.raises(subprocess.TimeoutExpired):
        merge_train._git(tmp_path, *waiting, timeout=0.4)
    assert time.monotonic() - began < _SOON
    assert manager._run_git("--version", cwd=str(tmp_path))[0] == 0


@_needs_git
def test_the_limit_of_a_development_deployment_ends_git(tmp_path):
    from openprogram.operations.self_update.control import dev_deploy

    began = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        dev_deploy._git(tmp_path, "-c", f"alias.wait=!sleep {_LONG}", "wait", timeout=0.4)
    assert time.monotonic() - began < _SOON


@_needs_git
def test_a_git_command_ended_at_its_limit_does_nothing_more(tmp_path):
    from openprogram.interfaces.server.websocket_actions.turn_files.diff import _git_output

    with pytest.raises(TimeoutError):
        _git_output(tmp_path, "-c", "alias.late=!sleep 1.0; echo done > late.txt", "late", timeout=0.3)
    time.sleep(1.2)
    assert not (tmp_path / "late.txt").exists()


@_needs_git
def test_a_stopped_checkout_does_nothing_more(tmp_path):
    from openprogram.state.store.project import project_store

    folder = _repository(tmp_path / "repo")
    hook = folder / ".git" / "hooks" / "post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nsleep 1.0\necho done > late.txt\n", newline="\n")
    hook.chmod(0o755)
    subprocess.run(["git", "config", "core.hooksPath", str(hook.parent)], cwd=folder, check=True, capture_output=True)
    stop = threading.Event()
    timer = threading.Timer(0.3, stop.set)
    timer.start()
    try:
        with pytest.raises(project_store.WorktreeStopped):
            project_store._checkout_files(folder, None, stop)
    finally:
        timer.cancel()
    time.sleep(1.2)
    assert not (folder / "late.txt").exists()


def _build_base_repo(folder: Path) -> None:
    repo = folder / "repo"
    repo.mkdir()
    for arguments in (["init", "-q"], ["config", "user.name", "t"], ["config", "user.email", "t@example.invalid"]):
        subprocess.run(["git", *arguments], cwd=repo, check=True, capture_output=True)
    (repo / "a.txt").write_text("a\n")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", "a"], cwd=repo, check=True, capture_output=True)


def _repository(folder: Path, *config: str) -> Path:
    """A repository with a committed ``a.txt`` that has changed since."""
    copy_folder(prepared(_build_base_repo)[0] / "repo", folder)
    for item in config:
        key, value = item.split("=", 1)
        subprocess.run(["git", "config", key, value], cwd=folder, check=True, capture_output=True)
    return folder


def _stages(folder: Path, name: str = "b.txt", *git_options: str) -> bool:
    (folder / name).write_text("b\n")
    return subprocess.run(["git", *git_options, "add", name], cwd=folder, capture_output=True).returncode == 0


@pytest.fixture
def slow_status(tmp_path) -> Path:
    """A repository whose ``git status`` waits for a filter inside its submodule."""
    top = _repository(tmp_path / "top")
    inner = _repository(top / "inner", f"filter.slow.clean=sleep {_LONG}; cat")
    subprocess.run(["git", "add", "inner"], cwd=top, check=True, capture_output=True)
    (inner / ".gitattributes").write_text("a.txt filter=slow\n")
    (inner / "a.txt").write_text("c\n")
    return top


@_needs_git
@pytest.mark.parametrize("runner", ["review", "project", "worktree"])
def test_a_status_ended_at_its_limit_leaves_the_index_free(slow_status, monkeypatch, runner):
    from openprogram.interfaces.server.websocket_actions.turn_files.diff import _git_output
    from openprogram.state.store.project.project_store import ProjectGit, ProjectStoreError
    from openprogram.state.worktree import manager

    if runner == "review":
        with pytest.raises(TimeoutError):
            _git_output(slow_status, "status", "--porcelain", timeout=0.6)
    elif runner == "project":
        with pytest.raises(ProjectStoreError):
            ProjectGit(slow_status)._run("status", "--porcelain", timeout=0.6)
    else:
        monkeypatch.setattr(manager, "_GIT_TIMEOUT_SECS", 0.6)
        assert manager._run_git("status", "--porcelain", cwd=str(slow_status))[0] == -1
    assert not (slow_status / ".git" / "index.lock").exists()
    assert _stages(slow_status)


@_needs_git
@pytest.mark.parametrize("runner", ["review", "worktree"])
def test_an_add_ended_at_its_limit_leaves_the_index_free(tmp_path, monkeypatch, runner):
    from openprogram.interfaces.server.websocket_actions.turn_files.diff import _git_output
    from openprogram.state.worktree import manager

    folder = _repository(tmp_path / "top", f"filter.slow.clean=sleep {_LONG}; cat")
    (folder / ".gitattributes").write_text("a.txt filter=slow\n")
    (folder / "a.txt").write_text("c\n")
    if runner == "review":
        with pytest.raises(TimeoutError):
            _git_output(folder, "--literal-pathspecs", "add", "--all", "--", "a.txt", timeout=0.6)
    else:
        monkeypatch.setattr(manager, "_GIT_TIMEOUT_SECS", 0.6)
        assert manager._run_git("-C", str(folder), "add", "a.txt", cwd=str(tmp_path))[0] == -1
    assert not (folder / ".git" / "index.lock").exists()
    # Skip re-running the unrelated slow clean filter on a.txt when verifying index usability.
    assert _stages(folder, "b.txt", "-c", "filter.slow.clean=cat")


@_needs_git
def test_a_file_with_a_slow_filter_is_staged(tmp_path, monkeypatch):
    """Reading the changes has a limit of 8 s; a filter may need longer to store a large file."""
    from openprogram.interfaces.server.websocket_actions.turn_files import diff
    from openprogram.interfaces.server.websocket_actions.turn_files.stage import stage_change

    assert diff._git_output.__kwdefaults__["timeout"] == 8.0
    monkeypatch.setitem(diff._git_output.__kwdefaults__, "timeout", 0.4)
    folder = _repository(tmp_path / "top", "filter.slow.clean=sleep 1.0; cat")
    (folder / ".gitattributes").write_text("a.txt filter=slow\n")
    (folder / "a.txt").write_text("c\n")
    assert stage_change(folder, "unstaged", {"rel": "a.txt", "op": "modify"}, None, (None, None)) == {"status": "ready"}


@_needs_git
def test_a_fetch_ended_at_its_limit_leaves_no_lock(tmp_path, monkeypatch):
    remote = _repository(tmp_path / "remote")
    folder = _repository(tmp_path / "top")
    waits = tmp_path / "waits.sh"
    waits.write_text(f"#!/bin/sh\nsleep {_LONG}\n", newline="\n")
    waits.chmod(0o755)
    config = tmp_path / "gitconfig"  # git reads this hook from the user's configuration only.
    config.write_text(f"[uploadpack]\n\tpackObjectsHook = {waits.as_posix()}\n[protocol \"file\"]\n\tallow = always\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    fetch = ["git", "fetch", "--depth", "1", remote.as_uri(), "HEAD"]
    with pytest.raises(subprocess.TimeoutExpired):
        run_with_deadline(fetch, cwd=folder, timeout=0.6)
    assert not (folder / ".git" / "shallow.lock").exists()


@_needs_git
@pytest.mark.skipif(os.name == "nt", reason="Windows refuses to delete a file another process has open")
@pytest.mark.parametrize("runner", ["deadline", "review"])
def test_the_lock_a_running_git_holds_outlives_a_command_ended_beside_it(tmp_path, runner):
    """The ended command holds no lock itself, and another git took the lock after it had started."""
    from openprogram.interfaces.server.websocket_actions.turn_files.diff import _git_output

    folder = _repository(tmp_path / "top", f"filter.slow.clean=sleep {_LONG}; cat")
    (folder / ".gitattributes").write_text("a.txt filter=slow\n")
    (folder / "a.txt").write_text("c\n")
    lock = folder / ".git" / "index.lock"
    # ``git apply`` reads its patch before it locks the index.
    patch = tmp_path / "patch"
    os.mkfifo(patch)
    holder: list[subprocess.Popen] = []

    def take_the_lock() -> None:
        time.sleep(0.15)
        holder.append(subprocess.Popen(["git", "add", "a.txt"], cwd=folder))

    other = threading.Thread(target=take_the_lock)
    other.start()
    # Keep the writer in pytest. Git waits in read(), so if the test worker
    # dies it sees EOF instead of waiting forever for a writer in open().
    writer = os.open(patch, os.O_RDWR | os.O_NONBLOCK)
    try:
        if runner == "deadline":
            with pytest.raises(subprocess.TimeoutExpired):
                run_with_deadline(["git", "apply", "--cached", str(patch)], cwd=folder, timeout=0.8)
        else:
            with pytest.raises(TimeoutError):
                _git_output(folder, "apply", "--cached", str(patch), timeout=0.8)
        other.join()
        assert holder[0].poll() is None and lock.exists()
    finally:
        os.close(writer)
        other.join()
        holder[0].terminate()
        holder[0].wait()
    assert not lock.exists()


@_needs_git
@pytest.mark.skipif(os.name == "nt", reason="Windows cannot ask a process to end")
def test_a_git_that_does_not_end_when_asked_is_killed(tmp_path):
    program = tmp_path / "git"
    program.write_text("#!/bin/sh\ntrap '' TERM\nwhile :; do sleep 0.2; done\n")
    program.chmod(0o755)
    began = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_with_deadline([str(program), "add", "a.txt"], cwd=tmp_path, timeout=0.4)
    assert time.monotonic() - began < _SOON


@_needs_git
@pytest.mark.skipif(os.name != "nt", reason="elsewhere git deletes its own lock and no other is touched")
def test_the_lock_of_another_git_stays(tmp_path):
    from openprogram.host._platform.git_locks import remove_locks_left_by

    folder = _repository(tmp_path / "top")
    lock = folder / ".git" / "index.lock"
    lock.write_text("")
    started = time.time()
    os.utime(lock, (started - 60, started - 60))
    remove_locks_left_by(["git", "add", "a.txt"], since=started, cwd=folder)
    os.utime(lock)
    remove_locks_left_by(["git", "status"], since=started, cwd=folder)
    remove_locks_left_by(["npm", "add", "a.txt"], since=started, cwd=folder)
    remove_locks_left_by("git add a.txt", since=started, cwd=folder)
    assert lock.exists()
    remove_locks_left_by(["git", "add", "a.txt"], since=started, cwd=folder)
    assert not lock.exists()


# ── the terminal ───────────────────────────────────────────────────────────

_windows_only = pytest.mark.skipif(os.name != "nt", reason="a console is a Windows object")


def _in_a_console(tmp_path, body: str) -> dict:
    """Run ``body`` in a hidden console of its own, as in a terminal; it fills ``found``."""
    answer = tmp_path / "found.json"
    script = tmp_path / "in-a-console.py"
    script.write_text(
        "import ctypes, json, os, sys, threading, time\n"
        f"sys.path.insert(0, {str(Path(__file__).parents[3])!r})\n"
        "from openprogram.host._platform.process_ownership import run_with_deadline\n"
        "sys.stdin = open('CONIN$')\n"
        "found = {}\n"
        f"{body}\n"
        f"open({str(answer)!r}, 'w').write(json.dumps(found))\n", encoding="utf-8")
    done = subprocess.run([sys.executable, str(script)], creationflags=subprocess.CREATE_NO_WINDOW,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert answer.exists(), done.stderr
    return json.loads(answer.read_text())


@_windows_only
def test_ctrl_c_ends_a_command_at_once(tmp_path):
    found = _in_a_console(tmp_path, f"""
ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
import signal
signal.signal(signal.SIGINT, signal.default_int_handler)
for shares in (False, True):
    threading.Timer(2, ctypes.windll.kernel32.GenerateConsoleCtrlEvent, (0, 0)).start()
    began = time.monotonic()
    try:
        run_with_deadline({_launcher(_LONG)!r}, timeout=60, terminal=shares)
    except KeyboardInterrupt:
        found[str(shares)] = time.monotonic() - began
""")
    assert set(found) == {"False", "True"} and max(found.values()) < _SOON


@_windows_only
def test_a_command_prompts_where_the_user_can_answer(tmp_path):
    """With a terminal it shares the console; without one, git and ssh are told not to prompt."""
    look = ("import ctypes, os; ids = (ctypes.c_uint32 * 64)(); "
            "count = ctypes.windll.kernel32.GetConsoleProcessList(ids, 64); "
            "print(os.environ['ASKER'] in map(str, ids[:count]), os.environ.get('GIT_TERMINAL_PROMPT'), "
            "os.environ.get('SSH_ASKPASS_REQUIRE'), os.environ.get('GCM_INTERACTIVE'))")
    found = _in_a_console(tmp_path, f"""
os.environ["ASKER"] = str(os.getpid())
for name in ("GIT_TERMINAL_PROMPT", "SSH_ASKPASS_REQUIRE", "GCM_INTERACTIVE"):
    os.environ.pop(name, None)
look = [sys.executable, "-c", {look!r}]
def ask(**options):
    return run_with_deadline(look, timeout=30, text=True, **options).stdout.strip()
found["terminal"], found["hidden"] = ask(terminal=True), ask()
""")
    assert found == {"terminal": "True None None None", "hidden": "False 0 force never"}


def test_clones_prompt_in_the_terminal_there_is(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from openprogram.extensions.plugins import installer
    from openprogram.state import directory_references

    seen = []

    def run(command, **options):
        seen.append(options["terminal"])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(shutil, "which", lambda name, **_options: name)
    for module in (installer, directory_references):
        monkeypatch.setattr(module, "run_with_deadline", run)
    console = SimpleNamespace(isatty=lambda: True)  # An object without a descriptor answers for itself.
    with open(os.devnull) as nothing:
        for stdin in (console, nothing):
            monkeypatch.setattr(sys, "stdin", stdin)
            installer._run(["git"])
            directory_references._run_git(["clone"], cwd=tmp_path)
    assert seen == [True, True, False, False]


@_windows_only
@pytest.mark.parametrize("folder", ["", r"%SystemRoot%\System32\OpenSSH"], ids=["on PATH", "of Windows"])
def test_a_prompt_nobody_can_answer_fails_at_once(tmp_path, monkeypatch, folder):
    program = shutil.which("ssh-keygen", path=os.path.expandvars(folder) or None)
    if program is None:
        pytest.skip("OpenSSH is not installed")
    for name in ("SSH_ASKPASS", "SSH_ASKPASS_REQUIRE"):
        monkeypatch.delenv(name, raising=False)
    key = str(tmp_path / "key")
    run_with_deadline([program, "-q", "-t", "ed25519", "-N", "for this test", "-f", key], timeout=60, check=True)
    assert run_with_deadline([program, "-y", "-f", key], timeout=30).returncode != 0


# ── checks after an edit ───────────────────────────────────────────────────

def test_the_limit_of_the_typescript_check_ends_it(tmp_path):
    from openprogram.runtime.verification import gates

    (tmp_path / "tsconfig.json").write_text("{}")
    edited = tmp_path / "a.ts"
    edited.write_text("export const a = 1;\n")
    folder = tmp_path / "node_modules" / ".bin"
    folder.mkdir(parents=True)
    _program(folder, "tsc", f"import subprocess, sys; subprocess.run([sys.executable, '-c', 'import time; time.sleep({_LONG})'])")
    began = time.monotonic()
    gates.tsc_check_verifier([str(edited)], timeout_s=0.4)
    assert time.monotonic() - began < _SOON


@pytest.mark.parametrize("runner, arguments", [
    ("vitest", ["--no-install", "vitest", "related", "./src/a.ts", "--run"]),
    ("jest", ["--no-install", "jest", "--findRelatedTests", "--passWithNoTests", "./src/a.ts"]),
])
def test_the_javascript_tests_run_through_npx(tmp_path, monkeypatch, runner, arguments):
    from openprogram.runtime.verification import gates

    tools, project = tmp_path / "tools", tmp_path / "project"
    (project / "src").mkdir(parents=True)
    tools.mkdir()
    (project / "package.json").write_text(json.dumps({"devDependencies": {runner: "1"}}))
    edited = project / "src" / "a.ts"
    edited.write_text("export const a = 1;\n")
    seen = tmp_path / "seen.json"
    _program(tools, "npx", "import json, sys\n"
                           f"open({str(seen)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
                           "print('1 test failed')\nsys.exit(1)\n")
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])
    report = gates.selective_js_test_verifier([str(edited)], timeout_s=60)
    assert json.loads(seen.read_text()) == arguments
    assert not report.passed and "1 test failed" in report.issues[0].message


# ── credential helpers ─────────────────────────────────────────────────────

def _helper_config(tmp_path, seconds: float):
    from openprogram.models.auth.methods.credential_process import CredentialProcessConfig

    helper = _program(tmp_path, "token", f"import time; time.sleep({_LONG})")
    return CredentialProcessConfig(command=[str(helper)], parses="text", timeout_seconds=seconds)


def test_the_limit_of_a_credential_helper_ends_it(tmp_path):
    from openprogram.models.auth.methods import credential_process

    began = time.monotonic()
    with pytest.raises(RuntimeError, match="timed out"):
        asyncio.run(credential_process._run_helper(_helper_config(tmp_path, 0.4)))
    assert time.monotonic() - began < _SOON


def test_a_cancelled_call_ends_its_credential_helper(tmp_path):
    from openprogram.models.auth.methods import credential_process

    config = _helper_config(tmp_path, 60)
    late = tmp_path / "late.txt"
    _program(tmp_path, "token", f"import time; time.sleep(1.0); open({str(late)!r}, 'w').close()")

    async def cancelled() -> None:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(credential_process._run_helper(config), 0.3)

    asyncio.run(cancelled())
    time.sleep(1.3)
    assert not late.exists()


# ── the check commands of an Antigravity agent ─────────────────────────────

def test_the_limit_of_a_check_ends_what_it_left_in_the_background(tmp_path):
    from openprogram.models.gateway.agents.fasttools import checks

    waiting = tmp_path / "waiting.py"
    waiting.write_text(f"import time; time.sleep({_LONG})")
    python = sys.executable
    command = (f"cmd /c 'start /b \"\" \"{python}\" \"{waiting}\"'" if os.name == "nt"
               else f"'{python}' '{waiting}' & exit 0")
    began = time.monotonic()
    result = checks.run_one(str(tmp_path), checks.Check(cmd=command), 1)
    assert time.monotonic() - began < _SOON + 1
    assert result.timeout and not result.ok


def test_a_check_shows_what_it_printed_as_written(tmp_path):
    from openprogram.models.gateway.agents.fasttools import checks

    result = checks.run_one(str(tmp_path), checks.Check(cmd="echo '项目 café'; exit 3"), 60)
    assert result.out.strip() == "项目 café"
    assert (result.ok, result.code) == (False, 3)
