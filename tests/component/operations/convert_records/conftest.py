from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from openprogram.state.store.record import close_all
from tests.support.old_conversations import unpack

ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
def state(tmp_path: Path) -> Iterator[Path]:
    """A state directory with the kept conversations of the old form."""
    yield unpack(tmp_path / "state")
    close_all()


@pytest.fixture(scope="module")
def killed_at() -> Iterator[Callable[[Path, int], bool]]:
    """Converts in a process of its own that is killed at its ``at``-th change; whether it came that far."""
    worker = [sys.executable, "-m", "tests.support.convert_worker"]
    if not hasattr(os, "fork"):
        yield lambda state, at: subprocess.run([*worker, str(state), str(at)], cwd=ROOT, capture_output=True, timeout=60).returncode != 0
        return
    with subprocess.Popen([*worker, "--serve"], cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as serving:
        def killed(state: Path, at: int) -> bool:
            assert serving.stdin is not None and serving.stdout is not None
            print(json.dumps([str(state), at]), file=serving.stdin, flush=True)
            ended = json.loads(serving.stdout.readline())["exit"]
            assert ended in (0, -signal.SIGKILL), "the conversion failed by itself"
            return ended != 0
        yield killed
