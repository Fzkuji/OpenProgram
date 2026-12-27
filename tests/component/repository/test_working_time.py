"""Limits and measured times in the tests count the time in which the tests could run.

The clock is ``tests/support/working_time.py``, the calls ``patient_calls.py``
and what applies them to the test files ``patient_tests.py``."""
from __future__ import annotations

import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import pickle
import queue
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from tests.support import patient_calls, working_time
from tests.support.patient_calls import Elapsed, Reading, holds, patient
from tests.support.patient_tests import TestLimit, wall_clocks
from tests.support.working_time import Used, WorkingTime, _LinuxProcesses, clock

ROOT = Path(__file__).resolve().parents[3]


class Machine:
    """Processes whose use of the processor the test decides, and a wall clock it moves."""

    def __init__(self, processors: float = 100) -> None:
        self.at = 100.0
        self.processes: dict[int, Used] = {1: Used(0.0, 0.0)}
        self.below: dict[int, list[int]] = {}
        self.time = WorkingTime(self, wall=lambda: self.at, pid=1, processors=processors)

    def children(self, pid: int) -> list[int]:
        return self.below.get(pid, [])

    def used(self, pid: int) -> dict[object, Used]:
        return {pid: self.processes[pid]} if pid in self.processes else {}

    def passes(self, seconds: float, **more: tuple[float, float]) -> None:
        """``p1=(ran, waited)``: what process 1 had in this time."""
        self.at += seconds
        for name, (ran, waited) in more.items():
            before = self.processes.get(int(name[1:]), Used(0.0, 0.0))
            self.processes[int(name[1:])] = Used(before.ran + ran, before.waited + waited, before.children)


def test_the_clock_is_the_wall_clock_when_nothing_waits_for_a_processor():
    machine = Machine()
    began = machine.time.now()
    machine.passes(10, p1=(3, 0))
    assert machine.time.now() - began == pytest.approx(10)
    machine.passes(10)  # blocked: on a busy machine too, a stuck test is ended without delay
    assert machine.time.now() - began == pytest.approx(20)
    assert machine.time.lost() == 0


def test_time_in_which_a_process_was_ready_and_did_not_run_does_not_count():
    machine = Machine()
    began = machine.time.now()
    machine.passes(10, p1=(2, 8))
    assert machine.time.now() - began == pytest.approx(2)
    machine.below[1] = [2]
    machine.passes(10, p2=(1, 4))  # the test waits for a child, which waits for a processor
    assert machine.time.now() - began == pytest.approx(8)
    machine.passes(10, p1=(5, 5), p2=(5, 15))  # both at the same time: their share, never nothing at all
    assert machine.time.now() - began == pytest.approx(8 + 10 * 10 / 30)


def test_children_that_ended_between_two_looks_are_taken_to_have_waited_like_the_others():
    machine = Machine()
    began = machine.time.now()
    machine.at += 10
    machine.processes[1] = Used(1.0, 2.0, children=2.0)
    assert machine.time.now() - began == pytest.approx(10 - 2 - 2 * 2)


def test_the_work_of_a_child_and_of_its_children_is_counted_once():
    machine = Machine()
    machine.below = {1: [2]}
    machine.processes[2] = Used(0.0, 0.0)
    machine.passes(1)
    machine.time.now()
    machine.processes[2] = Used(1.0, 0.0, children=3.0)  # it has collected a child of its own
    machine.passes(5)
    machine.time.now()
    del machine.processes[2]
    machine.processes[1] = Used(0.0, 0.0, children=4.0)
    machine.passes(5)
    machine.time.now()
    assert machine.time.ran() == pytest.approx(4)


def test_what_a_test_starts_beyond_the_number_of_processors_does_not_stop_the_clock():
    machine = Machine(processors=4)
    began = machine.time.now()
    machine.passes(10, p1=(40, 360))  # forty threads that never end, on an idle machine
    assert machine.time.now() - began == pytest.approx(10)
    machine.passes(10, p1=(10, 390))  # the same, and others take three of the four processors
    assert machine.time.now() - began == pytest.approx(12.5)


def test_the_clock_never_goes_back():
    machine = Machine()
    first = machine.time.now()
    machine.at += 0.004  # too soon for another look
    second = machine.time.now()
    machine.passes(0.002, p1=(0, 0.006))
    assert first <= second <= machine.time.now()


@pytest.fixture
def clock_ticks(monkeypatch):
    """What Linux answers for ``SC_CLK_TCK``, on a system that has no ``os.sysconf``."""
    if not hasattr(os, "sysconf"):
        monkeypatch.setattr(os, "sysconf", lambda _name: 100, raising=False)


