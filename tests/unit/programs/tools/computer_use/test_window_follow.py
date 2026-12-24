"""Following a shown window by the operating system's events: which windows are
followed, when the platform source runs, and what each platform's event means."""
from __future__ import annotations

import sys

import pytest

from openprogram.host._platform import changes
from openprogram.programs.tools.computer_use.computer_use.desktop import embedding
from openprogram.programs.tools.computer_use.computer_use.desktop.embedding import follow
from openprogram.programs.tools.computer_use.computer_use.desktop.embedding.follow.linux import (CONFIGURE_NOTIFY,
    DESTROY_NOTIFY, PROPERTY_NOTIFY, changed_window)
from openprogram.programs.tools.computer_use.computer_use.desktop.embedding.follow.macos import windows_for
from openprogram.programs.tools.computer_use.computer_use.desktop.embedding.follow.windows import (EVENT_OBJECT_LOCATIONCHANGE,
    EVENT_SYSTEM_FOREGROUND, window_event)


class _Source:
    """A platform source that records what it is asked, with no thread."""

    made = 0

    def __init__(self, report, accept=True):
        _Source.made += 1
        self.report = report
        self.accept = accept
        self.windows: set[int] = set()
        self.closed = False

    def add(self, window_id, pid):
        if self.accept:
            self.windows.add(window_id)
        return self.accept

    def remove(self, window_id):
        self.windows.discard(window_id)

    def close(self):
        self.closed = True


def test_the_source_runs_from_the_first_followed_window_to_the_last():
    sources, told = [], []
    follower = follow.Follower(lambda report: sources.append(_Source(report)) or sources[-1], told.append)
    assert sources == [], "nothing runs before a window is shown"
    assert follower.follow(5, 10) is True
    assert follower.follow(6, 10) is True
    assert follower.follow(5, 10) is True, "following again is the same follow"
    assert len(sources) == 1 and sources[0].windows == {5, 6}

    sources[0].report(5)
    sources[0].report(99)
    assert told == [5], "only followed windows are told"

    follower.unfollow(5)
    assert sources[0].windows == {6} and not sources[0].closed
    sources[0].report(5)
    assert told == [5], "an unfollowed window is quiet"
    follower.unfollow(6)
    assert sources[0].closed, "the last window stops the source"
    assert follower.follow(7, 1) is True and len(sources) == 2, "a new view starts a new one"
    follower.stop()
    assert sources[1].closed and not follower.following(7)


def test_no_events_means_the_view_looks_on_its_own():
    def broken(_report):
        raise RuntimeError("no Accessibility access")

    assert follow.Follower(broken, lambda _w: None).follow(5, 1) is False

    made = []
    follower = follow.Follower(lambda report: made.append(_Source(report, accept=False)) or made[-1],
                               lambda _w: None)
    assert follower.follow(5, 1) is False
    assert made[0].closed, "a source holding no window does not keep running"


def test_platform_events_name_the_window_that_changed():
    # X11: structure events on the window, and only its name or state among properties.
    assert changed_window(CONFIGURE_NOTIFY, 9, 0, {9}, {101}) == 9
    assert changed_window(DESTROY_NOTIFY, 9, 0, {9}, {101}) == 9
    assert changed_window(PROPERTY_NOTIFY, 9, 101, {9}, {101}) == 9
    assert changed_window(PROPERTY_NOTIFY, 9, 555, {9}, {101}) is None
    assert changed_window(CONFIGURE_NOTIFY, 8, 0, {9}, {101}) is None
    # Windows: the window object itself, or it becoming the foreground window.
    assert window_event(EVENT_OBJECT_LOCATIONCHANGE, 9, 0, 0, {9: 1}) == 9
    assert window_event(EVENT_OBJECT_LOCATIONCHANGE, 9, -8, 0, {9: 1}) is None, "its caret moving is not it"
    assert window_event(EVENT_SYSTEM_FOREGROUND, 9, 0, 0, {9: 1}) == 9
    assert window_event(EVENT_OBJECT_LOCATIONCHANGE, 7, 0, 0, {9: 1}) is None
    # macOS: the window an observer names, or every window of its application.
    windows = {1: "a", 2: "b"}
    assert windows_for(windows, "b", lambda x, y: x == y) == [2]
    assert windows_for(windows, "app", lambda x, y: x == y) == [1, 2]


