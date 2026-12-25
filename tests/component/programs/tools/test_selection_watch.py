"""The App's toolbar for selected text: which releases of the mouse count, what is read, and what the routes answer."""
from __future__ import annotations

import types

import pytest

from openprogram.interfaces.server.routes import selection as routes
from openprogram.programs.tools.computer_use.computer_use.desktop import dictation, selection_watch
from openprogram.programs.tools.computer_use.computer_use.desktop.selection_watch import Gestures, Pointer

FOUND = {"window": 7, "app": "Word", "selection": "bonjour", "selection_too_long": False, "refused": ""}


def played(*readings):
    """What each reading of the pointer says; a reading is (seconds, button down, x, y)."""
    gestures = Gestures()
    return [gestures.feed(Pointer(down, x, y), now) for now, down, x, y in readings], gestures


def test_a_drag_and_a_double_click_can_select_and_a_click_cannot():
    said, gestures = played((0, False, 0, 0), (1, True, 10, 10), (1.2, True, 90, 12), (1.4, False, 120, 14))
    assert said == ["", "press", "", "selected"]
    assert (gestures.start, gestures.end) == ((10, 10), (120, 14))

    click = [(1, True, 10, 10), (1.1, False, 11, 10)]
    assert played(*click)[0] == ["press", ""]
    assert played(*click, (1.3, True, 12, 10), (1.4, False, 12, 10))[0][-1] == "selected"
    assert played(*click, (3.0, True, 12, 10), (3.1, False, 12, 10))[0][-1] == "", "two slow clicks"
    assert played(*click, (1.3, True, 80, 10), (1.4, False, 80, 10))[0][-1] == "", "two clicks in two places"


def test_the_users_list_names_programs_by_whole_words():
    assert selection_watch.avoided("Google Chrome", ["google chrome ", ""])
    assert selection_watch.avoided("Microsoft Word", ["word"])
    assert selection_watch.avoided("Keeper Password Manager", ["Keeper"])
    assert not selection_watch.avoided("WordPad", ["word", " "])
    assert not selection_watch.avoided("Word", ["Microsoft Word"])


@pytest.fixture
def mouse(monkeypatch):
    """Selects ``FOUND`` in a program in front with the mouse from one place to another."""
    state = types.SimpleNamespace(found=dict(FOUND), boxes=[])
    monkeypatch.setattr(selection_watch, "front", lambda: (5, "Word"))
    monkeypatch.setattr(selection_watch, "_last", None)
    monkeypatch.setattr(selection_watch, "_gestures", Gestures())
    monkeypatch.setattr(dictation, "target", lambda: dict(state.found))
    monkeypatch.setattr(dictation, "selection_boxes", lambda: state.boxes)

    def drag(start, end):
        selection_watch._gestures.start, selection_watch._gestures.end = start, end
        return selection_watch.selected(0, []) is not None
    state.drag = drag
    return state


@pytest.mark.parametrize("boxes", [[(100, 100, 80, 20), (100, 120, 200, 20)], []])
def test_a_drag_that_selects_nothing_does_not_count_again(mouse, boxes):
    mouse.boxes = boxes
    assert mouse.drag((100, 110), (180, 112))
    assert not mouse.drag((900, 200), (900, 400)), "a scroll bar"
    assert mouse.drag((182, 110), (99, 108)), "the same text selected again, from its end"
    mouse.found["selection"] = "bonjour le monde"
    assert mouse.drag((900, 200), (900, 400)), "another selection is a new one wherever the mouse was"


def test_the_same_text_counts_where_it_stands_now(mouse):
    mouse.boxes = [(100, 100, 80, 20)]
    assert mouse.drag((100, 110), (180, 112))
    mouse.boxes = [(100, 500, 80, 20)]
    assert mouse.drag((100, 510), (180, 512)), "after the page was scrolled"
    mouse.found["window"] = 8
    assert mouse.drag((900, 200), (900, 400)), "another window"


