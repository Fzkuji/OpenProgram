"""Files run outside the sandbox stay read-only inside it (host.sandbox.protected_writes)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

import pytest

from openprogram.host import sandbox
from openprogram.host.sandbox import SandboxPolicy, _bwrap_args, protected_writes, recoverable_delete, repository_watch


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A fake home with a state folder, a login agent folder and a repository."""
    root = tmp_path / "home"
    (root / ".openprogram" / "worktrees" / "w1").mkdir(parents=True)
    (root / "Library" / "LaunchAgents").mkdir(parents=True)
    (root / ".zshrc").write_text("# rc\n")
    repo = root / "project"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("USERPROFILE", str(root))
    monkeypatch.setenv("APPDATA", str(root / "AppData" / "Roaming"))
    monkeypatch.setenv("OPENPROGRAM_HOME", str(root / ".openprogram"))
    return root.resolve()


def _policy() -> SandboxPolicy:
    return SandboxPolicy()


def test_direct_writes_refuse_startup_files_state_and_repository_git(home):
    roots = [str(home)]
    assert protected_writes.denial(str(home / ".zshrc"), str(home), roots)
    assert protected_writes.denial(str(home / ".openprogram" / "config.json"), str(home), roots)
    assert protected_writes.denial(str(home / "Library" / "LaunchAgents" / "x.plist"), str(home), roots)
    repo = home / "project"
    assert protected_writes.denial(str(repo / ".git" / "hooks" / "pre-commit"), str(repo), [str(repo)])
    assert protected_writes.denial(str(repo / ".git" / "config"), str(repo), [str(repo)])
    assert protected_writes.denial(str(repo / ".vscode" / "tasks.json"), str(repo), [str(repo)])
    assert protected_writes.denial(str(repo / "src" / "app.py"), str(repo), [str(repo)]) is None
    assert protected_writes.denial(str(repo / ".git" / "HEAD"), str(repo), [str(repo)]) is None


def test_a_worktree_inside_the_state_folder_stays_writable_but_keeps_name_rules(home):
    worktree = str(home / ".openprogram" / "worktrees" / "w1")
    assert protected_writes.denial(os.path.join(worktree, "main.py"), worktree, [worktree]) is None
    assert protected_writes.denial(os.path.join(worktree, ".bashrc"), worktree, [worktree])
    sibling = str(home / ".openprogram" / "worktrees" / "other.txt")
    assert protected_writes.denial(sibling, worktree, [worktree])


@pytest.mark.skipif(os.name != "nt", reason="Windows startup locations")
@pytest.mark.parametrize("path", [
    r"AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup\x.cmd",
    r"appdata\roaming\microsoft\windows\start menu\programs\STARTUP\x.cmd",
    r"Documents\WindowsPowerShell\Microsoft.PowerShell_profile.ps1",
    r"Documents\PowerShell\Modules\Added\Added.psm1",
    ".BASHRC",
    ".bashrc::$DATA",
    r"project\.VSCode\tasks.json",
    r"project\.git\HOOKS\pre-commit",
])
def test_windows_startup_locations_are_refused_in_any_spelling(home, path):
    cwd = str(home / "project")
    assert protected_writes.denial(str(home / path), cwd, [str(home)])


@pytest.mark.skipif(os.name != "nt", reason="Windows startup locations")
def test_the_documents_folder_is_protected_where_windows_keeps_it(home, monkeypatch, tmp_path):
    moved = tmp_path / "OneDrive" / "Documents"
    folders = {protected_writes._CSIDL_DOCUMENTS: str(moved), protected_writes._CSIDL_STARTUP: ""}
    monkeypatch.setattr(protected_writes, "_windows_folder", folders.__getitem__)
    roots = [str(tmp_path)]
    assert protected_writes.denial(str(moved / "PowerShell" / "profile.ps1"), str(home), roots)
    assert protected_writes.denial(str(moved / "notes.txt"), str(home), roots) is None
    assert protected_writes.denial(str(home / "AppData" / "Roaming" / "Tool" / "state.json"), str(home), roots) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows startup locations")
def test_windows_names_its_documents_and_startup_folders():
    for folder in (protected_writes._CSIDL_DOCUMENTS, protected_writes._CSIDL_STARTUP):
        assert os.path.isabs(protected_writes._windows_folder(folder))


@pytest.mark.skipif(os.name != "nt", reason="the WSL2 sandbox")
def test_the_wsl_sandbox_mounts_the_startup_folder_read_only(home):
    startup = home / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    startup.mkdir(parents=True)
    trees, _names = protected_writes.concrete_paths(str(home), [str(home)])
    assert str(startup) in trees


