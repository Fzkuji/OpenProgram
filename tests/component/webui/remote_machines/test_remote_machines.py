"""Another computer's OpenProgram: paired once, listed beside this computer's, driven by forwarding.

The other computer is a real Worker app in this process for pairing; the
lists and the forwarding rules are exercised on what a connection stores,
without a second Worker running.
"""
from __future__ import annotations

import asyncio
import json
import os

import httpx
import pytest

from openprogram.host import machines
from openprogram.host.machines import peer
from openprogram.interfaces.server.remote_machines import forward, links


@pytest.fixture
def cfg_path(tmp_path, monkeypatch):
    p = tmp_path / "config.json"
    p.write_text("{}", encoding="utf-8")
    os.chmod(p, 0o600)
    monkeypatch.setattr("openprogram.state.paths.get_config_path", lambda: p)
    monkeypatch.setattr("openprogram.state.user.config.get_config_path", lambda: p)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(machines, "_remove_instances_later", lambda machine_id: None)
    return p


@pytest.fixture(autouse=True)
def clean_links():
    yield
    for machine_id in list(links._sessions) + list(links._projects):
        links._sessions.pop(machine_id, None)
        links._projects.pop(machine_id, None)
    links._owner.clear()
    links._route.clear()


@pytest.fixture(autouse=True)
def nothing_answers(monkeypatch):
    """The addresses here are nobody's; a test that has a computer answer puts it in place."""
    def off(url, **_sent):
        raise httpx.ConnectError("off")

    for method in ("get", "delete"):
        monkeypatch.setattr(httpx, method, off)


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(links, "_projects_changed", lambda: None)


def test_a_pairing_link_carries_every_address_and_round_trips():
    link = peer.build_link(["http://192.168.1.20:18100", "https://studio.tail1.ts.net"], "c0de")
    assert link == "http://192.168.1.20:18100/#pair=c0de&via=https%3A%2F%2Fstudio.tail1.ts.net"
    parsed = peer.parse_link(link)
    assert parsed.routes == ("http://192.168.1.20:18100", "https://studio.tail1.ts.net")
    assert parsed.code == "c0de"
    with pytest.raises(peer.PairingError):
        peer.parse_link("http://192.168.1.20:18100/")


def test_redeem_tries_each_address_and_keeps_them_all(monkeypatch):
    calls = []

    def post(url, json, timeout, trust_env):
        calls.append(url)
        if url.startswith("http://192.168.1.20"):
            raise httpx.ConnectError("away from home")
        assert json["code"] == "c0de" and json["label"].startswith("OpenProgram")
        return httpx.Response(200, json={"device_id": "a" * 16, "token": "opd1.x.y"})

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(peer.here, "is_this_computer", lambda host: False)
    paired = peer.redeem(peer.build_link(["http://192.168.1.20:18100", "https://studio.tail1.ts.net"], "c0de"))
    assert paired == {"url": "https://studio.tail1.ts.net", "routes": ["http://192.168.1.20:18100"],
                      "token": "opd1.x.y", "device_id": "a" * 16}
    assert len(calls) == 2


def test_redeem_refuses_this_very_worker_but_not_another_profile(monkeypatch):
    monkeypatch.setattr(peer.here, "is_this_computer", lambda host: True)
    with pytest.raises(peer.PairingError):
        peer.redeem("http://127.0.0.1:18200/#pair=c0de", own_port=18200)
    monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(401))
    with pytest.raises(peer.PairingError, match="expired"):
        peer.redeem("http://127.0.0.1:18100/#pair=c0de", own_port=18200)


def test_the_credential_is_kept_out_of_the_configuration(cfg_path):
    machine = machines.save_machine({"name": "Studio", "connection": {
        "kind": "openprogram", "url": "http://192.168.1.20:18100/", "routes": ["https://studio.tail1.ts.net"],
        "token": "opd1.0123456789abcdef.secret", "device_id": "0123456789abcdef"}})
    assert machine.id == "studio"
    stored = cfg_path.read_text(encoding="utf-8")
    assert "secret" not in stored.replace('"secret": true', "")
    assert machines.secret(machine, "token") == "opd1.0123456789abcdef.secret"
    public = machine.public()["connection"]
    assert public["url"] == "http://192.168.1.20:18100"
    assert public["token"] == {"secret": True}
    assert public["where"] == "http://192.168.1.20:18100"
    assert not machines.usable_as_environment(machine)


