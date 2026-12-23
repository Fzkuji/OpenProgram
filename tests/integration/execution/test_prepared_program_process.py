"""The process kept ready for the next Program call: what it saves, and that nothing of a call is left in it."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from openprogram.host._platform.processes import kill_process_tree

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="process groups and signals of POSIX"),
    pytest.mark.timeout(260),   # some fifteen starts of the whole runtime, once for all tests here
]

_HELPER = "VERSION = {version}\nSTATE = []\n"

# A Worker as far as Program calls go. It runs once, and each test reads its part of what it reports.
_WORKER = r'''
import contextvars, importlib.abc, json, os, subprocess, sys, threading, time
from pathlib import Path

imported = []


class Imports(importlib.abc.MetaPathFinder):
    """Notes when this process imports a product module."""

    def find_spec(self, name, path=None, target=None):
        if name.partition(".")[0] == "openprogram":
            imported.append((time.time(), name))
        return None


sys.meta_path.insert(0, Imports())
import helper
from openprogram import Agent
from openprogram.runtime.conversation import prepared_process

load = prepared_process._load
beyond_code = []


def note(event, arguments):
    if event in ("sqlite3.connect", "subprocess.Popen", "socket.connect", "_thread.start_new_thread"):
        beyond_code.append(event)
    elif event == "open" and arguments[2] & (os.O_WRONLY | os.O_RDWR) and "__pycache__" not in str(arguments[0]):
        beyond_code.append(f"write {arguments[0]}")


def load_and_tell(*arguments):
    sys.addaudithook(note)
    loaded = load(*arguments)
    (Path(sys.argv[1]) / f"loaded-{os.getpid()}").write_text("\n".join(beyond_code))
    return loaded


prepared_process._load = load_and_tell

left = contextvars.ContextVar("left", default="")


class Probes(Agent):
    method_options = {name: {"name": name, "tool": True} for name in ("prepared_probe", "prepared_wait")}

    @staticmethod
    def prepared_probe(folder: str, name: str):
        began, began_cpu = time.time(), time.process_time()
        import openprogram
        report = {"pid": os.getpid(), "group": os.getpgrp(), "began": began, "imported": list(imported),
                  "found": [list(helper.STATE), left.get(), os.environ.get("LEFT_BY_A_CALL", ""),
                            getattr(openprogram, "left_by_a_call", ""), threading.active_count()],
                  "directory": os.getcwd(), "changed": os.environ.get("CHANGED", ""), "version": helper.VERSION}
        helper.STATE.append(name)
        left.set(name)
        os.environ["LEFT_BY_A_CALL"] = name
        openprogram.left_by_a_call = name
        os.chdir(folder)
        threading.Thread(target=time.sleep, args=(600,), daemon=True).start()
        (Path(folder) / name).write_text(json.dumps(report))
        return name

    @staticmethod
    def prepared_wait(folder: str, name: str):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        started = Path(folder) / f"{name}.part"
        started.write_text(json.dumps({"pid": os.getpid(), "grandchild": child.pid}))
        started.rename(Path(folder) / name)
        while True:
            time.sleep(60)  # does not notice a stop: its parent has to end it


probes = Probes()   # registers its two Programs


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def until(condition, seconds=60):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "waited too long"
        time.sleep(0.02)


def main():
    import multiprocessing
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.process_runner import run_agent_method_in_subprocess
    from openprogram.runtime.execution.run_control.wakeups import set_and_fire
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.state.paths import get_config_path

    folder = Path(sys.argv[1])
    default_db().create_session("session", "main", work_dir=str(folder))
    report, given = {}, {}
    run = prepared_process.PreparedProcess.run

    def noting(self, arguments):
        given[self.process.pid] = time.time()
        return run(self, arguments)

    prepared_process.PreparedProcess.run = noting

    def call(name, tool="prepared_probe", cancel=None):
        called = time.time()
        out = run_agent_method_in_subprocess(
            tool_name=tool, kwargs={"folder": str(folder), "name": name}, session_id="session",
            anchor_msg_id="anchor", work_dir=str(folder), on_event=lambda _event: None, execution_id=name,
            authority=local_owner_authority(), cancel_event=cancel)
        if tool == "prepared_probe":
            assert out.get("ok"), out
            row = report[name] = json.loads((folder / name).read_text())
            row["seconds"] = row["began"] - called
            row["given"] = given.get(row["pid"])
        return out

    def waiting():
        until(lambda: prepared_process._waiting is not None)
        pid = prepared_process._waiting.process.pid
        until((folder / f"loaded-{pid}").exists)
        return pid

    def children():
        return len(multiprocessing.active_children())

    call("not a Worker")
    report["without permission"] = [children(), prepared_process._waiting is None]
    prepared_process.allow()
    report["before the first call"] = children()
    call("first")
    report["waiting after the first"] = waiting()
    report["children after the first"] = children()
    call("second")
    second = waiting()

    # Two at once: one gets the process, the other starts its own.
    calls = [threading.Thread(target=call, args=(name,)) for name in ("one", "other")]
    for thread in calls:
        thread.start()
    for thread in calls:
        thread.join()
    report["waiting for two"] = second
    kept = waiting()
    report["children after two"] = children()

    cancel = threading.Event()
    stopped = threading.Thread(target=lambda: report.update(stopped=call("stopped", "prepared_wait", cancel)))
    stopped.start()
    until((folder / "stopped").exists)
    began = json.loads((folder / "stopped").read_text())
    set_and_fire(cancel)
    stopped.join()
    until(lambda: not alive(began["grandchild"]))
    report["stopped in"] = [kept, began["pid"], alive(began["pid"])]

    # What a new process would find differently ends the waiting one.
    def change(name, make):
        pid = waiting()
        make()
        report[name] = {"taken": prepared_process.take("prepared_probe") is not None, "alive": alive(pid)}
        prepared_process.prepare_next()

    change("environment", lambda: os.environ.update(CHANGED="yes"))
    change("setting", lambda: (get_config_path().parent.mkdir(parents=True, exist_ok=True),
                               get_config_path().write_text("{}")))
    pid = waiting()
    (folder.parent / "helper.py").write_text(sys.argv[2])
    call("after an update")
    report["update"] = {"waited": pid, "alive": alive(pid)}

    waiting()
    prepared_process._expire(prepared_process._waiting)
    report["after a while"] = children()
    prepared_process.prepare_next()
    pid = waiting()
    prepared_process.stop()
    report["after the end"] = [children(), alive(pid)]
    prepared_process.prepare_next()
    report["prepared after the end"] = prepared_process._starting

    prepared_process.allow()
    prepared_process.prepare_next()
    report["left behind"] = waiting()
    report["beyond code"] = [path.read_text() for path in folder.glob("loaded-*")]
    (folder / "report").write_text(json.dumps(report))
    if sys.argv[3] == "killed":
        os._exit(0)


if __name__ == "__main__":
    main()
'''


def _worker(tmp_path: Path, ending: str) -> dict:
    folder, home = tmp_path / "work", tmp_path / "home"
    folder.mkdir()
    home.mkdir()
    (tmp_path / "helper.py").write_text(_HELPER.format(version=1))
    (tmp_path / "worker.py").write_text(_WORKER)
    finished = subprocess.run(
        [sys.executable, str(tmp_path / "worker.py"), str(folder), _HELPER.format(version=22), ending],
        text=True, capture_output=True, timeout=240, cwd=tmp_path,
        env={**os.environ, "HOME": str(home), "OPENPROGRAM_PROFILE": "",
             "PYTHONPATH": str(Path(__file__).resolve().parents[3])},
    )
    assert finished.returncode == 0, finished.stdout + finished.stderr
    return json.loads((folder / "report").read_text())


@pytest.fixture(scope="module")
def report(tmp_path_factory) -> dict:
    return _worker(tmp_path_factory.mktemp("worker"), "killed")


def test_there_is_no_process_before_the_first_call_of_a_worker(report):
    assert report["without permission"] == [0, True]    # any other process that runs a Program
    assert report["before the first call"] == 0


def test_the_second_call_imports_nothing_before_its_program_begins(report):
    second = report["second"]
    assert second["pid"] == report["waiting after the first"] != report["first"]["pid"]
    assert [name for when, name in second["imported"] if when >= second["given"]] == []
    assert second["seconds"] < report["first"]["seconds"]


def test_a_call_finds_nothing_of_an_earlier_one(report):
    calls = [report[name] for name in ("not a Worker", "first", "second", "one", "other", "after an update")]
    assert len({row["pid"] for row in calls}) == len(calls)
    for row in calls:
        assert row["found"][:4] == [[], "", "", ""]
        assert row["found"][4] == calls[0]["found"][4]    # the threads every call has
        assert row["group"] == row["pid"]
        assert row["directory"] == calls[0]["directory"]


def test_loading_in_advance_reads_code_and_nothing_else(report):
    assert len(report["beyond code"]) > 4 and set(report["beyond code"]) == {""}


def test_only_one_process_waits_and_a_second_call_starts_its_own(report):
    assert report["children after the first"] == report["children after two"] == 1
    assert [report["one"]["pid"], report["other"]["pid"]].count(report["waiting for two"]) == 1


def test_a_stop_ends_the_program_and_what_it_started(report):
    kept, ran_in, still_there = report["stopped in"]
    assert ran_in == kept and not still_there
    assert report["stopped"]["killed"]


@pytest.mark.parametrize("change", ["environment", "setting"])
def test_a_change_since_it_was_loaded_ends_it(report, change):
    assert report[change] == {"taken": False, "alive": False}


def test_changed_code_runs_in_a_new_process(report):
    after = report["after an update"]
    assert (after["version"], after["changed"]) == (22, "yes")
    assert after["pid"] != report["update"]["waited"] and not report["update"]["alive"]


def test_it_ends_unused_and_with_the_worker(report):
    assert report["after a while"] == 0
    assert report["after the end"] == [0, False]
    assert report["prepared after the end"] is False
    end = time.monotonic() + 30
    while time.monotonic() < end:       # the Worker was killed while this one waited
        try:
            os.kill(report["left behind"], 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail("the prepared process outlived its Worker")


_ENDS_WITHOUT_STOP = """
import time
from pathlib import Path
from openprogram.runtime.conversation import prepared_process
prepared_process.allow()

def waits(*_arguments):
    Path("waiting").touch()
    time.sleep(600)

if __name__ == "__main__":
    prepared_process._child = waits
    prepared_process.prepare_next()
    while prepared_process._waiting is None or not Path("waiting").exists():
        time.sleep(0.02)
    print("prepared")
"""


def test_a_worker_that_ends_without_its_shutdown_does_not_wait_for_the_process(tmp_path):
    """The process waits for a call, and at the exit multiprocessing waits for the process."""
    script = tmp_path / "worker.py"
    script.write_text(_ENDS_WITHOUT_STOP)
    with open(tmp_path / "said", "w+", encoding="utf-8") as said:
        worker = subprocess.Popen([sys.executable, str(script)], stdout=said, stderr=said, cwd=tmp_path,
                                  start_new_session=True,
                                  env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[3])})
        try:
            assert worker.wait(40) == 0
        finally:
            kill_process_tree(worker.pid)   # its child waits in the same group
        said.seek(0)
        assert said.read() == "prepared\n"
