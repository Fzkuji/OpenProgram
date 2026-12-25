"""Open from anywhere: the embedded Tailscale sidecar, as the Worker runs and reports it.

The sidecar is replaced by a fake process that prints the same JSON state
lines ``openprogram-tailnet`` prints.
"""
from __future__ import annotations

import io
import json
import queue
import time
import uuid
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.host.security import remote_access as ways
from openprogram.host.security import ways_in
from openprogram.interfaces.server import share_app
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes.identity import remote_access as routes

PUBLIC = "https://openprogram-mac.tail1234.ts.net"


class FakeProcess:
    """A sidecar that says what the test tells it to, and exits when told."""

    def __init__(self, command, **options):
        self.command = command
        self.options = options
        self.returncode = None
        self.stdin = io.StringIO()
        self._lines: queue.Queue = queue.Queue()
        self.stdout = iter(self._lines.get, None)

    def say(self, **state) -> None:
        self._lines.put(json.dumps(state) + "\n")

    def exit(self, code: int) -> None:
        self.returncode = code
        self._lines.put(None)

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        if self.returncode is None:
            self.exit(-15)

    kill = terminate

    def wait(self, timeout=None):
        return self.returncode


@pytest.fixture
def profile(monkeypatch):
    """A profile of this test's own, so its config starts empty."""
    monkeypatch.setenv("OPENPROGRAM_PROFILE", f"anywhere-{uuid.uuid4().hex[:8]}")


@pytest.fixture
def sidecar(monkeypatch, profile, tmp_path):
    """A fresh manager whose processes are fakes; ``spawned`` lists them."""
    binary = tmp_path / "openprogram-tailnet"
    binary.write_text("")
    monkeypatch.setenv("OPENPROGRAM_TAILNET_BIN", str(binary))
    spawned: list[FakeProcess] = []

    def popen(command, **options):
        process = FakeProcess(command, **options)
        spawned.append(process)
        return process

    monkeypatch.setattr(ways.subprocess, "Popen", popen)
    manager = ways.Anywhere()
    monkeypatch.setattr(ways, "anywhere", manager)
    monkeypatch.setattr(ways, "lan_origin", lambda port: "")
    return manager, spawned


def _auth() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(bytes(range(32)), owner_principal_id="owner/install/0123456789abcdef",
                                         bind_host="127.0.0.1", port=18100, allowed_origins=())


