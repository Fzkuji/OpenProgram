"""Programs of a chat in their real processes: what stops them, what refuses them, and what a crash leaves."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "tests/support/programs_in_a_chat.py"

# Each case starts a Python process for the chat and one for every Program.
pytestmark = pytest.mark.slow

by_the_model = pytest.mark.parametrize("way", ["direct", "program"])


def _run(tmp_path: Path, case: str, way: str) -> subprocess.CompletedProcess:
    home = tmp_path / "home"
    folder = tmp_path / "folder"
    home.mkdir(exist_ok=True)
    folder.mkdir(exist_ok=True)
    env = {key: value for key, value in os.environ.items()
           if key not in {"OPENPROGRAM_PROFILE", "OPENPROGRAM_DATA_DIR"}}
    env |= {"HOME": str(home), "USERPROFILE": str(home), "CODEX_HOME": str(home / ".codex"),
            "OPENPROGRAM_CONFIG_DIR": str(home / ".openprogram"),
            "PROGRAMS_IN_A_CHAT": str(folder), "PYTHONPATH": str(ROOT)}
    return subprocess.run([sys.executable, str(SCRIPT), case, way], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=110)


def _happened(tmp_path: Path, case: str, way: str) -> dict:
    done = _run(tmp_path, case, way)
    assert done.returncode == 0, done.stdout + done.stderr[-4000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def _read_in_the_next_turn(result: dict) -> str:
    """The text the next turn's request holds for the one call the model made."""
    [[call_id, *_call]] = result["next turn"]["calls"]
    assert list(result["next turn"]["read"]) == [call_id]
    return result["next turn"]["read"][call_id]


@pytest.mark.parametrize("way", ["direct", "program", "code", "form"])
def test_a_stop_ends_every_program_of_the_turn(tmp_path, way):
    """Also Programs that look at no signal, and all of the ones code runs side by side."""
    result = _happened(tmp_path, "stop_deaf", way)

    assert result["still working"] == 0
    assert result["execution"] == "cancelled"
    assert set(result["records"].values()) == {"cancelled"}
    assert len(result["records"]) == (3 if way == "code" else 1)
    if way != "form":
        assert "Stopped by the user" in _read_in_the_next_turn(result)


@pytest.mark.parametrize("way", ["direct", "program", "code", "form"])
def test_a_program_hears_the_stop_before_its_process_ends(tmp_path, way):
    result = _happened(tmp_path, "stop_listening", way)

    assert result["still working"] == 0
    assert result["heard"] == (["a", "b", "c"] if way == "code" else ["a"])


@by_the_model
@pytest.mark.parametrize("case, ran, reason", [
    ("plain", True, "wrote started"),
    ("allowed", True, "wrote started"),
    ("declined", False, "you declined it"),
    ("deny", False, "your deny rule"),
    ("plan", False, "Plan mode"),
])
def test_a_program_the_model_calls_runs_only_when_the_owner_lets_it(tmp_path, case, ran, reason, way):
    result = _happened(tmp_path, case, way)

    assert result["ran"] is ran
    assert result["asked"] is (case in {"allowed", "declined"})
    assert result["execution"] == "completed"
    [read] = result["read"]
    assert reason in read
    assert _read_in_the_next_turn(result) == read


@by_the_model
def test_a_program_cut_off_by_a_crash_is_not_silently_run_again(tmp_path, way):
    assert _run(tmp_path, "crash_deaf", way).returncode != 0
    result = _happened(tmp_path, "crash_deaf", way)

    assert result["did"] == ["started"]
    assert result["execution"] == "completed"
    assert "was interrupted" in result["read"][0]
    assert _read_in_the_next_turn(result) == result["read"][0]
    assert result["records"] == {"a": "interrupted"}


@by_the_model
def test_a_program_with_steps_goes_on_after_a_crash(tmp_path, way):
    assert _run(tmp_path, "crash_stepped", way).returncode != 0
    result = _happened(tmp_path, "crash_stepped", way)

    assert result["did"] == ["first", "second"]
    assert result["read"] == ["both steps are done"] == [_read_in_the_next_turn(result)]
    assert result["left"] == {"a": "interrupted"}
    assert result["records"] == {"a": "completed"}


@by_the_model
def test_a_program_with_steps_goes_on_after_a_pause(tmp_path, way):
    result = _happened(tmp_path, "pause_stepped", way)

    assert result["between"] == "paused"
    assert result["did"] == ["first", "second"]
    assert result["read"] == ["both steps are done"] == [_read_in_the_next_turn(result)]
    assert result["at work"] == {"a": "running"}
    assert result["records"] == {"a": "completed"}


def test_a_pause_waits_for_the_end_of_the_code_that_runs_a_program_with_steps(tmp_path):
    """Code cannot go on in its middle, so the Program it runs does not stop between its steps."""
    result = _happened(tmp_path, "pause_stepped", "code")

    assert result["between"] == "paused"
    assert result["did"] == ["first", "second"]
    assert "both steps are done" in result["read"][0]
    assert _read_in_the_next_turn(result) == result["read"][0]
    assert result["records"] == {"a": "completed"}