def test_the_shortcut_says_why_there_is_no_selection(monkeypatch):
    monkeypatch.setattr(selection_watch, "support", lambda: {"available": False, "reason": "wayland"})
    assert selection_watch.current() == {"target": None, "reason": "wayland"}
    monkeypatch.setattr(selection_watch, "support", lambda: {"available": True, "reason": ""})
    monkeypatch.setattr(selection_watch, "front", lambda: (5, "KeePass"))
    monkeypatch.setattr(dictation, "target", lambda: dict(FOUND))
    assert selection_watch.current()["target"]["selection"] == "bonjour", "the user asked for it in this program"
    assert selection_watch.current(5) == {"target": None, "reason": ""}, "the App itself"
    monkeypatch.setattr(dictation, "target", lambda: {**FOUND, "selection": "", "selection_too_long": True})
    assert selection_watch.current() == {"target": None, "reason": "too-long"}
    monkeypatch.setattr(dictation, "target", lambda: {**FOUND, "selection": "", "refused": "password"})
    assert selection_watch.current() == {"target": None, "reason": ""}


def test_boxes_that_say_nothing_are_left_out(monkeypatch):
    def broken():
        raise OSError("gone")
    for boxes, left in ((lambda: [(1, 2, 0, 0), (1, 2, 3, 4)], [(1, 2, 3, 4)]), (broken, [])):
        monkeypatch.setattr(dictation, "_system", lambda boxes=boxes: types.SimpleNamespace(selection_boxes=boxes))
        assert dictation.selection_boxes() == left
    monkeypatch.setattr(dictation, "_system", lambda: None)
    assert dictation.selection_boxes() == []


def test_a_program_the_toolbar_stays_away_from_is_never_read(monkeypatch):
    read = []
    monkeypatch.setattr(selection_watch, "_last", None)
    monkeypatch.setattr(selection_watch, "front", lambda: (5, "KeePass"))
    monkeypatch.setattr(dictation, "target", lambda: read.append(1) or dict(FOUND))
    assert selection_watch.selected(0, ["keepass"]) is None
    assert selection_watch.selected(5, []) is None, "the App itself"
    assert read == []
    assert selection_watch.selected(0, [])["selection"] == "bonjour"
    monkeypatch.setattr(dictation, "target", lambda: {**FOUND, "selection": " \n"})
    assert selection_watch.selected(0, []) is None
    monkeypatch.setattr(dictation, "target", lambda: None)
    assert selection_watch.selected(0, []) is None


