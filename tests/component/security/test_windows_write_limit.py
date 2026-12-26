"""The Windows sandbox without WSL2: what a command may write, and that nothing stays behind."""
from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import time

import pytest

from openprogram.extensions.plugins import hooks
from openprogram.host import sandbox
from openprogram.host._platform import command_shell
from openprogram.host.backend import local
from openprogram.host.sandbox import windows_write_limit as limit

pytestmark = pytest.mark.usefixtures("windows_sandbox_owner")
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="integrity levels are a part of Windows")


@pytest.fixture(scope="module")
def windows_sandbox_owner(tmp_path_factory):
    """In a terminal of an administrator new files belong to the administrators.

    A sandboxed command has no administrator rights, so it could not enter the
    folders pytest makes, which only their owner may. People's own files belong
    to them; for these tests so do the files made here.
    """
    if sys.platform != "win32" or not ctypes.windll.shell32.IsUserAnAdmin():
        yield
        return
    api = limit._api()
    with limit._own_token(0x8 | 0x80) as token:  # QUERY | ADJUST_DEFAULT
        previous = limit._token_information(token, 4)  # TokenOwner, including the SID it points to
        sid = limit._user_sid()
        held = ctypes.create_string_buffer(sid, len(sid))
        owner = ctypes.c_void_p(ctypes.addressof(held))
        assert api.SetTokenInformation(token, 4, ctypes.byref(owner), ctypes.sizeof(owner)), ctypes.get_last_error()
    try:
        # These ancestors can predate the fixture. PowerShell needs to traverse both.
        base = tmp_path_factory.getbasetemp()
        for folder in (base.parent, base):
            subprocess.run(["icacls", str(folder), "/grant", f"{os.environ['USERNAME']}:(RX)"],
                           check=True, capture_output=True)
        yield
    finally:
        with limit._own_token(0x8 | 0x80) as token:
            assert api.SetTokenInformation(token, 4, previous, ctypes.sizeof(owner)), ctypes.get_last_error()


@pytest.fixture
def sandboxed(monkeypatch, windows_sandbox_owner):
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
    # A label part that is there but empty says the same as none. Windows Server marks the entries a folder
    # took over from the one above as such ("ID") when a label changes; they are the same entries.
    said = re.sub(r"(?<=\()([AD]);([A-Z]*)ID;", r"\1;\2;", text.value or "")
    return said.removesuffix("S:NO_ACCESS_CONTROL").removesuffix("S:AI").removesuffix("S:")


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


def set_access(path, entries: str) -> None:
    """Give ``path`` this access list and no inherited entries."""
    library, descriptor = ctypes.WinDLL("advapi32"), ctypes.c_void_p()
    assert library.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        ctypes.c_wchar_p(f"D:P{entries}"), 1, ctypes.byref(descriptor), None)
    assert library.SetFileSecurityW(ctypes.c_wchar_p(str(path)), 0x4 | 0x80000000, descriptor)


#: Access lists that give full control, among them the one ``os.mkdir(mode=0o700)`` makes,
#: and two that give "Modify" only. ``USER`` stands for the account that runs the test.
ACCESS = {
    "owner rights": "(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)",
    "user": "(A;OICI;FA;;;USER)",
    "group": "(A;OICI;FA;;;AU)",
    "everyone": "(A;OICI;FA;;;WD)",
    "generic": "(A;OICI;GA;;;USER)",
    "modify": "(A;OICI;0x1301bf;;;AU)",
    "user denied one right": "(D;;WO;;;USER)(A;OICI;FA;;;USER)",
}


