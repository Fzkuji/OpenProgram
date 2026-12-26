"""The permanent identity of an OpenProgram and of the computer it runs on."""
from __future__ import annotations

import asyncio
import shutil
import subprocess
import threading
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from starlette.applications import Starlette
from starlette.testclient import TestClient

from openprogram.host import machines
from openprogram.host._platform import keychain
from openprogram.host.machines import here, peer, proof, status
from openprogram.interfaces.server import handshake
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.remote_machines import links
from openprogram.interfaces.server.routes.identity import devices
from openprogram.interfaces.server.websocket_actions import machines as actions
from openprogram.runtime.permissions import authority


@pytest.fixture
def profile(tmp_path, monkeypatch):
    """Serve the data folder of the named profile, as a Worker that has just started does."""
    monkeypatch.setattr(here, "_system_id", lambda: "0c0c0c0c-raw-system-identifier")

    def use(name: str) -> dict:
        monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / name)
        authority._owner_cache.clear()
        here.hardware_id.cache_clear()
        return handshake.server_identity()["host"]

    yield use
    authority._owner_cache.clear()
    here.hardware_id.cache_clear()


def test_the_identity_survives_a_restart_and_an_update(profile, monkeypatch):
    before = profile("default")
    monkeypatch.setattr(handshake, "package_version", lambda: "99.0.0")
    monkeypatch.setattr(here, "own_name", lambda: "renamed")
    after = profile("default")
    assert (after["id"], after["machine"]) == (before["id"], before["machine"])
    assert len(before["id"]) == len(before["machine"]) == 32
    assert "raw-system" not in str(before)


def test_two_profiles_of_one_computer_are_two_openprograms_on_one_machine(profile):
    first, second = profile("default"), profile("dev")
    assert first["id"] != second["id"] and first["machine"] == second["machine"]


def test_a_data_folder_copied_to_another_computer_is_another_openprogram(profile, tmp_path, monkeypatch):
    first = profile("default")
    shutil.copytree(tmp_path / "default", tmp_path / "restored")
    assert profile("restored")["id"] == first["id"]  # The same computer: a restored backup.
    monkeypatch.setattr(here, "_system_id", lambda: "another-computer")
    copied = profile("restored")
    assert copied["id"] != first["id"] and copied["machine"] != first["machine"]


def test_making_it_starts_no_process_and_asks_no_keychain(monkeypatch):
    """The identifier of this very computer, read as in production."""
    def refused(*_args, **_kwargs):
        raise AssertionError("the identity must be read without this")

    monkeypatch.setattr(subprocess, "Popen", refused)
    monkeypatch.setattr(keychain, "_take", refused)
    here.hardware_id.cache_clear()
    authority._owner_cache.clear()
    try:
        host = handshake.host_identity()
        assert host["id"] and host == handshake.host_identity()
        assert set(host) == {"id", "machine", "name", "system", "profile"}
        if here.own_system() in ("macos", "windows"):
            assert host["machine"]
    finally:
        here.hardware_id.cache_clear()


def _worker() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)), owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1", port=18100, allowed_origins=())


def test_a_new_pairing_answers_with_the_same_identity(profile):
    host = profile("default")
    auth = _worker()
    with TestClient(OwnerAuthMiddleware(Starlette(), auth_state=auth), base_url="http://127.0.0.1:18100") as client:
        answers = [client.post("/api/auth/pair", json={"code": auth.devices.create_pairing()[0]}).json()
                   for _ in range(2)]
    assert answers[0]["device_id"] != answers[1]["device_id"]
    assert [answer["host"] for answer in answers] == [host, host]


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf-8")
    for name in ("openprogram.state.paths.get_config_path", "openprogram.state.user.config.get_config_path"):
        monkeypatch.setattr(name, lambda: Path(config))
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(machines, "_remove_instances_later", lambda machine_id: None)
    return config


def test_a_computer_paired_again_at_another_address_keeps_its_entry(cfg, network):
    studio = network["http://studio.local:18100"] = network[HOME] = Computer("Studio")
    first = actions._connect(studio.link("http://studio.local:18100"), "")
    _connected(first.id, "http://studio.local:18100", studio.host)
    assert machines.get_machine(first.id).public()["host_id"] == studio.host["id"]

    again = actions._connect(studio.link(HOME), "")
    assert (again.id, again.name, again.host_id) == (first.id, "Studio", studio.host["id"])
    assert len(studio.rows()) == 1


