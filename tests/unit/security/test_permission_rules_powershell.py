"""Permission rules for commands that run in PowerShell.

An allow rule covers a command only when the whole text is understood as
PowerShell reads it. ``{}`` (script blocks, hash tables) and ``,`` (arrays)
are not, so there "Always allow" keeps the exact text, which matches that text
only. Deny and ask rules read such a command as usual.
"""
from __future__ import annotations

import os
import time

import pytest

from openprogram.host._platform import command_shell
from openprogram.host._platform.command_shell import ShellProfile
from openprogram.runtime.permissions import command_acts, command_text
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.runtime.permissions.policy import kept_rules, match_rule
from openprogram.runtime.permissions.rule import PermissionRuleValue, holds_for, parse_rule, rule_to_string

POWERSHELL = ShellProfile("powershell51", "powershell.exe", "path", edition="5.1")
BASH = ShellProfile("bash", "/bin/bash", "system")


def use_shell(monkeypatch, profile):
    monkeypatch.setattr(command_shell, "resolve_shell", lambda *a, **kw: profile)


def allowed(pattern: str, command: str) -> bool:
    rules = PermissionRules(allow=[rule_to_string(PermissionRuleValue("bash", pattern))])
    return match_rule(rules, "bash", {"command": command})[0] == "allow"


def kept(command: str) -> str:
    rule, = kept_rules("bash", {"command": command})
    return parse_rule(rule).pattern


def denied(pattern: str, command: str) -> bool:
    return holds_for(pattern, {"command": command}) is True


@pytest.mark.parametrize("command", [
    "git status{Remove-Item -Recurse -Force C:\\work}",
    "git log --format=x,y",
    "git status @{a=1}",
    "git status }",
])
def test_powershell_command_with_unread_syntax_is_not_auto_allowed(monkeypatch, command):
    use_shell(monkeypatch, POWERSHELL)
    assert allowed("git:*", command) is False
    assert allowed("git *", command) is False


@pytest.mark.parametrize("command", [
    "git log --format=%h,%s",
    "git status @{a=1}",
])
def test_always_allow_keeps_its_exact_rule_for_that_very_command(monkeypatch, command):
    # The approval card offers "Always allow" for this command; the rule it
    # saves is the command's own text and matches nothing else.
    use_shell(monkeypatch, POWERSHELL)
    assert kept(command) == command
    assert allowed(command, command) is True
    assert allowed(command, command + "; Remove-Item x") is False
    assert allowed(command, command + " x") is False
    assert allowed(command, "'" + command + "'") is False


def test_an_exact_rule_does_not_match_a_differently_quoted_command(monkeypatch):
    # POSIX reads both as the same words; PowerShell does not ('a,b' is one
    # string, a,b an array), so only the identical text is allowed.
    use_shell(monkeypatch, POWERSHELL)
    rule = kept("make 'a,b'")
    assert allowed(rule, "make 'a,b'") is True
    assert allowed(rule, "make a,b") is False


@pytest.mark.parametrize("command", ["& (Remove-Item x)", "git status; Remove-Item x", "git status | Out-Null"])
def test_powershell_operators_stay_unmatched(monkeypatch, command):
    use_shell(monkeypatch, POWERSHELL)
    assert allowed("git:*", command) is False


def test_a_plain_powershell_command_is_still_allowed(monkeypatch):
    use_shell(monkeypatch, POWERSHELL)
    assert allowed("git:*", "git push --tags") is True
    assert kept("git push --tags") == "git push --tags"


def test_deny_rules_still_match_in_powershell(monkeypatch):
    use_shell(monkeypatch, POWERSHELL)
    assert denied("Remove-Item:*", "Remove-Item a,b") is True
    assert denied("git push*", "git push origin a,b") is True


def test_a_sandboxed_command_that_may_leave_to_powershell_is_read_as_powershell(monkeypatch):
    use_shell(monkeypatch, ShellProfile("wsl-bash", "/bin/bash", "sandbox", sandboxed=True, host=POWERSHELL))
    assert allowed("git:*", "git log --format=x,y") is False


