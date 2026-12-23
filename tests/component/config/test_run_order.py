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


def test_what_may_fail_soonest_runs_first(tmp_path: Path) -> None:
    files = _files(tmp_path, "abcde")
    order = tmp_path / "order.json"
    order.write_text(json.dumps({"soon": ["test_e.py"], "first": ["test_c.py", "test_d.py"],
                                 "seconds": {"test_b.py": 90, "test_a.py": 4, "test_d.py": 3, "test_c.py": 2}}))
    command, environment = _command(tmp_path, 1, "--slow-only-in=", f"--run-order={order}", *files)
    done = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    assert [line.split()[1] for line in (tmp_path / "ran").read_text().splitlines()] == ["e", "c", "d", "a", "b"]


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


def test_each_file_is_reported_when_it_ends_and_each_failure_with_what_ran_before_it(tmp_path: Path) -> None:
    (tmp_path / "test_broken.py").write_text(BROKEN)
    (tmp_path / "test_not_loaded.py").write_text("import nowhere\n")
    (tmp_path / "test_ends.py").write_text(
        "import os, pytest, signal\n\n\ndef test_ends_its_process():\n    os.kill(os.getpid(), signal.SIGKILL)\n\n\n"
        "def test_skipped():\n    pytest.skip()\n")
    command, environment = _command(tmp_path, 1, "--continue-on-collection-errors", "test_broken.py", "test_ends.py", "test_not_loaded.py")
    done = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=60)
    assert done.returncode == 1, done.stdout + done.stderr
    lines = read_progress(tmp_path / "progress")

    failing = {line["failing"]: line["before"] for line in lines if "failing" in line}
    assert failing["test_broken.py::test_third"] == ["test_broken.py::test_first", "test_broken.py::test_second"]
    assert set(failing) == {"test_broken.py::test_third", "test_ends.py::test_ends_its_process", "test_not_loaded.py"}
    ended = {line["file"]: (line["failed"], line["skipped"]) for line in lines if "file" in line}
    assert ended == {"test_broken.py": (1, 0), "test_ends.py": (1, 1)}
    assert "failing now: test_broken.py::test_third" in done.stdout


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