class Computer:
    """Another computer's Worker: its real sign-in and its real list of devices, at any address."""

    def __init__(self, name: str, *, version: str = "new", machine: str = "", profile: str = ""):
        self.version = version
        self.host = {"id": f"id-{name}-{profile}", "machine": machine or f"hw-{name}",
                     "name": f"{name} ({profile})" if profile else name, "system": "windows"}
        self.auth = _worker()
        app = FastAPI()
        app.state.owner_auth = self.auth
        app.include_router(devices.router)
        self.client = TestClient(OwnerAuthMiddleware(app, auth_state=self.auth), base_url="http://127.0.0.1:18100")
        # (method, path, the credential it was sent)
        self.asked: list[tuple[str, str, str]] = []
        self.refuses: set[str] = set()

    def rows(self) -> list[str]:
        return [row["id"] for row in self.auth.devices.list()]

    def link(self, *routes: str) -> str:
        return peer.build_link(list(routes), self.auth.devices.create_pairing()[0])

    def answer(self, method: str, path: str, sent: dict) -> httpx.Response:
        self.asked.append((method, path, (sent.get("headers") or {}).get("Authorization", "")))
        if method in self.refuses:
            raise httpx.ConnectError("off")
        if self.version == "1.16.0" and path == "/api/auth/challenge":
            return httpx.Response(400, json={"error": "host_rejected"})
        got = self.client.request(method, path, **sent)
        if self.version == "1.16.0" and path == "/api/auth/pair" and got.status_code == 200:
            return httpx.Response(200, json={key: got.json()[key] for key in ("device_id", "token", "name")})
        return httpx.Response(got.status_code, content=got.content)


@pytest.fixture
def network(monkeypatch):
    """Which computer answers at each address; every other address is off."""
    at: dict[str, Computer] = {}

    def carry(method: str):
        def request(url: str, **sent) -> httpx.Response:
            route, _, path = url.partition("/api/")
            computer = at.get(route)
            if computer is None:
                raise httpx.ConnectError("off")
            monkeypatch.setattr("openprogram.interfaces.server.owner_auth._this_computer", lambda: computer.host)
            return computer.answer(method, f"/api/{path}", {
                key: value for key, value in sent.items() if key in ("json", "params", "headers")})
        return request

    for method in ("get", "post", "delete"):
        monkeypatch.setattr(httpx, method, carry(method.upper()))
    monkeypatch.setattr(here, "is_this_computer", lambda host: False)
    monkeypatch.setattr(links, "_projects_changed", lambda: None)
    # A server of an earlier test lists the machines again at each change, and a listing checks them behind it.
    monkeypatch.setattr(status, "listeners", [])
    proof._recent.clear()
    yield at
    proof._recent.clear()
    for held in (links._sessions, links._projects, links._owner, links._route, links._seen_owner,
                 links._ambiguous_ids, links._earlier_ids):
        held.clear()


HOME, AWAY = "http://192.168.0.105:18100", "https://openprogram-omen.tail1.ts.net"


def _paired() -> list[machines.Machine]:
    return [machine for machine in machines.list_machines() if peer.is_paired(machine)]


def _connected(machine_id: str, route: str, told=None) -> None:
    """What a connection does with what the other computer says of itself."""
    links._route[machine_id] = route
    links._note_host(machines.get_machine(machine_id), told)


@pytest.mark.parametrize("version", ["new", "1.16.0"])
def test_pairing_twice_leaves_one_entry_here_and_one_row_there(cfg, network, version):
    omen = network[HOME] = Computer("Omen", version=version)
    first = actions._connect(omen.link(HOME), "")
    second = actions._connect(omen.link(HOME), "")

    [only] = _paired()
    assert first.id == second.id == only.id and only.stale == ()
    assert omen.rows() == [only.connection.get("device_id")]
    assert peer.reachable(only) == (HOME, "")
    # The body an older computer accepts is what it was.
    assert machines.get_machine(only.id).proves is (version == "new")