def test_lists_merge_marked_with_the_machine_and_a_local_id_wins(quiet):
    links._store("studio", "sessions", [{"id": "s-remote", "title": "On the studio"},
                                        {"id": "s-local", "title": "Same id as one here"}])
    links._store("studio", "projects", [
        {"id": "home", "name": "Home", "is_default": True, "machine_id": "local", "session_ids": ["s-remote"]},
        {"id": "p1", "name": "Paper", "is_default": False, "machine_id": "local", "session_ids": []},
    ])
    rows = links.remote_session_rows({"s-local"})
    assert [(row["id"], row["machine_id"], row["project_id"]) for row in rows] == [("s-remote", "studio", "@studio/home")]
    projects = links.remote_projects({"s-local"})
    assert [(p["id"], p["machine_id"], p["is_default"]) for p in projects] == [
        ("@studio/home", "studio", False), ("@studio/p1", "studio", False)]
    assert links.owner_of("s-remote") == "studio"
    assert links.remote_project_for("s-remote") == "@studio/home"
    links._forget("studio")
    assert links.owner_of("s-remote") is None and links.remote_session_rows(set()) == []


def test_a_row_of_another_machine_names_its_project_by_the_key_it_has_here(quiet):
    links._store("studio", "projects", [
        {"id": "home", "is_default": True, "session_ids": ["s-old-home"]},
        {"id": "p1", "session_ids": ["s-old"]}, {"id": "p2", "session_ids": []},
    ])
    links._store("studio", "sessions", [
        {"id": "s-new", "project_id": "p2"}, {"id": "s-gone", "project_id": "deleted"},
        # A Worker up to 1.16.0 names no project in a row; its projects list the conversations.
        {"id": "s-old"}, {"id": "s-old-home"},
    ])

    def projects() -> dict:
        return {row["id"]: row["project_id"] for row in links.remote_session_rows(set())}

    assert projects() == {"s-new": "@studio/p2", "s-gone": "@studio/home", "s-old": "@studio/p1",
                          "s-old-home": "@studio/home"}
    for data in ({"id": "s-made", "title": "x", "project": "Paper", "project_id": "p1"}, {"id": "s-new", "unread": True}):
        assert links._take_frame("studio", {"type": "session_updated", "data": data})
    assert (projects()["s-made"], projects()["s-new"]) == ("@studio/p1", "@studio/p2")


def test_actions_go_to_the_machine_the_conversation_lives_on(quiet):
    links._store("studio", "sessions", [{"id": "s-remote", "title": "x"}])
    assert forward.target({"action": "load_session", "session_id": "s-remote"}) == (
        "studio", {"action": "load_session", "session_id": "s-remote"})
    # Lists are answered here, merged.
    assert forward.target({"action": "list_projects", "session_id": "s-remote"}) is None
    assert forward.target({"action": "load_session", "session_id": "s-here"}) is None
    # A first send in a project there creates the conversation there.
    machine_id, sent = forward.target({"action": "chat", "session_id": "draft-1", "project_id": "@studio/p1"})
    assert (machine_id, sent["project_id"]) == ("studio", "p1")
    assert links.owner_of("draft-1") == "studio"
    assert forward.target({"action": "mark_sessions_read", "session_ids": ["s-remote"]})[0] == "studio"
    assert forward.target({"action": "mark_sessions_read", "session_ids": ["s-remote", "s-here"]}) is None


def test_a_conversation_kept_here_is_not_moved_to_a_project_kept_there(quiet):
    links._store("studio", "sessions", [{"id": "s-remote", "title": "x"}])
    move = {"action": "move_session_to_project", "project_id": "@studio/p1"}
    assert forward.target({**move, "session_id": "s-remote"})[0] == "studio"
    assert forward.target({**move, "session_id": "s-here"}) is None
    assert links.owner_of("s-here") is None, "its next turns still run here"


class _Page:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_text(self, text):
        self.sent.append(json.loads(text))


