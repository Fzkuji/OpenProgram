"""A user's hook: which shell runs it, and in which encoding it is spoken to."""
from __future__ import annotations

import subprocess
import sys
import types

import pytest

from openprogram.host._platform import command_shell
from openprogram.host._platform.command_shell import ShellProfile
from openprogram.runtime.events import shell_hooks


def _event(text: str = "写入 /tmp/x"):
    return types.SimpleNamespace(
        id="e1", ts=1.0, type="tool.before", origin="test",
        payload={"note": text}, metadata={},
    )


@pytest.fixture
def launched(monkeypatch):
    calls: list[dict] = []

    def run(args, **kwargs):
        calls.append({"args": args, **kwargs})
        return subprocess.CompletedProcess(args, 2, stdout="", stderr="不允许\n")

    monkeypatch.setattr("openprogram.host._platform.process_ownership.run_with_deadline", run)
    return calls


def test_windows_hook_runs_in_powershell_without_git_bash(monkeypatch, launched):
    monkeypatch.setattr(shell_hooks.sys, "platform", "win32")
    monkeypatch.setattr(command_shell, "host_shell",
                        lambda platform=None: ShellProfile("powershell51", "powershell.exe", "path"))
    monkeypatch.setattr(
        "openprogram.host._platform.process_ownership.no_window_creation_flags", lambda: 0x08000000,
    )

    reason = shell_hooks.make_shell_gate("python check.py; exit 2")(_event())

    call = launched[0]
    assert call["args"][0] == "powershell.exe" and call["shell"] is False
    source = call["env"]["OPENPROGRAM_INTERNAL_SHELL_COMMAND"]
    assert "\npython check.py; exit 2\n" in source
    assert "exit $LASTEXITCODE" in source
    assert call["creationflags"] == 0x08000000
    assert call["encoding"] == "utf-8"
    assert reason == "不允许"


def test_windows_hook_runs_in_git_bash_when_installed(monkeypatch, launched):
    monkeypatch.setattr(shell_hooks.sys, "platform", "win32")
    monkeypatch.setattr(command_shell, "host_shell",
                        lambda platform=None: ShellProfile("git-bash", r"C:\Git\bin\bash.exe", "install"))

    shell_hooks.make_shell_gate("./check.sh || exit 2")(_event())

    call = launched[0]
    assert call["args"][:2] == [r"C:\Git\bin\bash.exe", "-c"] and call["shell"] is False
    assert call["env"]["OPENPROGRAM_INTERNAL_SHELL_COMMAND"] == "./check.sh || exit 2"


def test_posix_hook_keeps_the_system_shell_and_speaks_utf8(monkeypatch, launched):
    monkeypatch.setattr(shell_hooks.sys, "platform", "darwin")

    shell_hooks.make_shell_gate("cat >&2; exit 2")(_event())

    call = launched[0]
    assert call["args"] == "cat >&2; exit 2" and call["shell"] is True
    assert call["env"] is None and call["creationflags"] == 0
    assert (call["encoding"], call["errors"]) == ("utf-8", "replace")
    assert "写入" in call["input"]


@pytest.mark.skipif(sys.platform == "win32", reason="runs the POSIX system shell")
def test_gate_denies_with_the_hooks_own_words():
    gate = shell_hooks.make_shell_gate("cat >&2; exit 2")
    assert "写入 /tmp/x" in gate(_event())
    assert shell_hooks.make_shell_gate("exit 0")(_event()) is None
    assert shell_hooks.make_shell_gate("exit 3")(_event()) is None


# -- a hook says which shell it is written for -------------------------------

GIT_BASH = ShellProfile("git-bash", r"C:\Git\bin\bash.exe", "install")
WINDOWS_POWERSHELL = ShellProfile("powershell51", "powershell.exe", "path", edition="5.1")


@pytest.fixture
def windows_host(monkeypatch):
    monkeypatch.setattr(shell_hooks.sys, "platform", "win32")
    monkeypatch.setattr(
        "openprogram.host._platform.process_ownership.no_window_creation_flags", lambda: 0,
    )
    told = []
    monkeypatch.setattr("openprogram.runtime.events.bus.emit_ws_frame", told.append)
    monkeypatch.setattr(shell_hooks, "_told", set())
    # Looking a program up on PATH as Windows does needs Windows.
    monkeypatch.setattr("openprogram.host._platform.terminal.executable_cmd", list)

    def use(profile):
        monkeypatch.setattr(command_shell, "host_shell", lambda platform=None: profile)
    use.told = told
    return use


