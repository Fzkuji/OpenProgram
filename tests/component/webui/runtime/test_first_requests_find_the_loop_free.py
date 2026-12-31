"""What the first requests after a start need is loaded in threads, not on the event loop."""
from __future__ import annotations

import asyncio
import json
import threading
import time
import types

import pytest

from openprogram.interfaces.server import owner_auth
from openprogram.interfaces.server.server_runtime import first_page, waiting
from openprogram.interfaces.server.websocket_actions.session import listing


@pytest.fixture(autouse=True)
def fresh_first_page():
    first_page.reset()
    yield
    first_page.reset()


def _office_requests(hosts):
    """Send one request per host; the hosts the Office service served and the threads that looked it up."""
    looked_up, served = [], []

    class Office:
        def is_office_host(self, scope, port):
            return True

        async def serve_asset(self, scope, receive, send, port, ancestors):
            served.append(dict(scope["headers"])[b"host"].decode())

    def office():
        looked_up.append(threading.current_thread())
        return Office()

    async def app(scope, receive, send):
        pass

    async def scenario():
        middleware = owner_auth.OwnerAuthMiddleware(
            app, types.SimpleNamespace(port=18100, effective_origins=frozenset()), office=office)
        for host in hosts:
            scope = {"type": "http", "method": "GET", "path": "/healthz", "query_string": b"",
                     "headers": [(b"host", host.encode())], "client": ("127.0.0.1", 1), "state": {}}

            async def send(_message):
                pass

            try:
                await middleware(scope, None, send)
            except Exception:  # noqa: BLE001 - what authentication does next is not of interest here
                pass

    asyncio.run(scenario())
    return looked_up, served


def test_an_ordinary_request_does_not_look_the_office_service_up():
    """The lookup imports every Program when nothing has yet."""
    looked_up, served = _office_requests(["127.0.0.1:18100", "localhost:18100"])
    assert looked_up == [] and served == []


def test_an_office_host_is_served_and_looked_up_off_the_loop():
    looked_up, served = _office_requests(["host-a1.office.localhost:18100"])
    assert served == ["host-a1.office.localhost:18100"]
    assert threading.main_thread() not in looked_up and len(looked_up) == 1


def test_the_conversation_list_reads_the_open_questions_off_the_loop(monkeypatch):
    """The Job runner holds the lock of the run tables while it reads them in at a start."""
    readers = []

    def read():
        readers.append(threading.current_thread())
        time.sleep(0.2)
        return frozenset()

    monkeypatch.setattr(waiting, "_waiting", None)
    monkeypatch.setattr(waiting, "_read", read)
    monkeypatch.setattr(listing, "_all_db_rows", lambda: [
        {"id": "local_1", "title": "one", "agent_id": "main", "updated_at": 1.0, "created_at": 1.0}])
    monkeypatch.setattr(listing, "_row_visible", lambda _row: True)
    sent = []

    class WS:
        async def send_text(self, text):
            sent.append(json.loads(text))

    async def scenario():
        beats = 0
        task = asyncio.create_task(listing.handle_list_sessions(WS(), {"local_only": True}))
        while not task.done():
            await asyncio.sleep(0.02)
            beats += 1
        await task
        return beats

    beats = asyncio.run(scenario())
    assert readers and threading.main_thread() not in readers
    assert beats >= 4, "the loop went on while the questions were read"
    assert [row["id"] for row in sent[0]["data"]] == ["local_1"]


def test_the_release_number_is_looked_up_once_and_in_a_thread(monkeypatch):
    """Every folder of sys.path is listed for it: 15 ms on the event loop at the first /healthz."""
    from openprogram.host._platform import served_version
    from openprogram.interfaces.server.routes.settings import system

    readers = []
    monkeypatch.setattr(served_version, "release", lambda: readers.append(threading.current_thread()) or "1.2.3")
    monkeypatch.setattr(system, "_release", None)
    serving = ["one"]
    monkeypatch.setattr(system, "_runtime_version", lambda: serving[0])

    async def scenario():
        assert [await system._product_version() for _ in range(3)] == ["1.2.3"] * 3
        serving[0] = "two"  # a version taken over while running
        await system._product_version()

    asyncio.run(scenario())
    assert len(readers) == 2 and threading.main_thread() not in readers


def test_the_first_healthz_loads_no_http_client():
    """It is the first thing the App asks, and it is answered on the event loop."""
    import subprocess
    import sys

    probe = """
import asyncio, sys
from openprogram.interfaces.server.routes.settings import system
before = "httpx" in sys.modules
asyncio.run(system._product_version())
print(before, "httpx" in sys.modules)
"""
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=60)
    assert done.stdout.split() == ["False", "False"], done.stderr
