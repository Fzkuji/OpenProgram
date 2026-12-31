"""The Utility host: jobs run in one child process, which never outlives the Worker.

Every test starts real processes, on a state folder of its own, and the
``host`` fixture fails a test that leaves one behind.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.host._platform.filesystem import retry_sharing_violation
from openprogram.host._platform.processes import process_alive
from openprogram.operations.utility_host import service
from openprogram.operations.utility_host.jobs import JOBS
from openprogram.operations.utility_host.service import JobFailed, UtilityHost
from openprogram.state.store import SessionStore
from tests.support import utility_jobs

ROOT = Path(__file__).resolve().parents[3]


def _until(condition, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def host(monkeypatch):
    """Makes hosts with the test jobs; ends them and checks their processes are gone."""
    monkeypatch.setenv(service.SWITCH, "on")
    hosts, pids = [], []
    start = service._Child.__init__

    def counted(self, *args):
        start(self, *args)
        pids.append(self.process.pid)

    monkeypatch.setattr(service._Child, "__init__", counted)

    def make(command=None, **options):
        hosts.append(UtilityHost(command=command or utility_jobs.command(**options), jobs=utility_jobs.JOBS))
        hosts[-1].pids = pids
        return hosts[-1]

    yield make
    for one in hosts:
        one.stop()
    assert _until(lambda: not any(map(process_alive, pids)), 2), "a child outlived its host"


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(service, "RESTART_DELAYS", (0.05,))


@pytest.fixture
def rows(monkeypatch):
    found = []
    monkeypatch.setattr(service.performance_log, "record", lambda kind, **fields: found.append({"kind": kind, **fields}))
    return found


def _in_background(call, *args, **kwargs):
    """A thread's outcome: the answer, or the failure's code."""
    out = []

    def run():
        try:
            out.append(call(*args, **kwargs))
        except JobFailed as exc:
            out.append(exc.code)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, out


# The child and the Worker's end

@pytest.mark.parametrize("beside", [False, True])
def test_no_child_is_left_when_the_worker_is_killed(tmp_path, beside):
    """SIGKILL (TerminateProcess on Windows) runs no handler: the end of the child's
    input is all it learns, also inside a loop that never returns."""
    pid_file = tmp_path / "pids"
    worker = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(f"""
            import sys; sys.path.insert(0, {str(ROOT)!r})
            from openprogram.operations.utility_host.service import UtilityHost
            from tests.support import utility_jobs
            host = UtilityHost(command=utility_jobs.command(), jobs=utility_jobs.JOBS)
            host.call("spin", {{"pid_file": {str(pid_file)!r}, "beside": {beside}}})
        """)], env={**os.environ, service.SWITCH: "on"}, cwd=tmp_path)
    try:
        assert _until(pid_file.exists, 20)
        pids = [int(pid) for pid in retry_sharing_violation(pid_file.read_text).split()]
        assert len(pids) == 1 + beside and all(map(process_alive, pids))
        worker.kill()
        worker.wait(5)
        assert _until(lambda: not any(map(process_alive, pids)), 2)
    finally:
        worker.kill()
        worker.wait(5)


@pytest.mark.skipif(os.name != "posix", reason="a Job Object ends the child on Windows")
@pytest.mark.parametrize("job, setup, holder", [
    ("held", "child.HELD_SECONDS = 1.0", False),
    ("where", "child.PARENT_SECONDS = 0.5", True),
])
def test_no_child_is_left_when_it_cannot_see_the_end_of_its_input(tmp_path, job, setup, holder):
    """One call into C keeps the interpreter lock from the thread that reads the input; or
    another process holds the killed Worker's side of it open."""
    pid_file = tmp_path / "pids"
    worker = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(f"""
            import subprocess, sys, time; sys.path.insert(0, {str(ROOT)!r})
            from pathlib import Path
            from openprogram.operations.utility_host.service import UtilityHost
            from tests.support import utility_jobs
            host = UtilityHost(command=utility_jobs.command({setup!r}), jobs=utility_jobs.JOBS)
            if {holder}:
                pid = host.call("where")["pid"]
                other = subprocess.Popen(["sleep", "30"], pass_fds=[host._child.process.stdin.fileno()])
                Path({str(tmp_path / "new")!r}).write_text(f"{{pid}} {{other.pid}}")
                Path({str(tmp_path / "new")!r}).replace({str(pid_file)!r})
                time.sleep(60)
            host.call({job!r}, {{"pid_file": {str(pid_file)!r}}})
        """)], env={**os.environ, service.SWITCH: "on"}, cwd=tmp_path)
    pids = []
    try:
        assert _until(pid_file.exists, 20)
        pids = [int(pid) for pid in retry_sharing_violation(pid_file.read_text).split()]
        time.sleep(0.4)
        assert all(map(process_alive, pids))
        worker.kill()
        worker.wait(5)
        assert _until(lambda: not process_alive(pids[0]), 8)
        assert all(map(process_alive, pids[1:]))
    finally:
        worker.kill()
        worker.wait(5)
        for pid in filter(process_alive, pids):
            os.kill(pid, signal.SIGKILL)


