"""Where recoverable deletion applies, how it is attributed, and how long it is kept."""
from __future__ import annotations

import json
import ntpath
import os
import shlex
import time
import types
from pathlib import Path

import pytest

from openprogram.host._platform.filesystem import container_path
from openprogram.host.sandbox import recoverable_delete as rd
from openprogram.host.sandbox import remote_delete, trash_retention


@pytest.fixture
def settings(monkeypatch, tmp_path):
    values: dict = {}
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {"execution": values})
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    return values


@pytest.fixture
def no_agent_work(monkeypatch):
    from openprogram.state.facts import execution as execution_facts

    facts = {"session": None, "turn": None, "execution": None, "job": None}
    monkeypatch.setattr(execution_facts, "current_session_id", lambda: facts["session"])
    monkeypatch.setattr(execution_facts, "current_execution_id", lambda: facts["execution"])
    monkeypatch.setattr(execution_facts, "current_job_resource_context", lambda: facts["job"])
    monkeypatch.setattr("openprogram.host.runtime_facts.foreground_turn", lambda _sid: facts["turn"])
    return facts


# -- attribution --------------------------------------------------------------

def test_a_turn_is_attributed_to_its_session_and_run(settings, no_agent_work):
    no_agent_work.update(session="s1", turn=types.SimpleNamespace(execution_id="e1"))
    scope = rd.current_trash_scope()
    assert (scope.owner, scope.run, scope.origin["kind"]) == ("s1", "e1", "turn")
    assert rd.current_trash_root() == rd.trash_base() / "s1" / "e1"


def test_work_after_the_turn_is_attributed_to_its_execution_then_its_job(settings, no_agent_work):
    assert rd.current_trash_scope() is None
    no_agent_work.update(session="s1", execution="bg-7")
    assert (rd.current_trash_scope().run, rd.current_trash_scope().origin["kind"]) == ("bg-7", "execution")
    no_agent_work.update(execution=None, job=types.SimpleNamespace(job_id="j9"))
    scope = rd.current_trash_scope()
    assert (scope.owner, scope.run, scope.origin) == ("s1", "job-j9", {"kind": "job", "session_id": "s1", "job_id": "j9"})
    no_agent_work.update(session=None)
    assert rd.current_trash_scope().owner == "jobs"


def test_a_scheduled_command_binds_its_own_scope(settings, no_agent_work):
    with rd.bind_trash_scope("task-4", "run-x", kind="scheduled task", task_id="4", title=""):
        scope = rd.current_trash_scope()
        assert scope.segments == ("task-4", "run-x")
        assert scope.origin == {"kind": "scheduled task", "task_id": "4"}
    assert rd.current_trash_scope() is None


def test_native_delete_turns_every_path_off(settings, no_agent_work):
    settings["native_delete"] = True
    no_agent_work.update(session="s1", turn=types.SimpleNamespace(execution_id="e1"))
    with rd.bind_trash_scope("task-4", "run-x"):
        assert rd.current_trash_scope() is None
        base = {"PATH": "/usr/bin"}
        assert rd.prepare_child_env(base) is base
        assert remote_delete.wrap("rm x", remote_delete.SSH_TRASH_BASE) == "rm x"


def test_the_child_environment_names_the_run_and_its_origin(settings, no_agent_work):
    with rd.bind_trash_scope("task-4", "run-x", kind="scheduled task", task_id="4"):
        env = rd.prepare_child_env({"PATH": "/usr/bin"})
    root = Path(env[rd.TRASH_ENV])
    assert root == rd.trash_base() / "task-4" / "run-x"
    assert env[rd.SHIMS_ENV] == str(root / "shims" / "bin")
    assert env["PATH"].startswith(env[rd.SHIMS_ENV])
    assert sorted(os.listdir(root / "shims" / "bin")) == sorted(
        f"{name}.lnk" if os.name == "nt" else name for name in rd.SHIMMED_COMMANDS)
    assert json.loads((root / "origin.json").read_text()) == {"kind": "scheduled task", "task_id": "4"}


def test_find_and_git_shims_start_python_only_when_they_delete():
    assert "case \" $* \" in *\" -delete \"*)" in rd._shell_shim("find")
    assert "case \" $* \" in *\" clean \"*)" in rd._shell_shim("git")
    assert "case" not in rd._shell_shim("rm")