def test_a_credential_that_could_not_be_ended_is_ended_at_the_next_connection(cfg, network):
    omen = network[HOME] = Computer("Omen")
    old = actions._connect(omen.link(HOME), "").connection.get("device_id")
    omen.refuses.add("DELETE")
    machine = actions._connect(omen.link(HOME), "")
    assert machine.stale == (old,) and len(omen.rows()) == 2
    # An edit in between does not forget it.
    machines.save_machine({**machine.public(), "name": "Den"})

    omen.refuses.clear()
    _connected(machine.id, HOME, omen.host)
    [only] = _paired()
    assert (only.name, only.stale) == ("Den", ()) and omen.rows() == [only.connection.get("device_id")]


def test_removing_a_computer_leaves_no_row_there_or_says_that_it_does(cfg, network):
    omen = network[HOME] = Computer("Omen")
    machine = actions._connect(omen.link(HOME), "")
    assert actions._delete_machine(machine.id) is True
    assert omen.rows() == [] and _paired() == []

    machine = actions._connect(omen.link(HOME), "")
    del network[HOME]
    assert actions._delete_machine(machine.id) is False
    assert len(omen.rows()) == 1 and _paired() == []

    # One that revoked this computer has nothing left to forget.
    network[HOME] = omen
    machine = actions._connect(omen.link(HOME), "")
    omen.auth.devices.revoke(machine.connection.get("device_id"))
    assert actions._delete_machine(machine.id) is True


def test_another_computer_at_a_known_address_gets_no_credential(cfg, network):
    omen = network[HOME] = Computer("Omen")
    machine = actions._connect(omen.link(HOME), "")
    assert peer.reachable(machine) == (HOME, "") and machines.get_machine(machine.id).proves

    stranger = network[HOME] = Computer("Stranger")
    proof._recent.clear()
    machine = machines.get_machine(machine.id)
    route, token = HOME, machines.secret(machine, "token")
    assert proof.prove(route, token) == "unknown" and proof.admits(route, token) is False
    assert peer.reachable(machine) == ("", f"{HOME}: another computer")
    assert peer.system_of(route, token) == "" and peer.end_row(route, token, "a" * 16) is False
    assert peer.leave(machine) is False
    with pytest.raises(ConnectionError):
        asyncio.run(links.open_socket(route, token))
    assert stranger.asked and {path for _, path, _ in stranger.asked} == {"/api/auth/challenge"}
    assert not any(sent for _, _, sent in stranger.asked)


def test_a_proof_says_whether_the_credential_still_holds(cfg, network):
    omen = network[HOME] = Computer("Omen")
    machine = actions._connect(omen.link(HOME), "")
    token = machines.secret(machine, "token")
    assert proof.prove(HOME, token) == "paired"
    omen.auth.devices.revoke(machine.connection.get("device_id"))
    assert proof.prove(HOME, token) == "revoked"
    assert peer.reachable(machine)[1] == "the other computer revoked this one; pair again"
    assert proof.prove("http://192.168.0.9:18100", token) == "unknown"
    assert not any(sent for _, path, sent in omen.asked if path == "/api/auth/challenge")


def test_the_development_version_is_a_device_of_its_own(cfg, network, monkeypatch):
    monkeypatch.setattr(here, "own_name", lambda: "Mac")
    omen = network[HOME] = Computer("Omen")
    for profile in ("", "dev", "work"):
        monkeypatch.setattr("openprogram.state.paths.get_active_profile", lambda profile=profile: profile or None)
        peer.redeem(omen.link(HOME))
    assert sorted(row["label"] for row in omen.auth.devices.list()) == [
        "OpenProgram on Mac", "OpenProgram on Mac (Dev)", "OpenProgram on Mac (work)"]

    # Two of them on one computer stay two entries here, and neither is offered as the other.
    network["http://mac.local:18100"] = Computer("Mac", machine="hw-mac")
    network["http://mac.local:18109"] = Computer("Mac", machine="hw-mac", profile="Dev")
    usual, _ = actions._connect_new(network["http://mac.local:18100"].link("http://mac.local:18100"), "")
    dev, before = actions._connect_new(network["http://mac.local:18109"].link("http://mac.local:18109"), "")
    assert usual.id != dev.id and before is None
    assert (usual.host_profile, dev.host_profile) == ("", "dev")
    for machine in (usual, dev):
        route = machine.connection.get("url")
        _connected(machine.id, route, network[route].host)
    assert [machine.name for machine in _paired()] == ["Mac", "Mac (Dev)"]


