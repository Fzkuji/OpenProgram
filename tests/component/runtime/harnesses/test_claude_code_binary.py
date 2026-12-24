"""Which Claude Code runs: the newest of every install, an unknown version never over a known one."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from openprogram.runtime.harnesses import kept, launch, models
from openprogram.runtime.harnesses.claude_code import client


def test_the_newest_known_version_is_taken():
    versions = {"/a/claude": "2.1.38", "/b/claude": "2.1.330", "/c/claude": "2.1.9"}
    assert client.pick(list(versions), read=versions.get, ask=lambda _p: "") == "/b/claude"


def test_an_install_that_cannot_say_its_version_never_wins_over_one_that_can():
    """An old npm build first on PATH that crashes on ``--version`` loses to the app's build."""
    asked = []

    def ask(path: str) -> str:
        asked.append(path)
        return ""  # it does not start

    picked = client.pick(["/nvm/bin/claude", "/app/claude"],
                         read={"/app/claude": "2.1.330"}.get, ask=ask)
    assert picked == "/app/claude"
    assert asked == ["/nvm/bin/claude"]


def test_a_version_asked_of_the_program_counts_like_one_read():
    picked = client.pick(["/a/claude", "/b/claude"], read=lambda _p: "",
                         ask={"/a/claude": "1.0.3", "/b/claude": "2.0.0"}.get)
    assert picked == "/b/claude"


def test_with_no_version_known_the_first_is_taken_and_one_alone_is_not_asked():
    assert client.pick(["/a/claude", "/b/claude"], read=lambda _p: "", ask=lambda _p: "") == "/a/claude"
    assert client.pick(["/only/claude"], read=lambda _p: "", ask=lambda _p: (_ for _ in ()).throw(AssertionError)) \
        == "/only/claude"
    assert client.pick([]) is None


def test_the_version_is_read_where_it_is_installed(tmp_path):
    app = tmp_path / "Claude" / "claude-code" / "2.1.330" / "abc" / "claude.app" / "Contents" / "MacOS" / "claude"
    app.parent.mkdir(parents=True)
    app.write_text("")
    assert client.installed_version(str(app)) == "2.1.330"
    native = tmp_path / "share" / "claude" / "versions" / "2.1.200"
    native.parent.mkdir(parents=True)
    native.write_text("")
    link = tmp_path / "bin-claude"
    link.symlink_to(native)
    assert client.installed_version(str(link)) == "2.1.200"
    package = tmp_path / "node_modules" / "@anthropic-ai" / "claude-code"
    package.mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({"name": "@anthropic-ai/claude-code", "version": "1.0.3"}))
    (package / "cli.js").write_text("")
    assert client.installed_version(str(package / "cli.js")) == "1.0.3"
    assert client.installed_version(str(tmp_path / "nowhere")) == ""


def test_the_override_wins_and_installs_are_listed_once(tmp_path, monkeypatch):
    binary = tmp_path / "mine"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    monkeypatch.setenv("OPENPROGRAM_CLAUDE_BINARY", str(binary))
    assert client.binary_path() == str(binary)
    monkeypatch.delenv("OPENPROGRAM_CLAUDE_BINARY")
    one, two = tmp_path / "one", tmp_path / "two"
    for folder in (one, two):
        folder.mkdir()
    real = one / "claude"
    real.write_text("#!/bin/sh\n")
    real.chmod(0o755)
    (two / "claude").symlink_to(real)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_APP_DIR", str(tmp_path / "app"))
    monkeypatch.setenv("PATH", f"{one}:{two}")
    monkeypatch.setattr(client, "_login_dirs", lambda: [])
    assert client.installs() == [str(real)]
    assert client.binary_path() == str(real)