class _Embedder:
    mode = "stream"
    place_input = True
    view_input = True

    def attach(self, window_id, host):
        return {"mode": self.mode, "id": window_id, "pid": 4, "open": True}

    def watch(self, window_id):
        return {"mode": self.mode, "id": window_id, "pid": 4, "open": True}

    def state(self, window_id):
        return {"mode": self.mode, "id": window_id, "pid": 4, "open": True}

    def detach(self, window_id):
        pass


@pytest.fixture
def actions(monkeypatch):
    from openprogram.interfaces.server.websocket_actions import embedded_window as module
    monkeypatch.setattr(module, "_holders", {})
    monkeypatch.setattr(module, "_placed", set())
    monkeypatch.setattr(module, "_follower", None)
    yield module
    module.stop_following()


def test_held_windows_are_followed_and_announced(monkeypatch, actions):
    made: list[_Source] = []
    actions.start_following(lambda report: made.append(_Source(report)) or made[-1])
    fake = _Embedder()
    signalled = []
    unsubscribe = changes.subscribe(actions.TOPIC, signalled.append)
    try:
        tab = actions.attach(fake, 5, "tab:a", True, {"rect": [0, 0, 10, 10]}, embedding.parse_host)
        view = actions.attach(fake, 5, "view:b", False, None, embedding.parse_host)
        assert tab["follows"] is True and view["follows"] is True
        made[0].report(5)
        assert signalled == [("5",)], "a change goes to the windows keyed by the window"

        actions.detach(fake, 5, "tab:a")
        assert made[0].windows == {5}, "a view still shows it"
        actions.detach(fake, 5, "view:b")
        assert made[0].closed, "nothing shows it: no events are followed"

        actions.attach(fake, 6, "view:c", False, None, embedding.parse_host)
        fake.state = lambda window_id: {"id": window_id, "open": False}
        actions.state(fake, 6, "view:c")
        assert made[1].closed, "a closed window is not followed"
    finally:
        unsubscribe()


def test_without_following_a_window_has_no_follows_mark(actions):
    window = actions.attach(_Embedder(), 5, "view:a", False, None, embedding.parse_host)
    assert "follows" not in window


@pytest.mark.skipif(sys.platform != "darwin", reason="the event loop of macOS")
def test_ax_event_loop_avoids_cf_file_descriptor_and_closes_without_race():
    import time
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import ax_events
    import inspect

    src = inspect.getsource(ax_events.AXEventLoop)
    assert "CFFileDescriptorCreate" not in src, "must not pass unwrapped bound method to CFFileDescriptorCreate"

    import ApplicationServices
    if not ApplicationServices.AXIsProcessTrusted():
        pytest.skip("Accessibility not trusted on host")
    exits = []
    t0 = time.monotonic()
    loop = ax_events.AXEventLoop(lambda *_a: None, exits.append, name="test-ax-loop")
    loop.close()
    assert time.monotonic() - t0 < 0.5, "close() right after start must not hang 2s"