def _until(check, seconds: float = 3.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("condition not reached")


# -- state lines --------------------------------------------------------------

def test_state_lines_are_read_and_anything_else_is_ignored():
    assert ways.parse_line('{"state":"needs_login","login_url":"https://login.tailscale.com/a/x"}') == {
        "state": "needs_login", "url": None, "login_url": "https://login.tailscale.com/a/x",
        "enable_url": None, "message": None, "expires": None}
    assert ways.parse_line('{"state":"running","url":"%s"}' % PUBLIC)["url"] == PUBLIC
    assert ways.parse_line('{"state":"needs_funnel","enable_url":"","message":"m"}') == {
        "state": "needs_funnel", "url": None, "login_url": None, "enable_url": None, "message": "m", "expires": None}
    assert ways.parse_line('{"state":"running","expires":"1798989856"}')["expires"] == 1798989856
    for odd in ('"soon"', "true", "[1]", "-1", '""', "1e99"):
        assert ways.parse_line('{"state":"running","expires":%s}' % odd)["expires"] is None
    for line in ("tsnet: log noise", "[]", '{"state":"off"}', '{"state":"bogus"}', '{"url":"x"}', ""):
        assert ways.parse_line(line) is None
    assert ways.parse_line('{"state":"error","message":7}')["message"] is None


def test_the_tailnet_name_is_one_dns_label_and_names_the_profile(monkeypatch):
    monkeypatch.setattr(ways.socket, "gethostname", lambda: "Jane's MacBook_Pro.local")
    monkeypatch.setenv("OPENPROGRAM_PROFILE", "dev")
    assert ways.node_name() == "openprogram-dev-jane-s-macbook-pro"
    monkeypatch.delenv("OPENPROGRAM_PROFILE")
    monkeypatch.setattr(ways.socket, "gethostname", lambda: "x" * 100)
    name = ways.node_name()
    assert len(name) <= 63 and name.startswith("openprogram-")


# -- config ---------------------------------------------------------------------

def test_the_switch_is_kept_in_config(profile):
    from openprogram.state.user.config import read_config

    assert ways.anywhere_configured() is False
    ways.set_anywhere_configured(True)
    assert ways.anywhere_configured() is True
    assert read_config()["web"]["anywhere"] is True
    ways.set_anywhere_configured(False)
    assert ways.anywhere_configured() is False


def test_the_worker_brings_the_sidecar_back_only_when_left_on(sidecar):
    manager, spawned = sidecar
    auth = _auth()
    ways.start_anywhere_if_configured(18100, auth.allow_origins)
    assert spawned == []
    ways.set_anywhere_configured(True)
    ways.start_anywhere_if_configured(18100, auth.allow_origins)
    assert len(spawned) == 1
    manager.stop()


# -- the running sidecar ------------------------------------------------------

def test_the_address_is_answered_while_running_and_dropped_when_stopped(sidecar):
    manager, spawned = sidecar
    auth = _auth()
    ways.set_anywhere_configured(True)
    manager.start(18100, auth.allow_origins)
    process = spawned[0]
    command = process.command
    assert command[command.index("--target") + 1] == "http://127.0.0.1:18100"
    assert Path(command[command.index("--state-dir") + 1]) == ways.state_dir()
    assert ways.state_dir().is_dir()
    assert command[command.index("--hostname") + 1].startswith("openprogram-")
    assert manager.status()["state"] == "starting"

    process.say(state="needs_login", login_url="https://login.tailscale.com/a/abc")
    status = _until(lambda: manager.status() if manager.status()["state"] == "needs_login" else None)
    assert status == {"on": True, "state": "needs_login", "address": None,
                      "login_url": "https://login.tailscale.com/a/abc", "enable_url": None, "message": None,
                      "expires": None}

    process.say(state="needs_funnel", enable_url="https://login.tailscale.com/f/funnel?node=n", message="m")
    status = _until(lambda: manager.status() if manager.status()["state"] == "needs_funnel" else None)
    assert status["enable_url"] == "https://login.tailscale.com/f/funnel?node=n" and status["login_url"] is None

    process.say(state="running", url=PUBLIC)
    _until(lambda: PUBLIC in auth.effective_origins)
    assert manager.status()["address"] == PUBLIC
    assert manager.address() == PUBLIC

    manager.start(18100, auth.allow_origins)  # already running: kept
    assert len(spawned) == 1

    ways.set_anywhere_configured(False)
    manager.stop()
    assert process.returncode is not None and process.stdin.closed
    assert PUBLIC not in auth.effective_origins
    assert manager.status() == {"on": False, "state": "off", "address": None, "login_url": None,
                                "enable_url": None, "message": None, "expires": None}


def test_a_sidecar_that_exits_reports_an_error_and_stops_answering(sidecar):
    manager, spawned = sidecar
    auth = _auth()
    ways.set_anywhere_configured(True)
    manager.start(18100, auth.allow_origins)
    spawned[0].say(state="running", url=PUBLIC)
    _until(lambda: PUBLIC in auth.effective_origins)
    spawned[0].exit(1)
    status = _until(lambda: manager.status() if manager.status()["state"] == "error" else None)
    assert "exit code 1" in status["message"] and status["address"] is None
    assert PUBLIC not in auth.effective_origins
    # Switching on again starts a new one.
    manager.start(18100, auth.allow_origins)
    assert len(spawned) == 2
    manager.stop()


def test_the_sidecar_goes_online_through_the_system_proxy(monkeypatch, sidecar):
    """An App-launched Worker has no proxy variables (or only NO_PROXY); behind a proxy Tailscale routes via it."""
    from openprogram.host.security import http_proxy

    manager, spawned = sidecar
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
                "NO_PROXY", "no_proxy", "OPENPROGRAM_PROXY_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(http_proxy, "_system_proxies",
                        lambda: {"https": "http://127.0.0.1:7890", "http": "http://127.0.0.1:7890"})
    ways.set_anywhere_configured(True)
    manager.start(18100, _auth().allow_origins)
    env = spawned[0].options["env"]
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7890" and env["HTTP_PROXY"] == "http://127.0.0.1:7890"
    manager.stop()
    # Even when NO_PROXY protects localhost, child_env still reads the OS system proxy.
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")
    assert ways.child_env()["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    # A proxy the environment already names is kept as it is.
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    assert ways.child_env()["HTTPS_PROXY"] == "http://proxy.example:3128"
    assert "HTTP_PROXY" not in ways.child_env()


def test_sidecar_restarts_when_system_proxy_changes(monkeypatch, sidecar):
    from openprogram.host.security import http_proxy

    manager, spawned = sidecar
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
                "NO_PROXY", "no_proxy", "OPENPROGRAM_PROXY_URL"):
        monkeypatch.delenv(key, raising=False)
    proxies = {"https": "http://127.0.0.1:7890", "http": "http://127.0.0.1:7890"}
    monkeypatch.setattr(http_proxy, "_system_proxies", lambda: dict(proxies))
    monkeypatch.setattr(ways, "_PROXY_CHECK_SECONDS", 0.02)
    auth = _auth()
    ways.set_anywhere_configured(True)
    manager.start(18100, auth.allow_origins)
    spawned[0].say(state="running", url=PUBLIC)
    _until(lambda: PUBLIC in auth.effective_origins)
    assert spawned[0].options["env"]["HTTPS_PROXY"] == "http://127.0.0.1:7890"

    proxies.clear()
    _until(lambda: len(spawned) == 2)
    assert spawned[0].returncode is not None
    assert "HTTPS_PROXY" not in spawned[1].options["env"]
    assert "HTTP_PROXY" not in spawned[1].options["env"]
    spawned[1].say(state="running", url=PUBLIC)
    _until(lambda: PUBLIC in auth.effective_origins)
    assert manager.status()["address"] == PUBLIC
    ways.set_anywhere_configured(False)
    manager.stop()


