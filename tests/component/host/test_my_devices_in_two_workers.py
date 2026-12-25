"""Two Workers on one state folder agree on the list of my devices."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from openprogram.host.my_devices import store


def test_a_number_is_good_once_in_all_workers(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    until = time.time() + 600
    assert store.spend("nonce", until)
    done = subprocess.run(
        [sys.executable, "-c", "from openprogram.host.my_devices import store; "
         f"print(store.spend('nonce', {until}), store.spend('third', {until}))"],
        env=dict(os.environ), cwd=Path(__file__).resolve().parents[3], capture_output=True, text=True, timeout=120, check=False)
    assert done.stdout.split() == ["False", "True"], done.stderr
    assert not store.spend("third", until)