def _in_this_thread(replaced, original):
    """``replaced`` for the test's own thread. The clock of this process calls the same name, and goes on."""
    test = threading.get_ident()
    return lambda *arguments: (replaced if threading.get_ident() == test else original)(*arguments)


def test_the_record_of_linux_is_read_for_every_thread(tmp_path, clock_ticks):
    (tmp_path / "self").mkdir()
    (tmp_path / "self" / "schedstat").write_text("0 0 0\n")
    for thread, record in {"7": "2000000000 500000000 9", "8": "1000000000 0 3"}.items():
        folder = tmp_path / "7" / "task" / thread
        folder.mkdir(parents=True)
        (folder / "schedstat").write_text(record + "\n")
        (folder / "children").write_text("9 " if thread == "8" else "")
    (tmp_path / "7" / "stat").write_text("7 (a (name) here) S 1 7 7 0 -1 0 0 0 0 0 11 12 300 100 20 0 2 0 5\n")
    record = _LinuxProcesses(tmp_path)
    seconds = 400 / record._clock_ticks
    assert record.children(7) == [9]
    used = record.used(7)
    assert sorted((used[key].ran, used[key].waited) for key in used) == [(1.0, 0.0), (2.0, 0.5)]
    assert sum(value.children for value in used.values()) == pytest.approx(seconds)
    assert record.used(12345) == {}


def test_a_test_that_replaces_or_refuses_file_access_does_not_reach_the_clock(tmp_path, monkeypatch, clock_ticks):
    folder = tmp_path / "7" / "task" / "7"
    folder.mkdir(parents=True)
    (tmp_path / "self").mkdir()
    for file in (folder / "schedstat", tmp_path / "self" / "schedstat"):
        file.write_text("1000000000 0 1\n")
    (folder / "children").write_text("")
    (tmp_path / "7" / "stat").write_bytes(b"7 (\xff\xfe) S 1 7 7 0 -1 0 0 0 0 0 11 12 0 0 20 0 1 0 5\n")
    record = _LinuxProcesses(tmp_path)

    def refused(*_arguments, **_named):
        raise AssertionError("the clock used what a test had replaced")

    with monkeypatch.context() as replaced:
        for owner, name in ((os, "open"), (os, "read"), (os, "listdir"), (os, "scandir"), (io, "open"),
                            (Path, "read_text"), (Path, "read_bytes"), (Path, "iterdir"), (Path, "open")):
            replaced.setattr(owner, name, refused)
        seen, children = record.used(7), record.children(7)
    assert [used.ran for used in seen.values()] == [1.0] and children == []


def test_a_failure_of_the_clock_does_not_end_the_limits(monkeypatch, capsys):
    """Its thread ends the tests that hang; what goes wrong in it is printed."""
    class Stopped(BaseException):
        pass

    machine, checked = Machine(), []
    pauses = iter([None, None, Stopped()])

    def pause(_seconds):
        machine.at += 0.1
        if (stop := next(pauses)) is not None:
            raise stop

    monkeypatch.setattr(working_time, "_sleep", _in_this_thread(pause, working_time._sleep))
    monkeypatch.setattr(machine, "used", lambda pid: 1 / 0)
    machine.time.watch(lambda: checked.append(True))
    with pytest.raises(Stopped):
        machine.time._tick()
    assert len(checked) == 2 and "ZeroDivisionError" in capsys.readouterr().err


def test_without_a_record_a_late_thread_counts_unless_this_process_held_it_up(monkeypatch):
    class Stopped(BaseException):
        pass

    at, used = [0.0], [0.0]
    looks = iter([(0.1, 0.0), (0.6, 0.0), (0.6, 0.5), None])  # on time; half a second late twice

    def pause(_seconds):
        if (step := next(looks)) is None:
            raise Stopped
        at[0] += step[0]
        used[0] += step[1]

    monkeypatch.setattr(working_time, "_sleep", _in_this_thread(pause, working_time._sleep))
    monkeypatch.setattr(working_time, "_process_time", _in_this_thread(lambda: used[0], working_time._process_time))
    late = WorkingTime(None, wall=lambda: at[0])
    with pytest.raises(Stopped):
        late._tick()
    assert late.lost() == pytest.approx(0.5) and not late.recorded


def test_a_change_to_a_file_of_the_clock_selects_every_test():
    from scripts.testing.affected_tests import build_python_graph, decides_every_result, repository_files

    graph = build_python_graph(ROOT, repository_files(ROOT))
    for name in ("working_time", "patient_calls", "patient_tests"):
        assert decides_every_result(f"tests/support/{name}.py", graph)