def test_frames_from_there_reach_the_page_but_not_the_other_workers_own(quiet, monkeypatch):
    links._store("studio", "sessions", [{"id": "s-remote", "title": "x"}])
    links._store("lab", "sessions", [{"id": "s-lab", "title": "y"}])
    monkeypatch.setattr(forward, "_is_local", lambda sid: sid == "s-here")
    page = _Page()
    upstream = forward.Upstream(page, "studio")
    frames = [
        {"type": "functions_list", "data": []},
        {"type": "frontend_build", "data": {"id": "x"}},
        {"type": "sessions_list", "data": []},
        {"type": "chat_response", "data": {"session_id": "s-remote", "type": "text"}},
        {"type": "chat_response", "data": {"session_id": "s-lab"}},
        {"type": "chat_response", "data": {"session_id": "s-here"}},
        {"type": "chat_ack", "data": {"session_id": "s-new"}},
        {"type": "branches_list", "data": {"branches": []}},
    ]
    for frame in frames:
        asyncio.run(upstream._relay(json.dumps(frame)))
    assert [(f["type"], (f.get("data") or {}).get("session_id")) for f in page.sent] == [
        ("chat_response", "s-remote"), ("chat_ack", "s-new"), ("branches_list", None)]
    assert links.owner_of("s-new") == "studio"


class _Socket:
    """The other Worker's end of a forwarded connection: what it was sent."""

    def __init__(self):
        self.sent = []

    async def send(self, text):
        self.sent.append(json.loads(text))

    async def close(self):
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.Event().wait()


@pytest.mark.parametrize("protocol", [3, 0])
def test_the_other_worker_is_told_how_the_page_reads_a_conversation_first(cfg_path, monkeypatch, protocol):
    """Without it, it answers in rows, which the page draws as an empty conversation."""
    import openprogram.interfaces.server.server  # noqa: F401 -- loads the dispatch module in its own order
    from openprogram.interfaces.server.server_runtime.websocket_dispatch import _note_history_protocol

    machines.save_machine({"name": "Studio", "connection": {
        "kind": "openprogram", "url": "http://192.168.1.20:18100/", "routes": [],
        "token": "opd1.0123456789abcdef.secret", "device_id": "0123456789abcdef"}})
    socket = _Socket()

    async def opened(routes, token, *, preferred="", known=False):
        return routes[0], socket

    monkeypatch.setattr(links, "open_best_socket", opened)
    page = _Page()
    page._history_protocol = protocol

    async def run():
        upstream = forward.Upstream(page, "studio")
        assert await upstream.send(json.dumps({"action": "load_session", "session_id": "there"}))
        assert await upstream.send(json.dumps({"action": "load_session", "session_id": "other"}))
        await upstream.close()

    asyncio.run(run())
    there = _Page()
    _note_history_protocol(there, socket.sent[0])
    assert getattr(there, "_history_protocol", 0) == protocol
    assert [cmd["session_id"] for cmd in socket.sent if cmd["action"] == "load_session"] == ["there", "other"]
    assert len(socket.sent) == (3 if protocol else 2)


def test_this_worker_says_it_can_be_listed_from_elsewhere():
    from openprogram.interfaces.server.handshake import REMOTE_CAPABILITY, server_identity
    assert REMOTE_CAPABILITY in server_identity()["capabilities"]


def test_pairing_retries_only_a_final_connection_timeout(monkeypatch):
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise httpx.ConnectTimeout("not yet connected")
        return httpx.Response(200, json={"device_id": "device", "token": "token"})

    monkeypatch.setattr(peer.here, "is_this_computer", lambda host: False)
    monkeypatch.setattr(httpx, "post", post)
    assert peer.redeem("https://studio.tail1.ts.net/#pair=c0de")["device_id"] == "device"
    assert len(calls) == 2


def test_pairing_reports_each_route_without_the_link_or_retrying_a_read(monkeypatch):
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        raise httpx.ReadTimeout("do not echo c0de")

    monkeypatch.setattr(peer.here, "is_this_computer", lambda host: False)
    monkeypatch.setattr(httpx, "post", post)
    routes = ["http://192.168.1.20:18100", "https://studio.tail1.ts.net"]
    with pytest.raises(peer.PairingError) as caught:
        peer.redeem(peer.build_link(routes, "c0de"))
    assert len(calls) == 2
    assert all(route in str(caught.value) for route in routes)
    assert "c0de" not in str(caught.value)