def test_a_computer_that_lost_its_data_is_offered_and_replaced_only_when_asked(cfg, network):
    before = network[HOME] = Computer("Omen")
    old = actions._connect(before.link(HOME), "Gaming laptop")
    after = network[HOME] = Computer("Omen")
    after.host = {**after.host, "id": "id-new"}
    new, replaces = actions._connect_new(after.link(HOME), "")
    assert (replaces.id, replaces.name) == (old.id, "Gaming laptop") and len(_paired()) == 2

    kept = actions._merge_machines(old.id, new.id)
    assert _paired() == [kept]
    assert (kept.id, kept.name, kept.host_id, kept.also) == (old.id, "Gaming laptop", "id-new", (new.id,))
    assert after.rows() == [kept.connection.get("device_id")] and peer.reachable(kept) == (HOME, "")
    # Asked twice it is done already; two other computers are never merged by it.
    assert actions._merge_machines(old.id, new.id).id == old.id
    network[AWAY] = Computer("Studio")
    studio = actions._connect(network[AWAY].link(AWAY), "")
    with pytest.raises(machines.MachineError):
        actions._merge_machines(old.id, studio.id)


def test_the_same_setup_stays_on_when_two_entries_become_one(cfg, network, tmp_path, monkeypatch):
    from openprogram.operations.own_computers import kept
    from openprogram.state import paths

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path)
    before = network[HOME] = Computer("Omen")
    old = actions._connect(before.link(HOME), "")
    after = network[HOME] = Computer("Omen")
    after.host = {**after.host, "id": "id-new"}
    new, _ = actions._connect_new(after.link(HOME), "")
    kept.update_computer(old.id, lambda state: state.update(last={"at": 1}))
    kept.update_computer(new.id, lambda state: state.update(on=True))
    actions._merge_machines(old.id, new.id)
    assert kept.computer(old.id) == kept.computer(new.id) == {"on": True}
    # Written once more, it is not taken for a computer that was removed.
    kept.update_computer(new.id, lambda state: state.update(last={"at": 2}))
    assert kept.computers() == {old.id: {"on": True, "last": {"at": 2}}}


def _double(network, *, version: str = "new", same: bool = True) -> tuple[Computer, Computer]:
    """Two entries as an older version made them: three equal addresses, no permanent id, one without a system."""
    routes = [HOME, "http://192.168.137.1:18100", AWAY]
    omen = Computer("Omen", version=version)
    other = omen if same else Computer("Studio", version=version)
    for name, computer in (("192", omen), ("192-2", other)):
        device, token = computer.auth.devices.redeem(computer.auth.devices.create_pairing()[0])
        machines.save_machine({"id": name, "name": "192.168.0.105", "connection": {
            "kind": "openprogram", "url": routes[0], "routes": routes[1:], "token": token, "device_id": device.id}})
    machines.note_host("192", system="windows")
    for route in routes:
        network[route] = omen
    return omen, other