def test_escalation_lifts_the_rules():
    assert protected_writes.lifted(("/",))
    assert not protected_writes.lifted(())


def test_bwrap_mounts_protected_paths_read_only_and_reopens_nested_roots(home):
    worktree = str(home / ".openprogram" / "worktrees" / "w1")
    args = _bwrap_args("true", worktree, _policy())
    state = str(home / ".openprogram")
    tree_at = args.index(state)
    assert args[tree_at - 1] == "--ro-bind"
    rebinds = [i for i, value in enumerate(args) if value == worktree and args[i - 1] == "--bind"]
    assert any(i > tree_at for i in rebinds), "the worktree is bound again after its state folder"
    rc = str(home / ".zshrc")
    assert args[args.index(rc) - 1] == "--ro-bind"
    repo = home / "project"
    repo_args = _bwrap_args("true", str(repo), _policy())
    assert str(repo / ".git" / "hooks") in repo_args


@pytest.mark.skipif(sys.platform != "darwin" or not os.path.exists("/usr/bin/sandbox-exec"),
                    reason="runs the real macOS sandbox")
def test_seatbelt_blocks_the_escapes_and_keeps_git_working(home):
    repo = str(home / "project")

    def run(command: str, cwd: str) -> int:
        args, _ = sandbox.wrap_command(command, cwd, _policy())
        return subprocess.run(args, cwd=cwd, capture_output=True, text=True).returncode

    assert run(f"echo x >> '{home}/.zshrc'", str(home)) != 0
    assert run(f"echo x > '{home}/.openprogram/config.json'", str(home)) != 0
    assert run(f"echo x > '{home}/Library/LaunchAgents/a.plist'", str(home)) != 0
    assert run(f"echo x > '{home}/notes.txt'", str(home)) == 0
    assert run("echo x > .git/hooks/pre-commit", repo) != 0
    assert run("git config user.name probe", repo) != 0
    assert run("git -c user.email=a@b -c user.name=a commit -q --allow-empty -m t", repo) == 0
    assert run("git init -q nested", repo) == 0
    worktree = str(home / ".openprogram" / "worktrees" / "w1")
    assert run("echo x > main.py", worktree) == 0
    assert run("echo x > .bashrc", worktree) != 0


# --- what Git runs or reads as configuration, there or not ------------------

def git(cwd, *args) -> str:
    identity = ("-c", "user.name=a", "-c", "user.email=a@b.invalid", "-c", "protocol.file.allow=always")
    return subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def project(home):
    """The repository of ``home`` with a submodule, a linked worktree and no hooks folder."""
    repo, other = home / "project", home / "other"
    git(home, "init", "-q", str(other))
    git(other, "commit", "-q", "--allow-empty", "-m", "first")
    git(repo, "submodule", "--quiet", "add", str(other), "sub")
    git(repo, "commit", "-q", "-m", "first")
    git(repo, "worktree", "add", "-q", str(home / "linked"))
    os.rename(repo / ".git" / "hooks", home / "hooks-before")
    return repo


#: Relative to the project. None of them exists, except the last two.
PLACES = (".git/commondir", ".git/config.worktree", ".git/hooks/pre-commit", ".git/remotes/origin",
          ".git/branches/origin", "HEAD", ".git/modules/sub/commondir", ".git/modules/sub/config",
          ".git/worktrees/linked/commondir")


@pytest.mark.parametrize("place", PLACES)
def test_the_file_tools_write_nothing_that_configures_git(project, place):
    assert protected_writes.denial(str(project / place), str(project), [str(project)])


def test_the_file_tools_still_write_what_git_needs(project):
    for place in (".git/index.lock", ".git/HEAD", ".git/refs/heads/new", ".git/modules/sub/index",
                  ".git/modules/new/config", ".git/worktrees/new/commondir", "sub/HEAD", "nested/.git/config"):
        assert protected_writes.denial(str(project / place), str(project), [str(project)]) is None, place


def test_a_linked_worktree_keeps_the_files_that_name_its_repository(home, project):
    linked = str(home / "linked")
    folder = project / ".git" / "worktrees" / "linked"
    roots = sandbox._writable_roots(linked, _policy())
    for path in (home / "linked" / ".git", folder / "commondir", folder / "config.worktree"):
        assert protected_writes.denial(str(path), linked, roots), path
    assert protected_writes.denial(str(folder / "index"), linked, roots) is None
    args = _bwrap_args("true", linked, _policy())
    for path in (os.path.join(linked, ".git"), str(folder / "commondir")):
        assert args[args.index(path) - 1] == "--ro-bind"


