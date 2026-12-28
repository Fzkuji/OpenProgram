"""Dictation into other programs on a Mac and on Linux under X11, with the system's answers stood in for."""
from __future__ import annotations

import types

import pytest

from openprogram.programs.tools.computer_use.computer_use.desktop.linux import dictation as linux
from openprogram.programs.tools.computer_use.computer_use.desktop.linux import screen as linux_screen
from openprogram.programs.tools.computer_use.computer_use.desktop.macos import dictation as mac
from openprogram.programs.tools.computer_use.computer_use.desktop.macos import screen as mac_screen


# -- macOS ---------------------------------------------------------------------

class Accessibility:
    """AXUIElement calls over one focused element."""

    def __init__(self, state):
        self.state = state

    def AXIsProcessTrusted(self):  # noqa: N802 - the framework's names
        return self.state.trusted

    def AXUIElementCreateSystemWide(self):  # noqa: N802
        return "system"

    def AXUIElementSetMessagingTimeout(self, _element, _seconds):  # noqa: N802
        return 0

    def AXUIElementCopyAttributeValue(self, element, name, _):  # noqa: N802
        if element == "system":
            return (0, "field") if self.state.field is not None else (-25212, None)
        return (0, self.state.field[name]) if name in self.state.field else (-25212, None)

    def AXUIElementIsAttributeSettable(self, _element, name, _):  # noqa: N802
        return 0, name in self.state.settable


@pytest.fixture
def macbook(monkeypatch):
    state = types.SimpleNamespace(
        trusted=True, front=7, settable={"AXSelectedText", "AXValue"}, secure=False, done=[], pastes=True,
        field={"AXRole": "AXTextArea", "AXSelectedText": "", "AXValue": "abc", "AXNumberOfCharacters": 3,
               "AXSelectedTextRange": "{3, 0}"})

    class Driver:
        def front(self):
            return mac_screen.Owner(state.front, "com.example.editor", "Editor") if state.front else None

        def secure_input(self):
            return state.secure

        def type(self, text):
            state.done.append(("type", text))

        def paste(self, text):
            state.done.append(("paste", text))
            if state.pastes:
                state.field = {**state.field, "AXNumberOfCharacters": 3 + len(text)}

    quartz = types.SimpleNamespace(CGEventSourceFlagsState=lambda _source: 0,
                                   CGEventSourceKeyState=lambda _source, code: code == 2)
    monkeypatch.setattr(mac_screen, "_frameworks", lambda: (None, Accessibility(state), quartz, None))
    monkeypatch.setattr(mac_screen, "backend", lambda: Driver())
    monkeypatch.setattr(mac_screen, "bundle_path", lambda _pid: "/Applications/Editor.app")
    monkeypatch.setattr(mac, "_bring_forward", lambda pid: (state.done.append(("front", pid)), setattr(state, "front", pid)))
    return state


def test_a_line_is_typed_on_a_mac_and_longer_text_is_pasted(macbook):
    assert mac.insert("hello") == {"inserted": True, "reason": ""}
    assert mac.insert("one\ntwo")["inserted"]
    assert mac.insert("x" * 201)["inserted"]
    assert [kind for kind, _ in macbook.done] == ["type", "paste", "paste"]


@pytest.mark.parametrize("change, reason", [
    ({"trusted": False}, "no-access"),
    ({"field": None}, "unreadable"),
    ({"field": {"AXRole": "AXWebArea"}, "settable": set()}, "not-text"),
    ({"field": {"AXRole": "AXTextArea"}, "settable": set()}, "not-text"),
    ({"front": 0}, "no-window"),
])
def test_a_mac_program_that_takes_no_text_gets_none(macbook, change, reason):
    for name, value in change.items():
        setattr(macbook, name, value)
    assert mac.insert("hello") == {"inserted": False, "reason": reason}
    assert macbook.done == []


@pytest.mark.parametrize("change", [
    {"field": {"AXRole": "AXSecureTextField"}},
    {"field": {"AXRole": "AXTextField", "AXSubrole": "AXSecureTextField"}},
    {"secure": True},
])
def test_a_mac_password_field_and_secure_input_take_dictation(macbook, change):
    for name, value in change.items():
        setattr(macbook, name, value)
    assert mac.target()["refused"] == ""
    assert mac.insert("hello") == {"inserted": True, "reason": ""}
    assert macbook.done == [("type", "hello")]


@pytest.mark.parametrize("framework, attribute", [
    ("Electron Framework", "AXManualAccessibility"), ("Google Chrome Framework", "AXEnhancedUserInterface")])