@pytest.mark.parametrize("version", ["new", "1.16.0"])
@pytest.mark.parametrize("first_connected", ["192", "192-2"])
def test_two_entries_of_one_computer_become_one_and_nothing_loses_it(cfg, network, version, first_connected):
    omen, _ = _double(network, version=version)
    for name in ("192", "192-2"):
        links._store(name, "projects", [{"id": "x", "name": "X", "path": "/x", "session_ids": ["c1"]}])
        links._store(name, "sessions", [{"id": "c1", "title": "One"}])
    assert links.ambiguous("c1")  # Listed by both entries, so neither showed it.

    worked = machines.secret(machines.get_machine(first_connected), "token")
    _connected(first_connected, HOME, None if version == "1.16.0" else omen.host)

    [only] = _paired()
    assert (only.id, only.also, only.system, only.stale) == ("192", ("192-2",), "windows", ())
    assert peer.credential(only) == ([HOME, "http://192.168.137.1:18100", AWAY], worked)
    assert omen.rows() == [only.connection.get("device_id")] and peer.reachable(only) == (HOME, "")
    if version == "new":
        assert only.name == "Omen"

    assert machines.get_machine("192-2").id == "192" == machines.canonical_id("192-2")
    assert links.split_project_key("@192-2/x") == ("192", "x")
    assert links.owner_of("c1") == "192" and not links.ambiguous("c1") and links.route_of("192-2") == HOME
    from openprogram.interfaces.server.remote_machines import passage
    assert passage._split({"path": "/via/192-2/s/c1", "raw_path": b"/via/192-2/s/c1"}) == ("192", b"/s/c1")
    # The id stays taken, by name and by hand.
    assert machines.new_machine_id("192") == "192-3"
    with pytest.raises(machines.MachineError):
        machines.save_machine({"id": "192-2", "name": "x", "connection": {"kind": "ssh", "host": "h"}})
    # After a restart too.
    links._earlier_ids.clear()
    links._wanted_machine_ids()
    assert links.split_project_key("@192-2/x") == ("192", "x")
    machines.save_machine({**only.public(), "name": "Den"})
    assert machines.get_machine("192-2").name == "Den"


@pytest.mark.parametrize("name", ["omen.example.ts.net", "omen.example.com"])
def test_an_entry_a_computer_of_1_16_0_has_forgotten_is_its_own_by_its_ts_net_name(cfg, network, monkeypatch, name):
    monkeypatch.setitem(globals(), "AWAY", f"https://{name}")
    omen, _ = _double(network, version="1.16.0")
    omen.auth.devices.revoke(machines.get_machine("192").connection.get("device_id"))
    _connected("192-2", HOME, None)
    if name.endswith(".ts.net"):
        [only] = _paired()
        assert (only.id, only.also) == ("192", ("192-2",)) and peer.reachable(only) == (HOME, "")
        assert omen.rows() == [only.connection.get("device_id")]
    else:
        assert [machine.id for machine in _paired()] == ["192", "192-2"]


def test_two_computers_that_had_the_same_address_stay_two(cfg, network):
    omen, studio = _double(network, same=False)
    _connected("192", HOME, omen.host)
    assert [machine.id for machine in _paired()] == ["192", "192-2"]
    assert len(omen.rows()) == len(studio.rows()) == 1
    # An older version did not note whom a credential was given to: that is made good at the connection.
    assert [machine.holder for machine in _paired()] == [peer.holder(), ""]


def test_a_merge_cut_short_is_finished_by_the_next_connection(cfg, network, monkeypatch):
    omen, _ = _double(network)
    with monkeypatch.context() as cut:
        def off(_change, **_expected):
            raise OSError("the disk is full")
        cut.setattr("openprogram.host.machines.user_config.update_config", off)
        with pytest.raises(OSError):
            machines.merge_machines("192", "192-2", credential_of="192-2")
    assert len(_paired()) == 2 and all(peer.reachable(machine)[0] == HOME for machine in _paired())
    _connected("192", HOME, omen.host)
    [only] = _paired()
    assert omen.rows() == [only.connection.get("device_id")] and peer.reachable(only) == (HOME, "")


def test_the_name_a_person_typed_survives_whichever_entry_had_it(cfg, network):
    omen, _ = _double(network)
    machines.save_machine({**machines.get_machine("192-2").public(), "name": "Den"})
    _connected("192", HOME, omen.host)
    [only] = _paired()
    assert (only.id, only.name) == ("192", "Den")


@pytest.mark.parametrize("behavior", ["allow", "ask", "deny"])
def test_a_rule_that_names_an_earlier_id_still_holds(cfg, network, monkeypatch, behavior):
    from openprogram.programs.tools.computer_use import computer_use  # noqa: F401  registers the tool
    from openprogram.runtime.permissions.policy import match_rule
    from openprogram.runtime.permissions.modes import PermissionRules

    omen, _ = _double(network)
    _connected("192", HOME, omen.host)
    call = {"device": "192-2", "type": "window", "app": "notes", "action": "click", "x": 1, "y": 1}
    for pattern in ("192-2 window notes", "192-2 window *", "192 window notes"):
        rules = PermissionRules(**{behavior: [f"computer_use({pattern})"]})
        for device in ("192-2", "192"):
            assert match_rule(rules, "computer_use", {**call, "device": device})[0] == behavior, (pattern, device)
    other = PermissionRules(**{behavior: ["computer_use(192-3 window notes)"]})
    assert match_rule(other, "computer_use", call) == (None, None)