def test_a_version_answer_is_kept_while_the_file_is_the_same(tmp_path, monkeypatch):
    windows = sys.platform == "win32"
    binary = tmp_path / ("claude.cmd" if windows else "claude")
    binary.write_text("@echo 2.1.5 (Claude Code)\n" if windows else
                      f'#!/bin/sh\n"{sys.executable}" -c "print(\'2.1.5 (Claude Code)\')"\n')
    binary.chmod(0o755)
    calls = []
    real = client.binary_version
    monkeypatch.setattr(client, "binary_version", lambda path: calls.append(path) or real(path))
    monkeypatch.setattr(launch, "_versions", {})
    assert client.version_of(str(binary)) == "2.1.5"
    assert client.version_of(str(binary)) == "2.1.5"
    assert calls == [str(binary)]


def test_installs_that_do_not_say_their_version_are_asked_at_once():
    together = threading.Barrier(2)

    def ask(path):
        together.wait(10)  # passes only while the other one is being asked
        return {"/one": "2.1.5", "/two": "2.1.9"}[path]

    assert client.pick(["/one", "/two"], read=lambda path: "", ask=ask) == "/two"


@pytest.fixture
def login_shell(monkeypatch):
    """A login shell that answers when it is let: ``asked`` counts, ``answer`` is its PATH, and
    ``read_again`` how often its answer had the harnesses read again."""
    class Shell:
        asked, answer, may, read_again = 0, ["/first"], threading.Event(), 0

        @classmethod
        def another_path(cls):
            cls.read_again += 1

    def ask():
        Shell.asked += 1
        assert Shell.may.wait(10)
        return list(Shell.answer)

    monkeypatch.setattr(client, "_login", (0.0, []))
    monkeypatch.setattr(client, "_login_changed", 0.0)
    monkeypatch.setattr(client, "_shell_path", ask)
    monkeypatch.setattr(models, "read_all_again", Shell.another_path)
    return Shell


def _login_asked():
    """Wait until nobody asks the login shell."""
    assert client._asking_login.acquire(timeout=10)
    client._asking_login.release()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no login shell")