def test_a_powershell_hook_runs_in_powershell_beside_git_bash(monkeypatch, launched, windows_host):
    windows_host(GIT_BASH)
    monkeypatch.setattr(command_shell, "windows_powershell", lambda environ=None: WINDOWS_POWERSHELL)
    shell_hooks.make_shell_gate("if (Test-Path .env) { exit 2 }", shell="powershell")(_event())
    assert launched[0]["args"][0] == "powershell.exe"
    assert windows_host.told == []


@pytest.mark.parametrize("available", [True, False], ids=["sandbox", "no sandbox"])
def test_a_posix_powershell_hook_keeps_its_source_beside_a_sandbox(monkeypatch, launched, available):
    """The source travels in a variable: neither removing the credentials nor
    the sandbox's own list of variables may drop it, or the gate allows."""
    from openprogram.host import sandbox

    policies = []

    def wrap(command, cwd, policy=None, **_kwargs):
        policies.append(policy)
        if not available:
            raise sandbox.SandboxUnavailable("none here")
        return ["sandboxed", command], False

    monkeypatch.setattr(shell_hooks.sys, "platform", "linux")
    monkeypatch.setattr("shutil.which", lambda name, *args, **kwargs: "/usr/bin/pwsh")
    monkeypatch.setattr(sandbox, "wrap_command", wrap)
    monkeypatch.setenv("DEMO_API_KEY", "secret")
    shell_hooks.make_shell_gate("Write-Error no; exit 2", shell="powershell", sandbox="auto")(_event())

    call = launched[0]
    assert (call["args"][0] == "sandboxed") is available
    for env in (call["env"], sandbox.child_env(policies[0], call["env"])):
        assert any("Write-Error no; exit 2" in value for value in env.values())
        assert "DEMO_API_KEY" not in env


def test_args_run_the_program_directly_without_a_shell(launched, windows_host):
    windows_host(WINDOWS_POWERSHELL)
    shell_hooks.make_shell_gate("python", args=["check.py", "a b"])(_event())
    call = launched[0]
    assert call["args"] == ["python", "check.py", "a b"] and call["shell"] is False
    assert windows_host.told == []


def test_args_run_directly_on_posix_too(monkeypatch, launched):
    monkeypatch.setattr(shell_hooks.sys, "platform", "darwin")
    shell_hooks.make_shell_gate("/usr/bin/python3", args=["check.py"])(_event())
    assert launched[0]["args"] == ["/usr/bin/python3", "check.py"] and launched[0]["shell"] is False


def test_a_bash_hook_without_bash_runs_in_powershell_and_says_so_once(launched, windows_host):
    windows_host(WINDOWS_POWERSHELL)
    gate = shell_hooks.make_shell_gate("test -f .env && exit 2")
    first = _event()
    first.metadata = {"session": "s1"}
    gate(first)
    gate(first)
    other = _event()
    other.metadata = {"session": "s2"}
    gate(other)
    assert all(call["args"][0] == "powershell.exe" for call in launched)
    told = [frame["data"]["session_id"] for frame in windows_host.told]
    assert told == ["s1", "s2"]
    assert "Install Git for Windows" in windows_host.told[0]["data"]["message"]
    assert '"shell": "powershell"' in windows_host.told[0]["data"]["message"]


def test_a_hook_that_times_out_still_allows(monkeypatch, windows_host):
    windows_host(GIT_BASH)

    def slow(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs.get("timeout"))

    monkeypatch.setattr("openprogram.host._platform.process_ownership.run_with_deadline", slow)
    assert shell_hooks.make_shell_gate("sleep 99", 1, shell="powershell")(_event()) is None


def test_config_entries_carry_their_shell_and_args():
    class Bus:
        def __init__(self):
            self.gates = []

        def subscribe_gate(self, event_type, gate, name=None):
            self.gates.append(gate)

        def subscribe(self, fn, types=None):
            self.gates.append(fn)

    bus = Bus()
    count = shell_hooks.install_config_hooks(bus, {"tool.before": [
        {"command": "a", "shell": "powershell"},
        {"command": "python", "args": ["x.py"]},
        {"command": "b", "args": "not a list"},
    ]})
    assert count == 2


def test_settings_check_the_shell_and_args_of_a_hook():
    from openprogram.state.settings import _validate_hooks
    assert _validate_hooks({"tool.before": [{"command": "a", "shell": "powershell"}]}) is None
    assert _validate_hooks({"tool.before": [{"command": "a", "args": ["b"]}]}) is None
    assert "shell" in _validate_hooks({"tool.before": [{"command": "a", "shell": "cmd"}]})
    assert "args" in _validate_hooks({"tool.before": [{"command": "a", "args": "b"}]})


WSL_BASH = ShellProfile("wsl-bash", "/bin/bash", "sandbox", sandboxed=True)