def test_a_project_and_a_conversation_kept_under_an_earlier_id_are_that_computers(cfg, network, tmp_path):
    from openprogram.runtime.conversation.overview import overview
    from openprogram.state.store.project import project_store

    omen, _ = _double(network)
    _connected("192", HOME, omen.host)
    assert project_store._machine_now("192-2") == "192" and project_store._machine_now("gone") == "gone"
    row = {"id": "192", "name": "Omen", "also": ("192-2",), "status": {"state": "connected"}}
    shown = overview([{"id": "c1", "title": "One", "machine_id": "192-2"}], [], [row], set())
    assert "192-2" not in str(shown) and "c1" in str(shown)


def test_a_copy_of_the_credential_is_renewed_before_the_old_one_ends(cfg, network, monkeypatch):
    omen = network[HOME] = Computer("Omen")
    first = actions._connect(omen.link(HOME), "")
    old, seen = machines.secret(first, "token"), []
    monkeypatch.setattr(machines, "credential_listeners",
                        [lambda before, after, routes: seen.append((before, after, routes, len(omen.rows())))])
    again = actions._connect(omen.link(HOME), "")
    assert seen == [(old, machines.secret(again, "token"), [HOME], 2)] and len(omen.rows()) == 1


def test_the_copies_are_renewed_before_a_merge_lets_the_old_credential_end(cfg, network, monkeypatch):
    omen, _ = _double(network)
    old, seen = machines.secret(machines.get_machine("192-2"), "token"), []
    monkeypatch.setattr(machines, "credential_listeners", [
        lambda before, after, routes: seen.append((before, len(_paired()), machines.get_machine("192").stale))])
    _connected("192", HOME, omen.host)
    assert seen == [(old, 2, ())] and proof.prove(HOME, old) == "revoked"


@pytest.mark.parametrize("how", ["paired again", "merged"])
def test_a_credential_whose_copy_was_not_renewed_ends_only_once_it_is(cfg, network, monkeypatch, how):
    if how == "merged":
        omen, _ = _double(network)
        old = machines.secret(machines.get_machine("192-2"), "token")
    else:
        omen = network[HOME] = Computer("Omen")
        old = machines.secret(actions._connect(omen.link(HOME), ""), "token")

    def locked(_before, _after, _routes):
        raise TimeoutError("the credential store is locked")

    monkeypatch.setattr(machines, "credential_listeners", [locked])
    if how == "merged":
        _connected("192", HOME, omen.host)
    else:
        actions._connect(omen.link(HOME), "")
    [only] = _paired()
    assert proof.prove(HOME, old) == "paired" and machines.owed(only) == [old]
    # An edit in between does not forget it, and nothing of it is shown.
    only = machines.save_machine({**only.public(), "name": "Den"})
    assert old not in str(only.public()) and old not in cfg.read_text(encoding="utf-8")

    seen = []
    monkeypatch.setattr(machines, "credential_listeners", [lambda before, after, _routes: seen.append((before, after))])
    _connected(only.id, HOME, omen.host)
    [only] = _paired()
    assert seen == [(old, machines.secret(only, "token"))] and machines.owed(only) == [] and only.stale == ()
    assert proof.prove(HOME, old) == "revoked" and len(omen.rows()) == 1