def test_a_paired_computer_is_named_from_its_name_never_from_part_of_a_number(cfg_path, monkeypatch):
    from openprogram.interfaces.server.websocket_actions import machines as actions

    assert peer.computer_name(["http://192.168.0.105:18100", "https://openprogram-omen.tail1.ts.net"]) == "Omen"
    assert peer.computer_name(["http://192.168.0.105", "http://172.20.144.1"]) == "192.168.0.105"
    assert peer.computer_name(["", "http://[fe80::1]"]) == "fe80::1"

    monkeypatch.setattr(peer, "redeem", lambda link, own_port=None: {
        "url": "http://192.168.0.105:18100", "routes": ["https://openprogram-omen.tail1.ts.net"],
        "token": "opd1.first", "device_id": "a" * 16})
    saved = actions._connect("http://192.168.0.105:18100/#pair=c0de", "")
    assert (saved.id, saved.name) == ("omen", "Omen")


def test_a_connected_computer_gives_its_own_name_and_system_unless_the_user_named_it(cfg_path, monkeypatch):
    route = "https://openprogram-omen.tail1.ts.net"
    monkeypatch.setattr(peer.here, "is_this_computer", lambda host: False)
    monkeypatch.setattr(peer, "system_of", lambda route, token: "windows")

    def paired(machine_id, name):
        machines.save_machine({"id": machine_id, "name": name, "connection": {
            "kind": "openprogram", "url": route, "token": "opd1.x", "device_id": "a" * 16}})
        return lambda: machines.get_machine(machine_id)

    # Paired by an older version: the whole label of its address, and no system.
    old = paired("old", "openprogram-omen")
    links._name_by_address("old")
    assert old().name == "Omen"
    # A Worker that does not introduce its computer is asked for the system only.
    links._note_host(old(), None)
    assert (old().name, old().system, old().public()["system"]) == ("Omen", "windows", "windows")
    links._note_host(old(), {"name": "OMEN", "system": "windows"})
    assert old().name == "OMEN"

    named = paired("named", "Gaming laptop")
    links._name_by_address("named")
    links._note_host(named(), {"name": "OMEN", "system": "windows"})
    assert (named().name, named().system) == ("Gaming laptop", "windows")
    # Editing a machine keeps what it said.
    machines.save_machine({**named().public(), "name": "Den"})
    assert (named().name, named().system) == ("Den", "windows")


def test_this_worker_introduces_its_computer():
    from openprogram.interfaces.server.handshake import server_identity
    host = server_identity()["host"]
    assert host["system"] in ("windows", "macos", "linux") and "." not in host["name"]
    assert machines.list_machines({})[0].public()["system"] == host["system"]


def test_pairing_again_with_the_same_computer_renews_its_entry(cfg_path, monkeypatch):
    from openprogram.interfaces.server.websocket_actions import machines as actions

    answers = iter([
        {"url": "http://192.168.0.105:18100", "routes": ["https://omen.tail1.ts.net"],
         "token": "opd1.first", "device_id": "a" * 16},
        # The second link answered at the other address first.
        {"url": "https://omen.tail1.ts.net", "routes": ["http://192.168.0.105:18100"],
         "token": "opd1.second", "device_id": "b" * 16},
    ])
    monkeypatch.setattr(peer, "redeem", lambda link, own_port=None: next(answers))
    first = actions._connect("link-1", "Gaming laptop")
    second = actions._connect("link-2", "")

    assert second.id == first.id and second.name == "Gaming laptop"
    [only] = [machine for machine in machines.list_machines() if peer.is_paired(machine)]
    assert peer.credential(only) == (["https://omen.tail1.ts.net", "http://192.168.0.105:18100"], "opd1.second")


