"""What Windows PowerShell 5.1 does with the files and folders OpenProgram gives it."""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from openprogram.programs.tools.files import apply_patch, read, write
from openprogram.programs.tools.files.edit import edit
from openprogram.state.files.text_encoding import for_powershell

MARK = b"\xef\xbb\xbf"
windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1 and Git Bash on Windows")


def _powershell(*arguments: str, env=None) -> subprocess.CompletedProcess:
    return subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", *arguments],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=60, env=env,
                          creationflags=subprocess.CREATE_NO_WINDOW)


@windows
def test_a_new_script_with_other_characters_runs(tmp_path):
    script = tmp_path / "脚本.ps1"
    result = write.execute(str(script), "param($n)\n[int][char]'é'\nif ('中文'.Length -eq 2) { exit 5 }\n")
    assert result.startswith("Wrote")
    assert script.read_bytes().startswith(MARK)
    done = _powershell("-File", str(script))
    assert (done.returncode, done.stdout.strip()) == (5, b"233")


@windows
def test_only_scripts_that_need_the_mark_get_it(tmp_path):
    write.execute(str(tmp_path / "ascii.ps1"), "'a'\n")
    write.execute(str(tmp_path / "说明.md"), "中文\n")
    assert (tmp_path / "ascii.ps1").read_bytes() == b"'a'\n"
    assert not (tmp_path / "说明.md").read_bytes().startswith(MARK)
    asyncio.run(edit.execute("call", {"file_path": str(tmp_path / "ascii.ps1"), "old_string": "'a'", "new_string": "'中'"}, None, None))
    assert (tmp_path / "ascii.ps1").read_bytes() == MARK + "'中'\n".encode()
    apply_patch.execute(f"*** Begin Patch\n*** Add File: {tmp_path / 'module.psm1'}\n+'中'\n*** End Patch")
    assert (tmp_path / "module.psm1").read_bytes().startswith(MARK)


@windows
def test_a_script_without_the_mark_keeps_its_encoding(tmp_path):
    script = tmp_path / "old.ps1"
    script.write_bytes("'旧'\n".encode())
    assert for_powershell(script, "'新'\n") == "'新'\n"


@windows
@pytest.mark.parametrize("before", ["'旧字'\n".encode("gbk"), "'旧字'\n".encode("utf-16")])
def test_a_script_in_another_encoding_becomes_utf_8_with_the_mark(tmp_path, before):
    script = tmp_path / "old.ps1"
    script.write_bytes(before)
    write.execute(str(script), "'新字'\n")
    assert script.read_bytes() == MARK + "'新字'\n".encode()


@windows
def test_a_script_other_systems_run_begins_with_its_first_line(tmp_path):
    write.execute(str(tmp_path / "tool.ps1"), "#!/usr/bin/env pwsh\n'中'\n")
    assert (tmp_path / "tool.ps1").read_bytes().startswith(b"#!")
    (tmp_path / "marked.ps1").write_bytes(MARK + "#!/usr/bin/env pwsh\n'旧'\n".encode())
    write.execute(str(tmp_path / "marked.ps1"), "#!/usr/bin/env pwsh\n'中'\n")
    assert (tmp_path / "marked.ps1").read_bytes().startswith(MARK)


def test_a_byte_order_mark_is_no_part_of_the_first_line(tmp_path):
    source = tmp_path / "a.py"
    source.write_bytes(MARK + b"x = 1\ny = 2\n")
    assert "\ufeff" not in read.execute(str(source))
    patch = "*** Begin Patch\n*** Update File: {}\n@@\n-{}\n+{}\n*** End Patch"
    for given, old, new in (("", "x = 1", "x = 3"), ("\ufeff", "x = 3", "x = 4")):
        result = apply_patch.execute(patch.format(source, given + old, given + new))
        assert result.startswith("Updated") and "syntax" not in result
        assert source.read_bytes() == MARK + f"{new}\ny = 2\n".encode()