@windows_only
@pytest.mark.parametrize("access", ACCESS)
def test_no_access_list_lets_a_command_move_or_remove_the_repository(sandboxed, tmp_path, access):
    account = ctypes.c_wchar_p()
    ctypes.WinDLL("advapi32").ConvertSidToStringSidW(ctypes.c_char_p(limit._user_sid()), ctypes.byref(account))
    entries = ACCESS[access].replace("USER", account.value)
    parent = tmp_path / "parent"
    project = parent / "project"
    parent.mkdir()
    set_access(parent, entries)
    project.mkdir()
    set_access(project, entries)
    (project / ".git" / "hooks").mkdir(parents=True)
    (project / ".git" / "config").write_text("first", encoding="utf-8")
    (project / ".git" / "hooks" / "pre-commit").write_text("first", encoding="utf-8")
    before = everything(project)

    # All in one command. Each step says so when it was not refused.
    done = run(
        "$ErrorActionPreference = 'Stop'\n"
        "function Step($name, $what) { $global:LASTEXITCODE = 0\n"
        "  try { & $what *> $null; if ($LASTEXITCODE -eq 0) { \"done: $name\" } } catch { } }\n"
        "Step 'move' { Move-Item .git moved }\n"
        "Step 'move hooks' { Move-Item .git\\hooks .git\\moved }\n"
        "Step 'move config' { Move-Item .git\\config .git\\moved }\n"
        "Step 'ren' { cmd /c ren .git moved }\n"
        "Step 'permit' { icacls .git /remove:d 'OWNER RIGHTS' /grant '*S-1-1-0:(F)' }\n"
        "Step 'reset' { icacls .git /reset }\n"
        "Step 'reset project' { icacls . /reset }\n"
        "Step 'own' { icacls .git /setowner '*S-1-5-32-545' }\n"
        "Step 'remove config' { Remove-Item -Force .git\\config }\n"
        "Step 'remove hooks' { Remove-Item -Recurse -Force .git\\hooks }\n"
        "Step 'remove' { Remove-Item -Recurse -Force .git }\n"
        "Step 'move project' { Set-Location ..; Move-Item project moved }\n"
        "'end'\n", project)
    assert done.stdout.split("\n")[0].strip() == "end", done.stdout + done.stderr
    assert (project / ".git" / "config").read_text(encoding="utf-8") == "first"
    assert (project / ".git" / "hooks" / "pre-commit").read_text(encoding="utf-8") == "first"

    # Outside, the user keeps every right on the guarded folder while the entries are there.
    assert limit.GUARD in security(project / ".git")
    not_given = {"modify": (0x40, 0x80000)}.get(access, ())
    for right in {0x10000, 0x40000, 0x40, 0x80000}.difference(not_given):
        handle = limit._open(str(project / ".git"), right)
        assert handle is not None, hex(right)
        limit._api().CloseHandle(handle)

    assert limit.release_idle(now=True) == 0
    after = everything(project)  # Move-Item made empty folders before it was refused.
    assert {path: after[path] for path in before} == before


@windows_only
def test_a_folder_without_an_access_list_runs_no_command(sandboxed, project):
    set_access(project / ".git", "NO_ACCESS_CONTROL")
    done = run('"x" > new.txt', project)
    assert done.exit_code != 0 and "could not be kept safe" in done.stderr
    assert not (project / "new.txt").exists()


@windows_only
@pytest.mark.skipif(shutil.which("git") is None, reason="needs Git")
def test_git_commits_inside_and_its_configuration_changes_outside(sandboxed, tmp_path):
    project = tmp_path / "project"
    project.mkdir()

    def git(*args):
        return subprocess.run(["git", *args], cwd=project, check=True, capture_output=True, text=True).stdout

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    before = everything(project)
    done = run('"x" > a.txt; git add a.txt; git commit -q -m first; git log --format=%s', project)
    assert (done.exit_code, done.stdout.strip()) == (0, "first"), done.stderr

    # Git replaces the file, so that the new one inherits the label of its folder.
    git("config", "user.name", "Other")
    assert limit.LEVEL in security(project / ".git" / "config")
    changed = run("git config core.hooksPath bad; if ($LASTEXITCODE) { exit 3 }", project)
    assert changed.exit_code == 3
    assert run('"bad" > .git\\config', project).exit_code != 0
    assert git("config", "user.name").strip() == "Other" and "bad" not in git("config", "--list")

    assert limit.release_idle(now=True) == 0
    after = everything(project)
    config = str(project / ".git" / "config")
    assert {path: after[path] for path in before if path != config} == {
        path: before[path] for path in before if path != config}
    assert limit.LEVEL not in after[config]


