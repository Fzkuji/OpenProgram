"""The Worker's loop does not give the interpreter away between two steps, and still reads its input."""
from __future__ import annotations

import asyncio
import selectors
import socket
import statistics
import sys
import threading
import time

import pytest

from openprogram.interfaces.server import event_loop

STEPS = 40
RUNS = 20


async def _steps(count: int = STEPS) -> None:
    for _ in range(count):
        await asyncio.sleep(0)


def _timed(loop) -> float:
    began = time.perf_counter()
    loop.run_until_complete(_steps())
    return time.perf_counter() - began


@pytest.fixture
def busy_thread():
    """A thread that computes without a pause, with the Worker's switch interval."""
    interval = sys.getswitchinterval()
    sys.setswitchinterval(0.0005)
    stop = threading.Event()

    def compute() -> None:
        while not stop.is_set():
            sum(range(200))

    thread = threading.Thread(target=compute, daemon=True)
    thread.start()
    yield
    stop.set()
    thread.join(10)
    sys.setswitchinterval(interval)


def test_a_coroutine_of_many_steps_keeps_the_interpreter(busy_thread):
    """Each step waited a switch interval behind the busy thread.

    Not on Windows, where a question that does not wait is over before the
    busy thread has woken up: asyncio's own loop keeps the interpreter there,
    so the steps are held to the switch interval instead of to that loop.
    """
    plain, paced = asyncio.new_event_loop(), event_loop.new_event_loop()
    try:
        times = [(_timed(plain), _timed(paced)) for _ in range(RUNS)]
    finally:
        plain.close()
        paced.close()
    usual, kept = (statistics.median(column) for column in zip(*times))
    bound = STEPS * sys.getswitchinterval() / 4 if sys.platform == "win32" else usual / 2
    assert kept <= bound, f"{usual * 1000:.1f} ms with asyncio's loop, {kept * 1000:.1f} ms with the Worker's"


@pytest.mark.skipif(sys.platform == "win32", reason="counts the questions of a selector")
def test_ready_callbacks_do_not_ask_for_events_each_time(monkeypatch):
    asked = []
    question = selectors.DefaultSelector.select
    monkeypatch.setattr(selectors.DefaultSelector, "select",
                        lambda self, timeout=None: asked.append(timeout) or question(self, timeout))
    clock = [0.0]
    monkeypatch.setattr(event_loop, "perf_counter", lambda: clock[0])
    loop = event_loop.new_event_loop()
    try:
        loop.run_until_complete(_steps(1_000))
        assert len(asked) <= 2, "no time passed, so nothing new was to be asked"
        asked.clear()

        async def slow_steps() -> None:
            for _ in range(100):
                clock[0] += event_loop.POLL_SECONDS / 2
                await asyncio.sleep(0)

        loop.run_until_complete(slow_steps())
        assert 45 <= len(asked) <= 55, "every other step is a millisecond after the last question"
    finally:
        loop.close()


def test_input_is_read_while_callbacks_arrive_without_a_pause():
    loop = event_loop.new_event_loop()
    ours, theirs = socket.socketpair()
    ours.setblocking(False)
    waits = []

    async def scenario() -> None:
        flowing = True

        def flow() -> None:
            if flowing:
                loop.call_soon(flow)

        flow()
        received: asyncio.Queue[float] = asyncio.Queue()

        async def read() -> None:
            while await loop.sock_recv(ours, 1):
                received.put_nowait(time.perf_counter())

        reader = loop.create_task(read())
        for _ in range(RUNS):
            await asyncio.sleep(0.003)
            sent = time.perf_counter()
            theirs.send(b"x")
            waits.append(await asyncio.wait_for(received.get(), 10) - sent)
        flowing = False
        theirs.close()
        await reader

    try:
        loop.run_until_complete(scenario())
    finally:
        loop.close()
        ours.close()
    assert statistics.median(waits) <= 0.005, [f"{wait * 1000:.1f}" for wait in waits]


def test_a_wait_and_a_call_from_another_thread_are_not_put_off():
    loop = event_loop.new_event_loop()

    async def scenario() -> float:
        done = loop.create_future()
        began, used = time.perf_counter(), time.thread_time()
        threading.Timer(0.05, lambda: loop.call_soon_threadsafe(done.set_result, time.perf_counter())).start()
        await done
        assert time.perf_counter() - began >= 0.04
        return time.thread_time() - used

    try:
        # Waiting is still the operating system's: a loop that skipped the
        # wait would compute the whole time.
        assert loop.run_until_complete(scenario()) < 0.02
    finally:
        loop.close()


def test_the_loop_is_the_platforms_usual_kind():
    loop, usual = event_loop.new_event_loop(), asyncio.new_event_loop()
    try:
        assert isinstance(loop, type(usual))
    finally:
        loop.close()
        usual.close()


def test_the_windows_selector_follows_the_same_rule(monkeypatch):
    """The completion port itself is only on Windows: here a stand-in for the part the rule is about."""

    class IocpProactor:
        def __init__(self):
            self._results, self.polls = [], []

        def select(self, timeout=None):
            if not self._results:
                self.polls.append(timeout)
            found, self._results = self._results, []
            return found

    clock = [0.0]
    monkeypatch.setattr(event_loop.asyncio, "IocpProactor", IocpProactor, raising=False)
    monkeypatch.setattr(event_loop, "perf_counter", lambda: clock[0])
    proactor = event_loop._proactor()
    assert proactor.select(0) == [] and proactor.select(0) == []
    assert proactor.polls == [0]
    proactor._results = ["completed"]
    assert proactor.select(0) == ["completed"], "what was collected is handed over at once"
    proactor.select(None)
    proactor.select(0.5)
    assert proactor.polls == [0, None, 0.5], "a wait is never left out"
    clock[0] += event_loop.POLL_SECONDS
    proactor.select(0)
    assert proactor.polls[-1] == 0