def test_stopped_sidecar_does_not_restart_on_proxy_change(monkeypatch, sidecar):
    from openprogram.host.security import http_proxy

    manager, spawned = sidecar
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
                "NO_PROXY", "no_proxy", "OPENPROGRAM_PROXY_URL"):
        monkeypatch.delenv(key, raising=False)
    proxies = {"https": "http://127.0.0.1:7890", "http": "http://127.0.0.1:7890"}
    monkeypatch.setattr(http_proxy, "_system_proxies", lambda: dict(proxies))
    monkeypatch.setattr(ways, "_PROXY_CHECK_SECONDS", 0.02)
    ways.set_anywhere_configured(True)
    manager.start(18100, _auth().allow_origins)
    ways.set_anywhere_configured(False)
    manager.stop()
    proxies.clear()
    time.sleep(0.08)
    assert len(spawned) == 1


def test_a_sidecar_that_never_gets_past_starting_says_it_cannot_reach_tailscale(monkeypatch, sidecar):
    manager, spawned = sidecar
    ways.set_anywhere_configured(True)
    manager.start(18100, _auth().allow_origins)
    assert manager.status()["state"] == "starting"
    monkeypatch.setattr(ways, "_REACH_SECONDS", -1.0)  # long over, also on a clock that moves in steps
    status = manager.status()
    assert status["state"] == "error" and "reach Tailscale" in status["message"]
    # It keeps trying; a sign-in link that comes late replaces the error.
    spawned[0].say(state="needs_login", login_url="https://login.tailscale.com/a/x")
    _until(lambda: manager.status()["state"] == "needs_login")
    manager.stop()


def test_a_sign_in_that_runs_out_is_reported_with_the_link_that_renews_it(monkeypatch, sidecar):
    manager, spawned = sidecar
    ways.set_anywhere_configured(True)
    manager.start(18100, _auth().allow_origins)
    link = "https://login.tailscale.com/a/again"
    spawned[0].say(state="running", url=PUBLIC, expires="1798989856", login_url=link)
    _until(lambda: manager.address())
    status = manager.status()
    assert (status["address"], status["expires"], status["login_url"]) == (PUBLIC, 1798989856, link)
    spawned[0].say(state="needs_login", expires="1798989856")
    _until(lambda: manager.status()["state"] == "needs_login")
    status = manager.status()
    assert (status["address"], status["expires"], status["login_url"]) == (None, 1798989856, None)
    # At "starting" again, it is told again when Tailscale stays out of reach.
    spawned[0].say(state="starting")
    _until(lambda: manager.status()["state"] == "starting")
    monkeypatch.setattr(ways, "_REACH_SECONDS", 0.0)
    assert manager.status()["state"] == "error"
    manager.stop()


