"""Real MSYS shell source keeps Python/JSON escapes across Windows argv."""
import os
from pathlib import Path
import shlex
import shutil
import sys

import pytest

from openprogram.host.backend import local
from openprogram.host._platform import command_shell


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native MSYS command-line parsing")


@pytest.fixture
def native_bash(monkeypatch):
    if command_shell.host_shell().kind != "git-bash":
        pytest.skip("Git Bash not installed")
    monkeypatch.setattr(local._sandbox, "resolve_policy", lambda **kw: None)


@pytest.mark.parametrize("value", [
    r"C:\Users\project", "ends\\", "\\\\server\\share", 'quote" and apostrophe\'',
    "中文 空格 $HOME `literal`", "first\nsecond\tthird",
])
def test_git_bash_keeps_nested_source_literals(value, native_bash):
    code = "print(repr(" + repr(value) + "))"
    command = shlex.join([Path(sys.executable).as_posix(), "-c", code])
    result = local.LocalBackend().run(command, timeout=10)
    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == repr(value)


def test_command_transport_is_not_exported_to_descendants(native_bash):
    code = "import os; print(os.environ.get('OPENPROGRAM_INTERNAL_SHELL_COMMAND', 'absent')); print(os.environ.get('__openprogram_source', 'absent'))"
    result = local.LocalBackend().run(shlex.join([Path(sys.executable).as_posix(), "-c", code]), timeout=10)
    assert result.exit_code == 0, result.stderr
    assert result.stdout.splitlines() == ["absent", "absent"]
    assert "OPENPROGRAM_INTERNAL_SHELL_COMMAND" not in os.environ


def test_multiline_shell_and_exit_status_are_preserved(native_bash):
    result = local.LocalBackend().run("cat <<'END'\nC:\\Users\\project\nEND\nexit 7", timeout=10)
    assert result.exit_code == 7
    assert result.stdout.strip() == r"C:\Users\project"


def test_windows_programs_write_utf8_in_git_bash(native_bash, tmp_path):
    # cmd.exe writes in the console's code page, which knows few of these.
    for name in ("café.log", "中文.log"):
        (tmp_path / name).write_text("", encoding="utf-8")
    result = local.LocalBackend().run("cmd //c dir //b", timeout=20, cwd=str(tmp_path))
    assert result.exit_code == 0, result.stderr
    assert sorted(result.stdout.split()) == sorted(["café.log", "中文.log"])


def test_a_batch_file_is_read_as_utf8_until_the_code_page_is_set_back(native_bash, tmp_path):
    import ctypes

    page = ctypes.WinDLL("kernel32").GetOEMCP()
    # A letter each system's own code page has: é in 437, 850 and 1252, 中 in 932, 936, 949 and 950.
    letter = next((c for c in "é中я" if c.encode(f"cp{page}", "ignore") and page != 65001), None)
    if letter is None:
        pytest.skip(f"code page {page} is UTF-8 or has none of the letters")
    (tmp_path / f"{letter}.txt").write_text("", encoding="utf-8")
    line = f"@if exist {letter}.txt (echo found) else (echo missing)\r\n"
    (tmp_path / "new.bat").write_bytes(line.encode("utf-8"))
    (tmp_path / "old.bat").write_bytes(line.encode(f"cp{page}"))

    def run(command):
        result = local.LocalBackend().run(command, timeout=20, cwd=str(tmp_path))
        assert result.exit_code == 0, result.stderr
        return result.stdout.split()[-1]

    assert run("./new.bat") == "found"
    assert f"chcp.com {page}" in command_shell.host_shell().syntax
    assert run(f"chcp.com {page} && ./old.bat") == "found"


def test_the_git_bash_command_keeps_the_stdin_it_is_given(native_bash):
    import subprocess

    args, _shell, env = local.host_shell_invocation("cat; echo end")
    done = subprocess.run(args, env=env, input="é\n".encode(), capture_output=True, timeout=20,
                          creationflags=subprocess.CREATE_NO_WINDOW)
    assert done.stdout.decode("utf-8") == "é\nend\n"


@pytest.fixture
def native_powershell(monkeypatch):
    monkeypatch.setattr(local._sandbox, "resolve_policy", lambda **kw: None)
    shell = shutil.which("powershell.exe")
    assert shell
    monkeypatch.setattr(command_shell, "host_shell",
                        lambda platform=None: command_shell.ShellProfile("powershell51", shell, "path"))


