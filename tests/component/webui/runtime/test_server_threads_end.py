"""What a server starts for itself ends with it.

A server is started again in one process by an update's trial and by every
test that opens one. The keeper of outside agents and the two watchers of
sample requests never ended, and the function list was read 20 s after a
start even when the server had stopped: a test process held one of each for
every server it had started, each reading the state folder of whichever test
ran by then, and a test failed because of a server stopped long before it.
"""
from __future__ import annotations

import collections
import threading
import time

from fastapi.testclient import TestClient

from openprogram.interfaces.server.server import create_app

#: One of each may stay: the process has one whatever number of servers it starts.
SHARED = {"skills-watcher", "codex-app-watch", "claude-warmup", "openprogram-transcript-publisher",
          "utility-host-bulk", "models-dev-refresh", "openprogram-tokenizer-load",
          "record-upkeep"}  # closes the databases nobody used for a while, then ends
SERVERS = 2


def _named() -> collections.Counter[str]:
    return collections.Counter(thread.name for thread in threading.enumerate())


def _serve_once() -> set[str]:
    with TestClient(create_app(), base_url="http://127.0.0.1:18100") as client:
        assert client.get("/healthz").status_code == 200
        deadline = time.monotonic() + 30
        while not _named()["gateway-agents-keep"] and time.monotonic() < deadline:
            time.sleep(0.01)
        return set(_named())


def test_a_server_that_stopped_leaves_no_thread_behind() -> None:
    before = _named()
    started: set[str] = set()
    for _ in range(SERVERS):
        started |= _serve_once()
    assert {"gateway-agents-keep", "openprogram-thread-sample"} <= started, "the threads this is about were not started"

    def left() -> dict[str, int]:
        return {name: count for name, count in (_named() - before).items()
                if count > (1 if name in SHARED else 0) and not name.startswith(("ThreadPoolExecutor", "asyncio_", "AnyIO"))}

    deadline = time.monotonic() + 30
    while left() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert left() == {}