# -- what rm and rmdir refuse ---------------------------------------------------

@pytest.fixture
def work(tmp_path, monkeypatch):
    """The working folder ``work``, with its trash beside it."""
    folder = tmp_path / "work"
    (folder / "kept").mkdir(parents=True)
    monkeypatch.chdir(folder)
    monkeypatch.setenv(rd.TRASH_ENV, str(tmp_path / "trash"))
    return folder


@pytest.fixture
def moved(work, monkeypatch):
    """What would go to the trash; nothing is moved."""
    seen: list[str] = []
    monkeypatch.setattr(rd, "_move", lambda source, *_args: seen.append(Path(os.path.relpath(source, work)).as_posix()))
    return seen


@pytest.mark.parametrize("operand", ["/", "//", ".", "./", "..", "../", "kept/..", "kept/../", "/tmp/.", "/tmp/.."])
def test_the_root_and_dot_folders_are_refused(moved, work, capsys, operand):
    # Made absolute, ".." is an ordinary folder: the parent of the working one.
    (work / "kept" / ".hidden").write_text("x")
    assert rd._shell_rm(["-rf", operand, "kept/.hidden"]) == 1
    assert moved == ["kept/.hidden"]
    assert f"rm: {operand}: refusing to remove" in capsys.readouterr().err
    assert rd._shell_rmdir([operand]) == 1
    # shutil.rmtree, os.rmdir and Node's fs come here without a shim's operands
    for expect in ("tree", "empty_directory", "any"):
        with pytest.raises(OSError, match="refusing to remove"):
            rd.move_to_trash(operand, expect=expect, missing_ok=True)
    assert moved == ["kept/.hidden"]


@pytest.mark.parametrize("operand", ["C:/", "D:\\", "D:", "\\\\server\\share\\", "//server/share", "C:\\a\\..", "C:/a/.\\"])
def test_a_windows_drive_or_share_is_a_root(monkeypatch, operand):
    monkeypatch.setattr(rd, "os", types.SimpleNamespace(name="nt", path=ntpath))
    assert rd._refusal(operand)
    assert rd._refusal(operand.replace("..", "").rstrip("/\\.") + "\\a\\b") is None


def test_a_drive_named_by_msys_is_refused_after_its_conversion(monkeypatch, capsys):
    monkeypatch.setattr(rd, "os", types.SimpleNamespace(name="nt", path=ntpath))
    monkeypatch.setattr(rd, "_msys_mounts", lambda: {"/": "C:/Git", "/tmp": "C:/Temp", "/d": "D:"})
    targets, left_out = rd._native_operands("rm", ["/d/", "/tmp/..", "/tmp/x"])
    assert (targets, left_out) == (["D:/", "C:/Temp/x"], True)
    assert "rm: /tmp/..: refusing to remove '.' or '..'" in capsys.readouterr().err
    assert rd._refusal("D:/") == "refusing to remove /"


def test_rmdir_parents_stops_at_the_current_folder(work, capsys):
    (work / "a" / "b").mkdir(parents=True)
    assert rd._shell_rmdir(["-p", "./a/b"]) == 1
    assert "rmdir: .: refusing" in capsys.readouterr().err
    assert work.is_dir() and not (work / "a").exists()
    (work / "-a" / "b").mkdir(parents=True)
    assert rd._shell_rmdir(["-p", "--", "-a/b"]) == 0
    assert os.listdir(work) == ["kept"]


def test_an_empty_path_is_missing_and_not_the_current_folder(work, capsys):
    assert rd._shell_rm(["-r", ""]) == 1 and "No such file" in capsys.readouterr().err
    assert rd._shell_rm(["-rf", ""]) == 0
    with pytest.raises(FileNotFoundError):
        rd.move_to_trash("", expect="tree")
    assert (work / "kept").is_dir()


# -- the commands that delete without rm ---------------------------------------

@pytest.mark.parametrize("platform, status, started", [("linux", 1, 0), ("win32", 1, 0), ("darwin", 0, 1)])
def test_find_refuses_prune_with_delete_where_gnu_find_does(monkeypatch, capsys, platform, status, started):
    ran: list[list[str]] = []
    monkeypatch.setattr(rd, "_run_real", lambda name, args: ran.append(args) or 0)
    monkeypatch.setattr(rd.sys, "platform", platform)
    pruned = [".", "-path", "./keep", "-prune", "-o", "-delete"]
    assert rd._shell_find(pruned) == status and len(ran) == started
    assert ("-prune does nothing" in capsys.readouterr().err) == bool(status)
    # -depth typed out says that the loss is known
    assert rd._shell_find([*pruned, "-depth"]) == 0 and len(ran) == started + 1


