"""What the Worker does on its own is counted by owner, and the lines add up to the process."""
from __future__ import annotations

import ast
import asyncio
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from openprogram.host._platform import background_passes, changes, thread_times
from openprogram.operations.diagnostics import background_passes as summary
from openprogram.operations.diagnostics.performance_log import PerfLog

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _counts(monkeypatch):
    """Only what the threads of the test do is counted: a loop that an earlier test left goes on in this process."""
    others = {thread.native_id for thread in threading.enumerate() if thread is not threading.current_thread()}
    end, passed = background_passes._end, background_passes._Steps._passed

    def end_here(owner, **how):
        if threading.get_native_id() in others:
            background_passes._nested.open.pop()
        else:
            end(owner, **how)

    def passed_here(steps, wall):
        if threading.get_native_id() not in others:
            passed(steps, wall)

    monkeypatch.setattr(background_passes, "_end", end_here)
    monkeypatch.setattr(background_passes._Steps, "_passed", passed_here)
    background_passes.take()
    yield
    background_passes.take()


def _work(seconds: float) -> None:
    until = time.thread_time() + seconds
    while time.thread_time() < until:
        pass


def test_a_pass_counts_its_own_time_and_not_that_of_one_inside_it():
    with background_passes.measured("outer"):
        _work(0.02)
        with background_passes.measured("inner", "signal"):
            _work(0.05)
    owners = background_passes.take().owners
    assert 0.02 <= owners["outer"].cpu < 0.045
    assert 0.05 <= owners["inner"].cpu < 0.075
    assert owners["outer"].wall >= 0.07
    assert (owners["outer"].reasons, owners["inner"].reasons) == ({"interval": 1}, {"signal": 1})


def test_a_pass_on_a_loop_counts_its_steps_and_its_threads_and_nothing_beside_them():
    async def one_pass():
        _work(0.02)
        await asyncio.to_thread(_work, 0.03)
        await asyncio.sleep(0.06)  # The other task works meanwhile.

    async def beside():
        for _ in range(4):
            _work(0.03)
            await asyncio.sleep(0)

    async def main():
        asyncio.get_running_loop().set_default_executor(background_passes.Executor())
        await asyncio.gather(background_passes.run("store-pass", one_pass(), "signal"), beside())

    asyncio.run(main())
    taken = background_passes.take()
    done = taken.owners.pop("store-pass")
    assert not taken.owners
    assert 0.05 <= done.cpu < 0.09
    assert (done.count, done.reasons) == (1, {"signal": 1})
    assert len(taken.threads) == 2


def test_a_followed_loop_counts_each_time_it_goes_on_and_why():
    async def loop():
        for turn in range(3):
            background_passes.because("signal") if turn == 1 else None
            await asyncio.sleep(0)  # The same pass still.
            await asyncio.sleep(background_passes.REST_SECONDS * 1.5)

    asyncio.run(background_passes.follow("a-loop", loop()))
    done = background_passes.take().owners["a-loop"]
    assert done.count == 4  # The last one ends the loop.
    assert done.reasons == {"interval": 3, "signal": 1}
    assert done.wall < background_passes.REST_SECONDS * 3


def test_a_cancelled_pass_ends_and_its_work_sees_the_cancellation():
    seen = []

    async def work():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            seen.append(True)
            raise

    async def main():
        task = asyncio.create_task(background_passes.run("a-pass", work()))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert seen == [True]
    assert background_passes.take().owners["a-pass"].count == 1


def test_an_error_of_a_pass_reaches_its_caller():
    async def work():
        await asyncio.sleep(0)
        raise LookupError("gone")

    with pytest.raises(LookupError):
        asyncio.run(background_passes.run("a-pass", work()))


@pytest.mark.parametrize("wait", ["event", "topic"])
def test_a_thread_that_loops_makes_a_pass_of_each_stretch_between_two_waits(wait):
    event, listener = threading.Event(), changes.listen("background-passes-test")
    if wait == "event":
        def next_one(timeout):
            asked = background_passes.wait(event, timeout)
            event.clear()
            return asked
    else:
        def next_one(timeout):
            return changes.wait_for(listener, resync=timeout)

    def loop():
        next_one(0.0)
        _work(0.02)
        event.set()
        changes.signal("background-passes-test")
        next_one(1.0)
        _work(0.02)
        next_one(0.0)

    thread = threading.Thread(target=loop, name="openprogram-a-watcher")
    thread.start()
    thread.join()
    listener.close()
    done = background_passes.take().owners["a-watcher"]
    assert (done.count, done.reasons) == (2, {"interval": 1, "signal": 1})
    # Windows counts a thread's time in steps of 16 ms, so each of the two may be one step longer.
    assert 0.04 <= done.cpu < 0.06 + (2 * 0.016 if sys.platform == "win32" else 0)


def test_names_made_from_data_are_refused():
    for owner in ("Holiday plans", "a title", "", "x" * 49):
        with pytest.raises(ValueError):
            with background_passes.measured(owner):
                pass
    for number in range(background_passes.MAX_OWNERS + 5):
        with background_passes.measured(f"owner-{number}"):
            pass
    owners = background_passes.take().owners
    assert len(owners) == background_passes.MAX_OWNERS + 1
    assert owners["other"].count == 5