def test_the_record_of_this_system_shows_a_process_at_work():
    if clock._processes is None:
        pytest.skip("this system keeps no record of waiting for a processor")
    before = clock.ran()
    child = subprocess.run([sys.executable, "-c", (
        "import time\nbegan = time.process_time()\nwhile time.process_time() - began < 0.3: pass")], check=True, timeout=60)
    clock.lost(fresh=True)
    assert child.returncode == 0
    assert clock.ran() - before >= 0.25


# The calls -----------------------------------------------------------------


@pytest.fixture
def busy(monkeypatch):
    """A machine that loses so much time, a part in every wait."""

    class Lost:
        def __init__(self) -> None:
            self.parts: list[float] = []
            self.total = 0.0

        def lost(self, *, fresh: bool = False) -> float:
            if fresh and self.parts:
                self.total += self.parts.pop(0)
            return self.total

        now = staticmethod(clock.now)

    lost = Lost()
    monkeypatch.setattr(patient_calls, "clock", lost)
    return lost


def _after(seconds: float, work) -> threading.Timer:
    timer = vars(threading)["Timer"](seconds, work)  # by the wall clock: it decides when, in these tests
    timer.start()
    return timer


def test_a_limit_is_extended_by_the_time_that_was_lost(busy):
    done = threading.Event()
    busy.parts = [0.2, 5.0]
    timer = _after(0.4, done.set)
    assert done.wait(0.05)
    timer.join()


def test_a_wait_that_shows_that_nothing_happens_is_not_longer_when_nothing_is_lost(busy):
    began = time.perf_counter()
    assert not threading.Event().wait(0.05)
    with pytest.raises(queue.Empty):
        queue.Queue().get(timeout=0.05)
    assert busy.total == 0 and time.perf_counter() - began >= 0.1


def test_a_condition_waits_on_without_missing_a_notice(busy):
    condition, ready = threading.Condition(), []
    busy.parts = [0.1, 5.0]

    def tell():
        with condition:
            ready.append(True)
            condition.notify()

    with condition:
        timer = _after(0.2, tell)
        assert condition.wait(0.05) and ready
    timer.join()
    with condition:
        assert not condition.wait(0.01)
    assert not condition._waiters


def test_the_other_waits_for_threads(busy):
    values = queue.Queue(maxsize=1)
    busy.parts = [5.0]
    timer = _after(0.1, lambda: values.put("late"))
    assert values.get(timeout=0.02) == "late"
    timer.join()

    simple = queue.SimpleQueue()
    busy.parts = [5.0]
    timer = _after(0.1, lambda: simple.put("late"))
    assert simple.get(timeout=0.02) == "late"

    busy.parts = [5.0]
    slow = _after(0.1, lambda: None)
    slow.join(0.02)
    assert not slow.is_alive()

    lock = threading.Lock()
    lock.acquire()
    busy.parts = [5.0]
    timer = _after(0.1, lock.release)
    assert lock.acquire(timeout=0.02)

    with ThreadPoolExecutor(1) as pool:
        busy.parts = [5.0]
        released = threading.Event()
        timer = _after(0.1, released.set)
        assert pool.submit(lambda: released.wait() and 7).result(timeout=0.02) == 7

        def fails():
            raise TimeoutError("of the work")
        with pytest.raises(TimeoutError, match="of the work"):
            pool.submit(fails).result(timeout=5)
    timer.join()


def test_the_waits_for_processes(busy):
    command = [sys.executable, "-c", "import sys, time; text = sys.stdin.read(); time.sleep(0.1); print(text * 2)"]
    busy.parts = [30.0]
    done = subprocess.run(command, input="ab", text=True, capture_output=True, timeout=0.01, check=True)
    assert done.stdout.strip() == "abab"
    busy.parts = [30.0]
    assert subprocess.check_output([sys.executable, "-c", "print(1)"], timeout=0.001).strip() == b"1"
    asleep = [sys.executable, "-c", "import time; time.sleep(60)"]
    with pytest.raises(subprocess.TimeoutExpired) as expired:
        subprocess.run(asleep, timeout=0.05)
    assert expired.value.timeout == 0.05
    with pytest.raises(subprocess.CalledProcessError):
        subprocess.run([sys.executable, "-c", "raise SystemExit(3)"], timeout=30, check=True)
    child = subprocess.Popen(asleep)
    with pytest.raises(subprocess.TimeoutExpired):
        child.wait(timeout=0.02)
    child.kill()
    assert child.wait(timeout=30) != 0


