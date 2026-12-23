"""A Worker that stops answering leaves the code it was in, once per stall."""
from __future__ import annotations

import logging

from openprogram.interfaces.server.server_runtime import loop_lag, loop_stall


def _monitor(now):
    """The loop's heartbeat with its two readers, on a clock of the test."""
    stall = loop_stall.LoopStallWatch(
        7, stack=lambda thread: f"busy.py:3 work (thread {thread})", others=lambda thread: "writer in store.py:9 fold")
    return loop_lag.LoopLagMonitor(lambda _kind, **_fields: None, 7, clock=lambda: now[0],
                                   sample=lambda _thread: {"stack": []}, stall=stall)


def test_a_late_answer_is_logged_once_with_where_the_loop_is(caplog):
    now = [0.0]
    monitor = _monitor(now)
    with caplog.at_level(logging.WARNING, logger=loop_stall.__name__):
        monitor._due = 0.0
        monitor.check()
        now[0] = 0.5
        monitor.check()
        assert not caplog.records, "half a second is not a stall"
        now[0] = 1.25
        monitor.check()
        now[0] = 4.0
        monitor.check()
        assert [r.getMessage() for r in caplog.records] == [
            "the Worker has not answered for 1.2s; it is in: busy.py:3 work (thread 7); "
            "other threads: writer in store.py:9 fold",
        ]
        monitor.woke(0.0)
        assert caplog.records[-1].getMessage() == "the Worker answers again"
        assert len(caplog.records) == 2


def test_a_loop_that_answers_in_time_logs_nothing(caplog):
    now = [0.0]
    monitor = _monitor(now)
    with caplog.at_level(logging.WARNING, logger=loop_stall.__name__):
        for step in range(40):
            monitor._due = now[0] = step * 0.25
            monitor.check()
            monitor.woke(now[0])
    assert not caplog.records


def test_the_stack_names_the_calls_of_the_thread_asked_for():
    import threading

    assert "test_the_stack_names_the_calls" in loop_stall.loop_stack(threading.get_ident())
    assert loop_stall.loop_stack(-1) == "(thread gone)"


def test_other_threads_are_named_only_while_they_work():
    import threading

    started, release, done = threading.Event(), threading.Event(), []

    def fold():
        started.set()
        while not done:
            pass

    waiting = threading.Thread(target=release.wait, name="sleeper")
    working = threading.Thread(target=fold, name="folder")
    waiting.start()
    working.start()
    started.wait()
    try:
        seen = loop_stall.busy_threads(-1)
    finally:
        done.append(True)
        release.set()
        waiting.join()
        working.join()
    assert "folder in test_loop_stall_watch.py" in seen
    assert "sleeper" not in seen


def test_a_thread_named_after_a_conversation_is_named_without_it():
    import threading

    done, started = [], threading.Event()

    def fold():
        started.set()
        while not done:
            pass

    threads = [threading.Thread(target=fold, name=name) for name in ("channel-cmd-Holiday plans", "Holiday plans")]
    for thread in threads:
        thread.start()
    started.wait()
    try:
        seen = loop_stall.busy_threads(-1)
    finally:
        done.append(True)
        for thread in threads:
            thread.join()
    assert "Holiday" not in seen and "channel-cmd and 1 more in" in seen


def test_helpers_asleep_at_one_line_do_not_crowd_out_the_thread_at_work():
    import select
    import socket
    import threading

    done = []
    quiet, other_end = socket.socketpair()  # Windows selects sockets and nothing less

    def doze():
        while not done:
            select.select([quiet], [], [], 0.2)  # time.sleep of a test waits in a file of its own

    def fold():
        while not done:
            pass

    threads = [threading.Thread(target=doze, name=f"asleep-{n}") for n in range(loop_stall._PLACES + 1)]
    threads.append(threading.Thread(target=fold, name="zz-at-work"))
    for thread in threads:
        thread.start()
    try:
        seen = loop_stall.busy_threads(-1)
    finally:
        done.append(True)
        for thread in threads:
            thread.join()
        quiet.close()
        other_end.close()
    assert "zz-at-work in test_loop_stall_watch.py" in seen
    assert f"asleep-0 and {loop_stall._PLACES} more in test_loop_stall_watch.py" in seen