def test_is_local_route_bypasses_tailscale_cgnat_and_lan(monkeypatch):
    import urllib.request

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")
    monkeypatch.setattr(
        urllib.request,
        "getproxies_macosx_sysconf",
        lambda: {"https": "http://127.0.0.1:7890", "http": "http://127.0.0.1:7890"},
        raising=False,
    )
    for local_route in (
        "http://127.0.0.1:18100",
        "http://localhost:18100",
        "http://[::1]:18100",
        "http://192.168.1.20:18100",
        "http://10.0.0.5:18100",
        "http://172.16.4.8:18100",
        "http://169.254.1.2:18100",
        "http://0.0.0.0:18100",
        "http://studio.local:18100",
        "http://100.64.0.1:18100",
        "http://100.100.100.100:18100",
        "http://100.127.255.254:18100",
        "http://[::ffff:100.64.0.1]:18100",
    ):
        assert peer.is_local_route(local_route) is True, local_route
        assert peer._trust_env(local_route) is False, local_route
        assert peer.proxy_for_route(local_route) is None, local_route
        opts = peer.httpx_options(local_route)
        assert opts == {"timeout": peer.TIMEOUT_SECONDS, "trust_env": False}

    for remote_route in (
        "https://openprogram-legion.taila8b168.ts.net",
        "http://100.63.255.255:18100",
        "http://100.128.0.1:18100",
    ):
        assert peer.is_local_route(remote_route) is False, remote_route
        assert peer._trust_env(remote_route) is True, remote_route
        assert peer.proxy_for_route(remote_route) == "http://127.0.0.1:7890", remote_route
        opts = peer.httpx_options(remote_route)
        assert opts == {
            "timeout": peer.REMOTE_TIMEOUT_SECONDS,
            "trust_env": False,
            "proxy": "http://127.0.0.1:7890",
        }


def test_paired_peer_http_callers_use_system_proxy_even_when_no_proxy_is_set(cfg_path, monkeypatch):
    import urllib.request

    from openprogram.host.machines import proof, status
    from openprogram.host.my_devices import join as device_join
    from openprogram.operations.own_computers import computer as own_computer
    from openprogram.programs.tools.computer_use.computer_use import tool as cu_tool

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")
    monkeypatch.setattr(
        urllib.request,
        "getproxies_macosx_sysconf",
        lambda: {"https": "http://127.0.0.1:7890", "http": "http://127.0.0.1:7890"},
        raising=False,
    )
    monkeypatch.setattr(peer.here, "is_this_computer", lambda _host: False)

    seen_posts: list[tuple[str, dict]] = []
    seen_gets: list[tuple[str, dict]] = []
    seen_requests: list[tuple[str, dict]] = []

    def fake_post(url, **kwargs):
        seen_posts.append((url, kwargs))
        if url.endswith("/api/auth/pair"):
            return httpx.Response(200, json={"device_id": "a" * 16, "token": "opd1." + "a" * 16 + "." + "B" * 43})
        if url.endswith("/api/computer-use/call"):
            return httpx.Response(200, json={"text": "ok", "images": [], "is_error": False})
        return httpx.Response(200, json={})

    def fake_get(url, **kwargs):
        seen_gets.append((url, kwargs))
        if "/api/auth/challenge" in url:
            return httpx.Response(404)
        if url.endswith("/api/auth/session"):
            return httpx.Response(204)
        return httpx.Response(200, json={})

    def fake_request(method, url, **kwargs):
        seen_requests.append((url, kwargs))
        return httpx.Response(200, json={"ok": True}, headers={"content-type": "application/json"})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "request", fake_request)

    ts_route = "https://openprogram-legion.taila8b168.ts.net"
    token = "opd1." + "a" * 16 + "." + "B" * 43

    # 1. peer.redeem uses system proxy with trust_env=False and 12s timeout.
    paired = peer.redeem(f"{ts_route}/#pair=c0de")
    assert paired["url"] == ts_route
    assert seen_posts[-1][1]["trust_env"] is False
    assert seen_posts[-1][1]["proxy"] == "http://127.0.0.1:7890"
    assert seen_posts[-1][1]["timeout"] == peer.REMOTE_TIMEOUT_SECONDS

    # 2. proof.ask uses resolved proxy by default and preserves explicit caller proxy.
    proof._recent.clear()
    proof.ask(ts_route, token)
    assert seen_gets[-1][1]["trust_env"] is False
    assert seen_gets[-1][1]["proxy"] == "http://127.0.0.1:7890"
    proof.ask(ts_route, token, proxy="http://127.0.0.1:9999")
    assert seen_gets[-1][1]["proxy"] == "http://127.0.0.1:9999"

    # 3. peer.reachable routes through resolved proxy.
    machine = machines.save_machine({
        "name": "Legion",
        "connection": {"kind": "openprogram", "url": ts_route, "token": token, "device_id": "a" * 16},
    })
    machines.change_entry(machine.id, lambda raw: raw.update(mine=True))
    assert peer.reachable(machines.get_machine(machine.id)) == (ts_route, "")
    assert seen_gets[-1][1]["proxy"] == "http://127.0.0.1:7890"
    assert seen_gets[-1][1]["trust_env"] is False

    # 4. my_devices/join._post routes through resolved proxy.
    device_join._post(ts_route, "/api/auth/hello", {"v": 1})
    assert seen_posts[-1][1]["proxy"] == "http://127.0.0.1:7890"
    assert seen_posts[-1][1]["trust_env"] is False

    # 5. own_computers.Computer.ask routes through resolved proxy.
    monkeypatch.setattr(proof, "trusted", lambda _r, _t: True)
    comp = own_computer.Computer(machine.id)
    assert comp.ask("GET", "/ping") == {"ok": True}
    assert seen_requests[-1][1]["proxy"] == "http://127.0.0.1:7890"
    assert seen_requests[-1][1]["trust_env"] is False

    # 6. computer_use/providers/paired routes through resolved proxy (no longer hardcoded direct).
    status.forget()
    res = cu_tool.run({"device": machine.id, "type": "screen", "action": "screenshot"}, "conv")
    assert not res.is_error
    assert seen_posts[-1][0] == f"{ts_route}/api/computer-use/call"
    assert seen_posts[-1][1]["proxy"] == "http://127.0.0.1:7890"
    assert seen_posts[-1][1]["trust_env"] is False