def test_the_limits_of_asyncio(busy):
    def late():
        """Done a tenth of a second from now, by a timer that is not a wait of this test."""
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        loop.call_later(0.1, future.set_result, "late")
        return future

    async def scenario():
        busy.parts = [5.0]
        assert await asyncio.wait_for(late(), 0.02) == "late"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.Event().wait(), 0.02)
        busy.parts = [5.0]
        async with asyncio.timeout(0.02):
            await late()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.02):
                await asyncio.Event().wait()
        busy.parts = [5.0]
        waited_for = late()
        done, pending = await asyncio.wait({waited_for}, timeout=0.02)
        assert done == {waited_for} and not pending

    asyncio.run(scenario())


def test_a_wait_handed_to_another_thread_is_extended_too(busy):
    done = threading.Event()
    busy.parts = [5.0]
    timer = _after(0.1, done.set)
    with ThreadPoolExecutor(1) as pool:
        assert pool.submit(done.wait, 0.02).result()
    timer.join()


def test_a_timer_of_a_test_is_put_off_and_can_be_cancelled(busy):
    fired = threading.Event()
    busy.parts = [0.2]
    timer = threading.Timer(0.01, fired.set)
    timer.start()
    assert not vars(threading.Event)["wait"](fired, 0.1)
    assert vars(threading.Event)["wait"](fired, 30)
    timer.join()
    cancelled = threading.Timer(30, fired.clear)
    cancelled.start()
    cancelled.cancel()
    cancelled.join()
    assert fired.is_set() and isinstance(cancelled, threading.Timer)


def test_a_timer_of_the_product_is_one_for_a_test_too():
    of_the_product = patient_calls._TIMER(30, print)
    assert isinstance(of_the_product, threading.Timer) and not isinstance(threading.Thread(), threading.Timer)


# Readings ------------------------------------------------------------------


def test_two_readings_are_compared_in_working_time_and_a_stamp_of_the_product_by_the_clock():
    began = Reading(100.0, 50.0)
    now = Reading(107.0, 52.0)  # seven seconds later, of which five were lost
    assert not (now > began + 5) and now < began + 5 and now >= began
    assert float(now - began) == 2.0 and (now - began).wall == 7.0
    assert max(0.0, began + 5 - now) == 3.0  # what is left for a wait
    stamp = 104.0
    assert now > stamp and not (now < stamp) and began < stamp
    assert float(stamp - began) == 4.0 and float(now - stamp) == 3.0


def test_an_assertion_of_a_least_time_counts_the_wall_clock():
    took = Reading(107.0, 52.0) - Reading(100.0, 50.0)
    assert holds("Lt", took, 3) and holds("GtE", took, 6) and not holds("Gt", took, 8)
    assert 6 <= took < 3  # as it is written in a test: both bounds of one wait
    assert took * 1000 < 3000 and took * 1000 > 6000
    assert not took > 8
    assert holds("Lt", 1, 2) and not holds("Gt", 1, 2)


def test_a_reading_is_stored_and_sent_as_a_plain_number():
    now = Reading(1.5, 1.0)
    assert json.dumps({"at": now, "for": now - Reading(1.0, 0.9)}).startswith('{"at": 1.5, "for": 0.0')
    assert type(pickle.loads(pickle.dumps(now))) is float
    assert type(pickle.loads(pickle.dumps(Elapsed(1.0, 2.0)))) is float


# What the test files get ---------------------------------------------------


def test_this_file_reads_the_clock_in_working_time_and_the_product_does_not(monkeypatch):
    from time import monotonic

    assert isinstance(time.monotonic(), Reading) and isinstance(monotonic(), Reading)
    assert isinstance(time.perf_counter(), Reading)
    began = time.time()
    assert isinstance(time.time() - began, Elapsed)

    # Shared code of the tests, and the standard library as the product sees it.
    from tests.support import waiting
    assert "@patient" in waiting.wait_until.__code__.co_names
    assert "@patient" not in vars(waiting)  # the product looks at what a function uses of its module
    assert type(threading._time()) is float
    get = {}.get
    assert patient(get) is get and patient(len) is len

    # A clock that a test puts in place is the one it reads.
    monkeypatch.setattr(time, "monotonic", lambda: 5.0)
    assert type(time.monotonic()) is float and time.monotonic() == 5.0


def test_a_time_stamp_that_a_test_gives_to_the_product_is_a_plain_number():
    """The product refuses in many places what is not exactly a ``float``."""
    given = []
    t0 = time.time()
    given += [t0, t0 + 300, time.time() - 60, {"created": time.time()}["created"]]
    assert given.append(time.time() + 1) is None
    expired = time.time() - 60
    given.append(expired)
    assert [type(value) for value in given] == [float] * 6 and t0 <= time.time()