def test_a_normal_stop_ends_a_busy_child_and_answers_who_waits(host, tmp_path):
    bulk, pid_file = host(), tmp_path / "pids"
    waiting = [_in_background(bulk.call, "spin", {"pid_file": str(pid_file), "beside": True}),
               _in_background(bulk.call, "where")]
    assert _until(pid_file.exists, 20)
    pids = [int(pid) for pid in retry_sharing_violation(pid_file.read_text).split()]
    began = time.monotonic()
    bulk.begin_stop()
    for thread, out in waiting:
        thread.join(1)
        assert out == ["stopping"]
    bulk.stop()
    assert time.monotonic() - began < 1
    assert _until(lambda: not any(map(process_alive, pids)), 1)
    with pytest.raises(JobFailed, match="stopping"):
        bulk.call("where")


def test_a_stop_while_the_child_starts_leaves_none(host):
    bulk = host(setup="import time; time.sleep(30)")
    thread, out = _in_background(bulk.call, "where")
    assert _until(lambda: bulk.pids)
    began = time.monotonic()
    bulk.stop()
    thread.join(1)
    assert out == ["stopping"] and time.monotonic() - began < 1.5


def test_the_child_reads_files_as_utf8(monkeypatch):
    """``-I`` drops PYTHONUTF8, and Windows then reads text in the ANSI code page."""
    monkeypatch.setattr(service, "sys", SimpleNamespace(flags=SimpleNamespace(isolated=1), executable=sys.executable))
    command = service.child_command("bulk")
    assert command[1:command.index("-m")] == ["-I", "-B", "-X", "utf8"]


@pytest.mark.skipif(os.name != "posix", reason="nice values")
def test_the_child_runs_at_low_priority(host):
    bulk = host()
    pid = bulk.call("where")["pid"]
    assert pid != os.getpid()
    # Below this process whatever priority the tests themselves run at.
    lowest = 20 if sys.platform == "darwin" else 19
    assert os.getpriority(os.PRIO_PROCESS, pid) == min(lowest, os.getpriority(os.PRIO_PROCESS, 0) + service.NICE)


def test_the_child_ends_when_nothing_was_asked_for_a_while(host, monkeypatch):
    monkeypatch.setitem(service.PROCESSES, "bulk", replace(service.PROCESSES["bulk"], idle=0.3))
    bulk = host()
    pid = bulk.call("where")["pid"]
    assert _until(lambda: not process_alive(pid), 5)
    assert bulk.call("where")["pid"] != pid


def test_a_child_left_large_ends_after_its_job(host, monkeypatch):
    monkeypatch.setitem(service.PROCESSES, "bulk", replace(service.PROCESSES["bulk"], resident=1))
    bulk = host()
    first = bulk.call("where", {"note": 1})["pid"]
    assert _until(lambda: not process_alive(first), 5)
    assert bulk.call("where", {"note": 2})["pid"] != first


def test_one_that_dies_while_idle_is_started_again(host, quick):
    bulk = host()
    pid = bulk.call("where")["pid"]
    os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
    assert _until(lambda: bulk._child is None, 5)
    assert not process_alive(pid)
    assert bulk.call("where")["pid"] != pid