def test_a_missing_binary_is_reported(monkeypatch, sidecar):
    manager, spawned = sidecar
    monkeypatch.setattr(ways, "binary_path", lambda: None)
    ways.set_anywhere_configured(True)
    manager.start(18100, _auth().allow_origins)
    assert spawned == []
    status = manager.status()
    assert status["state"] == "error" and "openprogram-tailnet" in status["message"]


# -- HTTP contract --------------------------------------------------------------

def _client(auth: OwnerAuthState) -> TestClient:
    app = FastAPI()
    app.state.owner_auth = auth
    app.include_router(routes.router)
    return TestClient(app)


def test_the_http_contract(sidecar):
    manager, spawned = sidecar
    auth = _auth()
    client = _client(auth)

    body = client.get("/api/auth/remote-access").json()
    assert set(body) == {"lan", "anywhere", "own"}
    assert set(body["lan"]) == {"on", "address"}
    assert body["anywhere"] == {"on": False, "state": "off", "address": None, "login_url": None,
                                "enable_url": None, "message": None, "expires": None}

    body = client.put("/api/auth/remote-access", json={"anywhere": True}).json()
    assert body["anywhere"]["on"] is True and body["anywhere"]["state"] == "starting"
    assert ways.anywhere_configured() is True
    spawned[0].say(state="running", url=PUBLIC)
    _until(lambda: client.get("/api/auth/remote-access").json()["anywhere"]["address"] == PUBLIC)

    # Pairing names the anywhere address once it answers.
    assert routes.routes_for_pairing(type("R", (), {"app": client.app})()) == [PUBLIC]

    body = client.put("/api/auth/remote-access", json={"anywhere": False}).json()
    assert body["anywhere"] == {"on": False, "state": "off", "address": None, "login_url": None,
                                "enable_url": None, "message": None, "expires": None}
    assert ways.anywhere_configured() is False
    assert PUBLIC not in auth.effective_origins
    assert routes.routes_for_pairing(type("R", (), {"app": client.app})()) == []


def test_pairing_opens_anywhere_first_in_a_browser_and_keeps_lan(monkeypatch, sidecar):
    from openprogram.host.machines.peer import parse_link
    from openprogram.interfaces.server.routes.identity.devices import router as devices
    manager, spawned = sidecar
    lan = "http://192.168.1.20:18100"
    from openprogram.interfaces.server import lan_listener
    monkeypatch.setattr(lan_listener, "origin", lambda: lan)
    auth = _auth()
    manager.start(18100, auth.allow_origins)
    spawned[0].say(state="running", url=PUBLIC)
    _until(lambda: PUBLIC in auth.effective_origins)
    request = type("R", (), {"app": type("A", (), {"state": type("S", (), {"owner_auth": auth})()})()})()
    assert routes.routes_for_pairing(request) == [PUBLIC, lan]
    monkeypatch.setattr(lan_listener, "configured", lambda: False)
    monkeypatch.setattr(ways, "lan_firewall_warning", lambda port: None)
    client = _client(auth)
    client.app.include_router(devices)
    result = client.post("/api/auth/pairings", json={}).json()
    link = result["links"][result["origins"][0]]
    assert link.startswith(PUBLIC + "/#pair=")
    assert parse_link(link).routes == (PUBLIC, lan)
    assert parse_link(result["links"][lan]).routes == (lan, PUBLIC)
    manager.stop()


# -- every way in, and an own address ---------------------------------------------

def _origins(*entries, host: str = "127.0.0.1") -> None:
    from openprogram.state.user.config import update_config

    update_config(lambda config: config.update(web={"host": host, "allowed_origins": list(entries)}))