def test_an_id_that_is_only_said_takes_no_entry_over(cfg, network):
    omen, friend = Computer("Omen"), Computer("Friend")
    network[HOME], network[AWAY] = omen, friend
    known = actions._connect(omen.link(HOME), "")
    other = actions._connect(friend.link(AWAY), "")
    token = machines.secret(known, "token")
    friend.host = {**friend.host, "id": omen.host["id"], "machine": omen.host["machine"]}
    # It lists the credentials of others too: neither is a proof.
    friend.auth.devices._devices[proof.row_of(token)] = friend.auth.devices._devices[
        machines.secret(other, "token").split(".")[1]]
    _connected(other.id, AWAY, friend.host)
    assert [machine.id for machine in _paired()] == [known.id, other.id]

    machines.delete_machine(other.id)
    new, replaces = actions._connect_new(friend.link(AWAY), "")
    assert new.id != known.id and replaces.id == known.id  # The person decides.
    assert machines.secret(machines.get_machine(known.id), "token") == token
    assert not any(token in sent for _, _, sent in friend.asked)


@pytest.mark.parametrize("known", [False, True])
def test_a_computer_with_a_copied_list_of_devices_is_not_taken_for_the_first(cfg, network, known):
    omen, copy = Computer("Omen"), Computer("Omen2")
    network[HOME], network[AWAY] = omen, copy
    first = actions._connect(omen.link(HOME), "Omen")
    if not known:  # Made by an older version, and off since the update.
        machines.change_entry(first.id, lambda raw: [raw.pop(key) for key in ("host_id", "host_machine")])
    copy.auth.devices._devices.update(omen.auth.devices._devices)
    second = actions._connect(copy.link(AWAY), "")
    _connected(second.id, AWAY, copy.host)
    assert [machine.id for machine in _paired()] == [first.id, second.id]
    omen.version = "1.16.0"  # The first may be too old to prove itself: what the copy proves says nothing of it.
    assert proof.prove(AWAY, machines.secret(first, "token")) == "paired"
    assert peer.reachable(machines.get_machine(first.id)) == (HOME, "") and len(omen.rows()) == 1


@pytest.mark.parametrize("how", ["removed", "paired again", "merged"])
def test_a_copied_data_folder_ends_no_credential_of_the_first(cfg, network, monkeypatch, how):
    """The copy speaks first, so Omen cannot tell it: this computer has noted whom the credential was given to."""
    omen, _ = _double(network)
    for name in ("192", "192-2"):
        peer.note_holder(machines.get_machine(name))
    tokens = [machines.secret(machine, "token") for machine in _paired()]
    monkeypatch.setattr(here, "hardware_id", lambda: "another-computer")
    if how == "removed":
        assert [actions._delete_machine(name) for name in ("192", "192-2")] == [True, True]
    elif how == "paired again":
        own = actions._connect(omen.link(HOME), "")
        assert not peer.is_copied(own) and own.stale == ()
        _connected(own.id, HOME, omen.host)
    else:
        _connected("192", HOME, omen.host)
    assert [proof.prove(HOME, token) for token in tokens] == ["paired", "paired"]


@pytest.mark.parametrize("before, after", [("1.16.0", "new"), ("new", "1.16.0")])
def test_an_address_given_to_another_computer_leaves_the_first_its_entry(cfg, network, before, after):
    omen = network[HOME] = Computer("Omen", version=before)
    first = actions._connect(omen.link(HOME), "Omen")
    token = machines.secret(first, "token")
    studio = network[HOME] = Computer("Studio", version=after)
    second, replaces = actions._connect_new(studio.link(HOME), "")
    assert second.id != first.id and machines.secret(machines.get_machine(first.id), "token") == token
    # Whether the older one is this computer cannot be known: the person is asked.
    assert (replaces is not None) is (before == "1.16.0")


def test_two_profiles_with_one_id_stay_two(cfg, network):
    """The data folder of the development version was made from the usual one's."""
    ports = ("http://mac.local:18100", "http://mac.local:18109")
    usual, dev = Computer("Mac", machine="hw"), Computer("Mac", machine="hw", profile="Dev")
    network.update(zip(ports, (usual, dev), strict=True))
    dev.host["id"] = usual.host["id"]
    first = actions._connect(usual.link(ports[0]), "")
    dev.auth.devices._devices.update(usual.auth.devices._devices)
    second, replaces = actions._connect_new(dev.link(ports[1]), "")
    assert first.id != second.id and replaces is None
    for machine, route in ((first, ports[0]), (second, ports[1])):
        _connected(machine.id, route, network[route].host)
    assert [(machine.name, machine.public().get("host_profile")) for machine in _paired()] == [
        ("Mac", None), ("Mac (Dev)", "dev")]