def test_other_systems_write_the_text_as_it_is(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert for_powershell(tmp_path / "a.ps1", "'中'") == "'中'"


@windows
def test_native_programs_find_the_real_git_and_find(tmp_path):
    """The shims on PATH are for the MSYS shells: PowerShell opened the file ``git`` as a document."""
    from openprogram.host.sandbox import recoverable_delete

    folder = recoverable_delete._write_shell_shims(tmp_path / "我的 run")
    recoverable_delete._write_shell_shims(tmp_path / "我的 run")
    env = {**os.environ, "PATH": f"{folder}{os.pathsep}{os.environ['PATH']}"}
    names = ",".join(recoverable_delete.SHIMMED_COMMANDS)
    done = _powershell("-Command", f"Get-Command {names} -CommandType Application -All -ErrorAction SilentlyContinue"
                                   " | ForEach-Object { $_.Source }", env=env)
    found = done.stdout.decode("utf-8", "replace").splitlines()
    assert not [path for path in found if "shims" in path.lower()], found
    where = subprocess.run(["where.exe", "find"], env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
                           creationflags=subprocess.CREATE_NO_WINDOW)
    assert b"shims" not in where.stdout.lower()


@windows
def test_git_bash_follows_the_links_to_the_shims(tmp_path):
    from openprogram.host._platform import command_shell
    from openprogram.host.sandbox import recoverable_delete

    shell = command_shell.host_shell()
    if shell.kind != "git-bash":
        pytest.skip("needs Git Bash")
    folder = recoverable_delete._write_shell_shims(tmp_path / "我的 run")
    where = command_shell.msys_path(str(folder))
    source = 'PATH="$1:$PATH"; for n in rm rmdir unlink find git; do command -v $n; done; sh -c "command -v rm"; echo rm | xargs which'
    done = subprocess.run([shell.path, "-c", source, "sh", where], stdin=subprocess.DEVNULL, capture_output=True,
                          timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
    assert done.stdout.decode().splitlines() == [
        f"{where}/{name}" for name in (*recoverable_delete.SHIMMED_COMMANDS, "rm", "rm")]


@windows
def test_the_first_commands_of_a_run_can_start_together(tmp_path):
    from openprogram.host.sandbox import recoverable_delete

    with ThreadPoolExecutor(6) as pool:
        for run in range(5):
            started = [pool.submit(recoverable_delete._write_shell_shims, tmp_path / str(run)) for _ in range(6)]
            assert {one.result() for one in started} == {tmp_path / str(run) / "shims" / "bin"}


@windows
def test_a_link_that_another_process_writes_meanwhile_is_kept(tmp_path, monkeypatch):
    from openprogram.host.sandbox import recoverable_delete as rd

    def written_by_both(path, content, mode):
        path.write_bytes(content)
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(rd, "_atomic_write", written_by_both)
    rd._write_msys_link(tmp_path, "rm")
    assert (tmp_path / "rm.lnk").read_bytes() == rd._msys_link("../commands/rm")


@windows
def test_an_agent_started_by_an_agent_reaches_the_real_command(tmp_path):
    """Both runs have their shims on PATH, and neither may start the other's."""
    from openprogram.host._platform.command_shell import ShellProfile, host_shell
    from openprogram.host.backend.local import host_shell_invocation
    from openprogram.host._platform.process_ownership import run_with_deadline
    from openprogram.host.sandbox import recoverable_delete as rd

    # This bash of Git for Windows puts none of its own folders before PATH.
    bash = os.path.join(os.path.dirname(os.path.dirname(host_shell().path)), "usr", "bin", "bash.exe")
    if not os.path.isfile(bash):
        pytest.skip("needs Git for Windows")
    outer, inner = (rd._write_shell_shims(tmp_path / name) for name in ("outer", "inner"))
    env = {**os.environ, "PATH": os.pathsep.join((str(inner), str(outer), os.environ["PATH"])),
           rd.SHIMS_ENV: str(inner), rd.TRASH_ENV: str(tmp_path / "inner"), "OPENPROGRAM_DELETE_PYTHON": sys.executable}
    args, _shell, env = host_shell_invocation("git --version && find . -maxdepth 0", env,
                                              profile=ShellProfile("git-bash", bash, "test"))
    done = run_with_deadline(args, timeout=30, env=env, text=True)
    assert done.stdout.startswith("git version") and done.stdout.endswith(".\n"), done


@windows
def test_a_user_who_runs_shortcuts_by_name_reaches_the_real_git(tmp_path, monkeypatch):
    from openprogram.host.sandbox import recoverable_delete as rd

    monkeypatch.setattr(rd, "trash_base", lambda: tmp_path / "trash")
    monkeypatch.setattr(rd, "native_delete", lambda: False)
    with rd.bind_trash_scope("owner", "run"):
        env = rd.prepare_child_env({**os.environ, "PATHEXT": ".COM;.EXE;.BAT;.CMD;.LNK"})
    done = _powershell("-Command", "(Get-Command git -CommandType Application)[0].Source", env=env)
    assert done.stdout.strip().lower().endswith(b".exe"), done


@windows
def test_a_run_folder_with_links_can_be_removed(tmp_path):
    from openprogram.host._platform.filesystem import remove_tree
    from openprogram.host.sandbox import recoverable_delete

    folder = recoverable_delete._write_shell_shims(tmp_path / "run")
    (folder / "git").write_text("an earlier version's script")
    recoverable_delete._write_shell_shims(tmp_path / "run")
    assert sorted(os.listdir(folder)) == sorted(f"{name}.lnk" for name in recoverable_delete.SHIMMED_COMMANDS)
    remove_tree(tmp_path / "run", ignore_errors=True)
    assert not (tmp_path / "run").exists()
    assert shutil.which("powershell")