def _names_with_data() -> list[tuple[str, str]]:
    """Every thread name in the code that is put together, as where it is and how it begins."""
    found = []
    listed = subprocess.run(["git", "ls-files", "openprogram/*.py"], cwd=ROOT, capture_output=True, text=True, check=True)
    for path in listed.stdout.split():
        source = (ROOT / path).read_text(encoding="utf-8")
        if "name=f" not in source and "_run_sync(" not in source and "prefix = f" not in source:
            continue
        for call in ast.walk(ast.parse(source)):
            if not isinstance(call, ast.Call):
                continue
            called = getattr(call.func, "attr", getattr(call.func, "id", ""))
            values = [word.value for word in call.keywords if word.arg in ("name", "thread_name_prefix")]
            if called == "_run_sync":
                values = call.args[1:]
            elif called not in ("Thread", "Timer", "ThreadPoolExecutor", "Executor", "_spawn", "start_owner_turn"):
                continue
            found += [(f"{path}:{call.lineno}", value.values[0].value) for value in values
                      if isinstance(value, ast.JoinedStr) and isinstance(value.values[0], ast.Constant)]
    return found


def test_a_threads_label_leaves_out_what_is_not_in_the_code():
    label = background_passes.thread_label
    assert label("openprogram-loop-stall-watch") == "loop-stall-watch"
    assert label("asyncio_12") == "asyncio"
    assert label("Thread-5 (keep_running)") == "thread-keep_running"
    assert label("channel-cmd-Someone_0") == "channel-cmd"
    assert label("A conversation about holidays") == "unnamed"
    names = _names_with_data()
    assert len(names) > 30
    shown = {where: label(start + "somebodys-machine") for where, start in names}
    assert not {where: name for where, name in shown.items() if "somebody" in name}


def test_the_lines_of_a_summary_add_up_to_the_process():
    lines, clock, process = [], [0.0], [1.0]
    times = {threading.get_native_id(): 0.5}

    def record(kind, **fields):
        lines.append((kind, fields))

    made = summary.Summary(record, times=lambda _threads: dict(times), process_time=lambda: process[0],
                           clock=lambda: clock[0])
    with background_passes.measured("a-pass"):
        _work(0.03)
    clock[0], process[0] = 600.0, 3.0
    times[threading.get_native_id()] = 1.5  # One second here, of which the pass took a little.
    made.write()
    rows = [fields for kind, fields in lines if kind == "background"]
    ((_kind, total),) = [line for line in lines if line[0] == "background_total"]
    assert (total["ms"], total["cpu_ms"]) == (600_000, 2000)
    assert sum(row["cpu_ms"] for row in rows) == pytest.approx(2000, abs=1)
    assert total["rest_cpu_ms"] == pytest.approx(1000, abs=1)  # A thread that ended used it.
    assert rows[0]["owner"] == "a-pass" and rows[0]["count"] == 1 and rows[0]["reasons"] == {"interval": 1}
    assert {row["thread"] for row in rows[1:]} == {"ended-threads", "mainthread"}


def test_the_system_tells_what_each_thread_used():
    before = thread_times.thread_times([threading.get_native_id()])
    _work(0.1)
    after = thread_times.thread_times([threading.get_native_id(), 2**40 if threading.get_native_id() < 2**40 else 1])
    assert list(before) == list(after) == [threading.get_native_id()]
    assert 0.08 <= after[threading.get_native_id()] - before[threading.get_native_id()] < 0.2


def test_the_log_takes_no_text_in_a_background_line(tmp_path):
    log = PerfLog(tmp_path / "performance.jsonl", start=False)
    assert log.record("background", owner="a-pass", count=2, ms=1.5, cpu_ms=0.5,
                      reasons={"signal": 2, "My holiday": 1}, title="My holiday")
    assert not log.record("background", owner="My holiday", cpu_ms=1)
    assert not log.record("background", owner="a-pass", cpu_ms="My holiday")
    assert log.record("background_total", ms=600_000, cpu_ms=10, load=2.5, note="My holiday")
    log.flush()
    text = (tmp_path / "performance.jsonl").read_text(encoding="utf-8")
    assert "holiday" not in text
    rows = [json.loads(line) for line in text.splitlines()]
    assert rows[0]["reasons"] == {"signal": 2} and rows[1]["load"] == 2.5


def test_the_writer_of_the_log_adds_a_summary_without_a_thread_of_its_own(tmp_path):
    log = PerfLog(tmp_path / "performance.jsonl")
    try:
        threads = threading.active_count()
        summary.write_regularly(log, every=0.05)
        assert threading.active_count() == threads
        deadline = time.monotonic() + 10
        path = tmp_path / "performance.jsonl"
        while (not path.exists() or path.read_text().count("background_total") < 2) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert path.read_text().count("background_total") >= 2
    finally:
        log.close()


def test_regular_lines_that_fail_leave_the_writer_at_work(tmp_path):
    def broken():
        raise LookupError("gone")

    log = PerfLog(tmp_path / "performance.jsonl")
    try:
        log.regularly(0.01, broken)
        time.sleep(0.1)
        log.record("ws", action="load_session", ms=120)
        deadline = time.monotonic() + 10
        while not (tmp_path / "performance.jsonl").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (tmp_path / "performance.jsonl").exists()
    finally:
        log.close()