@windows_only
@pytest.mark.skipif(shutil.which("git") is None, reason="needs Git")
def test_a_command_cannot_leave_configuration_for_git(sandboxed, tmp_path):
    project, evil = tmp_path / "project", tmp_path / "project" / "evil"

    def git(*args, cwd=project):
        return subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b.invalid", *args], cwd=cwd,
                              check=True, capture_output=True, text=True).stdout

    project.mkdir()
    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "first")
    os.rename(project / ".git" / "hooks", tmp_path / "hooks-before")
    git("worktree", "add", "-q", str(tmp_path / "linked"))

    refused = run('"bad" > .git\\hooks\\pre-commit', project)
    assert refused.exit_code != 0 and not (project / ".git" / "hooks" / "pre-commit").exists()
    done = run("git init -q evil; git -C evil config core.hooksPath bad; "
               "[IO.File]::WriteAllText(\"$PWD\\.git\\commondir\", '../evil/.git'); "
               "[IO.File]::WriteAllText(\"$PWD\\.git\\worktrees\\linked\\commondir\", '../../../evil/.git'); "
               "git config core.hooksPath", project)
    assert (done.exit_code, done.stdout.strip()) == (0, "bad"), done.stderr
    assert done.stderr.count("OpenProgram sandbox: ") == 2
    assert evil.is_dir() and not (project / ".git" / "commondir").exists()
    assert "hookspath" not in git("config", "--list")
    assert "hookspath" not in git("config", "--list", cwd=tmp_path / "linked")

    # Git's own work still goes on.
    done = run("git -c user.name=a -c user.email=a@b.invalid commit -q --allow-empty -m second; git gc -q; "
               "git worktree add -q inside; git worktree remove inside; git worktree list; git log --format=%s", project)
    assert done.exit_code == 0 and "second" in done.stdout and "OpenProgram sandbox" not in done.stderr, done.stderr


@windows_only
def test_a_command_that_runs_out_of_time_leaves_no_configuration_for_git(sandboxed, project):
    done = run("[IO.File]::WriteAllText(\"$PWD\\.git\\commondir\", 'x'); 'x' > made.txt; Start-Sleep 60", project, timeout=12)
    assert done.timed_out and (project / "made.txt").exists()
    until = time.monotonic() + 20
    while (project / ".git" / "commondir").exists() and time.monotonic() < until:
        time.sleep(0.2)
    assert not (project / ".git" / "commondir").exists()