@pytest.mark.parametrize("before", [None, {"AXRole": "AXWindow"}])
def test_a_chromium_program_is_asked_for_its_page(macbook, monkeypatch, tmp_path, framework, attribute, before):
    data = tmp_path / "Slack.app" / "Contents" / "Frameworks" / f"{framework}.framework" / "Resources" / "icudtl.dat"
    data.parent.mkdir(parents=True)
    data.write_bytes(b"")
    monkeypatch.setattr(mac_screen, "bundle_path", lambda _pid: str(tmp_path / "Slack.app"))
    field, macbook.field, asked, waits = {**macbook.field, "AXSelectedText": "old"}, before, [], []

    def ask(_self, element, name, value):
        asked.append((element, name, value))
        return -25205     # Electron says so and does it

    def wait(_seconds):
        waits.append(1)
        if len(waits) == 2:
            macbook.field = field
    monkeypatch.setattr(Accessibility, "AXUIElementCreateApplication", lambda _self, pid: f"app {pid}", raising=False)
    monkeypatch.setattr(Accessibility, "AXUIElementSetAttributeValue", ask, raising=False)
    monkeypatch.setattr(mac.time, "sleep", wait)
    assert mac.target()["selection"] == "old"
    assert asked == [("app 7", attribute, True)] and len(waits) == 2
    assert mac.insert("hello")["inserted"] and len(asked) == 1, "it is not asked when it already tells"

    macbook.field = before
    clock = iter(range(100))
    monkeypatch.setattr(mac.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(mac.time, "sleep", lambda _seconds: None)
    assert mac.target()["refused"] == "unreadable", "a page that never tells"


def test_a_field_that_stays_as_it_was_took_nothing(macbook):
    macbook.pastes = False
    assert mac.insert("one\ntwo")["reason"] == "not-pasted"
    macbook.field = {"AXRole": "AXTextArea"}
    assert mac.insert("one\ntwo")["inserted"], "a field that says nothing about itself is given the benefit"


def test_a_mac_selection_is_read_and_must_still_be_there(macbook):
    macbook.field["AXSelectedText"] = "old"
    assert mac.target() == {"window": 7, "app": "Editor", "selection": "old", "selection_too_long": False, "refused": ""}
    macbook.front = 1
    assert mac.insert("new", window=7, selection="old", paste=True)["inserted"]
    assert macbook.done == [("front", 7), ("paste", "new")]
    macbook.field["AXSelectedText"] = "other"
    assert mac.insert("new", window=7, selection="old", paste=True)["reason"] == "selection-changed"
    macbook.trusted = False
    assert mac.target()["refused"] == "no-access"


def test_a_mac_terminal_never_gets_lines_for_a_selection(macbook, monkeypatch):
    driver = mac_screen.backend()
    monkeypatch.setattr(type(driver), "front", lambda self: mac_screen.Owner(7, "com.apple.Terminal", "Terminal"))
    macbook.field["AXSelectedText"] = "old"
    assert mac.insert("a\nb", window=7, selection="old", paste=True)["reason"] == "not-pasted"
    assert macbook.done == []


def test_a_mac_says_where_the_selection_is(macbook, monkeypatch):
    box = types.SimpleNamespace(origin=types.SimpleNamespace(x=10, y=20), size=types.SimpleNamespace(width=30, height=40))
    asked = []

    def bounds(_self, element, name, chosen, _):
        asked.append((element, name, chosen))
        return 0, "value"
    monkeypatch.setattr(Accessibility, "AXUIElementCopyParameterizedAttributeValue", bounds, raising=False)
    monkeypatch.setattr(Accessibility, "AXValueGetValue", lambda _self, value, kind, _: (True, box), raising=False)
    monkeypatch.setattr(Accessibility, "kAXValueCGRectType", 3, raising=False)
    assert mac.selection_boxes() == [(10, 20, 30, 40)]
    assert asked == [("field", "AXBoundsForRange", "{3, 0}")]
    macbook.trusted = False
    assert mac.selection_boxes() == []


def test_a_key_is_watched_on_a_mac(macbook):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import keyboard
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(keyboard, "character_key", lambda char: ({"d": 2, "e": 14}.get(char, 0xFF), 0))
        assert mac.key_state("D")() is True
        assert mac.key_state("E")() is False
        assert mac.key_state("ß") is None
    assert mac.key_state("Space")() is False
    assert mac.key_state("MediaPlayPause") is None


# -- Linux ---------------------------------------------------------------------

class States:
    def __init__(self, editable):
        self.editable = editable

    def contains(self, _state):
        return self.editable


class Field:
    """An AT-SPI element with a text interface."""

    def __init__(self, role="text", editable=True):
        self.role, self.editable, self.length, self.selected = role, editable, 3, ""

    def get_role_name(self):
        return self.role

    def get_state_set(self):
        return States(self.editable)


@pytest.fixture
def x11_desktop(monkeypatch):
    state = types.SimpleNamespace(field=Field(), front=42, direct=False, pastes=True, done=[])
    text = types.SimpleNamespace(
        get_n_selections=lambda field: int(bool(field.selected)),
        get_selection=lambda field, _: types.SimpleNamespace(start_offset=0, end_offset=len(field.selected)),
        get_text=lambda field, _start, _end: field.selected,
        get_character_count=lambda field: field.length, get_caret_offset=lambda field: field.length)
    atspi = types.SimpleNamespace(Text=text, StateType=types.SimpleNamespace(EDITABLE="editable"))
    system = types.SimpleNamespace(
        active_window=lambda: (state.front, 9, ("gedit",)) if state.front else None,
        proc_name=lambda _pid: "gedit",
        _focused_accessible=lambda: state.field,
        insert_text=lambda words: bool(state.direct and (state.done.append(("direct", words)) or True)),
        xdotool=lambda *args, **_: state.done.append(("type", args[-1])))

    def paste(words):
        state.done.append(("paste", words))
        state.field.length += len(words) if state.pastes else 0
    driver = types.SimpleNamespace(
        _system=system, paste=paste, _owner_from_window=linux_screen.LinuxScreen(system)._owner_from_window)
    monkeypatch.setattr(linux_screen, "backend", lambda: driver)
    monkeypatch.setattr(linux.x11, "_atspi", lambda: atspi)
    monkeypatch.setattr(linux.x11, "_x", lambda *args, **_: (state.done.append(args[0]), setattr(state, "front", args[2])))
    monkeypatch.setattr(linux, "_keys_released", lambda _seconds: True)
    return state


def test_text_goes_into_a_linux_field_the_way_it_takes_it(x11_desktop):
    assert linux.insert("hello")["inserted"]
    assert linux.insert("你好")["inserted"]
    assert linux.insert("one\ntwo")["inserted"]
    x11_desktop.direct = True
    assert linux.insert("one\ntwo")["inserted"]
    assert x11_desktop.done == [("type", "hello"), ("paste", "你好"), ("paste", "one\ntwo"), ("direct", "one\ntwo")]


def test_a_linux_terminal_is_typed_into_and_never_given_a_line_break(x11_desktop):
    x11_desktop.field = Field("terminal", editable=False)
    assert linux.insert("ls 目录")["inserted"]
    assert linux.insert("rm x\n")["reason"] == "not-pasted"
    assert x11_desktop.done == [("type", "ls 目录")]


@pytest.mark.parametrize("change, reason", [
    ({"field": None}, "unreadable"),
    ({"field": Field("push button", editable=False)}, "not-text"), ({"front": 0}, "no-window"),
])
def test_a_linux_program_that_takes_no_text_gets_none(x11_desktop, change, reason):
    for name, value in change.items():
        setattr(x11_desktop, name, value)
    assert linux.insert("hello") == {"inserted": False, "reason": reason}


def test_a_linux_password_field_takes_dictation(x11_desktop):
    x11_desktop.field = Field("password text")
    assert linux.target()["refused"] == ""
    assert linux.insert("hello") == {"inserted": True, "reason": ""}


def test_a_linux_selection_is_read_and_replaced_only_where_it_is(x11_desktop):
    x11_desktop.field.selected = "old"
    assert linux.target() == {"window": 42, "app": "gedit", "selection": "old", "selection_too_long": False, "refused": ""}
    x11_desktop.front = 1
    assert linux.insert("new", window=42, selection="old", paste=True)["inserted"]
    assert x11_desktop.done == ["windowactivate", ("paste", "new")]
    assert linux.insert("new", window=42, selection="else", paste=True)["reason"] == "selection-changed"
    x11_desktop.pastes = False
    assert linux.insert("new", window=42, selection="old", paste=True)["reason"] == "not-pasted"


def test_linux_says_where_the_selection_is(x11_desktop):
    atspi = linux.x11._atspi()
    atspi.CoordType = types.SimpleNamespace(SCREEN="screen")
    atspi.Text.get_range_extents = lambda _field, start, end, kind: types.SimpleNamespace(
        x=start, y=5, width=end, height={"screen": 9}[kind])
    assert linux.selection_boxes() == []
    x11_desktop.field.selected = "old"
    assert linux.selection_boxes() == [(0, 5, 3, 9)]
    x11_desktop.field = None
    assert linux.selection_boxes() == []


def test_only_a_system_that_can_write_is_asked(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop import dictation
    monkeypatch.setattr(dictation.platform, "system", lambda: "Linux")
    monkeypatch.setattr(linux.x11, "support", lambda: {"available": False, "reason": "Wayland"})
    assert dictation.target() is None
    assert dictation.insert("hello") == {"inserted": False, "reason": "unsupported"}
    assert dictation.key_state("D") is None
