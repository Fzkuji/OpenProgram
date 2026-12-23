"""What a Worker does while nobody uses it, in counts.

The whole Worker runs in a process of its own with a new home, started as the
product starts it. Ten seconds in a row are counted, the first in which it
rests: each limit is far below what one loop that looks every second would add.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

from openprogram.operations.self_update.trial import sandbox

SECONDS = 10

#: The most in ten seconds.
LIMITS = {
    # The heartbeat that measures the loop beats four times a second.
    "loop turns": 110,
    # That heartbeat's thread, and the loops that look again every minute.
    "wakes": 60,
    "statements": 5,
    "processes": 0,
    "sent": 0,
}


@pytest.mark.skipif(sys.platform == "win32", reason="the limits are measured where a wait is not cut into seconds")
def test_a_worker_nobody_uses_rests(tmp_path):
    code = textwrap.dedent("""
        import asyncio.base_events
        import collections
        import json
        import os
        from pathlib import Path
        import sqlite3
        import sys
        import threading
        import time

        counts, where, bound = collections.Counter(), collections.Counter(), []

        def count(what, detail):
            counts[what] += 1
            where[f"{what}: {detail}"] += 1

        # The Worker starts here as for a person, so what would reach the person's programs is
        # refused: only Python processes start, and nothing leaves the computer.
        def audit(event, args):
            if event == "subprocess.Popen":
                count("processes", args[0])
                if os.path.realpath(str(args[0])) != os.path.realpath(sys.executable):
                    raise FileNotFoundError(2, "not started in this test", str(args[0]))
            elif event == "socket.bind":
                bound.append((args[0].type.name, str(args[1])))
            elif event in ("socket.connect", "socket.sendto") and isinstance(args[1], tuple):
                count("sent", args[1])
                if args[1][0] not in ("127.0.0.1", "::1"):
                    raise OSError("not reached in this test")

        sys.addaudithook(audit)

        connect = sqlite3.connect

        def counted_connect(database, *args, **kwargs):
            connection = connect(database, *args, **kwargs)
            name = os.path.basename(str(database))
            connection.set_trace_callback(lambda statement: count("statements", f"{name} {statement[:60]}"))
            return connection

        sqlite3.connect = sqlite3.dbapi2.connect = counted_connect

        wait, sleep = threading.Condition.wait, time.sleep

        def counted_wait(self, timeout=None):
            try:
                return wait(self, timeout)
            finally:
                count("wakes", threading.current_thread().name)

        def counted_sleep(seconds):
            count("wakes", threading.current_thread().name)
            sleep(seconds)

        threading.Condition.wait, time.sleep = counted_wait, counted_sleep

        turn = asyncio.base_events.BaseEventLoop._run_once

        def counted_turn(self):
            count("loop turns", threading.current_thread().name)
            turn(self)

        asyncio.base_events.BaseEventLoop._run_once = counted_turn

        from openprogram.interfaces.server.routes import docs
        from openprogram.interfaces.server.server_runtime import first_page
        from openprogram.operations.worker import runner

        limits, seconds = json.loads(sys.argv[1]), int(sys.argv[2])
        runner._stop_on_signals = lambda: None
        # It would write the documentation's site into the checkout, and end in the middle of that.
        docs._maybe_rebuild = lambda: None

        def wait_for_rest():
            # A page has loaded, so all that waits for one has begun.
            first_page.mark()
            seen = [(counts.copy(), where.copy())]
            for _ in range(7 * seconds):
                sleep(1)
                seen.append((counts.copy(), where.copy()))
                if len(seen) > seconds:
                    (then, there), (now, here) = seen[-seconds - 1], seen[-1]
                    result = {"counts": {name: now[name] - then[name] for name in limits},
                              "where": dict((here - there).most_common(25))}
                    if all(result["counts"][name] <= most for name, most in limits.items()):
                        break
            result["bound"] = bound
            result["mesh"] = [str(path) for path in Path.home().rglob("mesh_federation.db*")]
            print("IDLE " + json.dumps(result), flush=True)
            raise KeyboardInterrupt

        runner._wait_for_stop = wait_for_rest
        raise SystemExit(runner.run_foreground())
    """)
    port = sandbox.free_port()
    # A Python process the Worker starts has no such hook: what it finds first under the name of
    # macOS' keychain tool is this.
    refused = tmp_path / "refused"
    refused.mkdir()
    tool = refused / "security"
    tool.write_text(f"#!/bin/sh\necho asked >> '{refused / 'asked'}'\nexit 44\n")
    tool.chmod(0o755)
    kept = {name: value for name, value in os.environ.items()
            if name in ("PATH", "LANG", "LC_ALL", "LD_LIBRARY_PATH", "TZ", "VIRTUAL_ENV")}
    environment = {**kept, "PATH": os.pathsep.join([str(refused), kept.get("PATH", os.defpath)]), "HOME": str(tmp_path),
                   "OPENPROGRAM_NO_WEB": "1", "OPENPROGRAM_WEB_PORT": str(port),
                   "PYTHONPATH": str(Path(__file__).resolve().parents[3])}
    done = subprocess.run([sys.executable, "-c", code, json.dumps(LIMITS), str(SECONDS)], env=environment,
                          cwd=tmp_path, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                          timeout=115)
    output = done.stdout + done.stderr
    [line] = [line for line in output.splitlines() if line.startswith("IDLE ")] or [""]
    assert line, output[-3000:]
    result = json.loads(line.removeprefix("IDLE "))
    print(result)
    over = {name: most for name, most in LIMITS.items() if result["counts"][name] > most}
    assert not over, result
    assert result["mesh"] == [], "no computer is paired"
    assert not (refused / "asked").exists(), "the person's keychain is asked for nothing"
    # A look whether the port is free, and the listener.
    assert {tuple(each) for each in result["bound"]} == {("SOCK_STREAM", str(("127.0.0.1", port)))}