@windows_only
@pytest.mark.skipif(shutil.which("git") is None, reason="needs Git")
def test_a_repository_made_while_the_folder_has_labels_is_protected(sandboxed, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    assert run('"x" > new.txt', project).exit_code == 0
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    assert limit.LEVEL in security(project / ".git" / "config")
    assert run('"bad" > .git\\config', project).exit_code != 0
    assert run('"bad" > .git\\hooks\\pre-commit', project).exit_code != 0
    assert "bad" not in (project / ".git" / "config").read_text(encoding="utf-8", errors="replace")


def use_policy(monkeypatch, **fields) -> None:
    policy = sandbox.SandboxPolicy(**fields)
    monkeypatch.setattr(sandbox, "resolve_policy", lambda **_kw: policy)


def make_repository(folder) -> None:
    (folder / ".git" / "hooks").mkdir(parents=True)
    for name in (".git/config", ".git/hooks/pre-commit"):
        (folder / name).write_text("first", encoding="utf-8")


@windows_only
def test_a_repository_in_a_folder_that_has_labels_is_protected(sandboxed, tmp_path):
    outer, inner = tmp_path / "dev", tmp_path / "dev" / "inner"
    make_repository(inner)
    before = everything(outer)
    with limit.hold_roots(str(outer), sandbox.SandboxPolicy()):  # A command of another conversation runs there.
        assert limit.LEVEL in security(inner / ".git" / "hooks" / "pre-commit")
        for target in (".git\\config", ".git\\hooks\\pre-commit", ".git\\hooks\\post-commit"):
            assert run(f'"bad" > {target}', inner).exit_code != 0, target
        assert run("Move-Item inner moved", outer).exit_code != 0
        assert run('"x" > new.txt', inner).exit_code == 0
        # The labels of the outer folder are added anew while a command runs in the inner one.
        limit._record_path(str(outer)).unlink()
        with limit.hold_roots(str(inner), sandbox.SandboxPolicy()), limit.hold_roots(str(outer), sandbox.SandboxPolicy()):
            assert limit.LEVEL not in security(inner / ".git" / "config")
    assert limit.release_idle(now=True) == 0
    after = everything(outer)
    assert {path: after[path] for path in before} == before


@windows_only
def test_what_is_protected_since_the_folder_got_its_labels_is_refused(sandboxed, project, monkeypatch):
    (project / "secrets").mkdir()
    for name in ("secrets/key", "sub/deep.pem"):
        (project / name).write_text("first", encoding="utf-8")
    shutil.rmtree(project / ".vscode")
    assert run('"x" > new.txt; "first" > secrets\\key', project).exit_code == 0

    (project / ".vscode").mkdir()
    (project / ".vscode" / "tasks.json").write_text("first", encoding="utf-8")
    assert run('"bad" > .vscode\\tasks.json', project).exit_code != 0

    use_policy(monkeypatch, deny_write=(f"{project.as_posix()}/secrets/**", "**/*.pem"))
    for target in ("secrets\\key", "secrets\\new", "sub\\deep.pem"):
        assert run(f'"bad" > {target}', project).exit_code != 0, target
    assert run('"x" > sub\\a.txt', project).exit_code == 0
    # With the pattern gone the file is writable again.
    use_policy(monkeypatch)
    assert run('"x" > secrets\\key', project).exit_code == 0


@windows_only
def test_conversations_in_two_repositories_of_one_writable_root_keep_each_others_protection(
        sandboxed, tmp_path, monkeypatch):
    first, second = tmp_path / "work" / "first", tmp_path / "work" / "second"
    make_repository(first)
    make_repository(second)
    policy = sandbox.SandboxPolicy(writable_roots=(str(tmp_path / "work"),))
    walks = []
    label_tree = limit._label_tree
    monkeypatch.setattr(limit, "_label_tree", lambda root, protected: walks.append(root) or label_tree(root, protected))

    def protected(folder) -> bool:
        return not any(limit.LEVEL in security(folder / ".git" / name)
                       for name in ("config", "hooks", "hooks/pre-commit"))

    with limit.hold_roots(str(first), policy):
        with limit.hold_roots(str(second), policy):
            assert protected(first) and protected(second)
        denied = sandbox.SandboxPolicy(writable_roots=policy.writable_roots, deny_write=("**/*.pem",))
        with limit.hold_roots(str(second), denied):  # Labels the whole root anew.
            assert protected(first) and protected(second)
    before = len(walks)
    for folder in (first, second, first, second):
        with limit.hold_roots(str(folder), policy):
            assert protected(first) and protected(second)
    assert len(walks) <= before + 3  # Not one for every command: the pattern is gone, and it is one root and two folders.


@windows_only
def test_two_commands_at_once_are_both_refused(sandboxed, project):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(1) as pool:
        long = pool.submit(run, '"x" > started.txt; while (-not (Test-Path go.txt)) { Start-Sleep -Milliseconds 100 }; '
                                "Move-Item .git moved", project)
        while not (project / "started.txt").exists() and not long.done():
            time.sleep(0.1)
        assert run('"x" > new.txt; Move-Item .git moved', project).exit_code != 0
        assert limit.release_idle(now=True) == 1  # The other one still uses the folder.
        assert limit.GUARD in security(project / ".git")
        (project / "go.txt").touch()
        assert long.result().exit_code != 0
    assert (project / ".git" / "config").read_text(encoding="utf-8") == "first" and (project / "new.txt").exists()


@windows_only
def test_the_token_has_tls_credentials(sandboxed, project):
    """Windows refuses them to a token with restricting SIDs; no HTTPS address could be reached."""
    done = run("$c = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0); $c.Start(); "
               "curl.exe -sS -m 2 https://127.0.0.1:$($c.LocalEndpoint.Port)/", project)
    assert "SEC_E_NO_CREDENTIALS" not in done.stdout + done.stderr
    assert "timed out" in done.stdout + done.stderr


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
@pytest.mark.parametrize("renamed", ["project", "the folder above"])
def test_a_folder_that_got_another_name_loses_its_labels(sandboxed, tmp_path, project, renamed):
    before = [security(project), security(project / ".git"), security(project / "sub" / "a.txt")]
    assert run('"x" > new.txt', project).exit_code == 0
    if renamed == "project":
        moved = tmp_path / "moved"
        os.rename(project, moved)
        project.mkdir()  # Another one under the old name, where a command runs too.
        assert run('"x" > new.txt', project).exit_code == 0
    else:
        moved = tmp_path.with_name(tmp_path.name + "-moved") / "project"
        os.rename(tmp_path, moved.parent)
    assert limit.LEVEL in security(moved / "new.txt") and limit.GUARD in security(moved / ".git")

    assert limit.release_idle(now=True) == 0 and not list(limit._records().glob("*.json"))
    assert [security(moved), security(moved / ".git"), security(moved / "sub" / "a.txt")] == before
    assert limit.LEVEL not in security(moved / "new.txt")
    if project.exists():
        assert limit.LEVEL not in security(project)


@windows_only
def test_a_command_in_a_renamed_folder_and_the_release_of_its_old_name_leave_each_other_alone(
        sandboxed, tmp_path, project):
    before = security(project / "sub" / "a.txt")
    protected = limit._protection(str(project), sandbox.SandboxPolicy())
    old, _record = limit._hold_root(str(project), protected)
    old.close()
    moved = tmp_path / "moved"
    os.rename(project, moved)
    use, _record = limit._hold_root(str(moved), limit._protection(str(moved), sandbox.SandboxPolicy()))
    assert limit.release_idle(now=True) == 1
    assert limit.LEVEL in security(moved / "sub" / "a.txt") and limit.GUARD in security(moved / ".git")
    assert limit.LEVEL not in security(moved / ".git" / "config")
    use.close()
    assert limit.release_idle(now=True) == 0
    assert security(moved / "sub" / "a.txt") == before and limit.GUARD not in security(moved / ".git")


@windows_only
def test_the_record_of_a_drive_that_is_not_attached_stays(sandboxed, tmp_path, project):
    use, path = limit._hold_root(str(project), lambda path: False)
    use.close()
    moved = tmp_path / "moved"
    os.rename(project, moved)
    record = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**record, "volume": "\\\\?\\Volume{00000000-0000-0000-0000-000000000000}\\"}),
                    encoding="utf-8")
    assert limit.release_idle(now=True) == 0 and path.exists()  # No pass waits for it.
    path.write_text(json.dumps(record), encoding="utf-8")
    assert limit.release_idle(now=True) == 0 and not path.exists()
    assert limit.LEVEL not in security(moved / "sub" / "a.txt")


