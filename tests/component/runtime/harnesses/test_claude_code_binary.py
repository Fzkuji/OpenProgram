"""Which Claude Code runs: the newest of every install, an unknown version never over a known one."""
from __future__ import annotations

import json
import os
import sys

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
    binary = tmp_path / "claude"
    binary.write_text(f'#!/bin/sh\n"{sys.executable}" -c "print(\'2.1.5 (Claude Code)\')"\n')
    binary.chmod(0o755)
    calls = []
    real = client.binary_version
    monkeypatch.setattr(client, "binary_version", lambda path: calls.append(path) or real(path))
    client._versions.pop(str(binary), None)
    assert client.version_of(str(binary)) == "2.1.5"
    assert client.version_of(str(binary)) == "2.1.5"
    assert calls == [str(binary)]


def _windows(monkeypatch, tmp_path):
    """A Windows user's folders under ``tmp_path``: the platform says win32 and the
    environment names APPDATA and LOCALAPPDATA there, with nothing on PATH."""
    home = tmp_path / "home"
    roaming, local = home / "AppData" / "Roaming", home / "AppData" / "Local"
    for folder in (roaming, local):
        folder.mkdir(parents=True)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("HOME", str(home))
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


def test_on_windows_npms_install_is_found_and_its_cmd_runs_through_cmd_exe(tmp_path, monkeypatch):
    _home, roaming, _local = _windows(monkeypatch, tmp_path)
    npm = roaming / "npm"
    shim = _program(npm / "claude.cmd")
    assert client.installs() == [str(shim)]
    monkeypatch.setenv("COMSPEC", r"C:\Windows\system32\cmd.exe")
    assert client.stream_args(str(shim))[:4] == [r"C:\Windows\system32\cmd.exe", "/c", str(shim), "-p"]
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
