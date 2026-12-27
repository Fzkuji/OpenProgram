"""One pytest for all selected tests: which slow ones run, what runs first, and what is known of a run at any time."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from scripts.testing.affected_tests import read_progress
from scripts.testing.run_order import shares

ROOT = Path(__file__).resolve().parents[3]

NOTED = """
import os, pathlib, time
import pytest


def note(name):
    with open(pathlib.Path(__file__).with_name("ran"), "a") as ran:
        ran.write(f"{os.environ.get('PYTEST_XDIST_WORKER', '-')} {name}\\n")


@pytest.mark.slow
def test_slow():
    note("FILE slow")


def test_fast():
    note("FILE fast")
"""


def _command(folder: Path, processes: int, *arguments: str) -> tuple[list[str], dict[str, str]]:
    environment = {name: value for name, value in os.environ.items()
                   if not name.startswith(("PYTEST_", "OPENPROGRAM_TEST_"))}
    environment.update(PYTHONPATH=str(ROOT), OPENPROGRAM_TEST_RECORD=str(folder / "progress"))
    (folder / "pytest.ini").write_text("[pytest]\nmarkers = slow: takes long\n")
    return [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "scripts.testing.run_order",
            "-p", "scripts.testing.record", "-n", str(processes), "--dist", "worksteal", *arguments], environment


def _collection(folder: Path, on_demand: bool) -> None:
    if on_demand:
        (folder / "conftest.py").write_text("from tests.support.files_on_demand import pytest_configure\n")


def _files(folder: Path, names: str) -> list[str]:
    for name in names:
        (folder / f"test_{name}.py").write_text(NOTED.replace("FILE", name))
    return [f"test_{name}.py" for name in names]


def test_slow_tests_run_only_in_the_files_named_for_it(tmp_path: Path) -> None:
    files = _files(tmp_path, "abc")
    command, environment = _command(tmp_path, 2, "--slow-only-in=test_b.py", *files)
    done = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    ran = sorted(line.partition(" ")[2] for line in (tmp_path / "ran").read_text().splitlines())
    assert ran == ["a fast", "b fast", "b slow", "c fast"]


@pytest.mark.parametrize("on_demand", [False, True])
def test_what_may_fail_soonest_runs_first(tmp_path: Path, on_demand: bool) -> None:
    _collection(tmp_path, on_demand)
    files = _files(tmp_path, "abcde")
    order = tmp_path / "order.json"
    order.write_text(json.dumps({"soon": ["test_e.py"], "first": ["test_c.py", "test_d.py"],
                                 "seconds": {"test_b.py": 90, "test_a.py": 4, "test_d.py": 3, "test_c.py": 2}}))
    command, environment = _command(tmp_path, 1, "--slow-only-in=", f"--run-order={order}", *files)
    done = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    assert [line.split()[1] for line in (tmp_path / "ran").read_text().splitlines()] == ["e", "c", "d", "a", "b"]


def test_on_demand_workers_import_only_the_files_they_run_and_report_each_one(tmp_path: Path):
    _collection(tmp_path, True)
    files = _files(tmp_path, "abcdefgh")
    for name in files:
        path = tmp_path / name
        path.write_text(path.read_text() + f'\nnote("{name} import")\n')
    order = tmp_path / "order.json"
    order.write_text(json.dumps({"soon": ["test_h.py", "test_g.py"], "first": ["test_e.py", "test_f.py"],
                                 "seconds": {"test_a.py": 20, "test_h.py": 4, "test_g.py": 3}}))
    command, environment = _command(tmp_path, 2, "--slow-only-in=test_b.py", f"--run-order={order}", *files)
    done = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    ran = [line.split() for line in (tmp_path / "ran").read_text().splitlines()]
    imports = [(worker, name) for worker, name, what in ran if what == "import"]
    assert sorted(name for worker, name in imports) == sorted(files)
    assert all((worker, f"test_{name}.py") in imports for worker, name, what in ran if what != "import")
    assert imports[0][1] in {"test_g.py", "test_h.py"}
    counts = [(line["file"], line["started"]) for line in read_progress(tmp_path / "progress")]
    assert sorted(counts) == [(name, 2 if name == "test_b.py" else 1) for name in files]


def test_every_process_gets_about_the_same_time() -> None:
    seconds = {"tests/z.py": 300.0, "tests/y.py": 100.0, **{f"tests/{number:03}.py": 5.0 for number in range(100)}}
    given = shares(dict.fromkeys(seconds, 1), 3, {"seconds": seconds})
    assert sorted(file for one in given for file in one) == sorted(seconds), "every file once"
    assert given[0] == ["tests/z.py"] and "tests/y.py" in given[1]
    assert max(sum(seconds[file] for file in one) for one in given) == 300, "no more than the longest file"
    assert all(one == sorted(one) for one in given), "in alphabetical order"
    unknown = shares(dict.fromkeys("abcd", 1), 2, {})
    assert sorted(map(len, unknown)) == [2, 2]


BROKEN = """
import os, pathlib, time


