"""What counts as a terminal, and what comes in when there is none."""
from __future__ import annotations

import getpass
import io
import os
import sys
import time
from types import SimpleNamespace

import pytest

from openprogram.host._platform.environment import input_arrives
from openprogram.host._platform.terminal import is_terminal, split_command
from openprogram.interfaces.cli import terminal

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="getpass reads the console only on Windows")


def test_the_null_device_a_file_and_a_pipe_are_no_terminal(tmp_path) -> None:
    (tmp_path / "in.txt").write_text("x")
    read_end, write_end = os.pipe()
    with open(os.devnull) as null, open(tmp_path / "in.txt") as file, os.fdopen(read_end) as pipe:
        assert [is_terminal(null), is_terminal(file), is_terminal(pipe), is_terminal(None)] == [False] * 4
    os.close(write_end)


def test_a_stream_without_a_descriptor_answers_for_itself() -> None:
    assert is_terminal(SimpleNamespace(isatty=lambda: True))
    assert not is_terminal(io.StringIO())


def test_waiting_for_input_ends_with_the_first_byte_and_with_the_end_of_the_pipe() -> None:
    read_end, write_end = os.pipe()
    try:
        started = time.monotonic()
        assert not input_arrives(read_end, 0.1)
        assert time.monotonic() - started < 5
        os.write(write_end, b"x")
        assert input_arrives(read_end, 0)
        assert os.read(read_end, 1) == b"x"
    finally:
        os.close(write_end)
    try:
        assert input_arrives(read_end, 0)
    finally:
        os.close(read_end)


@pytest.mark.parametrize("command, windows, posix", [
    ("code --wait", ["code", "--wait"], ["code", "--wait"]),
    (r'"C:\Program Files\x\code.exe" --wait', [r"C:\Program Files\x\code.exe", "--wait"],
     [r"C:\Program Files\x\code.exe", "--wait"]),
    ("", [], []),
])
def test_a_command_written_as_one_string(command, windows, posix) -> None:
    assert split_command(command) == (windows if sys.platform == "win32" else posix)


@windows_only
def test_a_secret_is_read_from_the_pipe_when_there_is_no_console(monkeypatch, capsys) -> None:
    monkeypatch.setattr(getpass, "getpass", lambda _prompt: pytest.fail("waits for a console"))
    monkeypatch.setattr(sys, "stdin", io.StringIO("first\nsecond\n"))
    assert [terminal.read_secret("Token: "), terminal.read_secret("Token: ")] == ["first", "second"]
    with pytest.raises(EOFError):
        terminal.read_secret("Token: ")
    with open(os.devnull) as null:
        monkeypatch.setattr(sys, "stdin", null)
        with pytest.raises(EOFError):
            terminal.read_secret("Token: ")
    assert capsys.readouterr().out == ""


@windows_only
@pytest.mark.parametrize("encoding", ["cp1252", "cp936"])
def test_a_secret_from_powershell_comes_without_its_byte_order_mark(monkeypatch, encoding) -> None:
    # What Windows PowerShell sends with $OutputEncoding = [Text.Encoding]::UTF8.
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"\xef\xbb\xbf123:abc\r\nxapp-1\r\n"), encoding=encoding))
    assert [terminal.read_secret("Token: "), terminal.read_secret("Token: ")] == ["123:abc", "xapp-1"]


@windows_only
def test_a_secret_after_a_plain_answer_is_the_next_line(monkeypatch) -> None:
    """The text layer has read ahead; neither its lines nor the pipe's end are waited for."""
    read_end, write_end = os.pipe()
    os.write(write_end, "region\nsecret\npass é\n".encode("utf-8"))
    with os.fdopen(read_end, encoding="utf-8") as pipe:
        monkeypatch.setattr(sys, "stdin", pipe)
        try:
            assert pipe.readline() == "region\n"
            assert [terminal.read_secret("Key: "), terminal.read_secret("Key: ")] == ["secret", "pass é"]
        finally:
            os.close(write_end)


def test_a_channel_login_saves_only_what_can_start(monkeypatch, capsys, tmp_path) -> None:
    from openprogram.interfaces.channels import accounts
    from openprogram.interfaces.cli.commands.background_processes.channels import _login_account

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    answers = iter(["", EOFError()])

    def nothing(_prompt):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(terminal, "read_secret", nothing)
    assert not _login_account("slack", "default")
    assert "No token given" in capsys.readouterr().err

    # One of two values cannot start the account: nothing is saved, and the message names the other.
    monkeypatch.setattr(terminal, "read_secret", lambda prompt: " bot " if "Bot" in prompt else "")
    assert not _login_account("slack", "default")
    assert "App-level token" in capsys.readouterr().err
    assert accounts.list_all_accounts() == []

    monkeypatch.setattr(terminal, "read_secret", lambda prompt: " bot " if "Bot" in prompt else "app")
    assert _login_account("slack", "default")
    # An empty entry keeps the saved value.
    monkeypatch.setattr(terminal, "read_secret", lambda prompt: "new" if "Bot" in prompt else "")
    assert _login_account("slack", "default")
    assert accounts.load_credentials("slack", "default") == {"bot_token": "new", "app_token": "app"}


def test_logout_asks_nobody_when_stdin_is_the_null_device(monkeypatch, capsys) -> None:
    from openprogram.interfaces.cli.commands.providers import logout

    stored = SimpleNamespace(credentials=[SimpleNamespace(display_label=lambda: "a key")])
    monkeypatch.setattr(logout, "get_store", lambda: SimpleNamespace(get=lambda _provider: stored))
    with open(os.devnull) as null:
        monkeypatch.setattr(sys, "stdin", null)
        assert logout._cmd_logout("openai", skip_confirm=False) == 1
    assert "--yes" in capsys.readouterr().err


@pytest.mark.parametrize("data", [
    "说 你好\n看\n".encode("utf-8"), "说 你好\n看\n".encode("utf-8-sig"),
    "说 你好\r\n看\r\n".encode("utf-16"), "\ufeff说 你好\n看\n".encode("utf-16-be"),
])
def test_piped_text_is_unicode_whatever_the_code_page(data) -> None:
    # The text layer decodes as a Windows console program's does by default.
    assert terminal.read_all(io.TextIOWrapper(io.BytesIO(data), encoding="cp1252")) == "说 你好\n看\n"


def test_a_line_that_is_not_utf8_leaves_the_others_readable() -> None:
    text = terminal.decoded("你好\n".encode() + b"caf\xe9 1\n" + "看\n".encode())
    assert text.startswith("你好\ncaf") and text.endswith(" 1\n看\n")