def test_one_login_shell_answers_all_who_wait(login_shell):
    with ThreadPoolExecutor(6) as pool:
        waiting = [pool.submit(client._login_dirs) for _ in range(6)]
        login_shell.may.set()
        assert [found.result(10) for found in waiting] == [["/first"]] * 6
    assert login_shell.asked == 1


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no login shell")
def test_an_old_login_path_is_answered_while_the_shell_is_asked_again(login_shell, monkeypatch):
    login_shell.may.set()
    assert client._login_dirs() == ["/first"]
    login_shell.may.clear()
    login_shell.answer = ["/second"]
    monkeypatch.setattr(client, "_login", (time.monotonic() - client.LOGIN_PATH_SECONDS, ["/first"]))
    with ThreadPoolExecutor(1) as pool:
        assert pool.submit(client._login_dirs).result(5) == ["/first"]
    login_shell.may.set()
    _login_asked()
    assert client._login_dirs() == ["/second"] and login_shell.asked == 2
    login_shell.answer = []  # it did not answer: the last PATH stays
    monkeypatch.setattr(client, "_login", (time.monotonic() - client.LOGIN_PATH_SECONDS, ["/second"]))
    client._login_dirs()
    _login_asked()
    assert client._login_dirs() == ["/second"] and login_shell.asked == 3
    assert login_shell.read_again == 1  # for the other PATH, not for the shell that did not answer


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no login shell")
def test_nobody_waits_for_the_login_shell_over_the_path_the_last_worker_kept(login_shell, tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr(kept, "in_worker", lambda: True)
    kept.put("login-path", client._login_stamp(), ["/kept"])
    began = time.monotonic()
    with ThreadPoolExecutor(6) as pool:
        waiting = [pool.submit(client._login_dirs) for _ in range(6)]
        try:
            assert [found.result(5) for found in waiting] == [["/kept"]] * 6  # the shell has not answered
        finally:
            login_shell.may.set()
    _login_asked()
    assert client._login_dirs() == ["/first"] and login_shell.asked == 1
    assert login_shell.read_again == 1 and not client.login_path_unchanged_since(began)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no login shell")
def test_a_folder_under_another_link_is_the_same_path(login_shell, tmp_path, monkeypatch):
    """fnm gives each shell a link of its own to the folder of one Node version."""
    links = [tmp_path / "one", tmp_path / "two"]
    for link in links:
        link.symlink_to(tmp_path)
    login_shell.may.set()
    login_shell.answer = [str(links[1])]
    monkeypatch.setattr(client, "_login", (float("-inf"), [str(links[0])]))
    client._login_dirs()
    _login_asked()
    assert client._login_dirs() == [str(links[1])] and login_shell.read_again == 0


def _windows(monkeypatch, tmp_path):
    """A Windows user's folders under ``tmp_path``: the platform says win32 and the
    environment names APPDATA and LOCALAPPDATA there, with nothing on PATH."""
    home = tmp_path / "home"
    roaming, local = home / "AppData" / "Roaming", home / "AppData" / "Local"
    for folder in (roaming, local):
        folder.mkdir(parents=True)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.delenv("CLAUDE_APP_DIR", raising=False)
    monkeypatch.delenv("OPENPROGRAM_CLAUDE_BINARY", raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(client, "_login_dirs", lambda: [])
    return home, roaming, local


def _program(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("MZ")
    path.chmod(0o755)
    return path


def test_on_windows_the_claude_apps_builds_and_the_native_installers_exe_are_found(tmp_path, monkeypatch):
    """claude.exe, not a bare ``claude``: the Claude app keeps its builds in
    %APPDATA%\\Claude\\claude-code\\<version>, the native installer in ~\\.local\\bin."""
    home, roaming, _local = _windows(monkeypatch, tmp_path)
    old = _program(roaming / "Claude" / "claude-code" / "2.1.9" / "claude.exe")
    new = _program(roaming / "Claude" / "claude-code" / "2.1.330" / "claude.exe")
    native = _program(home / ".local" / "bin" / "claude.exe")
    _program(home / ".local" / "bin" / "claude")  # never run on Windows: CreateProcess refuses it
    assert client.app_dir() == roaming / "Claude"
    assert client.app_binaries() == [new, old]
    assert client.installs() == [str(new), str(old), str(native)]
    assert client.installed_version(str(new)) == "2.1.330"


def test_on_windows_npms_install_is_found(tmp_path, monkeypatch):
    _home, roaming, _local = _windows(monkeypatch, tmp_path)
    npm = roaming / "npm"
    shim = _program(npm / "claude.cmd")
    assert client.installs() == [str(shim)]
    assert client.stream_args(str(shim))[:2] == [str(shim), "-p"]
    assert client.stream_args(r"C:\x\claude.exe")[:2] == [r"C:\x\claude.exe", "-p"]


def test_on_windows_the_program_npms_sh_shim_runs_is_found(tmp_path, monkeypatch):
    """What a failed npm install left (the sh shim alone) still leads to Claude Code's own exe."""
    _home, roaming, _local = _windows(monkeypatch, tmp_path)
    npm = roaming / "npm"
    exe = _program(npm / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe")
    (npm / "claude").write_text('#!/bin/sh\nbasedir=$(dirname "$0")\n'
                                'exec "$basedir/node_modules/@anthropic-ai/claude-code/bin/claude.exe"   "$@"\n')
    assert [os.path.normpath(p) for p in client.installs()] == [os.path.normpath(str(exe))]


def test_on_windows_msix_claude_desktop_binaries_are_found(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from openprogram.models.gateway.agents import desktop_dirs

    _home, _roaming, local = _windows(monkeypatch, tmp_path)
    monkeypatch.setattr(desktop_dirs, "sys", SimpleNamespace(platform="win32"))
    msix_exe = _program(
        local / "Packages" / "Claude_pzs8sxrjxfjjc" / "LocalCache" / "Roaming" / "Claude"
        / "claude-code" / "2.1.400" / "claude.exe"
    )
    assert client.app_binaries() == [msix_exe]
    assert client.installs() == [str(msix_exe)]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch files")
def test_a_batch_file_below_a_folder_with_blanks_gets_every_argument(tmp_path):
    folder = tmp_path / "John Doe & Co"
    folder.mkdir()
    (folder / "echo.py").write_text("import json, sys; print(json.dumps({'type': 'said', 'argv': sys.argv[1:]}))")
    binary = folder / "claude.cmd"
    binary.write_text(f'@"{sys.executable}" "%~dp0echo.py" %*\n')
    arguments = ["--settings", str(folder / "launch.json"), "--mcp-config", '{"a": "b & c", "n": "%PATH%"}']
    process = client.ClaudeProcess([*client.command(str(binary)), *arguments])
    process.start()
    try:
        assert process.messages.get(timeout=30)["argv"] == arguments
    finally:
        process.kill()
    with pytest.raises(client.ClaudeError, match="line breaks"):
        client.ClaudeProcess([str(binary), "one\ntwo"]).start()


@pytest.mark.skipif(sys.platform != "win32", reason="the PATH a Windows program's installer changes")
def test_an_agent_installed_while_openprogram_runs_is_found(tmp_path, monkeypatch):
    """Its installer changed the PATH in the registry, which a running Worker does not get."""
    from openprogram.runtime.harnesses.codex import client as codex
    from openprogram.runtime.harnesses.cursor import client as cursor
    from openprogram.runtime.harnesses.deepseek import client as deepseek
    from openprogram.runtime.harnesses.gemini_cli import client as gemini
    from openprogram.runtime.harnesses.hermes import client as hermes

    login_dirs = client._login_dirs
    _home, roaming, local = _windows(monkeypatch, tmp_path)
    monkeypatch.setattr(client, "_login_dirs", login_dirs)
    registry: list[str] = []
    monkeypatch.setattr(client, "_registry_path", lambda: list(registry))
    for name in ("CURSOR_AGENT_BINARY", "DSH_BINARY", "GEMINI_CLI_BINARY", "HERMES_BINARY"):
        monkeypatch.delenv(name, raising=False)
    missing = tmp_path / "no-codex"
    monkeypatch.setenv("OPENPROGRAM_CODEX_BINARY", str(missing))
    assert codex.binary_path() is None
    monkeypatch.delenv("OPENPROGRAM_CODEX_BINARY")
    monkeypatch.setattr("openprogram.state.user.config.read_config_value", lambda *_a, **_k: None)

    def found() -> dict:
        monkeypatch.setattr(cursor, "_found", (None, 0.0))
        monkeypatch.setattr(gemini, "_found", {})
        monkeypatch.setattr(hermes, "_found", {})
        return {"codex": codex.binary_path(), "cursor-agent": cursor.binary_path(), "dsh": deepseek.binary_path(),
                "gemini": gemini.binary_path(), "hermes": hermes.binary_path()}

    assert set(found().values()) == {None}
    folder = tmp_path / "New Tools"
    for name in ("codex", "cursor-agent", "dsh", "gemini", "hermes"):
        _program(folder / f"{name}.cmd")
    registry.append(str(folder))  # seen at once, not after the login shell's hour
    assert {name: os.path.dirname(path or "") for name, path in found().items()} == dict.fromkeys(found(), str(folder))
    # npm's own folder counts too, and Node's joins the PATH the agent's process gets.
    registry[:] = [str(tmp_path / "nodejs")]
    _program(tmp_path / "nodejs" / "node.exe")
    _program(roaming / "npm" / "codex.cmd")
    _program(local / "cursor-agent" / "cursor-agent.cmd")
    assert codex.binary_path().lower() == str(roaming / "npm" / "codex.cmd").lower()
    monkeypatch.setattr(cursor, "_found", (None, 0.0))
    assert cursor.binary_path() == str(local / "cursor-agent" / "cursor-agent.cmd")
    assert client.node_path_env()["PATH"].split(os.pathsep)[-1] == str(tmp_path / "nodejs")