def test_first():
    pass


def test_second():
    pass


def test_third():
    assert False


def test_last():
    pass
"""


@pytest.mark.parametrize("on_demand", [False, True])
def test_each_file_is_reported_when_it_ends_and_each_failure_with_what_ran_before_it(tmp_path: Path, on_demand: bool) -> None:
    _collection(tmp_path, on_demand)
    order = tmp_path / "order.json"
    order.write_text("{}")
    (tmp_path / "test_broken.py").write_text(BROKEN)
    (tmp_path / "test_not_loaded.py").write_text("import nowhere\n")
    (tmp_path / "test_ends.py").write_text(
        "import os, pytest, signal\n\n\ndef test_ends_its_process():\n    os.kill(os.getpid(), signal.SIGKILL)\n\n\n"
        "def test_skipped():\n    pytest.skip()\n")
    command, environment = _command(tmp_path, 1, "--continue-on-collection-errors", f"--run-order={order}", "test_broken.py", "test_ends.py", "test_not_loaded.py")
    done = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=60)
    assert done.returncode == 1, done.stdout + done.stderr
    lines = read_progress(tmp_path / "progress")

    failing = {line["failing"]: line["before"] for line in lines if "failing" in line}
    assert failing["test_broken.py::test_third"] == ["test_broken.py::test_first", "test_broken.py::test_second"]
    assert set(failing) == {"test_broken.py::test_third", "test_ends.py::test_ends_its_process", "test_not_loaded.py"}
    ended = {line["file"]: (line["failed"], line["skipped"]) for line in lines if "file" in line}
    assert ended == {"test_broken.py": (1, 0), "test_ends.py": (1, 1)}
    line = next(line for line in done.stdout.splitlines() if "failing now: test_broken.py::test_third" in line)
    assert "test_broken.py:" in line and "assert False" in line


@pytest.mark.parametrize("processes", [0, 2])
def test_a_run_that_is_ended_has_reported_the_files_that_passed(tmp_path: Path, processes: int) -> None:
    (tmp_path / "test_a.py").write_text("def test_one():\n    pass\n")
    (tmp_path / "test_b.py").write_text("import time\n\n\ndef test_quick():\n    pass\n\n\ndef test_hangs():\n    time.sleep(600)\n")
    command, environment = _command(tmp_path, processes, "test_a.py", "test_b.py")
    process = subprocess.Popen(command, cwd=tmp_path, env=environment, stdout=subprocess.DEVNULL, start_new_session=True)
    try:
        while not any(line.get("file") == "test_a.py" for line in read_progress(tmp_path / "progress")):
            assert process.poll() is None
    finally:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    assert [line["file"] for line in read_progress(tmp_path / "progress")] == ["test_a.py"]


def test_a_line_that_was_cut_off_is_left_out(tmp_path: Path) -> None:
    (tmp_path / "progress").write_text('{"file": "a"}\n{"file": "b", "sec')
    assert read_progress(tmp_path / "progress") == [{"file": "a"}]
    assert read_progress(tmp_path / "nowhere") == []


FOLLOWS = """
import os, pathlib, time
import pytest

