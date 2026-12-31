"""How long a read of a macOS window may take, and what it holds meanwhile. The Accessibility tree is faked."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import base, ocr
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.tree import Node
from openprogram.programs.tools.computer_use.computer_use.desktop.macos import actions, computer as macos, frameworks


class _Clock:
    now = 100.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class _Ax:
    """A window of ``count`` buttons whose app takes ``each`` seconds per request and is silent until ``back``."""

    def __init__(self, clock, count, each=0.0, back=0.0):
        self.clock, self.count, self.each, self.back = clock, count, each, back

    def AXUIElementCreateApplication(self, pid):
        return "root"

    def AXUIElementSetMessagingTimeout(self, element, seconds):
        self.timeout = seconds
        return 0

    def _answer(self, value):
        if self.clock.now < self.back:
            self.clock.now += self.timeout
            return frameworks._NOT_ANSWERED, None
        self.clock.now += self.each
        return 0, value

    def AXUIElementCopyAttributeValue(self, element, name, _):
        return self._answer(None)

    def AXUIElementCopyMultipleAttributeValues(self, element, names, _options, _):
        children = [f"b{i}" for i in range(self.count)] if element == "window" else []
        values = {"AXRole": "AXWindow" if element == "window" else "AXButton", "AXTitle": element,
                  "AXChildren": children}
        return self._answer([values.get(name) for name in names])

    def AXUIElementCopyActionNames(self, element, _):
        return self._answer([])


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    return clock


def _computer(monkeypatch, ax):
    monkeypatch.setattr(frameworks, "_frameworks", lambda: (None, ax, None, None))
    monkeypatch.setattr(frameworks, "_frameworks_cached", lambda: (None, ax, None, None))
    return macos.MacComputer()


def test_a_read_of_a_slow_app_ends_in_time_with_what_it_has(monkeypatch, clock):
    computer = _computer(monkeypatch, _Ax(clock, count=1000, each=0.1))
    nodes, elements, complete = computer._read_tree("root", "window")
    assert not complete and 10 < len(nodes) < 1000 and len(elements) == len(nodes)
    assert clock.now - 100.0 <= frameworks.READ_MAX + 0.2


def test_a_pause_of_the_app_is_waited_out_and_silence_ends_the_read(monkeypatch, clock):
    computer = _computer(monkeypatch, _Ax(clock, count=3, back=102.5))
    nodes, _, complete = computer._read_tree("root", "window")
    assert complete and [node.label for node in nodes] == ["window", "b0", "b1", "b2"]
    assert frameworks._frameworks_cached()[1].timeout == 0, "a later step waits the usual time for the element"
    computer = _computer(monkeypatch, _Ax(clock, count=3, back=10_000.0))
    started = clock.now
    assert computer._read_tree("root", "window") == ([], [], False)
    assert clock.now - started <= frameworks.READ_MAX + frameworks.READ_ANSWER_TIMEOUT
    app = SimpleNamespace(localizedName=lambda: "Notes", processIdentifier=lambda: 7)
    with pytest.raises(base.NotAnswering, match="Notes has not answered for"):
        with computer._reading(app):
            computer._attr("window", "AXTitle")


def test_a_read_counts_the_unnamed_containers_it_visits(monkeypatch):
    computer = macos.MacComputer()
    visited = []
    monkeypatch.setattr(computer, "_attr", lambda element, name: None)
    monkeypatch.setattr(computer, "_node", lambda element, depth: (
        visited.append(element) or Node("AXGroup", depth), [element * 2, element * 2 + 1]))
    nodes, _, complete = computer._read_tree("root", 1)
    assert not complete and nodes == [] and len(visited) == frameworks.MAX_VISITED


def _notes(monkeypatch, clock):
    """A computer whose application Notes shows one window, found without asking Accessibility."""
    computer = _computer(monkeypatch, _Ax(clock, count=1))
    app = SimpleNamespace(processIdentifier=lambda: 7, localizedName=lambda: "Notes", isActive=lambda: True,
                          bundleIdentifier=lambda: "com.apple.Notes", isHidden=lambda: False)
    monkeypatch.setattr("openprogram.programs.tools.computer_use.computer_use.desktop.macos.state._unlocked",
                        lambda: None)
    monkeypatch.setattr("openprogram.programs.tools.computer_use.computer_use.desktop.macos.actions._unlocked",
                        lambda: None)
    for name, value in {"resolve_app": app, "_await_answer": None, "_pick_window": "window", "_window_id": 20,
                        "_frame": (0.0, 0.0, 600.0, 400.0), "_control": None, "_windows": ["window"],
                        "_window_key": 20, "_file_panel": False, "_follow_window": None, "_cue": None}.items():
        monkeypatch.setattr(computer, name, lambda *a, value=value, **k: value)
    return computer


def test_a_silent_helper_process_does_not_use_up_the_time_to_read_the_app(monkeypatch, clock):
    computer = _computer(monkeypatch, _Ax(clock, count=1))
    monkeypatch.setattr(computer, "associated_pids", lambda app: (7, 8))
    monkeypatch.setattr(computer, "_root_pid", lambda *a: 7)
    monkeypatch.setattr(computer, "_answers", lambda pid: pid != 8)
    monkeypatch.setattr(computer, "_windows", lambda root: ["window"] if root == "main" else pytest.fail("asked"))
    monkeypatch.setattr(computer, "_ax_window_id", lambda window: 20)
    assert computer._candidate_windows(object(), "main") == [("window", 7)]


def test_a_tree_the_time_cut_short_adds_the_text_of_the_screenshot_and_reports_nothing_as_gone(monkeypatch, clock):
    computer = _notes(monkeypatch, clock)
    monkeypatch.setattr(computer, "_capture", lambda *a, **k: (b"png", 1.0))
    monkeypatch.setattr(computer, "_read_text", lambda *a: [ocr.TextBox("the reply", 10, 10, 50, 20)])
    monkeypatch.setattr(computer, "_read_shapes", lambda *a: [])
    rows = [Node("AXButton", min(i, 1), label=f"b{i}") for i in range(40)]
    monkeypatch.setattr(computer, "_read_tree", lambda *a: (rows, rows, True))
    assert "the reply" not in computer.get_state("s", "Notes").text
    monkeypatch.setattr(computer, "_read_tree", lambda *a: (rows[:35], rows[:35], False))
    text = computer.get_state("s", "Notes").text
    assert "The tree was cut after 35 elements" in text and "the reply" in text
    assert "Accessibility tree:\n" in text and "- " not in text.partition("Accessibility tree:")[2]


def test_reading_and_waiting_leave_the_lock_to_other_input(monkeypatch, clock):
    computer = _notes(monkeypatch, clock)
    held = []

    def note(result):
        held.append(computer._lock._is_owned())
        return result
    monkeypatch.setattr(computer, "_capture", lambda *a, **k: note((b"png", 1.0)))
    monkeypatch.setattr(computer, "_read_tree", lambda *a: note(([Node("AXButton", 0, label="OK")], ["ok"], True)))
    monkeypatch.setattr(computer, "_read_text", lambda *a: [])
    monkeypatch.setattr(computer, "_read_shapes", lambda *a: [])
    computer.get_state("s", "Notes")
    computer.zoom("s", "Notes", 0, 0, 50, 50)
    monkeypatch.setattr(computer, "_do_hover", lambda *a: "hovered")
    monkeypatch.setattr(computer, "_pass_time", lambda seconds: note(None))
    monkeypatch.setattr(actions, "waited", lambda args: note("waited"))
    monkeypatch.setattr(computer, "_do_open_file", lambda *a: note("opened"))
    computer.act("s", "hover", {"app": "Notes", "x": 1, "y": 1, "seconds": 5})
    computer.act("s", "wait", {"app": "Notes", "seconds": 5})
    computer.act("s", "open_file", {"app": "Notes", "path": "/a.txt"})
    assert held == [False] * 6


def test_an_inner_read_limit_never_outlasts_the_one_around_it(clock):
    assert base.read_time_left() is None
    with base.read_limit(3):
        with base.read_limit(10):
            assert base.read_time_left() == 3
        with base.read_limit(1):
            assert base.read_time_left() == 1
    assert base.read_time_left() is None