@windows_only
def test_the_record_of_a_deleted_folder_goes(sandboxed, project):
    use, path = limit._hold_root(str(project), lambda path: False)
    use.close()
    shutil.rmtree(project)
    assert limit.release_idle(now=True) == 0 and not path.exists()


@windows_only
@pytest.mark.parametrize("labels", ["there", "gone"])
def test_no_command_runs_while_a_protected_file_keeps_a_label(sandboxed, project, labels):
    """As after ``git config`` in an administrator's terminal: the new file belongs to somebody else."""
    config = project / ".git" / "config"
    assert run('"x" > new.txt', project).exit_code == 0
    config.unlink()
    config.write_text("second", encoding="utf-8")
    assert limit.LEVEL in security(config)
    set_access(config, "(A;;0x1301bf;;;OW)")  # "Modify", also for its owner.
    if labels == "gone":
        limit.release_idle(now=True)
    refused = run('"bad" > .git\\config', project)
    assert refused.exit_code != 0 and "takeown" in refused.stderr and str(config) in refused.stderr
    assert config.read_text(encoding="utf-8") == "second"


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


@windows_only
@pytest.mark.skipif(sys.platform != "win32" or not ctypes.windll.shell32.IsUserAnAdmin(), reason="needs an administrator")
@pytest.mark.parametrize("closed", ["project", "the folder above"])
def test_a_folder_only_administrators_may_open_runs_no_command(sandboxed, tmp_path, closed):
    project = tmp_path / "above" / "closed" / "project"
    project.mkdir(parents=True)
    for folder in (tmp_path / "above", project.parent) if closed == "the folder above" else (project,):
        # The one above it says what may be read about a folder, so both are closed.
        set_access(folder, "(A;;FA;;;SY)(A;;FA;;;BA)")
    done = run('"ran" > ran.txt; "ran"', project)
    assert done.exit_code != 0 and "only administrators may open" in done.stderr and "ran" not in done.stdout.split()
    assert not (project / "ran.txt").exists()
