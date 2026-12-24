"""What is told to the helper that lets go of held keys, and what the helper makes of it. No key is pressed."""
from __future__ import annotations

import ctypes
import os
from types import SimpleNamespace

import pytest

from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import held_input
from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import MacScreen
from openprogram.programs.tools.computer_use.computer_use.desktop.windows import send_input


class Helpers:
    """The helpers a :class:`HeldInput` starts, each a pipe whose other end is read here."""

    def __init__(self) -> None:
        self.ends: list[int] = []
        self.started: list = []
        self.now = 0.0

    def start(self):
        read, write = os.pipe()
        self.ends.append(read)
        process = SimpleNamespace(stdin=os.fdopen(write, "wb", buffering=0))
        self.started.append(process)
        return process

    def told(self, which: int = -1) -> list[str]:
        """What was written to a helper, once its pipe is closed."""
        if not self.started[which].stdin.closed:
            self.started[which].stdin.close()
        with os.fdopen(self.ends[which], "rb") as read:
            return read.read().decode().splitlines()


@pytest.fixture
def helpers():
    return Helpers()


@pytest.fixture
def held(helpers):
    return held_input.HeldInput(start=helpers.start, clock=lambda: helpers.now)


def test_a_press_is_told_before_it_is_sent_and_a_release_after(helpers, held):
    order = []
    write = held._write
    held._write = lambda names, sign: order.append((sign, *names)) or write(names, sign)
    with held.sending([("key 16", False)]):
        order.append("sent")
    with held.sending([("key 16", True)]):
        order.append("sent")
    assert order == [("+", "key 16"), "sent", "sent", ("-", "key 16")]
    assert helpers.told() == ["+ key 16", "- key 16"]


def test_what_goes_down_and_up_together_needs_no_helper(helpers, held):
    with held.sending([("key 13", False), ("key 13", True)]):
        pass
    with held.sending([]):
        pass
    assert helpers.started == []


def test_a_press_the_system_did_not_take_is_taken_back(helpers, held):
    with pytest.raises(ValueError), held.sending([("button left", False)]):
        raise ValueError("not accepted")
    assert helpers.told() == ["+ button left", "- button left"]


def test_a_release_the_system_did_not_take_leaves_it_down(helpers, held):
    held.pressed("key 16")
    with pytest.raises(ValueError), held.sending([("key 16", True)]):
        raise ValueError("not accepted")
    assert helpers.told() == ["+ key 16"]


def test_a_helper_that_ended_is_replaced_and_told_everything_that_is_down(helpers, held):
    held.pressed("key 16")
    helpers.started[0].stdin.close()
    held.pressed("button left")
    assert len(helpers.started) == 2
    held.released("key 16")
    assert helpers.told() == ["+ key 16", "+ button left", "- key 16"]


def test_a_helper_about_to_exit_is_not_used_for_the_next_press(helpers, held):
    held.pressed("key 16")
    helpers.now = held_input.REPLACE_SECONDS + 1
    held.released("key 16")
    held.pressed("key 16")
    assert len(helpers.started) == 1
    held.released("key 16")
    helpers.now += held_input.REPLACE_SECONDS + 1
    held.pressed("key 16")
    assert len(helpers.started) == 2 and helpers.started[0].stdin.closed
    assert held_input.REPLACE_SECONDS < held_input.IDLE_SECONDS


def test_input_goes_on_when_no_helper_can_be_started(caplog):
    def fail():
        raise OSError("no process")

    held = held_input.HeldInput(start=fail)
    with held.sending([("key 16", False)]):
        pass
    with held.sending([("key 16", True)]):
        pass
    assert "no helper" in caplog.text


def _follow(text: bytes, **options) -> list[str]:
    read, write = os.pipe()
    os.write(write, text)
    os.close(write)
    try:
        return held_input.follow(read, **options)
    finally:
        os.close(read)


def test_the_helper_lets_go_of_what_is_left_the_last_first():
    assert _follow(b"+ key 16\n+ key 17\n+ button left\n- key 17\n") == ["button left", "key 16"]
    assert _follow(b"+ key 16\n- key 16\n") == []


def test_a_helper_with_nothing_to_hold_ends_by_itself():
    read, write = os.pipe()
    assert held_input.follow(read, idle=0.01) == []
    os.close(write)