def test_find_delete_becomes_the_trash_rm_after_depth():
    rm = ["-exec", "/shims/rm", "{}", "+"]
    assert rd.find_delete_arguments(["-L", ".", "src", "-name", "*.o", "-delete"], rm) == [
        "-L", ".", "src", "-depth", "-name", "*.o", *rm]
    assert rd.find_delete_arguments(["-delete"], rm) == ["-depth", *rm]
    assert rd.find_delete_arguments(["--", ".", "-delete"], rm) == ["--", ".", "-depth", *rm]
    assert rd.find_delete_arguments([".", "-name", "x", "-print"], rm) is None


@pytest.mark.parametrize("argument", [
    ["-name", "-delete"], ["-newermt", "-delete"], ["-fprintf", "-delete", "-delete"],
    ["-exec", "echo", "-delete", ";"], ["-exec", "echo", "-delete", "{}", "+"], ["-exec", "echo", "+", "-delete", ";"],
])
def test_an_argument_spelled_like_the_action_stays_an_argument(argument):
    assert rd.find_delete_arguments([".", *argument], ["X"]) is None
    assert rd.find_delete_arguments([".", *argument, "-delete"], ["X"]) == [".", "-depth", *argument, "X"]


@pytest.mark.parametrize("expression, one_by_one", [
    ("-empty -delete", True), ("-type d -empty -delete", True), ("! -empty -delete", True),
    ("-type f -empty -delete", False), ("-empty -type f -delete", False), ("-name -empty -delete", False),
    ("( -type f -o -type d ) -empty -delete", True), ("-type d -delete", False),
])
def test_only_a_question_about_folders_is_asked_one_by_one(expression, one_by_one):
    parts = rd._find_expression([".", *expression.split()])[1]
    assert rd._find_asks_about_folders_left(parts) is one_by_one


@pytest.mark.parametrize("args, plan", [
    (["clean", "-fdx"], ([], [], ["-fdx"], False)),
    (["-C", "repo", "-c", "a=b", "clean", "-fdq", "-e", "keep", "--", "src"],
     (["repo"], ["-c", "a=b"], ["-fd", "-e", "keep", "--", "src"], True)),
    (["clean", "-fekeep", "--quiet"], ([], [], ["-f", "-ekeep"], True)),
    (["clean", "-fn"], None),
    (["clean", "--dry-run", "-f"], None),
    (["clean", "-i"], None),
    (["status"], None),
    (["--no-pager", "log", "clean"], None),
])
def test_git_clean_is_planned_only_when_it_deletes(args, plan):
    assert rd.git_clean_plan(args) == plan


def test_git_quoted_paths_are_read_back():
    assert rd._c_unquote('"we ird\\"q"') == 'we ird"q'
    assert rd._c_unquote('"caf\\303\\251\\tx"') == "café\tx"


# -- retention ------------------------------------------------------------------

def _run(base: Path, *parts: str, age_days: float = 0, size: int = 1) -> Path:
    run = base.joinpath(*parts)
    (run / "items").mkdir(parents=True)
    (run / "items" / "blob").write_bytes(b"x" * size)
    (run / "manifest.jsonl").write_text("{}\n")
    stamp = time.time() - age_days * 86400
    for path in (run / "manifest.jsonl", run):
        os.utime(path, (stamp, stamp))
    return run


def test_runs_past_their_age_go_and_the_current_one_stays(tmp_path):
    base = tmp_path / "trash"
    old = _run(base, "s1", "old", age_days=40)
    fresh = _run(base, "s1", "fresh", age_days=1)
    container_old = _run(base, "containers", "c1", "s2", "old", age_days=40)
    current = _run(base, "s3", "now", age_days=40)
    (base / "containers" / "c1" / ".shims" / "v1" / "bin").mkdir(parents=True)

    removed = trash_retention.prune(base, trash_retention.Policy(30, 0), keep=current)

    assert sorted(removed) == sorted([old, container_old])
    assert fresh.exists() and current.exists()
    assert (base / "containers" / "c1" / ".shims" / "v1").exists()