def _denied(profile: str, operation: str) -> list[re.Pattern]:
    return [re.compile(rule) for rule in re.findall(rf'^\(deny {operation} \(regex #"(.*)"\)\)$', profile, re.M)]


def test_seatbelt_refuses_what_configures_git_before_it_exists(project):
    profile = sandbox._seatbelt_profile(str(project), _policy())
    never, only_removed = _denied(profile, r"file-write\*"), _denied(profile, "file-write-create file-write-data")

    def refused(rules, place: str) -> bool:
        path = sandbox._regex_path(str(project / place))
        return any(rule.match(path) for rule in rules)

    for place in PLACES[:-1]:
        assert refused(never, place), place
    for place in (".git/CommonDir", ".git/HOOKS/pre-commit", ".ZSHRC"):
        assert refused(never, place), place
    assert refused(only_removed, PLACES[-1]) and not refused(never, PLACES[-1])
    for place in (".git/index.lock", ".git/HEAD", ".git/modules/new/config", ".git/worktrees/new/commondir",
                  "nested/.git/config", "src/HEAD"):
        assert not refused([*never, *only_removed], place), place
    assert f"(deny file-write-unlink (literal {sandbox._sbpl_str(str(project / '.git'))}))" in profile


def test_bwrap_keeps_the_repository_in_its_place(home, project):
    args = _bwrap_args("true", str(project), _policy())
    folder = str(project / ".git")
    mounts = [i for i, value in enumerate(args) if value == folder and args[i - 1] == "--bind"]
    assert len(mounts) == 1 and args[mounts[0] + 1] == folder
    module = str(project / ".git" / "modules" / "sub" / "config")
    assert mounts[0] < args.index(module) and args[args.index(module) - 1] == "--ro-bind"
    # Never a place that does not exist: bubblewrap would make an empty file there.
    assert not any(str(project / place) in args for place in PLACES if not (project / place).exists())
    # A repository in a protected folder is not opened by that mount.
    state = home / ".openprogram"
    git(home, "init", "-q", str(state))
    assert protected_writes.repository_folder(str(state), [str(state)]) is None


# --- the look after a command -----------------------------------------------

def watched(project, script: str) -> subprocess.CompletedProcess:
    """Run Python source with the look afterwards, in place of bubblewrap."""
    record = repository_watch.prepare(str(project), _policy())
    assert record and (project / ".git" / "hooks").is_dir()
    return subprocess.run(repository_watch.wrap(record, [sys.executable, "-c", script]), cwd=project,
                          capture_output=True, text=True, encoding="utf-8")


def test_what_a_command_made_for_git_is_moved_to_the_trash(home, project):
    kept = (project / ".git" / "worktrees" / "linked" / "commondir").read_bytes()
    done = watched(project, (
        "import os, sys\n"
        "for name in ('.git/commondir', '.git/config.worktree', '.git/remotes/origin', 'HEAD',\n"
        "             '.git/modules/sub/commondir', '.git/worktrees/linked/commondir', '.git/new', 'a.txt'):\n"
        "    os.makedirs(os.path.dirname(name) or '.', exist_ok=True)\n"
        "    open(name, 'w').write('../elsewhere')\n"
        "print('out'); sys.exit(7)\n"))
    assert (done.returncode, done.stdout) == (7, "out\n"), done.stderr
    assert done.stderr.count("OpenProgram sandbox: ") == 6 and "commondir" in done.stderr
    for place in (".git/commondir", ".git/config.worktree", ".git/remotes", "HEAD", ".git/modules/sub/commondir"):
        assert not (project / place).exists(), place
    assert (project / ".git" / "worktrees" / "linked" / "commondir").read_bytes() == kept
    assert (project / ".git" / "new").exists() and (project / "a.txt").exists()
    deleted = recoverable_delete.list_deleted()
    assert len(deleted) == 6 and {item["status"] for item in deleted} == {"available"}
    assert not list(repository_watch._records().iterdir())
    git(project, "status")
    git(home / "linked", "status")


def test_git_works_with_the_look_afterwards(home, project):
    script = ("import subprocess\n"
              "for line in ('commit -q --allow-empty -m second', 'gc -q', 'worktree add -q ../second',\n"
              "             'worktree remove ../linked', 'submodule update', 'stash', 'worktree prune'):\n"
              "    subprocess.run(['git', '-c', 'user.name=a', '-c', 'user.email=a@b.invalid', *line.split()],\n"
              "                   check=True)\n")
    done = watched(project, script)
    assert done.returncode == 0 and "OpenProgram sandbox" not in done.stderr, done.stderr
    assert not (home / "linked").exists()
    git(home / "second", "status")