@pytest.mark.parametrize("keys, left", [(("K", "L"), 2), (("K", "K"), 1), (("K", ""), 1)])
def test_a_key_of_its_own_makes_an_entry_another_computer(cfg, network, monkeypatch, keys, left):
    """Two entries that one computer can prove are one, unless each has proved another key."""
    monkeypatch.setattr("openprogram.interfaces.server.device_doors.is_here", lambda url: url in (HOME, AWAY))
    omen = network[HOME] = network[AWAY] = Computer("Omen")
    first = actions._connect(omen.link(HOME), "", mine=False)
    other, token = omen.auth.devices.redeem(omen.auth.devices.create_pairing()[0])
    second = machines.save_machine({"name": "Den", "connection": {
        "kind": "openprogram", "url": AWAY, "token": token, "device_id": other.id}})
    for machine, key in zip((first, second), keys, strict=True):
        machines.change_entry(machine.id, lambda raw, key=key: raw.update(key=key, host_id=omen.host["id"]))
    _connected(second.id, AWAY, omen.host)
    kept = _paired()
    # "Only this computer" is an answer that no edit and no merge loses.
    assert len(kept) == left and kept[0].mine is False and kept[0].key == "K"
    assert machines.save_machine({**kept[0].public(), "name": "Den"}).mine is False


def test_two_pairings_at_once_leave_one_row_there(cfg, network, monkeypatch):
    omen = network[HOME] = Computer("Omen")
    actions._connect(omen.link(HOME), "")
    pages = [omen.link(HOME), omen.link(HOME)]
    redeem, both, one = peer.redeem, threading.Barrier(2, timeout=30), threading.Lock()

    def redeemed(link, **asked):
        with one:
            paired = redeem(link, **asked)
        both.wait()  # Neither goes on before the other has its credential too.
        return paired

    monkeypatch.setattr(peer, "redeem", redeemed)
    pairing = [threading.Thread(target=actions._connect, args=(link, "")) for link in pages]
    for thread in pairing:
        thread.start()
    for thread in pairing:
        thread.join()
    [only] = _paired()
    _connected(only.id, HOME, omen.host)
    [only] = _paired()
    assert omen.rows() == [only.connection.get("device_id")] and peer.reachable(only) == (HOME, "")


def test_removing_a_computer_that_dropped_this_one_says_so(cfg, network):
    omen = network[HOME] = Computer("Omen", version="1.16.0")
    machine = actions._connect(omen.link(HOME), "")
    omen.auth.devices.revoke(machine.connection.get("device_id"))
    assert actions._delete_machine(machine.id) is True and _paired() == []


def test_an_entry_whose_credential_was_ended_there_joins_the_other(cfg, network):
    omen, _ = _double(network)
    omen.auth.devices.revoke(machines.get_machine("192-2").connection.get("device_id"))
    _connected("192", HOME, omen.host)
    [only] = _paired()
    assert (only.id, only.also, only.stale) == ("192", ("192-2",), ()) and peer.reachable(only) == (HOME, "")


def test_an_entry_without_an_id_is_offered_when_its_computer_is_paired_elsewhere(cfg, network):
    omen = network[HOME] = Computer("Omen", version="1.16.0")
    old = actions._connect(omen.link(HOME), "")
    omen.version = "new"
    omen.auth.devices.revoke(old.connection.get("device_id"))
    network[AWAY] = network.pop(HOME)
    new, replaces = actions._connect_new(omen.link(AWAY), "")
    assert replaces.id == old.id
    kept = actions._merge_machines(old.id, new.id)
    assert _paired() == [kept] and peer.reachable(kept) == (AWAY, "") and len(omen.rows()) == 1


def test_only_the_expected_computer_is_kept(cfg, network):
    omen = network[HOME] = Computer("Omen")
    with pytest.raises(peer.PairingError):
        peer.pair_link(omen.link(HOME), "id-studio")
    assert _paired() == [] and omen.rows() == []
    assert peer.pair_link(omen.link(HOME), omen.host["id"]).host_id == omen.host["id"]