def test_the_size_limit_removes_the_oldest_runs_first(tmp_path):
    base = tmp_path / "trash"
    oldest = _run(base, "s1", "a", age_days=3, size=600)
    middle = _run(base, "s1", "b", age_days=2, size=600)
    newest = _run(base, "files", "p", age_days=1, size=600)

    removed = trash_retention.prune(base, trash_retention.Policy(0, 1300))

    assert removed == [oldest]
    assert middle.exists() and newest.exists()
    assert trash_retention.prune(base, trash_retention.Policy(0, 0)) == []


@pytest.mark.parametrize("policy", [trash_retention.Policy(30, 0), trash_retention.Policy(0, 1300)])
def test_third_party_sessions_stay_until_the_user_empties_their_trash(settings, policy):
    from openprogram.state.store.session.external_import.app_removals import trash_root

    base = rd.trash_base()
    session = trash_root() / "codex" / "20260101T000000.000000-s1"
    (session / "files").mkdir(parents=True)
    (session / "files" / "0-rollout.jsonl").write_bytes(b"x" * 2000)
    (session / "manifest.json").write_text("{}")
    stamp = time.time() - 40 * 86400
    for path in (session, session.parent):
        os.utime(path, (stamp, stamp))
    run = _run(base, "s1", "a", age_days=1, size=600)

    # Neither old nor counted: the run beside them is below the size limit by itself.
    assert trash_retention.prune(base, policy) == []
    assert (session / "files" / "0-rollout.jsonl").exists() and run.exists()


def test_pruning_runs_at_most_once_an_hour(tmp_path, settings, monkeypatch):
    calls = []
    monkeypatch.setattr(trash_retention, "prune", lambda base, policy, keep=None: calls.append(policy))
    base = tmp_path / "trash"
    trash_retention.prune_if_due(base)
    trash_retention.prune_if_due(base)
    assert calls == [trash_retention.Policy(30, 5120 * 1024 * 1024)]


# -- remote machines ------------------------------------------------------------

def test_ssh_and_docker_commands_carry_the_prelude_only_with_agent_work(settings, no_agent_work, tmp_path):
    from openprogram.host.backend.docker import DockerBackend
    from openprogram.host.backend.ssh import SshBackend

    ssh = SshBackend("me@devbox", workdir="/srv")
    assert ssh._ssh_argv("rm x")[-1] == "cd /srv && rm x"
    docker = DockerBackend("alpine:3", container="openprogram-box-s1", mounts=("/w",))
    assert docker._argv("rm x")[-1] == "rm x"

    with rd.bind_trash_scope("s1", "e1", kind="turn"):
        remote = ssh._ssh_argv("rm x")[-1]
        inside = docker._argv("rm x")[-1]
    assert remote.endswith("cd /srv && rm x")
    assert '_op_base="$HOME/.openprogram/trash"' in remote
    assert 'export OPENPROGRAM_RECOVERABLE_TRASH="$_op_base/s1/e1"' in remote
    assert '"machine": "me@devbox"' in remote
    trash = str(rd.container_trash_dir("openprogram-box-s1"))
    assert f"_op_base={shlex.quote(container_path(trash))}" in inside
    assert inside.endswith("\nrm x")


def test_the_container_mounts_its_trash_folder_at_its_own_path(settings, monkeypatch):
    from openprogram.host.backend import docker

    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return types.SimpleNamespace(returncode=1 if argv[1] == "inspect" else 0, stdout="", stderr="")

    monkeypatch.setattr(docker.subprocess, "run", run)
    monkeypatch.setattr(docker, "_ready", {})
    backend = docker.DockerBackend("alpine:3", container="openprogram-box-s1", mounts=("/w",))
    assert backend._ensure_container() is None
    created = next(argv for argv in calls if argv[1] == "run")
    trash = backend.trash_dir
    assert f"{trash}:{container_path(trash)}" in created and os.path.isdir(trash)
    assert backend.mount_key != docker._mount_hash("alpine:3", ("/w",))