def test_two_profiles_have_a_child_each(host, monkeypatch, tmp_path):
    answers = []
    for name in ("one", "two"):
        monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / name))
        answers.append(host().call("where"))
    assert [Path(a["state"]).name for a in answers] == ["one", "two"]
    assert answers[0]["pid"] != answers[1]["pid"] and all(process_alive(a["pid"]) for a in answers)


# Answers

def test_what_a_job_prints_is_not_an_answer(host, capfd):
    bulk = host()
    assert bulk.call("noisy") == {"input": ""}
    assert bulk.call("where")["pid"] != os.getpid()
    assert "a stray print" in capfd.readouterr().err


def test_a_long_answer_and_an_odd_file_name_arrive_whole(host):
    assert host().call("big", {"size": 600_000}) == "\u00e9" * 600_000 + "\udcff"


def test_a_failed_job_names_its_error_and_leaves_the_child(host):
    bulk = host()
    pid = bulk.call("where")["pid"]
    with pytest.raises(JobFailed) as failed:
        bulk.call("fails")
    assert failed.value.code == "LookupError"
    assert bulk.call("where", {"note": "after"})["pid"] == pid


def test_equal_requests_are_one_run(host, tmp_path):
    bulk, log = host(), tmp_path / "log"
    bulk.call("where")
    asked = {"log": str(log), "seconds": 0.2}
    waiting = [_in_background(bulk.call, "counted", asked) for _ in range(3)]
    for thread, _out in waiting:
        thread.join(10)
    assert [out for _, out in waiting] == [[{"runs": 1, "more": False}]] * 3
    assert bulk.call("counted", asked)["runs"] == 2  # a finished run answers nobody later


def test_a_request_after_an_import_does_not_join_a_run_from_before(host, tmp_path):
    bulk, log = host(), tmp_path / "log"
    bulk.call("where")
    asked = {"log": str(log), "seconds": 0.2}
    before, _ = _in_background(bulk.call, "counted", asked)
    assert _until(lambda: bulk._current is not None)
    bulk.raise_generation()
    assert bulk.call("counted", asked)["runs"] == 2
    before.join(10)


def test_a_row_of_the_performance_log_names_the_cost_and_no_content(host, rows, tmp_path):
    secret = tmp_path / "a private name"
    secret.write_text("private text")
    host().call("read", {"paths": [str(secret)]})
    (row,) = rows
    assert {"kind": "job", "name": "read", "place": "child", "outcome": "ok", "scheduled": False}.items() <= row.items()
    assert row["peak_mb"] > 5 and row["cpu_ms"] >= 0 and row["wait_ms"] >= 0 and row["ms"] >= 0
    assert "private" not in json.dumps(row)


# Scheduled jobs

def test_nothing_scheduled_starts_before_the_first_page(host, tmp_path):
    bulk, log = host(), tmp_path / "log"
    done = bulk.schedule("counted", {"log": str(log)})
    assert bulk.call("where")["pid"]  # what somebody waits for does not wait for the page
    time.sleep(0.3)
    assert not log.exists() and not done.done()
    bulk.allow_scheduled()
    assert done.result(10)["runs"] == 1


def test_scheduled_steps_rest_and_let_a_request_go_first(host, tmp_path):
    bulk, log = host(), tmp_path / "log"
    bulk.allow_scheduled()
    done = bulk.schedule("counted", {"log": str(log), "more": 3})
    assert bulk.schedule("counted", {"log": str(log), "more": 3}) is done
    assert _until(log.exists)
    bulk.call("where")
    assert not done.done(), "the request waited for every step"
    assert done.result(20)["runs"] == 4
    steps = [tuple(map(float, line.split())) for line in log.read_text().splitlines()]
    for (began, ended), (after, _) in zip(steps, steps[1:]):
        assert after - ended >= 0.9 * (ended - began)


# Crashes

def test_a_crash_delays_the_next_start_longer_each_time(host):
    bulk, delays = host(), []
    for _ in range(5):
        bulk._crashed(service._Run("where", {}, "k", False, 0.0, file=f"/no/{len(delays)}"), "ended", 0.0)
        delays.append(round(bulk._restart_at - time.monotonic()))
    assert delays == [1, 5, 30, 300, 300]
    bulk._failed_at -= service.CALM_SECONDS + 1
    assert bulk._delay_restart() == 1