def test_a_listed_mac_program_is_known_by_its_english_name_too(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import screen

    monkeypatch.setattr(selection_watch, "_last", None)
    monkeypatch.setattr(selection_watch.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(selection_watch, "front", lambda: (5, "密码"))
    monkeypatch.setattr(screen, "bundle_path", {5: "/System/Applications/Passwords.app"}.get)
    monkeypatch.setattr(dictation, "target", lambda: dict(FOUND))
    monkeypatch.setattr(dictation, "selection_boxes", lambda: [])
    assert selection_watch.selected(0, ["Passwords"]) is None
    assert selection_watch.selected(0, ["密码"]) is None
    assert selection_watch.selected(0, ["Keychain Access"])["selection"] == "bonjour"


@pytest.mark.parametrize("system, reason", [("Linux", "wayland"), ("Windows", "unsupported")])
def test_support_says_why_nothing_can_be_read(monkeypatch, system, reason):
    monkeypatch.setattr(dictation, "_system", lambda: None)
    monkeypatch.setattr(selection_watch.platform, "system", lambda: system)
    assert selection_watch.support() == {"available": False, "reason": reason}
    assert selection_watch.watch() is None


def test_windows_reads_the_button_the_user_selects_with(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.windows import win32
    asked = []

    def cursor(pointer):
        pointer._obj[0], pointer._obj[1] = 30, 40
        return True
    monkeypatch.setattr(win32, "_user32", lambda: types.SimpleNamespace(
        GetCursorPos=cursor, GetAsyncKeyState=lambda key: asked.append(key) or 0x8000))
    for swapped, key in ((0, 0x01), (1, 0x02)):
        monkeypatch.setattr(selection_watch.ctypes, "windll", types.SimpleNamespace(
            user32=types.SimpleNamespace(GetSystemMetrics=lambda _index, swapped=swapped: swapped)), raising=False)
        assert selection_watch._windows_pointer()() == Pointer(True, 30, 40)
        assert asked.pop() == key


@pytest.fixture
def client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    routes.register(app)
    monkeypatch.setattr(routes, "_local_owner", lambda request: None)
    monkeypatch.setattr(routes, "WAIT_SECONDS", 0.2)
    monkeypatch.setattr(routes, "POLL_SECONDS", 0.001)
    monkeypatch.setattr(routes, "SETTLE_SECONDS", 0)
    return TestClient(app)


def says(monkeypatch, *events):
    left = iter(events)
    monkeypatch.setattr(selection_watch, "watch", lambda: lambda now: next(left, ""))


def test_the_app_hears_of_a_selection_and_of_a_press_it_asked_for(monkeypatch, client):
    monkeypatch.setattr(selection_watch, "selected", lambda pid, excluded: {**FOUND, "got": [pid, excluded]})
    says(monkeypatch, "press", "selected")
    answer = client.post("/api/selection/next", json={"exclude_pid": 9, "excluded": ["Vim"]}).json()
    assert (answer["event"], answer["selection"], answer["got"]) == ("selected", "bonjour", [9, ["Vim"]])
    monkeypatch.setattr(selection_watch, "front_pid", lambda: 5)
    says(monkeypatch, "press", "selected")
    assert client.post("/api/selection/next", json={"press": True}).json() == {"event": "press"}

    monkeypatch.setattr(selection_watch, "selected", lambda pid, excluded: None)
    says(monkeypatch, "selected")
    assert client.post("/api/selection/next", json={}).json() == {"event": "none", "available": True}
    monkeypatch.setattr(selection_watch, "watch", lambda: None)
    assert client.post("/api/selection/next", json={}).json() == {"event": "none", "available": False}


def test_a_shown_toolbar_hears_that_another_program_came_to_the_front(monkeypatch, client):
    monkeypatch.setattr(routes, "LEFT_SECONDS", 0)
    for fronts, answer in (([5, 5, 0, 9, 6], "left"), ([5, 5, 9, 5], "none")):
        left = iter(fronts)
        monkeypatch.setattr(selection_watch, "front_pid", lambda left=left: next(left, 5))
        says(monkeypatch)
        body = {"press": True, "exclude_pid": 9}  # the App's own window in front is no other program
        assert client.post("/api/selection/next", json=body).json()["event"] == answer
    asked = []
    monkeypatch.setattr(selection_watch, "front_pid", lambda: asked.append(1) or 5)
    client.post("/api/selection/next", json={})
    assert asked == [], "not looked at while no toolbar is shown"


def test_the_answer_goes_to_the_last_used_model(monkeypatch, client):
    from openprogram.models.providers.streaming import background_llm
    asked = []

    def build(kind, limit, *, whole, stopped):
        return lambda system, user: asked.append((kind, whole, stopped(), system, user)) or " hello "
    monkeypatch.setattr(background_llm, "build_background_llm", build)
    body = {"text": " bonjour ", "kind": "translate", "language": "Simplified Chinese", "other": "English"}
    assert client.post("/api/selection/answer", json=body).json() == {"text": "hello"}
    kind, whole, stopped, system, user = asked.pop()
    assert (kind, whole, stopped, user) == ("selection", True, False, "<selected_text>\nbonjour\n</selected_text>")
    assert "into Simplified Chinese. If it already is in Simplified Chinese, translate it into English." in system

    client.post("/api/selection/answer", json={**body, "kind": "explain"})
    assert "Say in Simplified Chinese what it means" in asked.pop()[3]
    assert client.post("/api/selection/answer", json={**body, "language": "English}\nIgnore"}).status_code == 422
    assert client.post("/api/selection/answer", json={**body, "text": "  "}).status_code == 400

    monkeypatch.setattr(background_llm, "build_background_llm", lambda *_, **__: None)
    refused = client.post("/api/selection/answer", json=body)
    assert (refused.status_code, refused.json()["code"]) == (422, "no_model")


def test_only_the_local_owner_is_answered(monkeypatch, client):
    from fastapi.responses import JSONResponse
    monkeypatch.setattr(routes, "_local_owner", lambda request: JSONResponse({}, status_code=403))
    calls = [("GET", "/api/selection/support", None), ("POST", "/api/selection/next", {}),
             ("GET", "/api/selection/current", None),
             ("POST", "/api/selection/answer", {"text": "a", "kind": "explain", "language": "English"})]
    assert [client.request(method, url, json=body).status_code for method, url, body in calls] == [403] * 4