def test_the_shims_are_installed_once_per_version():
    scope = rd.TrashScope("s1", "e1", {"kind": "turn"})
    text = remote_delete.prelude(remote_delete.SSH_TRASH_BASE, scope, retention_days=30)
    version = remote_delete.shim_version()
    assert f'_op_s="$_op_base/.shims/{version}"' in text
    assert 'if [ ! -x "$_op_s"/bin/delete ]; then' in text
    for command in rd.SHIMMED_COMMANDS:
        assert f'ln -sf delete "$_op_tmp/bin/{command}"' in text
    assert "-mtime +30" in text
    assert "-mtime" not in remote_delete.prelude(remote_delete.SSH_TRASH_BASE, scope)


class _Listing:
    """A machine whose trash holds one deletion; records what is run."""

    def __init__(self, item_present: bool = True) -> None:
        self.commands: list[str] = []
        entry = {"id": "ab12", "original_path": "/srv/a.txt", "trash_path": "/h/.t/s1/e1/items/ab12-a.txt",
                 "kind": "file", "deleted_at": 5}
        self.output = ("@@run /h/.t/s1/e1\n@@origin {\"kind\": \"turn\"}\n" + json.dumps(entry) + "\n"
                       + ("@@item ab12\n" if item_present else ""))
        self.restore_code = 0

    def run(self, command, timeout, cwd=None):
        from openprogram.host.backend.base import RunResult

        self.commands.append(command)
        if command.startswith("exec sh -c ") and "_op_base=" in command:
            return RunResult(0, self.output, "")
        return RunResult(self.restore_code, "", "")


def test_a_machines_trash_is_listed_and_restored_through_its_backend():
    backend = _Listing()
    [record] = remote_delete.list_on_machine(backend, where="ssh:devbox")
    assert (record["status"], record["session"], record["turn"], record["where"]) == (
        "available", "s1", "e1", "ssh:devbox")
    assert record["origin"] == {"kind": "turn"}

    assert remote_delete.restore_on_machine(backend, "ab12", where="ssh:devbox") == "/srv/a.txt"
    script = backend.commands[-1]
    assert "mv -- /h/.t/s1/e1/items/ab12-a.txt /srv/a.txt" in script
    assert '"restore_status":"complete"' in script and ">> /h/.t/s1/e1/manifest.jsonl" in script

    with pytest.raises(KeyError):
        remote_delete.restore_on_machine(backend, "missing", where="ssh:devbox")
    backend.restore_code = 17
    with pytest.raises(FileExistsError):
        remote_delete.restore_on_machine(backend, "ab12", where="ssh:devbox")
    assert remote_delete.list_on_machine(_Listing(item_present=False), where="x")[0]["status"] == "missing"


def test_the_settings_default_to_the_trash_with_a_bounded_keep(settings):
    from openprogram.state.settings import setting_value

    assert setting_value("execution.native_delete") is False
    assert setting_value("execution.trash_retention_days") == 30
    assert setting_value("execution.trash_max_mb") == 5120


def test_a_containers_deletion_is_listed_and_restored_from_its_mounted_folder(tmp_path, monkeypatch):
    """The container writes its own path of the item: below ``/mnt/c`` for a folder of Windows."""
    run = tmp_path / "trash" / rd.CONTAINERS_DIR / "box" / "s1" / "e1"
    (run / "items").mkdir(parents=True)
    kept = run / "items" / "1-notes.txt"
    kept.write_text("mine")
    inside = container_path(str(run))
    (run / "manifest.jsonl").write_text(json.dumps({
        "id": "d1", "original_path": "/w/notes.txt", "trash_path": f"{inside}/items/1-notes.txt", "deleted_at": 1}) + "\n")
    [listed] = rd.list_deleted(trash_base=tmp_path / "trash")
    assert (listed["status"], listed["where"]) == ("available", "container:box")
    assert Path(listed["trash_path"]) == kept

    ran = []

    def docker(argv, **_options):
        ran.append(argv)
        return types.SimpleNamespace(returncode=0, stdout="true", stderr="")

    monkeypatch.setattr(remote_delete.subprocess, "run", docker)
    rd.restore_deleted_anywhere("d1", trash_base=tmp_path / "trash")
    script = ran[-1][-1]
    assert f"mv -- {shlex.quote(inside + '/items/1-notes.txt')} /w/notes.txt" in script
    assert f">> {shlex.quote(inside + '/manifest.jsonl')}" in script