def test_ways_in_are_the_addresses_for_other_devices_and_no_others(monkeypatch):
    monkeypatch.setattr(ways.anywhere, "address", lambda: PUBLIC)
    lan = "http://192.168.1.20:18100"
    found = ways_in.current(lan, ["https://B.example.com", "http://localhost:18100", "not an address", lan,
                                  "https://a.example.com:8443", "http://[::1]:18100"])
    assert found == [ways_in.Way("tailscale", PUBLIC), ways_in.Way("wifi", lan),
                     ways_in.Way("own", "https://a.example.com:8443"), ways_in.Way("own", "https://b.example.com")]
    assert ways_in.names("https://b.example.com:443", found) and ways_in.names(lan, found)
    for url in ("https://b.example.com:444", "http://127.0.0.1:18100", "https://b.example.com/x", "", None):
        assert not ways_in.names(url, found)
    monkeypatch.setattr(ways.anywhere, "address", lambda: "")
    assert ways_in.current("", []) == []


def test_the_address_for_wsl_is_answered_but_never_named(sidecar):
    auth = _auth()
    auth.allow_origins(added=["http://172.17.32.1:18100"])
    assert routes.ways_now(auth) == []


def test_an_own_address_applies_at_once_and_is_kept(sidecar):
    _origins("http://localhost:3000", "http://10.0.0.5:18100")
    auth = _auth()
    client = _client(auth)
    own, old = "https://agent.example.com", "http://10.0.0.5:18100"

    body = client.put("/api/auth/remote-access", json={"own": [f" {own}/ ", old, own]}).json()
    assert body["own"] == sorted([own, old]) and {own, old} <= auth.effective_origins
    assert ways_in.own_configured() == body["own"]
    assert routes.ways_now(auth) == [ways_in.Way("own", old), ways_in.Way("own", own)]

    # A new address is an https one; a refusal changes nothing.
    for bad in ("http://10.0.0.6:18100", "https://localhost", "https://a.example.com/path", "agent"):
        refused = client.put("/api/auth/remote-access", json={"own": [bad]})
        assert (refused.status_code, refused.json()["detail"]) == (409, "own_address_invalid")
    assert ways_in.own_configured() == sorted([own, old])

    assert client.put("/api/auth/remote-access", json={"own": []}).json()["own"] == []
    assert not {own, old} & auth.effective_origins
    from openprogram.state.user.config import read_config
    assert read_config()["web"]["allowed_origins"] == ["http://localhost:3000"]


def test_the_last_address_of_a_server_on_every_interface_stays(sidecar):
    only = "http://192.168.1.20:18100"
    _origins(only, host="0.0.0.0")
    auth = OwnerAuthState.from_raw_token(bytes(range(32)), owner_principal_id="owner/install/0123456789abcdef",
                                         bind_host="0.0.0.0", port=18100, allowed_origins=[only])
    refused = _client(auth).put("/api/auth/remote-access", json={"own": []})
    assert (refused.status_code, refused.json()["detail"]) == (409, "own_address_needed")
    assert auth.effective_origins == {only} == set(ways_in.own_configured())


def test_an_own_address_that_is_also_anywhere_stays_answered_when_taken_out(sidecar):
    manager, spawned = sidecar
    auth = _auth()
    client = _client(auth)
    ways.set_anywhere_configured(True)
    manager.start(18100, auth.allow_origins)
    spawned[0].say(state="running", url=PUBLIC)
    _until(lambda: PUBLIC in auth.effective_origins)
    client.put("/api/auth/remote-access", json={"own": [PUBLIC]})
    assert routes.ways_now(auth) == [ways_in.Way("tailscale", PUBLIC)]
    client.put("/api/auth/remote-access", json={"own": []})
    assert PUBLIC in auth.effective_origins
    manager.stop()


def test_each_change_of_the_addresses_is_told_once(sidecar):
    manager, spawned = sidecar
    auth = _auth()
    client = _client(auth)
    own = "https://agent.example.com"
    told: list[list[str]] = []

    client.put("/api/auth/remote-access", json={"own": [own]})  # nobody to tell yet
    client.app.state.ways_changed = lambda now: told.append([way.url for way in now])
    client.get("/api/auth/remote-access")
    client.get("/api/auth/remote-access")
    assert told == [[own]]

    # Nothing is told while Anywhere is starting; then its address is.
    client.put("/api/auth/remote-access", json={"anywhere": True})
    assert told == [[own]]
    spawned[0].say(state="running", url=PUBLIC)
    _until(lambda: PUBLIC in auth.effective_origins)
    client.get("/api/auth/remote-access")
    assert told == [[own], [PUBLIC, own]]
    client.put("/api/auth/remote-access", json={"anywhere": False})
    assert told[2:] == [[own]]

    # What could not be told is told again.
    def fails(now):
        raise OSError("disk full")

    client.app.state.ways_changed = fails
    assert client.put("/api/auth/remote-access", json={"own": []}).json()["own"] == []
    client.app.state.ways_changed = lambda now: told.append([way.url for way in now])
    client.get("/api/auth/remote-access")
    assert told[3:] == [[]]