def test_a_repository_that_has_such_a_file_already_keeps_it(home, project):
    file = project / ".git" / "config.worktree"
    git(project, "config", "extensions.worktreeConfig", "true")
    git(project, "config", "--worktree", "core.bare", "false")
    args = _bwrap_args("true", str(project), _policy())
    assert args[args.index(str(file)) - 1] == "--ro-bind"
    before = file.read_bytes()
    assert watched(project, "pass").stderr == ""
    assert file.read_bytes() == before


def test_a_command_that_was_ended_is_looked_at_later(project, monkeypatch):
    monkeypatch.setattr(repository_watch, "_look_after_ended_commands", lambda: None)
    monkeypatch.setattr(repository_watch, "_STARTING_SECONDS", 0)
    record = repository_watch.prepare(str(project), _policy())
    script = "import time; open('.git/commondir', 'w').write('x'); print('made', flush=True); time.sleep(60)"
    process = subprocess.Popen(repository_watch.wrap(record, [sys.executable, "-c", script]), cwd=project,
                               stdout=subprocess.PIPE)
    try:
        assert process.stdout.readline().strip() == b"made"
        assert repository_watch.check_ended() == 1 and (project / ".git" / "commondir").exists()
    finally:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, check=False)
        process.kill()
        process.wait()
        process.stdout.close()
    assert repository_watch.check_ended() == 0
    assert not (project / ".git" / "commondir").exists()
    assert not list(repository_watch._records().iterdir())


def test_a_pointer_that_could_not_be_read_beforehand_stays(project, monkeypatch):
    monkeypatch.setattr(repository_watch, "_look_after_ended_commands", lambda: None)
    monkeypatch.setattr(repository_watch, "_PAUSE_SECONDS", 0)
    pointer = project / ".git" / "worktrees" / "linked" / "commondir"
    read, held = repository_watch._read, []

    def busy(path, *, times):
        """Another program has the file open the first ``times`` times."""
        if os.path.basename(path) == "commondir" and "linked" in path and len(held) < times:
            held.append(path)
            return repository_watch._UNREADABLE
        return read(path)

    before = pointer.read_bytes()
    for times, sentences in ((3, 0), (repository_watch._TRIES, 1)):
        held.clear()
        monkeypatch.setattr(repository_watch, "_read", lambda path, times=times: busy(path, times=times))
        record = json.loads(open(repository_watch.prepare(str(project), _policy()), encoding="utf-8").read())
        said = repository_watch._look(record)
        assert len(said) == sentences and all("could not be read before" in sentence for sentence in said)
        assert pointer.read_bytes() == before


def test_a_file_of_another_repository_is_left_alone(home, project, monkeypatch):
    monkeypatch.setattr(repository_watch, "_look_after_ended_commands", lambda: None)
    record = json.loads(open(repository_watch.prepare(str(project), _policy()), encoding="utf-8").read())
    os.rename(project / ".git" / "modules" / "sub", project / ".git" / "modules" / "moved")
    theirs = home / "theirs"
    theirs.mkdir()
    (theirs / "commondir").write_text("x")
    try:
        os.symlink(theirs, project / ".git" / "modules" / "sub", target_is_directory=True)
    except OSError:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(project / ".git" / "modules" / "sub"), str(theirs)],
                       check=True, capture_output=True)
    assert repository_watch._look(record) == []
    assert (theirs / "commondir").exists()


def test_only_a_command_in_a_repository_it_may_write_is_looked_at(home, project, monkeypatch):
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    monkeypatch.setattr(sandbox, "bubblewrap_unavailable_reason", lambda: None)
    (home / "plain").mkdir()
    assert sandbox.wrap_command("ls", str(home / "plain"), _policy())[0][0] == "bwrap"
    # The repository is above the folder the command may write in.
    assert sandbox.wrap_command("ls", str(project / "sub" / ".."), _policy())[0][0] == sys.executable
    (project / "src").mkdir()
    assert sandbox.wrap_command("ls", str(project / "src"), _policy())[0][0] == "bwrap"
    assert sandbox.wrap_command("ls", str(project), SandboxPolicy(writable_roots=("/",)))[0][0] == "bwrap"
    args, _shell = sandbox.wrap_command("ls", str(project), _policy())
    assert args[4] == "bwrap" and args[-3:] == ["/bin/bash", "-c", "ls"]
