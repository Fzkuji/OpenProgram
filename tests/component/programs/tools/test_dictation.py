"""Dictation in other programs: where text may be written, how it is written, and what the routes answer."""
from __future__ import annotations

import types

import pytest

from openprogram.interfaces.server.routes import dictation as routes
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.base import NotDispatched
from openprogram.programs.tools.computer_use.computer_use.desktop.windows import dictation, front_window, win32

EDIT, BUTTON, TEXT, PANE, DOCUMENT = 50004, 50000, 50020, 50033, 50030


class Element:
    """A focused element as UI Automation reports it."""

    def __init__(self, control_type=EDIT, password=False, read_only=None):
        self.CurrentControlType = control_type
        self.CurrentIsPassword = password
        self._read_only = read_only

    def GetCurrentPattern(self, pattern):  # noqa: N802 - COM method name
        if pattern != win32.VALUE or self._read_only is None:
            return None
        value = types.SimpleNamespace(CurrentIsReadOnly=self._read_only)
        return types.SimpleNamespace(QueryInterface=lambda _interface: value)


@pytest.fixture
def desktop(monkeypatch):
    """A window in front with a text field, and a record of what would have been typed."""
    state = types.SimpleNamespace(front=42, element=Element(), window_class="Notepad", selected="", elevated=False,
                                  done=[])
    user32 = types.SimpleNamespace(GetForegroundWindow=lambda: state.front, GetAsyncKeyState=lambda _vk: 0,
                                   IsWindow=lambda hwnd: hwnd != 99)
    monkeypatch.setattr(win32, "_user32", lambda: user32)
    monkeypatch.setattr(win32, "_uia", lambda: (
        types.SimpleNamespace(GetFocusedElement=lambda: state.element),
        types.SimpleNamespace(IUIAutomationValuePattern=object)))
    monkeypatch.setattr(win32, "_class", lambda _hwnd: state.window_class)
    monkeypatch.setattr(win32, "_window_pid", lambda _hwnd: 7)

    def privilege(_pid, _label):
        if state.elevated:
            raise NotDispatched("elevated")
    monkeypatch.setattr(dictation, "refuse_higher_privilege", privilege)
    monkeypatch.setattr(dictation, "TARGET_SECONDS", 0.05)
    monkeypatch.setattr(dictation, "FOCUS_SECONDS", 0.05)
    monkeypatch.setattr(dictation, "_ask_for_page", lambda _hwnd: None)
    monkeypatch.setattr(front_window, "app_name", lambda _hwnd: "Notepad")
    monkeypatch.setattr(front_window, "selected_text", lambda _hwnd: state.selected)
    monkeypatch.setattr(dictation, "_type", lambda text: state.done.append(("type", text)))
    monkeypatch.setattr(dictation, "_paste", lambda text: state.done.append(("paste", text)))
    monkeypatch.setattr(dictation._Forward, "restore", staticmethod(
        lambda hwnd: (state.done.append(("front", hwnd)), setattr(state, "front", hwnd))))
    return state


def test_a_line_is_typed_and_text_with_line_breaks_is_pasted(desktop):
    assert dictation.insert("hello") == {"inserted": True, "reason": ""}
    assert dictation.insert("one\r\ntwo")["inserted"]
    assert dictation.insert("new", paste=True)["inserted"]
    assert desktop.done == [("type", "hello"), ("paste", "one\ntwo"), ("paste", "new")]


@pytest.mark.parametrize("change, reason", [
    ({"element": Element(password=True)}, "password"),
    ({"elevated": True}, "elevated"),
    ({"element": Element(BUTTON)}, "not-text"),
    ({"element": Element(DOCUMENT, read_only=True)}, "not-text"),
    ({"element": Element(EDIT, read_only=True)}, "not-text"),
    ({"element": None}, "unreadable"),
    ({"element": Element(PANE), "window_class": "Chrome_WidgetWin_1"}, "unreadable"),
    ({"front": 0}, "no-window"),
    ({"window_class": "Progman"}, "no-window"),
])
def test_nothing_is_written_where_text_does_not_belong(desktop, change, reason):
    for name, value in change.items():
        setattr(desktop, name, value)
    assert dictation.insert("hello") == {"inserted": False, "reason": reason}
    assert desktop.done == []


@pytest.mark.parametrize("element", [
    Element(EDIT, read_only=False), Element(DOCUMENT), Element(TEXT), Element(PANE)])
def test_editors_terminals_and_programs_without_details_take_text(desktop, element):
    desktop.element = element
    assert dictation.insert("hello")["inserted"]


