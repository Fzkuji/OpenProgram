"""The Windows sandbox without WSL2: what a command may write, and that nothing stays behind."""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys

import pytest

from openprogram.extensions.plugins import hooks
from openprogram.host import sandbox
from openprogram.host._platform import command_shell
from openprogram.host.backend import local
from openprogram.host.sandbox import windows_write_limit as limit

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="integrity levels are a part of Windows")


@pytest.fixture
def sandboxed(monkeypatch):
    """A computer without WSL2 whose Sandbox switch is on."""
    monkeypatch.delenv("OPENPROGRAM_WINDOWS_SANDBOX", raising=False)
    monkeypatch.setattr(sandbox.platform_environment, "windows_wsl_sandbox_reason", lambda: "no WSL2 here")
    monkeypatch.setattr(sandbox, "resolve_policy", lambda **_kw: sandbox.SandboxPolicy())
    # The test's own end removes the labels; no thread of this process does.
    monkeypatch.setattr(limit, "keep_clear", lambda: None)
    yield
    limit.release_idle(now=True)


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    (root / "sub").mkdir(parents=True)
    (root / ".git" / "hooks").mkdir(parents=True)
    (root / ".vscode").mkdir()
    (tmp_path / "outside").mkdir()
    for name in ("sub/a.txt", ".git/config", ".git/hooks/pre-commit", ".mcp.json", "tool.exe"):
        (root / name).write_text("first", encoding="utf-8")
    (tmp_path / "outside" / "o.txt").write_text("first", encoding="utf-8")
    os.link(tmp_path / "outside" / "o.txt", root / "hard.txt")
    return root


def run(command: str, cwd, timeout: float = 90):
    return local.LocalBackend().run(command, timeout=timeout, cwd=str(cwd))


def security(path) -> str:
    """Owner, access list and label of ``path`` as text."""
    library, descriptor, text = ctypes.WinDLL("advapi32"), ctypes.c_void_p(), ctypes.c_wchar_p()
    wanted = 0x1 | 0x4 | 0x10
    assert library.GetNamedSecurityInfoW(
        ctypes.c_wchar_p(str(path)), 1, wanted, None, None, None, None, ctypes.byref(descriptor)) == 0
    assert library.ConvertSecurityDescriptorToStringSecurityDescriptorW(
        descriptor, 1, wanted, ctypes.byref(text), None)
    # A label part that is there but empty says the same as none.
    return (text.value or "").removesuffix("S:NO_ACCESS_CONTROL").removesuffix("S:AI").removesuffix("S:")


def everything(root) -> dict[str, str]:
    paths = [str(root)]
    for folder, folders, files in os.walk(root):
        paths += [os.path.join(folder, name) for name in (*folders, *files)]
    return {path: security(path) for path in paths}


@windows_only
def test_a_command_writes_in_the_project_and_its_temporary_folder_only(sandboxed, project):
    done = run('"x" > new.txt; "y" > sub\\a.txt; Rename-Item sub\\a.txt b.txt; "t" > "$env:TEMP\\t.txt"; '
               'gc "$env:TEMP\\t.txt"; [Console]::Out.Write($env:TEMP)', project)
    assert done.exit_code == 0, done.stderr
    assert (project / "new.txt").exists() and (project / "sub" / "b.txt").exists()
    assert done.stdout.rstrip().endswith("openprogram-sandbox")

    for target in ("..\\outside\\o.txt", "..\\outside\\new.txt"):
        refused = run(f'"bad" > {target}', project)
        assert refused.exit_code != 0 and refused.sandbox_error == "denied"
    outside = project.parent / "outside"
    assert os.listdir(outside) == ["o.txt"] and (outside / "o.txt").read_text() == "first"


@windows_only
@pytest.mark.parametrize("command", [
    '"bad" > .git\\config', '"bad" > .git\\hooks\\pre-commit', '"bad" > .mcp.json', '"bad" > .vscode\\tasks.json',
    '"bad" > tool.exe', '"bad" > hard.txt', "Move-Item .git moved", "Move-Item .git\\hooks .git\\moved",
])
def test_what_something_outside_reads_or_runs_stays_as_it_is(sandboxed, project, command):
    assert run(command, project).exit_code != 0
    for name in (".git/config", ".git/hooks/pre-commit", ".mcp.json", "tool.exe", "hard.txt"):
        assert (project / name).read_text(encoding="utf-8") == "first"
    assert not (project / ".vscode" / "tasks.json").exists()


@windows_only
def test_the_labels_go_and_the_access_rights_are_the_same_as_before(sandboxed, project):
    before = everything(project)
    assert run('"x" > new.txt', project).exit_code == 0
    assert limit.LEVEL in security(project) and limit.LEVEL in security(project / "new.txt")
    assert limit.GUARD in security(project / ".git")

    assert limit.release_idle(now=True) == 0
    after = everything(project)
    assert {path: after[path] for path in before} == before
    assert limit.LEVEL not in after[str(project / "new.txt")]


@windows_only
def test_a_command_that_was_ended_leaves_labels_that_the_next_pass_removes(sandboxed, project):
    before = security(project)
    assert run("Start-Sleep 60", project, timeout=8).timed_out
    assert limit.LEVEL in security(project)
    assert limit.release_idle(now=True) == 0
    assert security(project) == before


@windows_only
def test_a_folder_in_use_keeps_its_labels(sandboxed, project):
    use, record = limit._hold_root(str(project), lambda path: False)
    try:
        assert limit.release_idle(now=True) == 1
        assert limit.LEVEL in security(project)
    finally:
        use.close()
    assert limit.release_idle(now=True) == 0 and not record.exists()


