"""What a Worker asks of the operating system's file events when it starts."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import textwrap

from openprogram.operations.self_update.trial import sandbox


def test_the_registrations_of_a_start_become_one_stream(tmp_path):
    code = textwrap.dedent("""
        import time

        from openprogram.host._platform import file_events
        from openprogram.operations.worker import runner

        runner._stop_on_signals = lambda: None

        def stop_once_no_more_is_registered():
            hub, registered, since = file_events._hub, -1, 0.0
            while registered != len(file_events._watched) or time.monotonic() < since + 3:
                if registered != len(file_events._watched):
                    registered, since = len(file_events._watched), time.monotonic()
                time.sleep(0.1)
            trees = sum(entry.recursive for entry in file_events._watched)
            print("registered", registered, "trees", trees, "made", hub.source.made, flush=True)
            raise KeyboardInterrupt

        runner._wait_for_stop = stop_once_no_more_is_registered
        raise SystemExit(runner.run_foreground())
    """)
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    environment = {
        **os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "TMPDIR": str(temporary),
        "OPENPROGRAM_TRIAL": "1", "OPENPROGRAM_NO_WEB": "1", "OPENPROGRAM_WEB_PORT": str(sandbox.free_port()),
        "PYTHONPATH": str(Path(__file__).resolve().parents[3]),
    }
    done = subprocess.run([sys.executable, "-c", code], env=environment, cwd=tmp_path, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, errors="replace", timeout=110)
    output = done.stdout + done.stderr
    counted = re.search(r"registered (\d+) trees (\d+) made (\d+)", output)
    assert counted, output[-3000:]
    registered, trees, made = map(int, counted.groups())
    assert registered >= 10
    # On a slow machine a folder outside the state folder may come after the first request.
    requests = 3
    assert made <= (requests if sys.platform == "darwin" else requests + trees), output[-3000:]
    assert not list(temporary.glob("openprogram-file-events-*")), "the hub's own files are gone with it"