@pytest.fixture
def wsl_sandbox(monkeypatch, windows_host):
    """A Windows host with Git Bash whose sandbox is bash inside WSL2; gives the commands it was asked to run."""
    from openprogram.host import sandbox

    windows_host(GIT_BASH)
    wrapped = []
    monkeypatch.setattr(command_shell, "resolve_shell", lambda *a, **k: WSL_BASH)
    monkeypatch.setattr(command_shell, "windows_powershell", lambda environ=None: WINDOWS_POWERSHELL)
    monkeypatch.setattr(sandbox, "wrap_command",
                        lambda command, cwd, policy=None, **_k: (wrapped.append(command) or ["wsl.exe", command], False))
    return wrapped


def test_a_powershell_hook_never_reaches_the_bash_of_the_sandbox(launched, wsl_sandbox):
    """Automatic falls back to the host's PowerShell; required denies, since nothing else may run the hook."""
    shell_hooks.make_shell_gate("Write-Error no; exit 2", shell="powershell", sandbox="auto")(_event())
    assert launched[0]["args"][0] == "powershell.exe"
    assert "Write-Error no" in launched[0]["env"]["OPENPROGRAM_INTERNAL_SHELL_COMMAND"]
    denied = shell_hooks.make_shell_gate("exit 0", shell="powershell", sandbox="required")(_event())
    assert "not in PowerShell" in denied
    assert len(launched) == 1 and wsl_sandbox == []


def test_args_are_quoted_for_the_shell_of_the_sandbox(launched, wsl_sandbox):
    shell_hooks.make_shell_gate("python3", args=["check.py", "a b", "$HOME", r"x\y"], sandbox="required")(_event())
    assert wsl_sandbox == [r"python3 check.py 'a b' '$HOME' 'x\y'"]


@pytest.mark.parametrize("hook, runs", [
    ({"command": "${CLAUDE_PLUGIN_ROOT}/check.sh"}, "'/mnt/c/my plugins/demo'/check.sh"),
    ({"command": "sh '${CLAUDE_PLUGIN_ROOT}/check.sh'"}, "sh '/mnt/c/my plugins/demo/check.sh'"),
    ({"command": "python3", "args": ["${CLAUDE_PLUGIN_ROOT}/check.py", "a b"]},
     "python3 '/mnt/c/my plugins/demo/check.py' 'a b'"),
    ({"command": "python3", "args": ["x.py", "${CLAUDE_PLUGIN_DATA}/state.json"]}, "python3 x.py /mnt/c/data/state.json"),
    ({"command": "python3 x.py '${CLAUDE_PLUGIN_DATA}/state.json'"}, "python3 x.py '/mnt/c/data/state.json'"),
])
def test_a_plugin_hook_finds_its_folder_inside_wsl(launched, wsl_sandbox, monkeypatch, tmp_path, hook, runs):
    from openprogram.extensions.plugins import hooks, trust

    root = "C:\\my plugins\\demo"
    monkeypatch.setattr(trust, "get_trust", lambda name: "community")
    monkeypatch.setattr(hooks, "_sandbox_missing", lambda hook: "")
    monkeypatch.setattr(hooks, "_community_hook_cwd", lambda: str(tmp_path))
    monkeypatch.setattr("openprogram.host._platform.environment.windows_path_to_wsl",
                        lambda path: "/mnt/c/my plugins/demo" if path == root else "/mnt/c/data")
    gates = []
    ctx = types.SimpleNamespace(name="demo", root=root, gate=lambda event, gate: gates.append(gate))
    made, = hooks.command_hooks({"tool.before": [hook]}, root)
    assert hooks.mount(ctx, made) == ""
    gates[0](_event())
    folder = "'/mnt/c/my plugins/demo'"
    assert wsl_sandbox == [f"export CLAUDE_PLUGIN_ROOT={folder} PLUGIN_ROOT={folder} "
                           f"CLAUDE_PLUGIN_DATA=/mnt/c/data\n{runs}"]
    assert launched[0]["args"][0] == "wsl.exe"


def test_a_plugin_folder_wsl_cannot_name_denies(launched, wsl_sandbox, monkeypatch):
    def refused(path):
        raise RuntimeError("could not translate")

    monkeypatch.setattr("openprogram.host._platform.environment.windows_path_to_wsl", refused)
    gate = shell_hooks.make_shell_gate("exit 0", sandbox="required", placed=lambda root, data: (root, None),
                                       extra_env={"CLAUDE_PLUGIN_ROOT": "C:\\demo"})
    assert "could not translate" in gate(_event())
    assert launched == [] and wsl_sandbox == []
