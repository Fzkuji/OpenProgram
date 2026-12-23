"""What the first requests after a start need is loaded in threads, not on the event loop."""
from __future__ import annotations

import asyncio
import gc
import json
import threading
import time
import types

import pytest

from openprogram.interfaces.server import owner_auth, server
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


def test_a_refused_tcp_setting_does_not_keep_udp_from_starting(monkeypatch):
    from openprogram.operations.mesh import lan_discovery, p2p_tcp, p2p_udp, transport

    started = []

    class Part:
        def __init__(self, name):
            self.name = name

        async def start(self, *_args):
            started.append(self.name)

        def sync_peer_endpoints_from_crdt(self):
            pass

    relay = types.SimpleNamespace(
        start=lambda _loop: None, get_p2p_transport=lambda: None, get_p2p_tcp_transport=lambda: None,
        attach_p2p_transport=lambda _t: None, attach_p2p_tcp_transport=lambda _t: None)

    def refuse(_relay):
        raise ValueError("invalid front_sni")

    monkeypatch.delenv("OPENPROGRAM_DISABLE_P2P_AUTOSTART", raising=False)
    monkeypatch.setattr(transport.MeshTransport, "_load", lambda _self: (object(), relay))
    monkeypatch.setattr(p2p_udp, "P2PUDPTransport", lambda _relay: Part("udp"))
    monkeypatch.setattr(p2p_tcp, "build_p2p_tcp_transport", refuse)
    monkeypatch.setattr(lan_discovery, "get_mesh_lan_discovery", lambda: Part("discovery"))
    first_page.mark()
    asyncio.run(_open_the_mesh(monkeypatch))
    assert started == ["udp", "discovery"]


async def _open_the_mesh(monkeypatch, while_waiting=None):
    """Run the server's mesh task, with a computer paired, until its connections are open."""
    from openprogram.operations.mesh import transport, use

    monkeypatch.setattr(use, "need", lambda: use.Need(True))
    app = server.create_app()  # noqa: F841 - keeps the nested function alive
    start = [item for item in gc.get_objects() if isinstance(item, types.FunctionType)
             and item.__qualname__ == "create_app.<locals>._run_mesh_transport"][-1]
    task = asyncio.create_task(start())
    try:
        if while_waiting is not None:
            await while_waiting()
        async with asyncio.timeout(10):
            while transport.current() is None or not transport.current().running:
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        transport.install(None)


def test_the_mesh_waits_for_the_first_page_and_loads_in_threads(monkeypatch):
    from openprogram.operations.mesh import lan_discovery, p2p_tcp, p2p_udp, transport

    steps: list[tuple[str, bool]] = []

    def note(name, result=None):
        steps.append((name, threading.current_thread() is threading.main_thread()))
        return result

    class Transport:
        def __init__(self, name):
            self.name = name

        async def start(self):
            note(f"{self.name}.start")

        def sync_peer_endpoints_from_crdt(self):
            note(f"{self.name}.sync")

    class Relay:
        def start(self, _loop):
            note("relay.start")

        def get_p2p_transport(self):
            return None

        get_p2p_tcp_transport = get_p2p_transport

        def attach_p2p_transport(self, _transport):
            pass

        attach_p2p_tcp_transport = attach_p2p_transport

    class Discovery:
        async def start(self, _coord):
            note("discovery.start")

    monkeypatch.delenv("OPENPROGRAM_DISABLE_P2P_AUTOSTART", raising=False)
    monkeypatch.setattr(transport.MeshTransport, "_load", lambda _self: note("load", (object(), Relay())))
    monkeypatch.setattr(p2p_udp, "P2PUDPTransport", lambda _relay: note("udp", Transport("udp")))
    monkeypatch.setattr(p2p_tcp, "build_p2p_tcp_transport", lambda _relay: note("tcp", Transport("tcp")))
    monkeypatch.setattr(lan_discovery, "get_mesh_lan_discovery", Discovery)

    async def the_page_is_served():
        await asyncio.sleep(0.3)
        assert steps == [], "nothing of the mesh is loaded while the first page is expected"
        first_page.mark()

    asyncio.run(_open_the_mesh(monkeypatch, the_page_is_served))
    names = [name for name, _ in steps]
    assert names.index("load") < names.index("relay.start") < names.index("udp.start")
    assert names.index("udp.start") < names.index("tcp.start") < names.index("discovery.start")
    on_loop = {name for name, on_main in steps if on_main}
    assert on_loop == {"relay.start", "udp.start", "tcp.start", "discovery.start"}


def test_a_worker_nobody_opens_starts_the_mesh_too(monkeypatch):
    from openprogram.operations.mesh import transport

    monkeypatch.setenv("OPENPROGRAM_DISABLE_P2P_AUTOSTART", "1")
    monkeypatch.setattr(first_page, "UNOPENED_SECONDS", 0.05)
    started = []
    monkeypatch.setattr(transport.MeshTransport, "_load",
                        lambda _self: (object(), types.SimpleNamespace(start=started.append)))
    asyncio.run(_open_the_mesh(monkeypatch))
    assert len(started) == 1


def test_the_conversation_list_reads_the_open_questions_off_the_loop(monkeypatch):
    """The Job runner holds the lock of the run tables while it reads them in at a start."""
    readers = []

    def read():
        readers.append(threading.current_thread())
        time.sleep(0.2)
        return frozenset()

    monkeypatch.setattr(waiting, "_waiting", None)
    monkeypatch.setattr(waiting, "_read", read)
    monkeypatch.setattr(listing, "_follow_registry", lambda: None)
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


def test_a_page_and_its_files_do_not_wait_for_the_gateways_agents(monkeypatch):
    """An agent's path at the server's root is looked up in all 95 agent modules; a page's own paths are none of them."""
    from openprogram.models.gateway import attribution

    asked = []
    monkeypatch.setattr(attribution, "root_paths", lambda: asked.append(True) or {})
    reached = []

    async def app(scope, receive, send):
        reached.append(scope["path"])

    state = owner_auth.OwnerAuthState.from_raw_token(
        bytes(range(32)), owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1", port=18100, allowed_origins=())
    middleware = owner_auth.OwnerAuthMiddleware(app, state)

    def request(path):
        async def send(_message):
            pass

        asyncio.run(middleware(
            {"type": "http", "method": "GET", "path": path, "query_string": b"", "scheme": "http",
             "headers": [(b"host", b"127.0.0.1:18100")], "client": ("127.0.0.1", 1), "state": {}}, None, send))

    own = ["/healthz", "/readyz", "/chat", "/s/abc", "/_next/static/chunks/app.js", "/favicon.ico", "/docs/index.html"]
    for path in own:
        request(path)
    assert reached == own and asked == []
    request("/muse-code/models")
    assert asked


def test_no_agent_asks_for_a_path_of_the_app():
    from openprogram.models.gateway.attribution import root_paths

    for path in root_paths():
        assert path not in owner_auth._PROBES
        assert not owner_auth._public_shell({"type": "http", "method": "GET", "path": path}), path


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
