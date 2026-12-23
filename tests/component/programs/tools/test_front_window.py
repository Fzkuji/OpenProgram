"""The window Quick Entry was opened from: what is reported, and what is left out."""
from __future__ import annotations

import sys
import threading
import types

import pytest

from openprogram.interfaces.server.routes import screenshot
from openprogram.programs.tools.computer_use.computer_use.desktop.windows import front_window, win32


@pytest.fixture
def desktop(monkeypatch):
    """A foreground window of a program without a version resource."""
    window = {"class": "Notepad", "pid": 7}
    monkeypatch.setattr(win32, "_user32", lambda: types.SimpleNamespace(GetForegroundWindow=lambda: 42))
    monkeypatch.setattr(win32, "_class", lambda hwnd: window["class"])
    monkeypatch.setattr(win32, "_window_pid", lambda hwnd: window["pid"])
    monkeypatch.setattr(win32, "_text", lambda hwnd: "notes.txt - Notepad")
    monkeypatch.setattr(win32, "_exe", lambda pid: r"C:\Tools\editor.exe")
    monkeypatch.setattr(front_window, "_description", lambda exe: "")
    monkeypatch.setattr(front_window, "_selection", lambda hwnd: "marked")
    return window


def test_the_window_in_front_comes_with_its_selected_text(desktop):
    assert front_window.front_window() == {
        "id": 42, "pid": 7, "app": "editor", "title": "notes.txt - Notepad", "selection": "marked"}


def test_the_app_itself_and_the_desktop_are_no_window_to_ask_about(desktop):
    assert front_window.front_window(exclude_pid=7) is None
    desktop["class"] = "Progman"
    assert front_window.front_window() is None


def test_an_application_that_fails_or_hangs_has_no_selection(desktop, monkeypatch):
    def broken(_hwnd):
        raise OSError("the element is gone")
    monkeypatch.setattr(front_window, "_selection", broken)
    assert front_window.selection(42) == ""
    release = threading.Event()
    monkeypatch.setattr(front_window, "_selection", lambda _hwnd: release.wait(5) and "late")
    assert front_window.selection(42, timeout=0.05) == ""
    release.set()


@pytest.mark.skipif(sys.platform != "win32", reason="reads a Windows program's version resource")
def test_a_program_is_named_by_its_version_resource():
    assert front_window._description(r"C:\Windows\explorer.exe")
    assert front_window._description(r"C:\Windows\win.ini") == ""


def test_the_route_answers_the_local_owner_only(monkeypatch):
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient

    app = FastAPI()
    screenshot.register(app)
    monkeypatch.setattr(front_window, "front_window", lambda exclude_pid: {"id": 1, "pid": exclude_pid})
    monkeypatch.setattr(screenshot, "_local_owner", lambda request: JSONResponse({}, status_code=403))
    client = TestClient(app)
    assert client.get("/api/screenshot/front-window").status_code == 403
    monkeypatch.setattr(screenshot, "_local_owner", lambda request: None)
    monkeypatch.setattr(screenshot.platform, "system", lambda: "Windows")
    assert client.get("/api/screenshot/front-window?exclude_pid=5").json() == {"window": {"id": 1, "pid": 5}}
    monkeypatch.setattr(screenshot.platform, "system", lambda: "Linux")
    assert client.get("/api/screenshot/front-window").json() == {"window": None}