def test_the_command_line_says_when_anywhere_stops(monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.background_processes import remote_access as command

    monkeypatch.setattr(command.time, "time", lambda: 1_000_000.0)

    def printed(state: str, days: float | None) -> str:
        command._print_status({"lan": {"on": False}, "own": ["https://agent.example.com"], "anywhere": {
            "on": True, "state": state, "login_url": "https://login.tailscale.com/a/x",
            "expires": None if days is None else int(1_000_000 + days * 86400)}}, as_json=False)
        return capsys.readouterr().out

    said = printed("running", 12)
    assert "Anywhere stops in 12 days. Sign in again." in said and "https://login.tailscale.com/a/x" in said
    assert "Own address:      https://agent.example.com" in said and "set --lan on" in said
    assert "stops in 1 day." in printed("running", 0.5)
    assert "Anywhere has stopped" in printed("needs_login", -1)
    assert "stop" not in printed("running", 100) and "stop" not in printed("running", None)


def test_a_starting_server_starts_the_exchange_and_tells_it_the_addresses(monkeypatch, sidecar):
    from types import SimpleNamespace

    from openprogram.interfaces import server as package
    from openprogram.interfaces.server.server import create_app
    from openprogram.interfaces.server.server_runtime import first_page

    said: queue.Queue = queue.Queue()
    monkeypatch.setattr(package, "my_devices_exchange", SimpleNamespace(
        start=lambda app: said.put("started"), ways_changed=said.put), raising=False)
    monkeypatch.setattr(first_page, "UNOPENED_SECONDS", 0.0)
    _origins("https://agent.example.com")
    app = create_app(owner_auth=_auth())  # The entry came into the config after this server had read it.
    with TestClient(app, base_url="http://127.0.0.1:18100"):
        assert said.get(timeout=60) == "started"
        assert said.get(timeout=60) == [ways_in.Way("own", "https://agent.example.com")]
        assert "https://agent.example.com" in app.state.owner_auth.effective_origins


# -- shared links ---------------------------------------------------------------

def test_a_shared_link_is_answered_only_for_what_the_sidecar_marks(monkeypatch, sidecar):
    """Through Anywhere the internet reaches the same listener as the tailnet: only the mark tells them apart."""
    manager, spawned = sidecar
    auth = _auth()
    ways.set_anywhere_configured(True)
    manager.start(18100, auth.allow_origins)
    mark = spawned[0].options["env"][ways._TAILNET_MARK_VARIABLE]
    spawned[0].say(state="running", url=PUBLIC)
    _until(manager.address)
    assert manager.tailnet_address() == "", "a sidecar that marks nothing cannot serve links"
    spawned[0].say(state="running", url=PUBLIC, marks_tailnet="yes")
    _until(manager.tailnet_address)

    async def links(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"the copy"})
    monkeypatch.setattr(share_app, "_builtin", links)
    # A refused request looks for the agent it came from, which starts processes: here they are the sidecar's fakes.
    monkeypatch.setattr("openprogram.models.gateway.agents.reasonix_wsl.distros", lambda: [])
    app = FastAPI()
    app.add_middleware(OwnerAuthMiddleware, auth_state=auth)
    client = TestClient(app, base_url=PUBLIC)

    assert client.get("/share/token/", headers={ways.TAILNET_HEADER: mark}).text == "the copy"
    for headers in ({}, {ways.TAILNET_HEADER: "guess"}, {ways.TAILNET_HEADER: ""}):
        assert client.get("/share/token/", headers=headers).text != "the copy"
    # The mark opens links and nothing else.
    assert client.get("/api/sessions", headers={ways.TAILNET_HEADER: mark}).status_code in (401, 403)
    manager.stop()
    assert client.get("/share/token/", headers={ways.TAILNET_HEADER: mark}).text != "the copy"