def test_a_run_that_crashes_waits_for_the_restart_and_is_given_up_after_the_second(host):
    bulk = host()
    began = time.monotonic()
    with pytest.raises(JobFailed) as failed:
        bulk.call("crash")
    assert failed.value.code == "crashed" and time.monotonic() - began >= 1
    assert len(bulk.pids) == 2
    with pytest.raises(JobFailed, match="refused"):
        bulk.call("crash")
    assert bulk._restart_at - time.monotonic() > service.PATIENCE_SECONDS
    # Another request does not pay for it, and nothing scheduled runs meanwhile.
    bulk.allow_scheduled()
    scheduled = bulk.schedule("counted", {"log": os.devnull})
    assert bulk.call("where")["pid"] == os.getpid()
    time.sleep(0.2)
    assert not scheduled.done()


def test_a_file_that_ends_the_child_twice_is_left_out_until_it_changes(host, quick, tmp_path, caplog):
    files = [tmp_path / name for name in ("a", "b", "c")]
    for path in files:
        path.write_text(path.name)
    files[1].write_text("crash")
    bulk, asked = host(), {"paths": [str(path) for path in files]}
    assert bulk.call("read", asked) == ["a", "c"]
    assert len(bulk.pids) == 3
    assert str(files[1]) in caplog.text and "left out until it changes" in caplog.text
    assert service.subsystems.snapshot()["utility_host"]["error"].startswith("1 file(s) left out")
    assert bulk.call("read", asked) == ["a", "c"]
    assert len(bulk.pids) == 3, "the file was read again"
    files[1].write_text("mended")
    assert bulk.call("read", asked) == ["a", "mended", "c"]


def test_a_file_that_ends_the_child_at_once_is_found_too(host, quick, tmp_path):
    """The first crash comes before the file is named; every file is named the next time."""
    files = [tmp_path / name for name in ("a", "b", "c")]
    for path in files:
        path.write_text(path.name)
    files[1].write_text("crash")
    bulk, asked = host(), {"paths": [str(path) for path in files], "slowly": False}
    assert bulk.call("read", asked) == ["a", "c"]
    assert list(bulk._skipped_files()) == [str(files[1])]
    assert bulk.call("read", asked) == ["a", "c"] and len(bulk.pids) == 4
    assert list(bulk._blame) == [str(files[1])], "a run that survived is still blamed"


def test_a_file_read_before_the_crash_is_not_blamed(host, quick, tmp_path):
    file = tmp_path / "a"
    file.write_text("a")
    bulk = host()
    with pytest.raises(JobFailed, match="crashed"):
        bulk.call("read", {"paths": [str(file)], "end_after": True})
    assert not bulk._skipped_files(after=1)


def test_what_ended_the_child_once_is_not_read_in_the_worker(host, monkeypatch, tmp_path):
    monkeypatch.setattr(service, "RESTART_DELAYS", (60.0,))
    good, bad = tmp_path / "good", tmp_path / "bad"
    good.write_text("good")
    bad.write_text("crash")
    bulk = host()
    first, _ = _in_background(bulk.call, "read", {"paths": [str(bad)]})
    assert _until(lambda: bulk._restart_at, 20)
    # Another run of the job does not wait a minute, and may not end this process.
    assert bulk.call("read", {"paths": [str(bad), str(good)]}) == ["good"]
    bulk.stop()
    first.join(5)


def test_a_job_over_its_time_limit_ends_the_child(host, quick, tmp_path, rows):
    bulk, pid_file = host(), tmp_path / "pids"
    with pytest.raises(JobFailed, match="crashed"):
        bulk.call("slow", {"pid_file": str(pid_file)})
    assert [row["outcome"] for row in rows] == ["time limit"] * 2
    assert not process_alive(int(retry_sharing_violation(pid_file.read_text)))


def test_the_memory_limit_ends_the_child(host, quick):
    bulk = host(hard_limit=120 * 1024 ** 2)
    with pytest.raises(JobFailed, match="crashed"):
        bulk.call("fill", {"limit_mb": 1000})
    assert _until(lambda: not any(map(process_alive, bulk.pids)), 2)


