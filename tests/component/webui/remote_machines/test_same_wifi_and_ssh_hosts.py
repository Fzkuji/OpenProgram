"""Settings → Devices: Same Wi-Fi as a second listener that comes and goes at once, and the SSH hosts Add device offers."""
from __future__ import annotations

import asyncio
import os
import socket

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from openprogram.host.backend.ssh_config import config_hosts
from openprogram.interfaces.server import lan_listener


def test_ssh_hosts_come_from_the_config_and_its_includes_without_patterns(tmp_path, monkeypatch):
    home = tmp_path / "home"
    ssh = home / ".ssh"
    (ssh / "conf.d").mkdir(parents=True)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    (ssh / "config").write_text(
        "Include conf.d/*\n"
        "Host lab gpu-*\n  HostName 10.0.0.5\n"
        "Host *\n  ServerAliveInterval 30\n"
        "host=devbox\n"
        "# Host commented\n"
        "Host !nope lab\n",
        encoding="utf-8",
    )
    (ssh / "conf.d" / "work").write_text("Host office\n  User me\n", encoding="utf-8")
    assert config_hosts() == ["lab", "devbox", "office"]


def test_no_ssh_config_means_no_hosts(tmp_path, monkeypatch):
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    assert config_hosts() == []


class _Auth:
    def __init__(self, port: int):
        self.port = port
        self.effective_origins: set[str] = set()

    def allow_origins(self, added=(), removed=()):
        self.effective_origins = (self.effective_origins - set(removed)) | set(added)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def wifi(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text("{}", encoding="utf-8")
    os.chmod(cfg, 0o600)
    monkeypatch.setattr("openprogram.state.paths.get_config_path", lambda: cfg)
    monkeypatch.setattr("openprogram.state.user.config.get_config_path", lambda: cfg)
    # The test's "local network" is loopback, so the listener is reachable here.
    monkeypatch.setattr("openprogram.host.security.remote_access.lan_address", lambda: "127.0.0.1")
    app = Starlette(routes=[Route("/ping", lambda request: PlainTextResponse("pong"))])
    yield app
    lan_listener._app = None


def test_same_wifi_listens_and_stops_at_once_and_its_origin_follows(wifi):
    async def scenario():
        auth = _Auth(_free_port())
        lan_listener.remember(True)
        origin = await lan_listener.apply(auth, wifi)
        assert origin == f"http://127.0.0.1:{auth.port}"
        assert origin in auth.effective_origins and lan_listener.origin() == origin
        async with httpx.AsyncClient(trust_env=False) as client:
            assert (await client.get(f"{origin}/ping")).text == "pong"
        # Reading again while nothing changed keeps the same listener.
        assert await lan_listener.apply(auth) == origin
        lan_listener.remember(False)
        assert await lan_listener.apply(auth) == ""
        assert origin not in auth.effective_origins and lan_listener.origin() == ""
        async with httpx.AsyncClient(trust_env=False) as client:
            with pytest.raises(httpx.ConnectError):
                await client.get(f"{origin}/ping")

    asyncio.run(scenario())


def test_a_taken_port_turns_nothing_on_and_the_worker_keeps_running(wifi):
    async def scenario():
        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        try:
            auth = _Auth(holder.getsockname()[1])
            lan_listener.remember(True)
            assert await lan_listener.apply(auth, wifi) == ""
            assert not auth.effective_origins and lan_listener.origin() == ""
        finally:
            holder.close()
        return "still running"

    assert asyncio.run(scenario()) == "still running"


def test_a_lock_left_held_by_an_ended_loop_does_not_stop_the_next_app():
    """An app started again in the same process runs on a new event loop."""
    async def left_held():
        lock = lan_listener._loop_lock()
        await lock.acquire()
        assert lan_listener._loop_lock() is lock

    asyncio.run(left_held())
    asyncio.run(asyncio.wait_for(lan_listener.stop(None), timeout=5))


def test_same_wifi_reuses_primary_wildcard_bind_without_duplicate_socket(wifi):
    class _WildcardAuth(_Auth):
        def __init__(self, port: int):
            super().__init__(port)
            self.bind_host = "0.0.0.0"
            self.effective_origins = {"http://192.168.1.20:18100"}

    async def scenario():
        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        try:
            port = holder.getsockname()[1]
            auth = _WildcardAuth(port)
            lan_listener.remember(True)
            origin = await lan_listener.apply(auth, wifi)
            assert origin == f"http://127.0.0.1:{port}"
            assert origin in auth.effective_origins
            assert lan_listener.origin() == origin
            lan_listener.remember(False)
            assert await lan_listener.apply(auth) == ""
            assert origin not in auth.effective_origins
            assert "http://192.168.1.20:18100" in auth.effective_origins
        finally:
            holder.close()
            await lan_listener.stop(None)

    asyncio.run(scenario())


def test_a_new_address_of_this_computer_is_noticed_and_told_while_the_server_runs(wifi, monkeypatch):
    """The computer joins another network, and later the owner edits the config file: nobody opens the settings."""
    from openprogram.host.security import remote_access
    from openprogram.host.security.ways_in import Way
    from openprogram.interfaces.server.routes.identity import remote_access as routes
    from openprogram.state.user.config import update_config

    monkeypatch.setattr(routes, "WATCH", 0.01)
    monkeypatch.setattr(remote_access.anywhere, "status", lambda: {"state": "off"})
    monkeypatch.setattr(remote_access.anywhere, "address", lambda: "")
    monkeypatch.setattr(lan_listener, "_refused", "")

    class _RunningAuth(_Auth):
        bind_host = "0.0.0.0"  # already listens on every address, as a loopback alias cannot be bound here
        own_origins = frozenset()

    async def scenario():
        auth, told = _RunningAuth(18100), asyncio.Queue()
        loop = asyncio.get_running_loop()
        wifi.state.owner_auth = auth
        wifi.state.ways_changed = lambda now: loop.call_soon_threadsafe(told.put_nowait, now)
        lan_listener.remember(True)
        stopping = asyncio.Event()
        address = ["192.168.1.20"]
        monkeypatch.setattr(remote_access, "lan_address", lambda: address[0])
        following = asyncio.create_task(routes.follow_ways(wifi, stopping))
        first, second = "http://192.168.1.20:18100", "http://10.0.0.7:18100"
        assert await asyncio.wait_for(told.get(), 30) == [Way("wifi", first)]
        address[0] = "10.0.0.7"
        assert await asyncio.wait_for(told.get(), 30) == [Way("wifi", second)]
        assert second in auth.effective_origins and first not in auth.effective_origins
        own = "https://agent.example.com"
        update_config(lambda config: config["web"].update(allowed_origins=[own]))
        assert await asyncio.wait_for(told.get(), 30) == [Way("wifi", second), Way("own", own)]
        assert own in auth.effective_origins
        stopping.set()
        await following
        await lan_listener.stop(auth)

    asyncio.run(scenario())
