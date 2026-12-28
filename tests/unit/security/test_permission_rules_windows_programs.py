"""On Windows a deny or ask rule holds for every spelling of a program and of a path."""
from __future__ import annotations

import base64
import os
import platform

import pytest

from openprogram.host._platform import command_shell, filesystem
from openprogram.host._platform.command_shell import ShellProfile
from openprogram.runtime.permissions.auto_mode.risk_tier import assess_tool_risk
from openprogram.runtime.permissions.file_safety import check_in_read_refusal
from openprogram.runtime.permissions.identity import destructive_delete
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.runtime.permissions.policy import kept_rules, match_rule
from openprogram.runtime.permissions.rule import parse_command

windows = pytest.mark.skipif(os.name != "nt", reason="Windows program names and paths")
BASH = ShellProfile("bash", "bash.exe", "system")
POWERSHELL = ShellProfile("powershell51", "powershell.exe", "path", edition="5.1")
ENCODED = base64.b64encode("git push --force origin main".encode("utf-16-le")).decode()


@pytest.fixture(params=[BASH, POWERSHELL], ids=["bash", "powershell"])
def shell(request, monkeypatch):
    monkeypatch.setattr(command_shell, "resolve_shell", lambda *a, **kw: request.param)
    return request.param


def verdict(command: str, **rules) -> str | None:
    return match_rule(PermissionRules(**rules), "bash", {"command": command})[0]


@windows
@pytest.mark.parametrize("command", [
    "git.exe push --force origin main",
    "GIT.EXE push --force origin main",
    "Git push --force origin main",
    "git.cmd push --force",
    "'C:\\Program Files\\Git\\cmd\\git.exe' push --force",
    '"C:/Program Files/Git/cmd/git.exe" push --force',
    "/c/tools/git/git.exe push --force",
    "echo hi && git.exe push --force",
    "env.exe A=1 git.exe push --force",
    'bash.exe -c "git.exe push --force"',
    "winpty git push --force",
    'start "" /b git.exe push --force',
    "cmd /c git push --force",
    "cmd.exe //d //c 'git.exe push --force'",
    "cmd /c 'C:\\tools\\git.exe push --force'",
    "powershell -NoProfile -ExecutionPolicy Bypass -Command 'git push --force'",
    "powershell.exe git push --force",
    f"pwsh -enc {ENCODED}",
    'start "Dev server" git push --force',
    'start "Dev server" /min /b git push --force',
    "start /d C:/x git push --force",
    "start /dC:/x git.exe push --force",
    'start "x" //d C:/x //wait git push --force',
    "cmd /c 'start \"x\" git push --force'",
    "cmd /d/c git push --force",
    "cmd /q/c 'git push --force'",
    "cmd /e:on/v:off/c git push --force",
    "cmd /r git push --force",
    "cmd /c 'call git push --force'",
    "cmd /c '@git push --force'",
    "cmd /c 'echo a & @call git push --force'",
    "powershell -Command '& { git push --force }'",
    "powershell -Command '& {git push --force}'",
])
def test_a_prefix_rule_holds_for_every_spelling_of_the_program(shell, command):
    assert verdict(command, deny=["bash(git push --force:*)"]) == "deny"
    assert verdict(command, ask=["bash(git push:*)"]) == "ask"


@windows
@pytest.mark.parametrize("command", [
    "C:\\tools\\git\\git.exe push --force",
    "& C:\\tools\\git\\git.exe push --force",
    "echo hi; C:\\tools\\git\\git.exe push --force",
])
def test_an_unquoted_folder_does_not_hide_a_program_in_powershell(monkeypatch, command):
    monkeypatch.setattr(command_shell, "resolve_shell", lambda *a, **kw: POWERSHELL)
    assert verdict(command, deny=["bash(git push --force:*)"]) == "deny"


@windows
def test_exact_and_wildcard_rules_hold_for_the_program_file_too(shell):
    assert verdict("git.exe push", deny=["bash(git push)"]) == "deny"
    assert verdict("curl.exe https://example.com/x", deny=["bash(curl *)"]) == "deny"
    assert verdict("'C:\\Windows\\System32\\curl.exe' x", deny=["bash(curl *)"]) == "deny"