def test_bash_keeps_reading_braces_and_commas(monkeypatch):
    use_shell(monkeypatch, BASH)
    assert allowed("git:*", "git log --format=x,y") is True
    assert allowed("git:*", "git status{a}") is True


# -- deny rules written for bash also read PowerShell's delete, move and copy

def decide(command: str, *, deny=(), ask=(), allow=()):
    rules = PermissionRules(allow=list(allow), deny=list(deny), ask=list(ask))
    return match_rule(rules, "bash", {"command": command})


@pytest.mark.parametrize("command", [
    "Remove-Item -Recurse -Force .",
    "Remove-Item -Force -Recurse .",
    "ri -r -fo .",
    "Microsoft.PowerShell.Management\\Remove-Item -LiteralPath . -Recurse -Force",
    "git status; del -Recurse -Force .",
    "Remove-Item -Path:. -Recurse -Force",
    "Remove-Item -Filter:*.tmp -Recurse -Force .",
    "Remove-Item -Path: . -Recurse -Force",
])
def test_a_bash_delete_rule_stops_the_powershell_delete(monkeypatch, command):
    use_shell(monkeypatch, POWERSHELL)
    assert decide(command, deny=["bash(rm -rf *)"]) == ("deny", "bash(rm -rf *)")


@pytest.mark.parametrize("command", ["ri x", "del x", "erase x", "rd x", "Remove-Item -Path x"])
def test_every_delete_alias_reads_as_rm(monkeypatch, command):
    use_shell(monkeypatch, POWERSHELL)
    assert decide(command, deny=["bash(rm:*)"]) == ("deny", "bash(rm:*)")


def test_move_and_copy_read_as_mv_and_cp(monkeypatch):
    use_shell(monkeypatch, POWERSHELL)
    assert decide("Move-Item -Path a -Destination b", deny=["bash(mv a b)"])[0] == "deny"
    assert decide("Copy-Item -Recurse a b", deny=["bash(cp -r *)"])[0] == "deny"
    assert decide("Move-Item -PassThru a b", deny=["bash(mv a b)"])[0] == "deny"


def test_an_unreadable_delete_is_asked_about_when_a_delete_rule_exists(monkeypatch):
    use_shell(monkeypatch, POWERSHELL)
    assert decide("& (gcm Remove-Item) x", deny=["bash(rm -rf *)"]) == ("ask", "bash(rm -rf *)")
    assert decide("iex $cmd", deny=["bash(rm:*)"]) == ("ask", "bash(rm:*)")


def test_an_unreadable_command_is_left_alone_without_a_delete_rule(monkeypatch):
    use_shell(monkeypatch, POWERSHELL)
    assert decide("& (gcm Remove-Item) x", deny=["bash(git push*)"]) == (None, None)
    assert decide("Write-Output $env:PATH", deny=["bash(rm -rf *)"]) == (None, None)


def test_a_real_deny_still_wins_over_the_ask(monkeypatch):
    use_shell(monkeypatch, POWERSHELL)
    verdict = decide("& (gcm Remove-Item) x", deny=["bash(rm -rf *)", "bash"])
    assert verdict == ("deny", "bash")


def test_allow_rules_do_not_read_the_lowered_command(monkeypatch):
    use_shell(monkeypatch, POWERSHELL)
    assert allowed("rm:*", "Remove-Item x") is False
    assert kept("Remove-Item -Recurse x") == "Remove-Item -Recurse x"


def test_bash_hosts_read_commands_as_before(monkeypatch):
    use_shell(monkeypatch, BASH)
    assert decide("Remove-Item -Recurse -Force .", deny=["bash(rm -rf *)"]) == (None, None)
    assert decide("& (gcm Remove-Item) x", deny=["bash(rm -rf *)"]) == (None, None)


def posix_words(script: str, shell: str = "powershell") -> list[list[str]]:
    return [words for command in command_text.every_command(script, (shell,)) if (words := command_acts.posix_words(command))]


