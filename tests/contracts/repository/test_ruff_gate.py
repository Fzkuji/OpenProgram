"""The ruff gate of docs/reference/design/repository/error-handling.html runs on every change.

CI runs it too, but CI starts only by hand before a release; routine work runs
scripts/testing/affected_tests.py, which always runs the contract tests. Without
this test a swallowed exception or a stray print reaches dev unseen.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[3]


def test_ruff_gate_passes() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--no-cache", "--output-format", "concise",
         "openprogram", "tests", "scripts"],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 0, (
        "ruff check openprogram tests scripts found violations "
        "(docs/reference/design/repository/error-handling.html says how to fix each):\n"
        + done.stdout + done.stderr
    )