@windows
def test_a_rule_written_with_the_suffix_or_folder_holds_for_the_program(shell):
    assert verdict("git push origin", deny=["bash(git.exe push:*)"]) == "deny"
    assert verdict("git push origin", deny=["bash(git.exe push *)"]) == "deny"
    named = "bash(C:\\Program Files\\Git\\cmd\\git.exe push:*)"
    assert verdict('"C:/Program Files/Git/cmd/git.exe" push x', deny=[named]) == "deny"
    assert verdict('"/c/Program Files/Git/cmd/git" push x', deny=[named]) == "deny"
    assert verdict('"D:/other/git.exe" push x', deny=[named]) is None


@windows
@pytest.mark.parametrize("rule", ["bash(C:/tools/git.exe push *)", "bash(/c/tools/git.exe push *)",
                                  "bash(C:/tools/git push *)", "bash(C:/tools/git.exe push x)"])
def test_a_wildcard_or_exact_rule_with_a_folder_holds_for_every_spelling(shell, rule):
    for command in ("/c/tools/git.exe push x", "C:/tools/git push x", "C:/tools/git.exe push x",
                    "'C:\\tools\\git.exe' push x", "echo a && C:/Tools/GIT.EXE push x",
                    "cmd /c 'C:\\tools\\git.exe push x'"):
        assert verdict(command, deny=[rule]) == "deny", command
    for command in ("D:/tools/git.exe push x", "git push x", "C:/tools/git.exe status x"):
        assert verdict(command, deny=[rule]) is None, command


@windows
def test_a_wildcard_rule_with_a_blank_in_the_folder_holds(shell):
    named = "bash(C:\\Program Files\\Git\\cmd\\git.exe push *)"
    assert verdict('"C:/Program Files/Git/cmd/git.exe" push x', deny=[named]) == "deny"
    assert verdict('"/c/Program Files/Git/cmd/git" push x', deny=[named]) == "deny"


@windows
def test_a_wildcard_rule_holds_for_the_command_inside_another_shell(shell):
    assert verdict("cmd /c git push x", deny=["bash(git push *)"]) == "deny"
    assert verdict("powershell -Command 'Remove-Item -Recurse x'", deny=["bash(rm *)"]) == "deny"


@windows
@pytest.mark.parametrize("script", [
    "Remove-Item -Recurse -Force $env:TEMP\\x", "& { Remove-Item $_ }", "$p=1; Remove-Item $p",
    "Get-ChildItem x | ForEach-Object { ri $_ }", "iex $command",
])
def test_an_unreadable_powershell_script_that_may_delete_is_asked_about(shell, script):
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    for command in (f"powershell -NoProfile -Command '{script}'", f"pwsh -enc {encoded}",
                    f"echo a && powershell -c '{script}'", f"powershell -enc {encoded} | cat"):
        for rule in ("bash(rm:*)", "bash(rm -rf *)"):
            assert verdict(command, deny=[rule]) in ("ask", "deny"), command
            assert verdict(command, ask=[rule]) == "ask", command
        assert verdict(command, deny=["bash(git push:*)"]) is None
        assert verdict(command, allow=["bash(powershell -File x:*)"]) is None


@windows
def test_a_readable_or_harmless_powershell_script_is_not_asked_about(shell):
    for script in ("Get-ChildItem $env:TEMP", "Write-Output { 1 }"):
        assert verdict(f"powershell -Command '{script}'", deny=["bash(rm:*)"], ask=["bash(rm:*)"]) is None


def test_a_command_after_a_shell_keyword_is_matched(shell):
    for command in ("{ git push; }", "! git push", "if true; then git push; fi", "for i in 1; do git push; done"):
        assert verdict(command, deny=["bash(git push:*)"]) == "deny", command