@pytest.mark.parametrize("command, tries", [
    (utility_jobs.command(setup="child.version = lambda _process: 'another'"), 1),
    ([sys.executable, "-c", "raise SystemExit(1)"], service.START_TRIES),
    (["/no/such/program"], service.START_TRIES),
])
def test_a_child_of_no_use_leaves_requests_to_the_worker(host, quick, command, tries):
    bulk = host(command=command)
    bulk.allow_scheduled()
    assert bulk.call("where")["pid"] == os.getpid()
    assert bulk._start_failures == (0 if tries == 1 else tries) and bulk._given_up
    started = len(bulk.pids)
    scheduled = bulk.schedule("counted", {"log": os.devnull})
    assert bulk.call("where", {"note": "again"})["pid"] == os.getpid()
    assert len(bulk.pids) == started and not scheduled.done()


# The switch, and the Worker's own jobs

def test_off_runs_every_job_in_the_worker(host, monkeypatch, tmp_path):
    monkeypatch.setenv(service.SWITCH, "off")
    bulk, log = host(), tmp_path / "log"
    assert bulk.call("where")["pid"] == os.getpid()
    file = tmp_path / "a"
    file.write_text("a")
    assert bulk.call("read", {"paths": [str(file)]}) == ["a"]
    with pytest.raises(JobFailed, match="LookupError"):
        bulk.call("fails")
    done = bulk.schedule("counted", {"log": str(log), "more": 1})
    time.sleep(0.2)
    assert not log.exists()
    bulk.allow_scheduled()
    assert done.result(10)["runs"] == 2
    assert not bulk.pids


def test_every_job_names_a_function_that_takes_what_it_is_given():
    import inspect

    for name, job in JOBS.items():
        parameters = inspect.signature(job.function()).parameters
        assert ("starting" in parameters) == job.reads_files, name


def _transcript(path: Path, session: str, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "type": "user", "uuid": "u", "parentUuid": None, "sessionId": session, "cwd": "/work",
        "timestamp": "2026-10-01T10:00:00Z", "message": {"role": "user", "content": text}}) + "\n" + json.dumps({
            "type": "assistant", "uuid": "a", "parentUuid": "u", "sessionId": session, "cwd": "/work",
            "timestamp": "2026-10-01T10:00:01Z", "requestId": "r", "entrypoint": "cli",
            "message": {"id": f"m-{session}", "role": "assistant", "model": "claude-test",
                        "content": [{"type": "text", "text": "done"}],
                        "usage": {"input_tokens": 1, "output_tokens": 2}}}) + "\n", encoding="utf-8")


@pytest.fixture
def product(monkeypatch, tmp_path):
    """The Worker's jobs over a home and a state folder of this test."""
    home = tmp_path / "claude"
    _transcript(home / "projects" / "-work" / "one.jsonl", "one", "first request")
    _transcript(home / "projects" / "-work" / "two.jsonl", "two", "second request")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    made = []

    def make(switch):
        state = tmp_path / f"state-{switch}"
        monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state))
        # The price catalogue, so that the child does not fetch it.
        (state / "cache").mkdir(parents=True)
        (state / "cache" / "models_dev.json").write_text(json.dumps({"anthropic": {"models": {
            "claude-test": {"cost": {"input": 1, "output": 1_000_000}}}}}))
        monkeypatch.setenv(service.SWITCH, switch)
        made.append(UtilityHost())
        monkeypatch.setattr(service, "bulk", made[-1])
        return made[-1]

    yield make
    for one in made:
        one.stop()


def test_the_import_list_is_the_same_from_both_processes(product):
    listed = {}
    for switch in ("on", "off"):
        product(switch)
        listed[switch] = service.import_summaries("claude-code")
    assert listed["on"] == listed["off"]
    assert sorted(row["title"] for row in listed["on"]) == ["first request", "second request"]


def test_the_harness_report_is_the_same_from_both_processes(product, monkeypatch):
    from openprogram.models.usage import harnesses

    reports = {}
    for switch in ("on", "off"):
        bulk = product(switch)
        monkeypatch.setattr(harnesses, "_store", None)
        monkeypatch.setattr(harnesses, "_last_scan", 0.0)
        report = service.harness_report(0.0, 4e9, 30)
        assert (bulk._child is not None) == (switch == "on")
        reports[switch] = {k: v for k, v in report.items() if k != "scanned_at"}
    assert reports["on"] == reports["off"]
    assert {row["id"] for row in reports["on"]["sessions"]} == {"one", "two"}
    assert reports["on"]["agents"][0]["cost"] == pytest.approx(4)