def test_the_wall_clock_is_a_clock_where_a_test_only_compares_it():
    def lines(text):
        return sorted(line for line, _column in wall_clocks(ast.parse(textwrap.dedent(text))))

    assert lines("""
        def waits():
            deadline = time.time() + 5
            while time.time() < deadline:
                sleep(max(0, deadline - time.time()))
            assert time.time() < deadline + 1
        """) == [3, 4, 5, 6]
    assert lines("""
        def gives_it_away():
            deadline = time.time() + 5
            work(deadline=deadline)
            assert work(time.time() - 60) and work(time.time() + 1) and {"at": time.time()}
        """) == []
    assert lines("""
        def compares_a_stamp_with_it():
            t0 = time.time()
            assert row(t0 - 50).at <= time.time() and time.time() - t0 < 3
        """) == [4]


def test_a_failed_assertion_reads_as_before():
    done = threading.Event()
    with pytest.raises(AssertionError) as failed:
        assert done.wait(0.001)
    assert "where False = wait(0.001)" in str(failed.value) and "patient" not in str(failed.value)
    elapsed = 3
    with pytest.raises(AssertionError, match="assert 3 < 2"):
        assert elapsed < 2


# The limit of a test -------------------------------------------------------


def test_a_test_ends_when_it_had_its_time_or_when_nothing_of_it_runs():
    machine = Machine()
    limit = TestLimit(120, machine.time)
    for _ in range(100):  # busy with a tenth of a processor, on a machine that gives it no more
        machine.passes(10, p1=(1, 9))
        assert limit.verdict() == ""
    for _ in range(19):
        machine.passes(1, p1=(1, 0))
        assert limit.verdict() == ""
    machine.passes(2, p1=(2, 0))
    assert "not finished in the 120 s" in limit.verdict() and "another 900 s for a processor" in limit.verdict()

    machine = Machine()
    limit = TestLimit(120, machine.time)
    machine.passes(20, p1=(20, 0))
    assert limit.verdict() == ""
    for _ in range(6):
        machine.passes(10, p1=(0.01, 0))
    assert limit.verdict().startswith("stuck: no process of this test has used the processor, or waited for one, for 60 s")

    machine = Machine()
    limit = TestLimit(120, machine.time)
    for _ in range(100):  # a machine that gives next to nothing: the test is not stuck
        machine.passes(10, p1=(0.01, 9.99))
        assert limit.verdict() == ""


_HANGS = {
    "a_lock": ("import threading", "lock = threading.Lock()\n    lock.acquire()\n    lock.acquire()", "stuck: "),
    "a_loop": ("", "while True:\n        pass", "not finished in the 2 s"),
    "a_dead_child": ("import os, subprocess, sys", (
        "reading, writing = os.pipe()\n"
        "    subprocess.Popen([sys.executable, '-c', ''], stdout=writing).wait()\n"
        "    os.read(reading, 1)"), "stuck: "),
}


@pytest.mark.parametrize("name", _HANGS)
@pytest.mark.parametrize("workers", [0, 1])
def test_a_test_that_hangs_is_ended_and_named(tmp_path, name, workers):
    imports, body, reason = _HANGS[name]
    if not clock.recorded:  # nothing tells a blocked test from a busy one: it has its whole time
        reason = "not finished in the "
    # Scale the three intervals in the child together. A one-second look
    # still samples ten ticks of the real clock on an idle machine.
    (tmp_path / "conftest.py").write_text(textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {str(ROOT)!r})
        from tests.support import patient_tests
        patient_tests.install()
        patient_tests._LOOK = 1.0
        patient_tests.STUCK = 1.5
        from tests.support.patient_tests import pytest_timeout_cancel_timer, pytest_timeout_set_timer
    """))
    (tmp_path / "test_hangs.py").write_text(f"{imports}\n\ndef test_{name}():\n    {body}\n\ndef test_after():\n    pass\n")
    (tmp_path / "pytest.ini").write_text(f"[pytest]\ntimeout = {2 if name == 'a_loop' else 3}\ntimeout_method = thread\n")
    ended = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-n", str(workers), str(tmp_path)],
        cwd=tmp_path, capture_output=True, text=True, timeout=60)
    text = ended.stdout + ended.stderr
    assert ended.returncode != 0
    assert f"test_hangs.py::test_{name}: {reason}" in text, text
    assert "Stack of MainThread" in text and f"in test_{name}" in text
    if workers:
        assert f"crashed while running 'test_hangs.py::test_{name}'" in text and "1 failed, 1 passed" in text
