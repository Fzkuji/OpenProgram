"""A function subprocess whose Worker was killed starts no further step."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

from tests.support.waiting import wait_until

_PROGRAM = r"""
import multiprocessing, os, sys, time
from pathlib import Path

from openprogram.host._platform.processes import parent_ended
from openprogram.runtime.agent import core  # registers the Agent base
from openprogram.runtime.agent.durable_steps import (
    FunctionSuspended, invoke, step, subprocess_function_execution,
)
from openprogram.runtime.execution.function_steps import place_of


def first(folder):
    Path(folder, "started").touch()
    until = time.monotonic() + 60
    while not Path(folder, "go").exists() and time.monotonic() < until:
        time.sleep(0.02)
    return "first"


def second(folder):
    Path(folder, "second").touch()
    return "second"


def both(folder):
    step("first", first, folder)
    return step("second", second, folder)


def call(folder):
    parent = os.getppid()
    seen = [parent_ended(parent)]
    try:
        with subprocess_function_execution(
            place_of(folder, "talk", "run"), attempt_id="attempt", generation=0,
            call_key="call", policy="keep_original",
        ):
            ended = invoke(both, "both", (folder,), {})
    except FunctionSuspended as exc:
        ended = f"suspended: {exc}"
    seen.append(parent_ended(parent))
    part = Path(folder, "part")
    part.write_text(f"{seen} {ended}")
    part.rename(Path(folder, "ended"))


if __name__ == "__main__":
    process = multiprocessing.get_context("spawn").Process(target=call, args=(sys.argv[1],))
    process.start()
    while not Path(sys.argv[1], "started").exists():
        time.sleep(0.02)
    if sys.argv[2] == "killed":
        os._exit(1)
    Path(sys.argv[1], "go").touch()
    process.join()
"""


def _run(tmp_path: Path, how: str) -> str:
    program = tmp_path / "program.py"
    program.write_text(_PROGRAM, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[3])}
    # Not captured: the subprocess left behind would keep the pipes open.
    subprocess.run([sys.executable, str(program), str(tmp_path), how], env=env, timeout=60,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (tmp_path / "go").touch()
    assert wait_until(lambda: (tmp_path / "ended").exists(), timeout=30)
    return (tmp_path / "ended").read_text()


def test_it_stops_at_the_step_it_was_in(tmp_path):
    assert _run(tmp_path, "killed") == "[False, True] suspended: the process that owned this function has exited"
    assert not (tmp_path / "second").exists()


def test_it_goes_on_while_the_worker_lives(tmp_path):
    assert _run(tmp_path, "alive") == "[False, False] second"