@pytest.mark.parametrize("command", ["Get-Item nosuch-item", "throw 'bad'", "Write-Error 'é中'", "if ("])
def test_powershell_errors_are_text(command, native_powershell):
    result = local.LocalBackend().run(command, timeout=30)
    assert result.exit_code == 1
    assert "CLIXML" not in result.stderr and "_x000D_" not in result.stderr
    assert "CategoryInfo" in result.stderr
    if "中" in command:
        assert "é中" in result.stderr


def test_a_long_powershell_command_starts(native_powershell):
    result = local.LocalBackend().run("$text = @'\n" + "é\n" * 50_000 + "'@\n$text.Length; exit 5", timeout=60)
    assert (result.exit_code, result.stdout.strip()) == (5, str(2 * 50_000 - 1)), result.stderr


def test_a_powershell_command_is_not_exported_to_descendants(native_powershell):
    result = local.LocalBackend().run("cmd /c set OPENPROGRAM_INTERNAL", timeout=30)
    assert result.exit_code == 1 and "INTERNAL_SHELL" not in result.stdout


@pytest.mark.parametrize("command", ["$input | % { \"[$_]\" }; exit 4", "[Console]::In.ReadLine(); exit 4",
                                     "findstr x; exit 4"])
def test_a_powershell_command_reads_its_stdin(command, native_powershell):
    import subprocess

    args, _shell, env = local.host_shell_invocation(command)
    done = subprocess.run(args, env=env, input=b"x y\n", capture_output=True, timeout=30,
                          creationflags=subprocess.CREATE_NO_WINDOW)
    assert done.returncode == 4, done.stderr
    assert b"x y" in done.stdout


def test_powershell_input_is_read_as_utf8(native_powershell):
    import subprocess

    text = "\u4f60\u597d \u00e9 \u0444"
    for command, piped, wanted in (
        ("$input | % { \"[$_]\" }; exit 4", f"{text}\n\nlast", f"[{text}]\n[]\n[last]\n"),
        ("\"$(@($input).Count)\"; exit 4", "", "0\n"),
    ):
        args, _shell, env = local.host_shell_invocation(command)
        # A console of its own has the OEM code page.
        done = subprocess.run(args, env=env, input=piped.encode("utf-8"), capture_output=True, timeout=60,
                              creationflags=subprocess.CREATE_NO_WINDOW)
        assert (done.returncode, done.stdout.decode("utf-8").replace("\r\n", "\n")) == (4, wanted), done.stderr


def test_powershell_input_arrives_in_constrained_language_mode():
    import subprocess

    from openprogram.host._platform import terminal

    shell = shutil.which("powershell.exe")
    assert shell
    args, env = terminal.powershell_invocation(shell, "$input | % { \"[$_]\" }; exit 4")
    done = subprocess.run(
        [*args[:-1], "$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'; " + args[-1]],
        env=env, input=b"x y\nz\n", capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
    assert (done.returncode, done.stdout.split(b"\r\n")[:2]) == (4, [b"[x y]", b"[z]"]), done.stderr


def test_native_powershell_fallback_preserves_unicode_and_paths(native_powershell):
    result = local.LocalBackend().run("Write-Output '中文 C:\\Users\\project'; exit 7", timeout=10)
    assert result.exit_code == 7
    assert result.stdout.strip() == r"中文 C:\Users\project"


@pytest.mark.parametrize("command", ["exit 3", "cmd /c exit 3", "$input; exit 3"])
def test_powershell_passes_the_exit_code_in_constrained_language_mode(command):
    # Under AppLocker or WDAC, PowerShell runs a command in ConstrainedLanguage,
    # where the UTF-8 setup before it cannot touch .NET types. That setup is
    # contained, and `exit` (not $host.SetShouldExit) works in either mode.
    import subprocess

    from openprogram.host._platform import terminal

    shell = shutil.which("powershell.exe")
    assert shell
    args, env = terminal.powershell_invocation(shell, command)
    done = subprocess.run(
        [*args[:-1], "$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'; " + args[-1]],
        env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 3, (done.stdout, done.stderr)