@pytest.mark.skipif(sys.platform != "darwin", reason="the event loop of macOS")
def test_mac_window_events_locks_element_lookup_and_cleans_destroyed_and_exited_windows(monkeypatch):
    from types import SimpleNamespace
    from openprogram.programs.tools.computer_use.computer_use.desktop.embedding.follow import macos as mac_follow

    dropped = []
    unobserved = []

    class FakeLoop:
        def __init__(self, on_ax, on_exit, *, name):
            self.on_ax = on_ax
            self.on_exit = on_exit

        def equal(self, a, b):
            return a == b

        def observe(self, pid, element, names):
            return True

        def unobserve(self, pid, element, names):
            unobserved.append((pid, element))

        def drop(self, pid):
            dropped.append(pid)

        def close(self):
            pass

    monkeypatch.setattr(mac_follow, "AXEventLoop", FakeLoop)
    reported = []
    events = mac_follow.MacWindowEvents(
        reported.append,
        element_of=lambda wid: f"win-{wid}",
    )
    events._ax = SimpleNamespace(AXUIElementCreateApplication=lambda pid: f"app-{pid}")

    assert events.add(10, 500) is True
    assert events.add(11, 500) is True
    assert events.add(20, 600) is True

    # AXUIElementDestroyed on window 10 removes window 10 from _apps[500] while keeping 11.
    events._on_ax(500, "win-10", "AXUIElementDestroyed")
    assert reported == [10]
    assert 10 not in events._apps[500] and 11 in events._apps[500]
    assert (500, "win-10") in unobserved

    # AXUIElementDestroyed on last window 11 drops pid 500 entirely.
    events._on_ax(500, "win-11", "AXUIElementDestroyed")
    assert 500 not in events._apps
    assert 500 in dropped

    # Process exit on pid 600 cleans _apps[600] and drops pid 600 from loop.
    events._on_exit(600)
    assert 600 not in events._apps
    assert 600 in dropped
    assert 20 in reported

    # event_source acquires the embedder's _lock when looking up element_of.
    lock_entries = []

    class TrackingLock:
        def __enter__(self):
            lock_entries.append("enter")

        def __exit__(self, *exc):
            lock_entries.append("exit")

    fake_embedder = SimpleNamespace(_lock=TrackingLock(), attached={77: {"element": "win-77"}})
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr(embedding, "embedder", lambda: fake_embedder)
    src = follow.event_source(lambda _wid: None)
    src._ax = events._ax
    assert src.add(77, 700) is True
    assert lock_entries == ["enter", "exit"]


@pytest.mark.skipif(sys.platform != "darwin", reason="the event loop of macOS")
def test_ax_event_loop_partial_startup_cleans_up_fds_without_leak(monkeypatch):
    import sys
    from types import SimpleNamespace
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import ax_events

    monkeypatch.setitem(sys.modules, "ApplicationServices", SimpleNamespace(
        AXIsProcessTrusted=lambda: True,
        AXObserverCreate=lambda *_a: (0, "obs"),
    ))
    monkeypatch.setitem(sys.modules, "CoreFoundation", SimpleNamespace(
        CFRunLoopGetCurrent=lambda: "loop",
        CFRunLoopStop=lambda _loop: None,
        CFRunLoopWakeUp=lambda _loop: None,
        kCFRunLoopDefaultMode="default",
    ))
    monkeypatch.setitem(sys.modules, "objc", SimpleNamespace(
        callbackFor=lambda _fn: (lambda cb: cb),
    ))

    # Case 1: os.pipe() fails with EMFILE after select.kqueue() succeeded -> kqueue must be closed.
    kq_closed = []

    class FakeKqueue:
        def __init__(self):
            self.closed = False

        def control(self, *_a, **_kw):
            return []

        def close(self):
            self.closed = True
            kq_closed.append(True)

    monkeypatch.setattr(ax_events.select, "kqueue", FakeKqueue)
    monkeypatch.setattr(ax_events.select, "kevent", lambda *a, **kw: (a, kw))
    monkeypatch.setattr(ax_events.os, "pipe", lambda: (_ for _ in ()).throw(OSError(24, "Too many open files")))
    with pytest.raises(OSError, match="Too many open files"):
        ax_events.AXEventLoop(lambda *_a: None, lambda _pid: None, name="fail-pipe")
    assert len(kq_closed) == 1, "kqueue must be closed when os.pipe() raises EMFILE"

    # Case 2: Thread.start() fails after kqueue + pipe were opened -> kqueue and both pipe FDs must be closed.
    closed_fds = []
    monkeypatch.setattr(ax_events.os, "pipe", lambda: (41, 42))
    monkeypatch.setattr(ax_events.os, "close", closed_fds.append)
    monkeypatch.setattr(ax_events.os, "write", lambda _fd, _b: 1)

    def fail_start(_self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(ax_events.threading.Thread, "start", fail_start)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        ax_events.AXEventLoop(lambda *_a: None, lambda _pid: None, name="fail-thread")
    assert len(kq_closed) == 2, "kqueue must be closed when Thread.start() fails"
    assert sorted(closed_fds) == [41, 42], "both pipe FDs must be closed when Thread.start() fails"