RAN, ROOM = (pathlib.Path(__file__).with_name(name) for name in ("ran", "processes"))


def give(room):
    # In one step: who reads meanwhile finds the number before or this one.
    new = ROOM.with_name(f"processes-{os.getpid()}")
    new.write_text(room)
    new.replace(ROOM)


@pytest.mark.parametrize("number", range(400))
def test_one(number):
    processes = {line.split()[0] for line in RAN.read_text().splitlines()}
    room = ROOM.read_text()
    if number == 0:
        give("3")
    elif room == "3" and len(processes) == 3:
        give("1")
    with open(RAN, "a") as ran:
        ran.write(f"{os.environ['PYTEST_XDIST_WORKER']} {number} {room}\\n")
    time.sleep(0.1 if room == "3" else 0.01)
"""


@pytest.mark.parametrize("on_demand", [False, True])
def test_the_number_of_processes_follows_the_room_there_is(tmp_path: Path, on_demand: bool) -> None:
    """One process, then three, then one again, and every test runs once."""
    _collection(tmp_path, on_demand)
    (tmp_path / "test_a.py").write_text(FOLLOWS)
    (tmp_path / "ran").touch()
    (tmp_path / "processes").write_text("1")
    order = tmp_path / "order.json"
    order.write_text(json.dumps({"processes": str(tmp_path / "processes"), "seconds": {"test_a.py": 3600}}))
    command, environment = _command(tmp_path, 1, f"--run-order={order}", "test_a.py")
    done = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=110)
    assert done.returncode == 0 and "400 passed" in done.stdout, done.stdout + done.stderr
    ran = [line.split() for line in (tmp_path / "ran").read_text().splitlines()]
    assert sorted(int(number) for _process, number, _room in ran) == list(range(400))
    assert {process for process, _number, room in ran if room == "3"} == {"gw0", "gw1", "gw2"}
    assert len({process for process, *_ in ran[-100:]}) == 1
    assert [(line["file"], line["started"]) for line in read_progress(tmp_path / "progress")] == [("test_a.py", 400)]


def test_no_process_starts_that_would_come_too_late_to_help(tmp_path: Path) -> None:
    files = _files(tmp_path, "abcde")
    (tmp_path / "processes").write_text("3")
    order = tmp_path / "order.json"
    order.write_text(json.dumps({"processes": str(tmp_path / "processes"), "seconds": dict.fromkeys(files, 0.01)}))
    command, environment = _command(tmp_path, 1, f"--run-order={order}", *files)
    done = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    assert {line.split()[0] for line in (tmp_path / "ran").read_text().splitlines()} == {"gw0"}


LONG = """
import os, pathlib, time
import pytest

with open(pathlib.Path(__file__).with_name("started"), "a") as started:
    started.write(f"{os.environ.get('PYTEST_XDIST_WORKER', '-')}\\n")


@pytest.mark.parametrize("number", range(TESTS))
def test_one(number):
    time.sleep(0.5)
"""


@pytest.mark.parametrize("tests, room", [(4, 2), (4, 6), (9, 2)])
@pytest.mark.parametrize("on_demand", [False, True])
def test_no_process_starts_that_would_get_no_test(tmp_path: Path, tests: int, room: int, on_demand: bool) -> None:
    """A process keeps the test it runs and the next one, however long they take."""
    _collection(tmp_path, on_demand)
    (tmp_path / "test_a.py").write_text(LONG.replace("TESTS", str(tests)))
    (tmp_path / "processes").write_text(str(room))
    order = tmp_path / "order.json"
    order.write_text(json.dumps({"processes": str(tmp_path / "processes"), "seconds": {"test_a.py": 3600}}))
    command, environment = _command(tmp_path, 2, f"--run-order={order}", "test_a.py")
    done = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and f"{tests} passed" in done.stdout, done.stdout + done.stderr
    assert sorted((tmp_path / "started").read_text().split()) == ["gw0", "gw1"]