def test_a_focus_that_cannot_be_read_counts_as_a_refusal(desktop, monkeypatch):
    def broken():
        raise OSError("the program does not answer")
    monkeypatch.setattr(win32, "_uia", broken)
    assert dictation.insert("hello")["reason"] == "unreadable"


def test_rewritten_text_replaces_only_what_was_selected(desktop):
    desktop.selected = "old\n"
    desktop.front = 1  # another window came to the front meanwhile
    assert dictation.insert("new\n", window=42, selection="old\n", paste=True)["inserted"]
    assert desktop.done == [("front", 42), ("paste", "new\n")]
    desktop.selected = "something else"
    assert dictation.insert("new", window=42, selection="old\n", paste=True)["reason"] == "selection-changed"
    assert dictation.insert("new", window=99, selection="old\n", paste=True)["reason"] == "no-window"
    assert len(desktop.done) == 2


def test_text_waits_until_the_shortcut_is_released(desktop, monkeypatch):
    monkeypatch.setattr(dictation, "RELEASE_SECONDS", 0.05)
    monkeypatch.setattr(win32._user32(), "GetAsyncKeyState", lambda _vk: -0x8000)
    assert dictation.insert("hello")["reason"] == "keys-held"


def test_the_target_comes_with_its_selection_as_it_stands(desktop):
    desktop.selected = " marked\n"
    assert dictation.target() == {"window": 42, "app": "Notepad", "selection": " marked\n",
                                  "selection_too_long": False, "refused": ""}
    desktop.selected = "x" * (front_window.MAX_SELECTION_CHARS + 1)
    found = dictation.target()
    assert (found["selection"], found["selection_too_long"]) == ("", True)
    desktop.element = Element(password=True)
    assert dictation.target()["refused"] == "password"


def test_one_key_event_pair_per_utf16_unit(monkeypatch):
    sent = []
    monkeypatch.setattr(dictation, "_send", lambda inputs: sent.extend((e.ki.wScan, e.ki.dwFlags) for e in inputs))
    dictation._type("a\U0001f600")
    assert sent == [(0x61, 4), (0x61, 6), (0xD83D, 4), (0xD83D, 6), (0xDE00, 4), (0xDE00, 6)]


def test_a_rewrite_keeps_the_whitespace_around_the_text(monkeypatch):
    from openprogram.models.providers.streaming import background_llm
    asked = []
    monkeypatch.setattr(background_llm, "build_background_llm",
                        lambda kind, limit: lambda system, user: asked.append(user) or "Better.\n")
    assert routes.rewrite("  worse.\n", "improve ") == "  Better.\n"
    assert asked == ["Request: improve\n\n<selected_text>\nworse.\n</selected_text>"]
    monkeypatch.setattr(background_llm, "build_background_llm", lambda kind, limit: lambda system, user: " ")
    with pytest.raises(RuntimeError):
        routes.rewrite("worse", "improve")


def test_the_routes_answer_the_local_owner_only(monkeypatch):
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient

    app = FastAPI()
    routes.register(app)
    client = TestClient(app)
    monkeypatch.setattr(dictation, "target", lambda: {"window": 1})
    monkeypatch.setattr(dictation, "insert", lambda text, **rest: {"inserted": True, "reason": "", "got": [text, rest]})
    calls = [("GET", "/api/dictation/target", None), ("POST", "/api/dictation/insert", {"text": "hello"}),
             ("POST", "/api/dictation/rewrite", {"text": "a", "request": "b"})]
    monkeypatch.setattr(routes, "_local_owner", lambda request: JSONResponse({}, status_code=403))
    assert [client.request(method, url, json=body).status_code for method, url, body in calls] == [403] * 3

    monkeypatch.setattr(routes, "_local_owner", lambda request: None)
    monkeypatch.setattr(routes.platform, "system", lambda: "Windows")
    assert client.get("/api/dictation/target").json() == {"target": {"window": 1}}
    assert client.post("/api/dictation/insert", json={"text": "hello"}).json()["got"] == [
        "hello", {"window": 0, "selection": "", "paste": False}]
    monkeypatch.setattr(routes.platform, "system", lambda: "Darwin")
    assert client.get("/api/dictation/target").json() == {"target": None}
    assert client.post("/api/dictation/insert", json={"text": "hello"}).json() == {
        "inserted": False, "reason": "unsupported"}

    def no_model(_text, _request):
        raise LookupError("No model has been used yet.")
    monkeypatch.setattr(routes, "rewrite", no_model)
    answer = client.post("/api/dictation/rewrite", json={"text": "a", "request": "b"})
    assert (answer.status_code, answer.json()) == (422, {"error": "No model has been used yet."})