@windows
@pytest.mark.parametrize("host", [
    "localhost", "LOCALHOST", "127.0.0.1", "127.1", "--1.ipv6-literal.net",
    pytest.param(platform.node(), id="own name"),
])
def test_a_path_rule_holds_for_a_share_of_this_computer(tmp_path, host):
    target = tmp_path / "secret" / "key.txt"
    drive, rest = os.path.splitdrive(str(target))
    share = f"\\\\{host}\\{drive[0]}$"
    for called in (share + rest, (share + rest).replace("\\", "/"), f"\\\\?\\UNC\\{share[2:]}{rest}"):
        for written in (f"{target.parent}\\**", target.parent.as_posix() + "/**"):
            for behavior in ("deny", "ask"):
                rules = PermissionRules(**{behavior: [f"read({written})"]})
                assert match_rule(rules, "read", {"file_path": called})[0] == behavior, called
    written = (share + os.path.dirname(rest)).replace("\\", "/") + "/**"
    assert match_rule(PermissionRules(deny=[f"read({written})"]), "read", {"file_path": str(target)})[0] == "deny"


def test_other_programs_and_arguments_stay_unmatched(shell):
    deny = ["bash(git push:*)", "bash(git add:*)", "bash(rm:*)"]
    for command in ("git.exe status", "github.exe push", "gitk push", "echo git.exe push", "cmd /c dir",
                    "powershell -File build.ps1 git push", "start notes.txt", "npm.cmd test"):
        assert verdict(command, deny=deny) is None, command
    assert verdict("git add tool.exe", deny=["bash(git add other.exe:*)"]) is None


@windows
def test_an_allow_rule_covers_only_the_command_as_written(shell):
    assert verdict("git status", allow=["bash(git status:*)"]) == "allow"
    assert verdict("git.exe status", allow=["bash(git status:*)"]) is None
    assert verdict("C:/downloads/git.exe status", allow=["bash(git status:*)", "bash(git *)"]) is None
    assert kept_rules("bash", {"command": "git.exe status"}) == ["bash(git.exe status)"]
    assert verdict("git.exe status", allow=["bash(git.exe status)"]) == "allow"


@pytest.mark.parametrize("command", [
    "git.exe clean -fd", "rm.exe -rf build", "C:/Git/usr/bin/rm.exe -r build", "Remove-Item -Recurse build",
])
def test_a_delete_by_its_program_file_is_recognized(command):
    assert destructive_delete("bash", {"command": command})


@windows
def test_a_folder_closed_to_reading_stays_closed_through_a_share_of_this_computer(tmp_path, monkeypatch):
    from openprogram.host import sandbox

    target = tmp_path / "vault" / "key.txt"
    target.parent.mkdir()
    target.write_text("x")
    policy = sandbox.SandboxPolicy(deny_read=(f"{target.parent}/**",), allow_read=(), deny_write=())
    monkeypatch.setattr(sandbox, "resolve_policy", lambda *args, **kwargs: policy)
    drive, rest = os.path.splitdrive(str(target))
    for called in (str(target), f"\\\\localhost\\{drive[0]}${rest}"):
        assert sandbox.validate_read_path(called), called
        assert sandbox.read_denier()(called), called
    # A network drive that stands for the share: the real path is the share's.
    real = os.path.realpath
    monkeypatch.setattr(os.path, "realpath", lambda path, **kw: real(str(path).replace("Q:", f"\\\\localhost\\{drive[0]}$"), **kw))
    assert sandbox.read_denier()(f"Q:{rest}")
    assert match_rule(PermissionRules(deny=[f"read({target.parent}\\**)"]), "read", {"file_path": f"Q:{rest}"})[0] == "deny"


@windows
@pytest.mark.parametrize("command", [
    "del x", "erase x", "rd /s /q x", "rd/s/q x", "ri x", "cmd /c del x", "cmd /d/c 'rd /s /q x'",
    "echo a && del x", "powershell -Command '& { ri $x }'",
    "powershell -enc " + base64.b64encode("del x".encode("utf-16-le")).decode(),
    "pwsh -enc " + base64.b64encode("rm x".encode("utf-16-le")).decode(),
])
def test_the_delete_commands_of_cmd_and_powershell_are_recognized(command):
    assert destructive_delete("bash", {"command": command})