def test_the_scan_after_the_first_page_makes_the_index_in_the_child(product, monkeypatch, tmp_path):
    from openprogram.models.usage import harnesses
    from openprogram.models.usage.harnesses.store import Store

    bulk = product("on")
    monkeypatch.setattr(harnesses, "scan", lambda *_args: pytest.fail("scanned in this process"))
    service.first_page_served()
    assert bulk.schedule("harness.scan").result(20) == {"more": False}
    with Store(tmp_path / "state-on" / "harnesses.db").connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 2


def test_a_moved_project_is_found_through_the_child(product, monkeypatch, tmp_path):
    from openprogram.state.store.project import discovery, project_store
    from openprogram.state.store.project.location import refresh_project_location

    bulk = product("on")
    monkeypatch.setattr(discovery, "_walk_elsewhere", None)
    service.install()
    work = tmp_path / "work"
    (work / "crowded").mkdir(parents=True)
    for index in range(10_000):
        (work / "crowded" / str(index)).touch()
    (work / "before").mkdir()
    project = project_store.resolve_project(work / "before")
    (work / "before").rename(work / "after")
    assert refresh_project_location(project.id) == "available"
    assert Path(project_store.get_project(project.id).path) == work / "after"
    assert bulk._child is not None


@pytest.fixture
def pages(product):
    from fastapi import FastAPI

    from openprogram.interfaces.server.routes import chat
    from openprogram.interfaces.server.routes.settings import usage
    from tests.support.owner_client import owner_client

    bulk, app = product("on"), FastAPI()
    usage.register(app)
    chat.register(app)
    return bulk, owner_client(app)


def test_the_pages_read_nothing_in_the_worker(pages, monkeypatch, tmp_path):
    """While both pages are asked again and again, no thread of this process is in the
    code that reads transcripts or walks session folders."""
    monkeypatch.setattr("openprogram.state.store.session.external_import.service._default_store",
                        lambda: SessionStore(tmp_path / "sessions"))
    bulk, client = pages
    seen, over = set(), threading.Event()

    def sample():
        while not over.wait(0.002):
            for frame in list(sys._current_frames().values()):
                while frame is not None:
                    seen.add((Path(frame.f_code.co_filename).as_posix(), frame.f_code.co_name))
                    frame = frame.f_back

    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    for _ in range(4):
        assert len(client.get("/api/usage/harnesses?since=0&until=4000000000").json()["sessions"]) == 2
        rows = client.get("/api/sessions/import/candidates").json()["candidates"]
        assert [row["state"] for row in rows] == ["new", "new"]
    over.set()
    sampler.join(5)
    assert any(name.endswith("utility_host/service.py") for name, _ in seen)
    assert not [(name, function) for name, function in seen if "models/usage/harnesses/" in name
                or name.endswith("external_import/claude_code.py")]


def test_what_a_page_changes_is_not_answered_from_before(pages, monkeypatch):
    bulk, client = pages
    generations = [bulk._generation]
    for call in (lambda: client.post("/api/usage/harnesses/delete", json={"agent": "claude_code", "ids": []}),
                 lambda: client.post("/api/usage/harnesses/restore", json={"key": "none"}),
                 lambda: client.post("/api/usage/harnesses/purge", json={"key": "none"}),
                 lambda: client.post("/api/sessions/import", json={"agents": ["codex"]})):
        call()
        generations.append(bulk._generation)
    assert generations == [0, 1, 2, 3, 4]


def test_a_page_is_told_when_there_is_no_answer(pages):
    bulk, client = pages
    bulk.begin_stop()
    for url in ("/api/usage/harnesses", "/api/sessions/import/candidates"):
        assert client.get(url).status_code == 503


def test_the_worker_ends_the_host_before_it_lets_the_profile_go():
    import inspect

    from openprogram.operations.worker import runner

    assert '_utility_host("begin_stop")' in inspect.getsource(runner._announce_stop)
    source = inspect.getsource(runner.run_foreground)
    assert source.index('_utility_host("stop")') < source.rindex("lock.release()")
    assert "utility_host.install()" in inspect.getsource(runner._after_bind)