@pytest.mark.parametrize("script,words", [
    ("Remove-Item 'it''s here' -Force | Out-Null; git status", ["rm", "-f", "it's here"]),
    ('del "a b" -Recurse', ["rm", "-r", "a b"]), ("Remove-Item a,b", ["rm", "a", "b"]), ("Remove-Item `x", ["rm", "x"]),
    ("Remove-Item \u201cx\u201d > log.txt", ["rm", "x"]), ("Get-ChildItem | % { Remove-Item $_ }", ["rm", "$_"]),
    ("Remove-Item (Join-Path a b) -Recurse", ["rm", "-r", "(Join-Path a b)"]), ("$x = ri -r -fo -Filter *.tmp a", ["rm", "-rf", "a"]),
])
def test_a_powershell_delete_is_read_as_rm_spells_it(script, words):
    assert posix_words(script) == [words]


# -- a backslash quotes nothing in PowerShell and cmd.exe

@pytest.mark.parametrize("command", [
    r"echo a\; Remove-Item -Recurse -Force C:\x", r"echo C:\x\| iex", r"echo C:\x\&whoami",
    'echo "C:\\" ; Remove-Item x ; echo "\\"', "echo \"a\u201d ; Remove-Item x ; echo \u201cb\"",
])
def test_a_backslash_or_a_typographic_quote_hides_no_second_command(monkeypatch, command):
    use_shell(monkeypatch, POWERSHELL)
    assert allowed("echo:*", command) is False
    assert allowed("echo:*", r"echo C:\x\y") is True


def outside(tool: str, command: str, mode: str = "ask", kind: str = "", **rules) -> tuple[str, str]:
    from types import SimpleNamespace

    from openprogram.runtime.harnesses.permissions import evaluate_harness_permission
    from openprogram.runtime.permissions.authority import local_owner_authority

    request = SimpleNamespace(**local_owner_authority(), permission_mode=mode, permission_rules=PermissionRules(**rules),
                              session_id="s", source="cli", agent_id="main")
    found = evaluate_harness_permission(request, tool=tool, arguments={"command": command}, kind=kind)
    return found.outcome, found.code


@pytest.mark.parametrize("tool", ["PowerShell", "pwsh", "cmd"])
def test_an_outside_agents_shell_is_read_as_that_shell_on_a_bash_host(monkeypatch, tool):
    use_shell(monkeypatch, BASH)
    for command in (r"echo a\; Remove-Item -Recurse -Force C:\x", r"echo C:\x\| iex", "echo {x}", "echo a,b"):
        assert outside(tool, command, allow=["bash(echo:*)"]) == ("ask", "MODE_APPROVAL"), command
    assert outside(tool, r"echo C:\x\y", allow=["bash(echo:*)"])[0] == "allow"
    assert outside(tool, "echo hi", allow=[f"{tool}(echo:*)"])[0] == "allow"
    for command in ("Remove-Item -Recurse -Force x", "rm -r -fo x", "rd -Recurse -Force x"):
        assert outside(tool, command, "bypass", deny=["bash(rm -rf *)"]) == ("deny", "RULE_DENY"), command
    # ``cmd`` has no such command.
    assert outside(tool, "iex $x", "bypass", deny=["bash(rm -rf *)"])[0] == ("allow" if tool == "cmd" else "ask")
    assert outside(tool, "Get-Date", "bypass", deny=["bash(rm -rf *)"])[0] == "allow"
    # The agent's own bash tool keeps the reading of the host shell.
    assert outside("bash", "echo a,b", allow=["bash(echo:*)"])[0] == "allow"


def test_an_outside_agents_cmd_command_is_read_as_cmd_reads_it(monkeypatch):
    use_shell(monkeypatch, BASH)
    for command in ("echo 'a & del x'", 'echo "a\\" & del x & rem "', 'echo ^" & del x & rem "', "echo %PATH%"):
        assert outside("cmd", command, allow=["bash(echo:*)"])[0] == "ask", command
    for command in ("rd /s /q x", "cd y && rd /s/q x", "del /f /s x", "r^d /s /q x"):
        assert outside("cmd", command, "bypass", deny=["bash(rm -rf *)"])[0] == "deny", command
    assert outside("cmd", "rd x", "bypass", deny=["bash(rm -rf *)"])[0] == "allow"
    assert outside("cmd", "rd x", "bypass", deny=["bash(rm:*)"])[0] == "deny"