def test_redeem_ambient_proxy_fallback_and_explicit_proxy_no_fallback(cfg_path, monkeypatch):
    import urllib.request

    from openprogram.host._platform.language import chinese_of

    monkeypatch.setattr(peer.here, "is_this_computer", lambda _host: False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(
        urllib.request,
        "getproxies_macosx_sysconf",
        lambda: {"https": "http://127.0.0.1:7890"},
        raising=False,
    )

    ts_route = "https://openprogram-legion.taila8b168.ts.net"
    calls: list[dict] = []

    def proxy_fails_direct_succeeds(url, **kwargs):
        calls.append(dict(kwargs))
        if kwargs.get("proxy"):
            raise httpx.ProxyError("502 Bad Gateway")
        return httpx.Response(200, json={"device_id": "b" * 16, "token": "opd1.x.y"})

    monkeypatch.setattr(httpx, "post", proxy_fails_direct_succeeds)
    paired = peer.redeem(f"{ts_route}/#pair=SECRET_PAIR_CODE_1")
    assert paired["device_id"] == "b" * 16
    assert len(calls) == 2
    assert calls[0]["proxy"] == "http://127.0.0.1:7890"
    assert "proxy" not in calls[1] and calls[1]["trust_env"] is False

    # Dead loopback proxy raising ConnectError(ConnectionRefusedError) also falls back once direct.
    calls.clear()

    def dead_proxy_then_direct(url, **kwargs):
        calls.append(dict(kwargs))
        if kwargs.get("proxy"):
            raise httpx.ConnectError("[Errno 61] Connection refused")
        return httpx.Response(200, json={"device_id": "c" * 16, "token": "opd1.x.z"})

    monkeypatch.setattr(httpx, "post", dead_proxy_then_direct)
    assert peer.redeem(f"{ts_route}/#pair=SECRET_PAIR_CODE_2")["device_id"] == "c" * 16
    assert len(calls) == 2 and "proxy" not in calls[1]

    # Explicit OPENPROGRAM_PROXY_URL NEVER falls back to direct.
    calls.clear()
    monkeypatch.setenv("OPENPROGRAM_PROXY_URL", "http://user:proxy-secret@127.0.0.1:7899")
    monkeypatch.setattr(httpx, "post", proxy_fails_direct_succeeds)
    with pytest.raises(peer.PairingError) as caught:
        peer.redeem(f"{ts_route}/#pair=SECRET_PAIR_CODE_3")
    assert len(calls) == 1
    assert calls[0]["proxy"] == "http://user:proxy-secret@127.0.0.1:7899"
    en, zh = str(caught.value), chinese_of(caught.value)
    assert "proxy" in en.lower() and "Same Wi-Fi" in en
    assert "代理" in zh and "同一 Wi-Fi" in zh
    assert "SECRET_PAIR_CODE_3" not in en and "SECRET_PAIR_CODE_3" not in zh
    assert "proxy-secret" not in en and "proxy-secret" not in zh

    # Configured security.outbound_url.policy_proxy also NEVER falls back to direct.
    monkeypatch.delenv("OPENPROGRAM_PROXY_URL")
    cfg_path.write_text(
        json.dumps({"security": {"outbound_url": {"policy_proxy": {"url": "http://127.0.0.1:7890", "enforces_target_policy": True}}}}),
        encoding="utf-8",
    )
    calls.clear()
    with pytest.raises(peer.PairingError):
        peer.redeem(f"{ts_route}/#pair=SECRET_PAIR_CODE_4")
    assert len(calls) == 1


def test_redeem_bilingual_diagnostics_classify_dns_tsnet_and_ssl_without_leaking_code(monkeypatch):
    import socket
    import urllib.request

    from openprogram.host._platform.language import chinese_of

    monkeypatch.setattr(peer.here, "is_this_computer", lambda _host: False)
    ts_route = "https://openprogram-omen.taila8b168.ts.net"
    secret_code = "TOPSECRETPAIRCODE999"

    # 1. DNS / gaierror on *.ts.net
    def raise_dns(_url, **_kwargs):
        raise httpx.ConnectError(f"failed {secret_code}") from socket.gaierror(8, "nodename nor servname provided")

    monkeypatch.setattr(httpx, "post", raise_dns)
    with pytest.raises(peer.PairingError) as dns_err:
        peer.redeem(f"{ts_route}/#pair={secret_code}")
    en, zh = str(dns_err.value), chinese_of(dns_err.value)
    assert "DNS" in en and "Anywhere" in en and "Same Wi-Fi" in en and ts_route in en
    assert "DNS" in zh and "任何地方" in zh and "同一 Wi-Fi" in zh and ts_route in zh
    assert secret_code not in en and secret_code not in zh

    # 2. Direct ConnectError on *.ts.net (no proxy active) -> mentions proxy/VPN, Anywhere, Same Wi-Fi.
    monkeypatch.setattr(httpx, "post", lambda _u, **_k: (_ for _ in ()).throw(httpx.ConnectError(f"reset {secret_code}")))
    with pytest.raises(peer.PairingError) as direct_err:
        peer.redeem(f"{ts_route}/#pair={secret_code}")
    en, zh = str(direct_err.value), chinese_of(direct_err.value)
    assert "proxy or VPN" in en and "Anywhere" in en and "Same Wi-Fi" in en
    assert "代理或 VPN" in zh and "任何地方" in zh and "同一 Wi-Fi" in zh
    assert secret_code not in en and secret_code not in zh

    # 3. Proxied SSL EOF on *.ts.net -> does NOT retry direct, explains awake + Anywhere + proxy rules.
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(
        urllib.request,
        "getproxies_macosx_sysconf",
        lambda: {"https": "http://127.0.0.1:7890"},
        raising=False,
    )
    attempts = []

    def raise_ssl_eof(_url, **kwargs):
        attempts.append(kwargs)
        raise httpx.ConnectError(f"[SSL: UNEXPECTED_EOF_WHILE_READING] {secret_code}")

    monkeypatch.setattr(httpx, "post", raise_ssl_eof)
    with pytest.raises(peer.PairingError) as ssl_err:
        peer.redeem(f"{ts_route}/#pair={secret_code}")
    assert len(attempts) == 1
    en, zh = str(ssl_err.value), chinese_of(ssl_err.value)
    assert "awake" in en and "Anywhere" in en and "proxy/VPN rules" in en
    assert "未休眠" in zh and "任何地方" in zh and "代理/VPN 规则" in zh
    assert secret_code not in en and secret_code not in zh