def test_a_word_that_only_looks_like_a_delete_command_is_not_one():
    for command in ("git commit -m 'del the flag'", "echo rd", "delta x", "rdiff-backup a b", "ripgrep x", "dir /s"):
        assert not destructive_delete("bash", {"command": command}), command
    assert not destructive_delete("execute_code", {"code": "x = 1\ndel x"})


@pytest.mark.parametrize("command", [
    "Remove-Item -Recurse -Force build", "ri build -r", "rd /s /q build", "rmdir /s build", "del /f /s build",
    "cmd /c rd /s/q build", "cmd //c 'rmdir //s build'",
])
def test_a_recursive_delete_of_cmd_and_powershell_is_demoted_to_medium_while_marked_deleting(command):
    risk = assess_tool_risk("bash", {"command": command})
    assert risk.tier == "medium"
    assert destructive_delete("bash", {"command": command}) is True


@pytest.mark.parametrize("command", [
    "cmd /c rd /s /q C:\\", "rd /s /q D:", "Remove-Item -Recurse -Force C:\\*", "Remove-Item C:\\ -Recurse",
    "rm -rf C:/", "Remove-Item -Recurse $env:USERPROFILE", "rd /s /q %USERPROFILE%",
])
def test_a_recursive_delete_of_a_drive_or_the_home_folder_is_critical(command):
    assert assess_tool_risk("bash", {"command": command}).tier == "critical"


def test_a_delete_of_one_file_or_folder_stays_an_ordinary_command():
    for command in ("del notes.txt", "rmdir empty", "rd C:/x/src", "Remove-Item notes.txt", "rmdir a/s"):
        assert assess_tool_risk("bash", {"command": command}).tier == "medium", command


def test_the_risk_of_a_command_does_not_depend_on_the_suffix():
    for plain, suffixed in (("git push --force origin main", "git.exe push --force origin main"),
                            ("git reset --hard", "git.exe reset --hard"), ("rm -rf build", "rm.exe -rf build"),
                            ("rm -rf /", "rm.exe -rf /"), ("git status", "git.exe status")):
        assert assess_tool_risk("bash", {"command": suffixed}).tier == assess_tool_risk("bash", {"command": plain}).tier


@windows
@pytest.mark.parametrize("tool", ["read", "write", "edit", "list"])
def test_a_path_rule_holds_for_the_git_bash_spelling(tmp_path, tool):
    target = tmp_path / "secret" / "key.txt"
    printed = command_shell.msys_path(str(target))
    assert printed.startswith("/")
    key = "path" if tool == "list" else "file_path"
    assert parse_command(tool, {key: printed}) == parse_command(tool, {key: str(target)})
    folder = target.parent
    for written in (f"{folder}\\**", folder.as_posix() + "/**", command_shell.msys_path(str(folder)) + "/**"):
        for called in (printed, printed.replace("/c/", "/C/", 1), str(target)):
            for behavior in ("deny", "ask", "allow"):
                rules = PermissionRules(**{behavior: [f"{tool}({written})"]})
                assert match_rule(rules, tool, {key: called})[0] == behavior, (written, called)


@windows
def test_a_patch_rule_holds_for_the_git_bash_spelling(tmp_path):
    printed = command_shell.msys_path(str(tmp_path / "secret" / "a.txt"))
    patch = f"*** Begin Patch\n*** Delete File: {printed}\n*** End Patch"
    rules = PermissionRules(deny=[f"apply_patch({tmp_path}\\secret\\**)"])
    assert match_rule(rules, "apply_patch", {"patch": patch})[0] == "deny"


@windows
def test_a_check_in_keeps_off_a_protected_folder_in_the_git_bash_spelling(tmp_path, monkeypatch):
    from openprogram.runtime.permissions import file_safety

    protected = tmp_path / ".ssh"
    protected.mkdir()
    monkeypatch.setattr(file_safety, "turn_dirs", lambda request: [str(tmp_path / "work")])
    monkeypatch.setattr(file_safety, "dangerous_path", lambda path, dirs, **kw: path)
    printed = command_shell.msys_path(str(protected / "config"))
    assert os.path.normpath(check_in_read_refusal(printed, None)) == filesystem.drive_path(printed)