CMD_DELETES = [
    "if exist x rd /s /q x", 'if not exist "a b" rd /s /q x', "if /i %A%==b rd /s /q x", 'if "%A%" == "b" rd /s /q x',
    "if 1 equ 1 rd /s /q x", "if errorlevel 1 rd /s /q x", "if exist x (rd /s /q x)", "if exist x (echo a) else rd /s /q x",
    "cd /d x && if exist b rd /s /q b", "call rd /s /q x", "@call rd /s /q x", "for %i in (a b) do rd /s /q %i",
    "for %i in (a b) do @if exist %i rd /s /q %i", "for /f %i in ('rd /s /q x') do echo %i", 'start "" /b rd /s /q x',
    "start /wait /d C:\\ rd /s /q x", "rd x/s/q", "rd /s /q ^\n x",
    pytest.param('cmd /c "if exist x rd /s /q x"',
                 marks=pytest.mark.skipif(os.name != "nt", reason="cmd is a program that starts another on Windows only")),
]


@pytest.mark.parametrize("command", [*CMD_DELETES, "echo don't & rd /s /q x & echo won't", 'echo 5" a\nrd /s /q x\necho 6" a'])
def test_a_delete_rule_holds_for_a_cmd_delete_behind_another_word(monkeypatch, command):
    use_shell(monkeypatch, BASH)
    assert outside("cmd", command, "bypass", deny=["bash(rm -rf *)"]) == ("deny", "RULE_DENY")
    assert outside("cmd", command, "bypass", deny=["bash(rm:*)"]) == ("deny", "RULE_DENY")


def test_a_rule_holds_for_every_command_of_a_cmd_line(monkeypatch):
    use_shell(monkeypatch, BASH)
    for command in ("if exist .git git push", "echo don't & git push & echo won't", "(git push)"):
        assert outside("cmd", command, "bypass", deny=["bash(git push:*)"])[0] == "deny", command
    for command in ("if exist x rd x", "echo a (rd /s /q x)", 'echo "a & rd /s /q x"', "dir /s x", "if exist x dir /s /q x"):
        assert outside("cmd", command, "bypass", deny=["bash(rm -rf *)"])[0] != "deny", command
    # A program named by a variable may be a delete.
    assert outside("cmd", "set r=rd & %r% /s /q x", "bypass", deny=["bash(rm -rf *)"]) == ("ask", "RULE_ASK")
    assert outside("cmd", "if exist x dir x", "bypass", deny=["bash(rm -rf *)"])[0] == "allow"


@pytest.mark.parametrize("command", CMD_DELETES[:3] + CMD_DELETES[9:10])
def test_a_delete_rule_holds_for_cmd_started_from_git_bash(monkeypatch, command):
    import os

    if os.name != "nt":
        pytest.skip("cmd.exe is read as a shell on Windows")
    use_shell(monkeypatch, BASH)
    assert decide("cmd //c '" + command + "'", deny=["bash(rm -rf *)"])[0] == "deny"


@pytest.mark.parametrize("command", [
    "# don't stop\nrm -rf x\n# it's done", "echo a # it's\nrm -rf x\necho 'b'", "# don't\necho $(rm -rf x)\n# it's",
    "cat > a <<'EOF'\nIt's\nEOF\nrm -rf x\necho 'b'", "cat <<A <<B\nit's\nA\nb\nB\nrm -rf x\necho 'b'",
])
def test_an_apostrophe_in_a_comment_or_a_here_document_hides_no_command(monkeypatch, command):
    use_shell(monkeypatch, BASH)
    assert decide(command, deny=["bash(rm -rf *)"])[0] == "deny"
    assert decide(command.replace("rm -rf", "ls"), deny=["bash(rm -rf *)"]) == (None, None)


