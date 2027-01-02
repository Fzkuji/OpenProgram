"""Hook and watch commands as real processes: their environment, their exit code and their time limit."""
from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from openprogram.runtime.events import make_event
from openprogram.runtime.events import shell_hooks


def _event(content: str = ""):
    return make_event("tool.before", "tool", {"tool": "write", "args": {"content": content}})


@pytest.fixture
def no_os_sandbox(monkeypatch):
    from openprogram.host import sandbox

    def unavailable(*_args, **_kwargs):
        raise sandbox.SandboxUnavailable("no sandbox on this computer")

    monkeypatch.setattr(sandbox, "wrap_command", unavailable)


def test_the_hook_of_a_verified_plugin_denies_without_a_sandbox(no_os_sandbox):
    gate = shell_hooks.make_shell_gate("exit 2", 30, sandbox="auto", trust_level="verified")
    assert gate(_event()) == "denied by hook: exit 2"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell")
def test_a_powershell_hook_starts_with_the_scrubbed_environment(no_os_sandbox):
    gate = shell_hooks.make_shell_gate("exit 2", 60, shell="powershell", sandbox="auto")
    assert gate(_event()) == "denied by hook: exit 2"


def test_a_program_opens_a_socket_with_the_scrubbed_environment(monkeypatch):
    monkeypatch.setenv("EXAMPLE_API_KEY", "secret")
    env = shell_hooks._scrub_hook_env(os.environ)
    assert "EXAMPLE_API_KEY" not in env
    done = subprocess.run([sys.executable, "-c", "import socket; socket.socket().close()"],
                          env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def test_windows_variable_names_are_compared_without_case(monkeypatch):
    monkeypatch.setattr(shell_hooks.sys, "platform", "win32")
    env = shell_hooks._scrub_hook_env(
        {"SYSTEMROOT": r"C:\Windows", "ProgramFiles": r"C:\Program Files", "Path": "p",
         "PythonPath": "x", "Http_Proxy": "x", "MY_TOKEN": "x", "OTHER": "x"},
        extra_vars={"CLAUDE_PLUGIN_ROOT": "r", "Node_Options": "x"},
    )
    assert env == {"SYSTEMROOT": r"C:\Windows", "ProgramFiles": r"C:\Program Files", "Path": "p",
                   "CLAUDE_PLUGIN_ROOT": "r"}


# The event is larger than a pipe holds, and `sleep` never reads it.
@pytest.mark.parametrize("content", ["", "x" * 300_000], ids=["small event", "large event"])
def test_the_time_limit_of_a_hook_ends_its_command(content):
    started = time.monotonic()
    assert shell_hooks.make_shell_gate("sleep 25", 1)(_event(content)) is None
    assert time.monotonic() - started < 12


def test_a_hook_reads_a_large_event():
    from openprogram.host._platform.process_ownership import run_with_deadline

    program = "import sys; data = sys.stdin.read(); print(len(data)); sys.exit(2)"
    done = run_with_deadline([sys.executable, "-c", program], input="x" * 300_000, timeout=60,
                             text=True, encoding="utf-8")
    assert (done.returncode, done.stdout.strip()) == (2, "300000")


def test_the_time_limit_of_a_watch_ends_its_command(monkeypatch, tmp_path):
    from openprogram.host.backend.local import host_shell_invocation
    from openprogram.runtime.scheduler import worker

    monkeypatch.setattr(worker, "WATCH_TIMEOUT_S", 1)
    monkeypatch.setattr(worker, "_task_invocation",
                        lambda spec, command, _task_id: (*host_shell_invocation(command), False))
    started = time.monotonic()
    assert worker._run_watch({"cwd": str(tmp_path), "watch": "sleep 25"}, "t1") == (False, "timed out after 1s")
    assert time.monotonic() - started < 12


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell")
@pytest.mark.parametrize("trust", ["verified", "community"])
def test_a_plugin_hook_for_powershell_runs_its_script_from_the_plugin_folder(no_os_sandbox, monkeypatch, tmp_path, trust):
    from types import SimpleNamespace

    from openprogram.extensions.plugins import hooks, trust as plugin_trust

    monkeypatch.setattr(plugin_trust, "get_trust", lambda name: trust)
    monkeypatch.setattr(hooks, "_community_hook_cwd", lambda: str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_PLUGIN_HOOK_SANDBOX", "auto")
    root = tmp_path / "my plugin"
    root.mkdir()
    (root / "check.ps1").write_text("[Console]::Error.Write(($input | Out-String | ConvertFrom-Json).payload.args.content)\n"
                                    "exit 2\n", encoding="utf-8")
    (root / "check.py").write_text("import sys; sys.stderr.write(sys.argv[1]); sys.exit(2)\n", encoding="utf-8")
    entries = [{"command": "$input | & ${CLAUDE_PLUGIN_ROOT}/check.ps1; exit $LASTEXITCODE", "shell": "powershell"},
               {"command": "$input | & \"${CLAUDE_PLUGIN_ROOT}/check.ps1\"; exit $LASTEXITCODE", "shell": "powershell"},
               {"command": sys.executable, "args": ["${CLAUDE_PLUGIN_ROOT}/check.py", "a \"b\" $c"]}]
    gates = []
    ctx = SimpleNamespace(name="demo", root=str(root), gate=lambda event, gate: gates.append(gate))
    for hook in hooks.command_hooks({"tool.before": entries}, str(root)):
        assert hooks.mount(ctx, hook) == ""
    assert [gate(_event("\u4f60\u597d \u00e9")) for gate in gates] == ["\u4f60\u597d \u00e9"] * 2 + ['a "b" $c']


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell")
@pytest.mark.parametrize("shell, command", [
    ("powershell", "& '${CLAUDE_PLUGIN_ROOT}/deny.ps1' a"),
    ("powershell", "powershell -NoProfile -ExecutionPolicy Bypass -File '${CLAUDE_PLUGIN_ROOT}\\deny.ps1' a"),
    ("powershell", "${CLAUDE_PLUGIN_ROOT}/deny.ps1 a"),
    ("powershell", "$a = 'a'; ${CLAUDE_PLUGIN_ROOT}/deny.ps1 $a"),
    # Written for bash, on a computer without one.
    ("bash", "python ${CLAUDE_PLUGIN_ROOT}/deny.py a"),
    ("bash", 'python "${CLAUDE_PLUGIN_ROOT}/deny.py" a'),
])
def test_a_plugin_hook_in_powershell_finds_its_folder(no_os_sandbox, monkeypatch, tmp_path, shell, command):
    from types import SimpleNamespace

    from openprogram.extensions.plugins import hooks, trust as plugin_trust
    from openprogram.host._platform import command_shell

    powershell = command_shell.windows_powershell()
    monkeypatch.setattr(command_shell, "host_shell", lambda *args, **kwargs: powershell)
    monkeypatch.setattr(shell_hooks, "_tell_fallback_once", lambda ev: None)
    monkeypatch.setattr(plugin_trust, "get_trust", lambda name: "verified")
    monkeypatch.setenv("PATH", os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"])
    root = tmp_path / "it's a plugin"
    root.mkdir()
    (root / "deny.ps1").write_text("[Console]::Error.Write(\"denied $args\")\nexit 2\n", encoding="utf-8")
    (root / "deny.py").write_text("import sys; sys.stderr.write('denied ' + sys.argv[1]); sys.exit(2)\n", encoding="utf-8")
    gates = []
    ctx = SimpleNamespace(name="demo", root=str(root), gate=lambda event, gate: gates.append(gate))
    hook, = hooks.command_hooks({"tool.before": [{"command": command, "shell": shell}]}, str(root))
    assert hooks.mount(ctx, hook) == ""
    assert gates[0](_event()) == "denied a"


@pytest.mark.parametrize("folder, command", [
    ("it's a $x plugin", "sh '${CLAUDE_PLUGIN_ROOT}/deny.sh' a"),
    ("it's a $x plugin", "bash -c 'sh \"${CLAUDE_PLUGIN_ROOT}/deny.sh\" a'"),
    ("it's a $x plugin", "sh ${CLAUDE_PLUGIN_ROOT}/deny.sh a"),
    # The second shell splits what it expands at blanks, as every shell does.
    ("it's$x", "bash -c 'sh ${CLAUDE_PLUGIN_ROOT}/deny.sh a'"),
    ("it's$x", "eval 'sh ${CLAUDE_PLUGIN_ROOT}/deny.sh a'"),
    ("plugin", 'bash -c "sh ${CLAUDE_PLUGIN_ROOT}/deny.sh a"'),
])
def test_a_plugin_hook_in_bash_finds_its_folder(no_os_sandbox, monkeypatch, tmp_path, folder, command):
    from types import SimpleNamespace

    from openprogram.extensions.plugins import hooks, trust as plugin_trust
    from openprogram.host._platform import command_shell

    if command_shell.host_shell().is_powershell:
        pytest.skip("this computer has no bash")
    monkeypatch.setattr(plugin_trust, "get_trust", lambda name: "verified")
    root = tmp_path / folder
    root.mkdir()
    (root / "deny.sh").write_bytes(b'echo "denied $1" >&2; exit 2\n')
    gates = []
    ctx = SimpleNamespace(name="demo", root=str(root), gate=lambda event, gate: gates.append(gate))
    hook, = hooks.command_hooks({"tool.before": [{"command": command}]}, str(root))
    assert hooks.mount(ctx, hook) == ""
    assert gates[0](_event()) == "denied a"


@pytest.mark.skipif(sys.platform != "win32", reason="batch and PowerShell files are programs on Windows")
@pytest.mark.parametrize("command", ["deny", "./tools/deny.cmd", "./tools/deny-too.ps1"])
@pytest.mark.parametrize("sandbox", ["off", "auto"])
def test_an_args_hook_starts_a_script_file_as_its_program(no_os_sandbox, monkeypatch, tmp_path, command, sandbox):
    """``npx`` and ``npm`` are such batch files on Windows."""
    tools = tmp_path / "my plugin" / "tools"
    tools.mkdir(parents=True)
    (tools / "deny.cmd").write_text("@echo off\necho denied %~1 1>&2\nexit /b 2\n", encoding="utf-8")
    (tools / "deny-too.ps1").write_text("[Console]::Error.Write(\"denied $($args[0])\")\nexit 2\n", encoding="utf-8")
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])
    gate = shell_hooks.make_shell_gate(command, 60, args=["a b"], sandbox=sandbox, cwd=str(tools.parent))
    assert gate(_event()) == "denied a b"