def test_a_release_the_system_does_not_take_yet_is_tried_again(monkeypatch):
    monkeypatch.setattr(held_input, "follow", lambda _source: ["button left", "key 16"])
    monkeypatch.setattr(held_input.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(held_input.os, "name", "nt")
    tried = []

    def let_go(name):
        tried.append(name)
        return tried.count(name) == (1 if name == "key 16" else 3)

    held_input.main(["serve"], let_go)
    assert tried == ["button left", "key 16", "button left", "button left"]


def test_a_stand_in_for_the_system_starts_no_helper(monkeypatch):
    monkeypatch.setattr(held_input, "_shared", None)
    with held_input.sending([("key 16", False)], through=SimpleNamespace()):
        pass
    seen = []
    monkeypatch.setattr(held_input, "_shared", SimpleNamespace(sending=seen.append))
    held_input.sending([("key 16", False)], through=ctypes.CDLL(None) if os.name != "nt" else ctypes.WinDLL("user32"))
    held_input.sending([("key 16", False)], through=ctypes)
    assert len(seen) == 2


def test_windows_events_are_named_by_key_and_button():
    def key(vk, flags=0):
        event = send_input._INPUT(type=1)
        event.ki.wVk, event.ki.dwFlags = vk, flags
        return send_input.held_changes(event)

    def mouse(flags):
        event = send_input._INPUT(type=0)
        event.mi.dwFlags = flags
        return send_input.held_changes(event)

    assert key(0x10) == [("key 16", False)] and key(0x10, 0x2) == [("key 16", True)]
    assert key(0x5B, 0x1) == [("key 91 extended", False)]
    assert key(0, 0x4) == [], "a character typed without a key"
    assert mouse(0x2) == [("button left", False)] and mouse(0x40) == [("button middle", True)]
    assert mouse(0x8001) == [] and mouse(0x0800) == []


def test_macos_events_are_named_by_key_and_button(monkeypatch):
    names = {name: number for number, name in enumerate((
        "kCGEventLeftMouseDown", "kCGEventLeftMouseUp", "kCGEventRightMouseDown", "kCGEventRightMouseUp",
        "kCGEventOtherMouseDown", "kCGEventOtherMouseUp", "kCGEventMouseMoved"), 1)}
    cg = SimpleNamespace(**names, kCGEventSourceStateHIDSystemState=1, CGEventSourceCreate=lambda _state: None,
                         CGEventCreateKeyboardEvent=lambda *_args: "event", CGEventSetFlags=lambda *_args: None,
                         CGEventSetTimestamp=lambda *_args: None, CGEventKeyboardSetUnicodeString=lambda *_args: None,
                         CGEventSetIntegerValueField=lambda *_args: None, kCGHIDEventTap=0,
                         CGEventPost=lambda *_args: None)
    assert MacScreen._button_change(cg, names["kCGEventOtherMouseUp"]) == ("button middle", True)
    assert MacScreen._button_change(cg, names["kCGEventLeftMouseDown"]) == ("button left", False)
    assert MacScreen._button_change(cg, names["kCGEventMouseMoved"]) is None
    told = []
    real = held_input.sending
    monkeypatch.setattr(held_input, "sending",
                        lambda changes, through=None: told.extend(changes) or real(changes, through))
    screen = MacScreen()
    screen._cg_provider = lambda: cg
    screen.hold("shift")
    screen.release("shift")
    screen._key(cg, 0, True, 0, "a", timestamp_ns=1)
    assert told == [("key 56", False), ("key 56", True)]


def test_the_helper_sends_windows_the_release_of_a_key_or_a_button(monkeypatch):
    sent = []

    class User32:
        def SendInput(self, count, event, size):
            assert (count, size) == (1, ctypes.sizeof(send_input._INPUT))
            copied = send_input._INPUT.from_buffer_copy(ctypes.string_at(ctypes.addressof(event._obj), size))
            sent.append((copied.type, copied.ki.wVk, copied.ki.dwFlags, copied.ki.dwExtraInfo) if copied.type
                        else (copied.type, 0, copied.mi.dwFlags, copied.mi.dwExtraInfo))
            return len(sent) != 3

    monkeypatch.setattr(ctypes, "WinDLL", lambda _name: User32(), raising=False)
    monkeypatch.setattr(held_input.sys, "platform", "win32")
    assert held_input.release("key 16") and held_input.release("key 91 extended")
    assert not held_input.release("button right"), "the system did not take it"
    assert sent == [(1, 16, 0x2, send_input.INPUT_TAG), (1, 91, 0x3, send_input.INPUT_TAG),
                    (0, 0, 0x10, send_input.INPUT_TAG)]


def test_the_helper_posts_macos_the_release_of_a_key_or_a_button(monkeypatch):
    calls = []

    class Function:
        def __init__(self, name):
            self.name = name

        def __call__(self, *args):
            calls.append((self.name, *args))
            return self.restype(1.0, 2.0) if self.name == "CGEventGetLocation" else self.name

    class Quartz:
        def __getattr__(self, name):
            function = Function(name)
            setattr(self, name, function)
            return function

    quartz = Quartz()
    monkeypatch.setattr(ctypes, "CDLL", lambda _path: quartz)
    monkeypatch.setattr(held_input.sys, "platform", "darwin")
    assert held_input.release("key 56")
    assert ("CGEventCreateKeyboardEvent", "CGEventSourceCreate", 56, False) in calls
    assert calls[-1] == ("CGEventPost", 0, "CGEventCreateKeyboardEvent")
    calls.clear()
    assert held_input.release("button middle")
    created = next(call for call in calls if call[0] == "CGEventCreateMouseEvent")
    assert created[2] == 26 and (created[3].x, created[3].y) == (1.0, 2.0) and created[4] == 2
    assert ("CGEventSetIntegerValueField", "CGEventCreateMouseEvent", 42, held_input.EVENT_TAG) in calls


def test_the_helper_asks_xdotool_on_linux(monkeypatch):
    ran = []
    monkeypatch.setattr(held_input.sys, "platform", "linux")
    monkeypatch.setattr(held_input.subprocess, "run",
                        lambda command, **_options: ran.append(command) or SimpleNamespace(returncode=0))
    assert held_input.release("key ctrl+shift") and held_input.release("button 1")
    assert ran == [["xdotool", "keyup", "ctrl+shift"], ["xdotool", "mouseup", "1"]]
