"""Working while the screen is locked: who may unlock, the one armed attempt, the unlock rule, and the lock check."""
from __future__ import annotations

import shutil
import socket
import sys
import tempfile
import time
from pathlib import Path

import pytest

from openprogram.programs.tools.computer_use.computer_use.desktop.macos import locked_use
from openprogram.programs.tools.computer_use.computer_use.desktop.macos.locked_use import plugin


@pytest.fixture
def state(monkeypatch):
    monkeypatch.setattr(locked_use, "_state", locked_use._State())
    return locked_use._state


def test_an_armed_attempt_is_answered_once_and_never_while_paused(state):
    assert locked_use._take_attempt() is False
    state.armed_until = time.monotonic() + 5
    assert locked_use._take_attempt() is True
    assert locked_use._take_attempt() is False
    state.armed_until, state.paused = time.monotonic() + 5, True
    assert locked_use._take_attempt() is False


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")
def test_the_socket_says_allow_only_for_the_armed_attempt(state, monkeypatch):
    # A Unix socket path has to be short, shorter than pytest's own temporary folders.
    folder = Path(tempfile.mkdtemp(prefix="opu-", dir="/tmp")) / "unlock"
    monkeypatch.setattr(locked_use, "SOCKET_DIRECTORY", folder)
    monkeypatch.setattr(locked_use, "SOCKET_PATH", folder / "s.sock")
    locked_use._serve()

    def ask(question: bytes = b"unlock\n") -> bytes:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(str(locked_use.SOCKET_PATH))
            client.sendall(question)
            return client.recv(16)
    try:
        assert ask() == b"deny\n"
        state.armed_until = time.monotonic() + 5
        assert ask(b"other\n") == b"deny\n"
        assert ask() == b"allow\n"
        assert ask() == b"deny\n"
    finally:
        state.server.close()
        shutil.rmtree(folder.parent, ignore_errors=True)


def test_only_an_attended_turn_the_owner_wrote_unlocks(state, monkeypatch):
    from openprogram.runtime.agent import turn_request
    from openprogram.runtime.permissions import identity
    monkeypatch.setattr(locked_use, "enabled", lambda: True)
    monkeypatch.setattr(locked_use, "_conversation", lambda: "chat")
    monkeypatch.setattr(turn_request, "get_turn_request", lambda: object())
    monkeypatch.setattr(identity, "unattended", lambda request: True)
    monkeypatch.setattr(identity, "outside_text", lambda request: False)
    assert "nobody attends" in locked_use.unlock()
    monkeypatch.setattr(identity, "unattended", lambda request: False)
    monkeypatch.setattr(identity, "outside_text", lambda request: True)
    assert "did not write" in locked_use.unlock()
    monkeypatch.setattr(identity, "outside_text", lambda request: False)
    state.paused = True
    assert "paused" in locked_use.unlock()
    state.paused = False
    monkeypatch.setattr(plugin, "installed", lambda: False)
    assert "not installed" in locked_use.unlock()


def test_off_by_default_says_where_to_turn_it_on(state, monkeypatch):
    monkeypatch.setattr(locked_use, "enabled", lambda: False)
    assert "Work while the screen is locked" in locked_use.unlock()


def test_the_unlock_rule_puts_ours_first_and_gives_back_what_was_there():
    codex = {"class": "rule", "rule": ["com.openai.sky.CUAService.AuthorizationPlugin.remote", "use-login-window-ui"],
             "k-of-n": 1, "comment": "kept", "created": 1.0}
    ours = plugin._with_ours(codex)
    assert ours["rule"] == [plugin.RIGHT, *codex["rule"]] and ours["k-of-n"] == 1 and ours["comment"] == "kept"
    assert "created" not in ours
    assert plugin._without_ours(ours)["rule"] == codex["rule"]
    plain = plugin._with_ours({"class": "rule", "rule": "use-login-window-ui"})
    assert plain["rule"] == [plugin.RIGHT, "use-login-window-ui"]
    assert plugin._without_ours(plain) == {"class": "rule", "rule": ["use-login-window-ui"]}


def test_a_lease_ends_with_its_run_and_the_last_one_locks(state, monkeypatch):
    locked = []
    monkeypatch.setattr("openprogram.programs.tools.computer_use.computer_use.desktop.macos.locked_use.shield.lock_now",
                        lambda: locked.append(True))
    state.ours, state.leases = True, {"run-a": time.monotonic(), "run-b": time.monotonic()}
    locked_use.release("run-a")
    assert state.ours and locked == []
    locked_use.release("run-b")
    assert not state.ours and locked == [True]


@pytest.mark.skipif(sys.platform != "darwin", reason="the macOS lock check")
def test_a_locked_screen_says_why_it_stays_locked(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import frameworks
    monkeypatch.setattr(frameworks, "_screen_locked", lambda: True)
    monkeypatch.setattr(locked_use, "unlock", lambda: "automatic unlock could not unlock it")
    with pytest.raises(Exception) as raised:
        frameworks._unlocked()
    assert "It stays locked: automatic unlock could not unlock it." in str(raised.value)
    touched = []
    monkeypatch.setattr(frameworks, "_screen_locked", lambda: False)
    monkeypatch.setattr(locked_use, "touch", lambda: touched.append(True))
    frameworks._unlocked()
    assert touched == [True]
