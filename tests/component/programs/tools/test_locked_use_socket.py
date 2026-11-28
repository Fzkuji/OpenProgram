"""Working while the screen is locked: the worker's socket answers the unlock plug-in."""
from __future__ import annotations

import shutil
import socket
import sys
import tempfile
import time
from pathlib import Path

import pytest

from openprogram.programs.tools.computer_use.computer_use.desktop.macos import locked_use


@pytest.fixture
def state(monkeypatch):
    monkeypatch.setattr(locked_use, "_state", locked_use._State())
    return locked_use._state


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
