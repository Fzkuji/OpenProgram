"""What the update drill measures and breaks is the update, not the drill's own doing."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture(scope="module")
def drill():
    spec = importlib.util.spec_from_file_location("update_drill", ROOT / "scripts/testing/update_drill.py")
    module = sys.modules["update_drill"] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop("update_drill", None)


def test_the_worker_alone_silent_counts_whole(drill):
    assert drill.own_silence([(0, 0.1), (1, 7)], []) == (6, 7)


def test_the_time_the_computer_was_silent_too_does_not_count(drill):
    # Six seconds without an answer; an idle server gave none for four of them.
    assert drill.own_silence([(10, 16)], [(9, 12), (13, 15), (40, 50)]) == (2, 16)


def test_a_restart_on_a_slow_computer_is_still_found(drill):
    assert drill.own_silence([(0, 5), (20, 40)], [(0, 5)]) == (20, 40)


@pytest.fixture
def cut_short(drill, tmp_path):
    """A drill without an installation: its processes are the ones named after its home."""
    found = object.__new__(drill.Drill)
    found.root, found.home, found.state = tmp_path, tmp_path / "live", tmp_path / "live/state"
    found.state.mkdir(parents=True)
    found.environment = {}
    program = found.home / "program.py"
    program.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    return found, [sys.executable, str(program)]


@pytest.mark.skipif(sys.platform == "win32", reason="the drill runs on macOS and Linux")
def test_what_starts_after_the_power_cut_is_left_alone(cut_short):
    found, command = cut_short
    found._json(command, {}, lambda _process: found.stop_everything())
    worker = subprocess.Popen(command)
    try:
        time.sleep(1.5)
        assert worker.poll() is None
    finally:
        worker.kill()
        worker.wait()


def test_an_update_that_was_not_cut_short_fails_the_drill(drill, cut_short):
    found, _command = cut_short
    found.layout = type("Layout", (), {"root": found.home, "versions": found.home})
    with pytest.raises(drill.DrillFailed, match="never got to building"):
        found._json([sys.executable, "-c", "pass"], {}, lambda process: drill._wait_for(found, process, "building"))