@pytest.mark.parametrize("command", [
    # ``#`` in the middle of a word begins no comment, so the quotes after it count.
    "echo \\ #'\n' ; rm -rf x #'", "echo a\\;#'\n'; rm -rf x '", "echo a\\&#'\n'; rm -rf x '",
    "echo a\\\n#'\n'; rm -rf x '", "echo $(true)#'\n'; rm -rf x '", "echo a\u00a0#'\n'; rm -rf x '",
    "echo ${x:- #'\n'}; rm -rf x; echo '", "echo `true #`'\n'; rm -rf x '",
    "echo a\\;#'\n'$(rm -rf x)'", "echo a\\;#'\n'`rm -rf x`'",
    # Here it does begin one, and an apostrophe in it opens no string.
    "echo a\\\\ # it's\nrm -rf x\n# it's", "echo \\\n# it's\nrm -rf x\n# it's", "(ls)# it's\nrm -rf x\n# it's",
    "# a\\\n# it's\nrm -rf x\n# it's",
    # Both in one command.
    "# it's\necho a\\;#'\n'; rm -rf x '",
    # After an escaped ``<`` no here-document follows.
    "cat <<A\nit's\nA\necho \\<<B\nrm -rf x\nB\n# it's",
])
def test_an_escaped_separator_before_a_number_sign_hides_no_command(monkeypatch, command):
    use_shell(monkeypatch, BASH)
    for rules in ({"deny": ["bash(rm:*)"]}, {"deny": ["bash(rm -rf *)"]}):
        assert decide(command, **rules)[0] == "deny"
    assert decide(command, ask=["bash(rm:*)"])[0] == "ask"
    assert decide(command.replace("rm -rf", "ls"), deny=["bash(rm:*)"]) == (None, None)


@pytest.mark.parametrize("command", [
    "rm$v -rf x", "$() rm -rf x", "{rm,-rf,x}", "echo ${v:-`rm -rf x`}", "echo $'\\'' ; rm -rf x #'",
    "echo $((1 << 2))\nrm -rf x", "v=$(case a in a) rm -rf x;; esac)", "cat <<A\nA\r\ncat <<'B'\nA\nrm -rf x\nB\n",
    "cat <<A\n$(rm -rf x)\nA", "bash <<'A'\nrm -rf x\nA", "echo 'rm -rf x' | sh", "c='rm -rf x'; $c", "find . -name a -exec rm -rf x \\;",
    "uv run bash -c 'rm -rf x'", "ssh host 'rm -rf x'", "env -S 'rm -rf x'", "f() { rm -rf x; }; f", "sudo -u a -- rm -r -f x",
])
def test_a_delete_rule_holds_wherever_bash_runs_the_command(monkeypatch, command):
    use_shell(monkeypatch, BASH)
    assert decide(command, deny=["bash(rm -rf *)"])[0] == "deny"
    assert decide(command.replace("rm", "ls"), deny=["bash(rm:*)"]) == (None, None)


def test_what_no_shell_runs_is_not_a_command(monkeypatch):
    use_shell(monkeypatch, BASH)
    for command in ("echo a # rm -rf x", "cat > a <<'A'\nrm -rf x\nA", "echo rm -rf x", "git commit -m 'a; rm -rf x'", "docker rm -rf x"):
        assert decide(command, deny=["bash(rm:*)"]) == (None, None), command


def test_nested_comments_are_read_in_reasonable_time():
    began = time.monotonic()
    command_text.every_command("$(# '\n' " * 60 + "ls" + ")" * 60, ("posix",))
    assert time.monotonic() - began < 5


@pytest.mark.parametrize("shell", ["powershell", "cmd"])
def test_an_escaped_quote_hides_no_command(shell):
    commands = {
        "powershell": ["echo `' ; git push ; echo `'", 'echo `" ; git push ; echo `"', "echo a`;#'\n'; git push '"],
        "cmd": ['echo ^" & git push & rem "', 'echo ^^^" & git push & rem ^"', 'echo "a^" & git push'],
    }[shell]
    for command in commands:
        assert holds_for("git push:*", {"command": command}, shell), command
        assert not holds_for("git pull:*", {"command": command}, shell), command


@pytest.mark.parametrize("tool,kind", [("run_command", ""), ("List the folder", "execute")])
def test_a_tool_that_names_no_shell_is_read_as_powershell_on_windows(monkeypatch, tool, kind):
    import os

    use_shell(monkeypatch, BASH)
    answer = outside(tool, r"echo a\; Remove-Item x", kind=kind, allow=["bash(echo:*)"])[0]
    assert answer == ("ask" if os.name == "nt" else "allow")
    assert outside(tool, "git status", kind=kind, allow=["bash(git:*)"])[0] == "allow"