@windows_only
def test_a_folder_inside_another_one_keeps_the_labels_it_needs(sandboxed, project):
    """The objects of a repository are a writable root of each linked worktree."""
    objects = project / ".git" / "objects"
    objects.mkdir()
    (objects / "1").write_text("x", encoding="utf-8")
    before = everything(project)
    protected = limit._protection(str(project), sandbox.SandboxPolicy())
    outer, outer_record = limit._hold_root(str(project), protected)
    inner, inner_record = limit._hold_root(str(objects), protected)
    inner.close()
    assert limit._release_record(inner_record)
    assert limit.LEVEL in security(objects) and limit.LEVEL in security(objects / "1")

    inner, inner_record = limit._hold_root(str(objects), protected)
    outer.close()
    assert limit._release_record(outer_record)
    assert limit.LEVEL not in security(project / "sub") and limit.LEVEL in security(objects / "1")
    inner.close()
    assert limit.release_idle(now=True) == 0
    assert everything(project) == before


@windows_only
def test_the_environment_block_says_how_to_write_for_this_sandbox(sandboxed):
    from openprogram.runtime.context.prompt_assembly import environment

    inside, _, outside = environment._command_shell_note(None).partition("outside the sandbox")
    assert "PowerShell" in inside and "syntax" in inside and "sandbox.writable_roots" in inside
    assert command_shell.host_shell().name in outside
    assert sandbox.denial_backend() == "windows-integrity-level"


@windows_only
def test_python_starts_programs_and_makes_temporary_folders_inside(sandboxed, project):
    script = project / "work.py"
    script.write_text(
        "import os, subprocess, sys, tempfile\n"
        "folder = tempfile.mkdtemp()\n"
        "open(os.path.join(folder, 'x'), 'w').close()\n"
        "print(subprocess.run([sys.executable, '-c', 'print(6 * 7)'], capture_output=True, text=True).stdout)\n",
        encoding="utf-8")
    done = run(f"& '{sys.executable}' work.py", project)
    assert (done.exit_code, done.stdout.strip()) == (0, "42"), done.stderr


@windows_only
def test_a_command_whose_sandbox_cannot_be_prepared_does_not_run(sandboxed, project, monkeypatch):
    args, _shell, env, confined = local._invocation('"ran" > ran.txt', cwd=str(project))
    assert confined
    payload = json.loads(env[limit.PAYLOAD_ENV])
    env[limit.PAYLOAD_ENV] = json.dumps({**payload, "shell": r"C:\no\such\shell.exe"})
    done = subprocess.run(args, env=env, cwd=project, capture_output=True, text=True, encoding="utf-8", timeout=90)
    assert done.returncode == limit.EXIT_NOT_STARTED
    assert done.stderr.startswith(limit.FAILURE_PREFIX)
    assert sandbox.did_not_start(done.returncode, done.stderr)
    assert not sandbox.is_sandbox_denial(done.returncode, "", done.stderr, sandboxed=True)
    assert not (project / "ran.txt").exists()


@windows_only
def test_the_home_folder_and_the_system_stay_read_only(monkeypatch, tmp_path):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    for root in (tmp_path / "home", tmp_path, "C:\\", os.environ["SYSTEMROOT"], r"\\server\share\x"):
        assert limit.root_refusal(str(root)), root
    assert limit.root_refusal(str(tmp_path / "home" / "project")) is None


@windows_only
def test_a_command_approved_to_leave_runs_in_the_host_shell_without_credentials(sandboxed, project, monkeypatch):
    monkeypatch.setenv("EXAMPLE_API_KEY", "secret")
    with sandbox.escalated_policy():
        policy = sandbox._execution_policy_override.get()
        args, _shell, env, confined = local._invocation("echo hi", cwd=str(project), policy=policy)
    assert not confined and args[0] == command_shell.host_shell().path
    assert "EXAMPLE_API_KEY" not in env and limit.PAYLOAD_ENV not in env


@windows_only
def test_the_model_is_told_the_shell_and_the_switch_says_what_is_limited(sandboxed):
    shell = command_shell.resolve_shell()
    assert shell.sandboxed and shell.is_powershell and "Git Bash" in shell.syntax
    state = sandbox.ui_state(True)
    assert state["sandbox_available"] and state["sandbox_limits_writing_only"]
    assert sandbox.unavailable_policy() == "refuse"
    assert not sandbox.is_network_denial(1, "", "could not resolve host", sandboxed=True)
    assert "require_escalated" in sandbox.named_denial_text()


@windows_only
def test_what_needs_the_whole_sandbox_does_not_take_this_one(sandboxed, monkeypatch):
    assert "WSL2" in sandbox.unavailable_reason()
    with pytest.raises(sandbox.SandboxUnavailable):
        sandbox.wrap_command("echo hi", os.getcwd())
    monkeypatch.setattr(sandbox, "_config_section", lambda: {})
    hook = type("Hook", (), {"shell": "bash", "args": None})()
    assert "WSL2" in hooks._sandbox_missing(hook)
    monkeypatch.setattr(sandbox, "_config_section", lambda: {"mode": "auto"})
    assert sandbox._resolve_configured_policy(None) is None


def test_a_limit_on_domains_is_refused(monkeypatch):
    with pytest.raises(sandbox.SandboxUnavailable, match="network domain"):
        sandbox.limit_writes("x", os.getcwd(), sandbox.SandboxPolicy(network_domains=(("example.com", "allow"),)))


@pytest.mark.skipif(sys.platform == "win32", reason="other systems have a whole sandbox or none")
def test_other_systems_have_no_such_sandbox():
    assert sandbox.write_limit_reason() == "it needs Windows"
    assert not sandbox.limits_writing_only()
    assert limit.release_idle(now=True) == 0
