"""One device is one entry, on both sides, with a real Worker.

Omen is the production Worker on a loopback port. The computers that pair with
it are this process too: the page of a computer asks its Worker for
``connect_openprogram``, and that Worker's own connection
(``remote_machines/links.py``) signs in to Omen. ``Computers.sit_at`` says which
computer that is: each has its own configuration, credentials and permanent id.
"""
from __future__ import annotations

import contextlib
import json
import shutil
import time

import httpx
import pytest
from websockets.sync.client import connect

from openprogram.host import machines
from openprogram.host.machines import here, peer, proof
from openprogram.interfaces.server import handshake
from openprogram.interfaces.server.remote_machines import links
from openprogram.interfaces.server.websocket_actions import my_devices  # noqa: F401  keeps Omen's own identity
from tests.support.live_worker import live_worker

MAC, DEV, COPY, PHONE = "a" * 32, "d" * 32, "c" * 32, "f" * 32


def until(ready, what: str):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if found := ready():
            return found
        time.sleep(0.02)
    raise AssertionError(f"not reached: {what}")


class Computers:
    def __init__(self, omen, root, patch):
        self.omen, self.root = omen, root
        self.me: dict = {}
        patch.setattr(handshake, "device_identity", lambda: self.me)
        patch.setattr(peer, "device_label", lambda: f"OpenProgram on {self.me['name']}")
        patch.setattr(peer, "holder", lambda: f"{self.me['machine']}/{self.me['profile']}")
        patch.setattr(here, "is_this_computer", lambda host: False)
        patch.setattr("openprogram.state.user.config.get_config_path", lambda: self.folder / "config.json")
        patch.setattr(machines, "_secrets_path", lambda machine_id: self.folder / "auth" / f"{machine_id}.json")

    @property
    def folder(self):
        return self.root / (self.me.get("name") or "nobody")

    def sit_at(self, name: str, member: str, machine: str, profile: str = "") -> None:
        self.me = {}  # Nobody's: every connection ends before the next computer is started.
        links.sync()
        until(lambda: not links._tasks, "no connection is left")
        self.me = {"id": member, "kind": "computer", "name": name, "system": "macos", "machine": machine,
                   "profile": profile}
        self.folder.mkdir(exist_ok=True)
        links.sync()

    def ask_own_worker(self, action: str, **fields) -> dict:
        """What this computer's page asks its Worker."""
        with self.socket(self.omen.token) as socket:
            socket.send(json.dumps({"action": action, "request_id": "r", **fields}))
            while True:
                data = json.loads(socket.recv(timeout=30)).get("data")
                if isinstance(data, dict) and data.get("request_id") == "r":
                    return data

    def pair(self) -> str:
        """Pair with Omen by a new link; returns the credential, once the connection has said who it is."""
        answer = self.ask_own_worker("connect_openprogram", link=peer.build_link([self.omen.url], self.code()))
        assert answer["ok"], answer
        token = machines.secret(machines.get_machine(answer["id"]), "token")
        until(lambda: self.row(token).get("member") == self.me["id"], "Omen knows the computer")
        return token

    def socket(self, token: str):
        return contextlib.closing(connect(self.omen.url.replace("http", "ws", 1) + "/ws", max_size=None, proxy=None,
                                          additional_headers={"Authorization": f"Bearer {token}"}))

    def http(self, method: str, path: str, token: str = "", **sent) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return httpx.request(method, self.omen.url + path, headers=headers, trust_env=False, timeout=30, **sent)

    def code(self) -> str:
        return self.http("POST", "/api/auth/pairings", self.omen.token, json={}).json()["code"]

    def rows(self) -> list[dict]:
        """Omen's list of devices."""
        return self.http("GET", "/api/auth/devices", self.omen.token).json()["devices"]

    def row(self, token: str) -> dict:
        return next((row for row in self.rows() if row["id"] == proof.row_of(token)), {})

    def listed(self) -> list[tuple[str, str, str]]:
        return sorted((row["label"], row["kind"], row["member"]) for row in self.rows())

    def refused(self, token: str) -> bool:
        return self.http("GET", "/api/auth/devices", token).status_code == 401


@pytest.fixture
def computers(tmp_path, monkeypatch):
    proof._recent.clear()
    with live_worker(tmp_path / "omen") as omen:
        yield Computers(omen, tmp_path, monkeypatch)
    proof._recent.clear()


def paired() -> list[machines.Machine]:
    return [machine for machine in machines.list_machines() if peer.is_paired(machine)]


def phone_pairs(computers: Computers, before: str = "") -> str:
    """What the phone app does: redeem, say who it is, end the credential it had."""
    token = computers.http("POST", "/api/auth/pair",
                           json={"code": computers.code(), "label": "OpenProgram on iPhone"}).json()["token"]
    with computers.socket(token) as socket:
        assert "my_devices" in json.loads(socket.recv(timeout=30))["server"]["capabilities"]
        socket.send(json.dumps({"action": "my_devices", "me": {
            "id": PHONE, "kind": "phone", "name": "iPhone", "system": "ios", "machine": "", "profile": ""}}))
        while json.loads(socket.recv(timeout=30))["type"] != "my_devices":
            pass
    if before:
        assert computers.http("DELETE", f"/api/auth/devices/{proof.row_of(before)}", token).status_code == 204
    return token


def test_every_device_is_one_entry_however_often_it_is_paired(computers):
    mac, dev = ("OpenProgram on Mac", "computer", MAC), ("OpenProgram on Mac (Dev)", "computer", DEV)
    phone = ("OpenProgram on iPhone", "phone", PHONE)

    computers.sit_at("Mac", MAC, "hw-mac")
    first, second = computers.pair(), computers.pair()
    assert computers.refused(first) and not computers.refused(second)
    assert computers.listed() == [mac]
    [seen] = paired()
    assert seen.stale == () and peer.reachable(seen) == (computers.omen.url, "")

    old = phone_pairs(computers)
    new = phone_pairs(computers, before=old)
    assert computers.refused(old) and not computers.refused(new)

    # The development version on the same computer is a device of its own, paired twice as well.
    computers.sit_at("Mac (Dev)", DEV, "hw-mac", "dev")
    third, fourth = computers.pair(), computers.pair()
    assert computers.refused(third) and len(paired()) == 1
    assert computers.listed() == [mac, dev, phone]

    # It ends no entry but its own when it leaves.
    [seen] = paired()
    answer = computers.ask_own_worker("delete_machine", id=seen.id)
    assert answer["ok"] and "note" not in answer
    assert computers.listed() == [mac, phone] and computers.refused(fourth) and paired() == []
    computers.sit_at("Mac", MAC, "hw-mac")
    [seen] = paired()
    assert machines.secret(seen, "token") == second and peer.reachable(seen)[0] == computers.omen.url


def test_a_copied_data_folder_gets_an_entry_of_its_own_and_ends_none(computers):
    computers.sit_at("Mac", MAC, "hw-mac")
    original = computers.pair()
    shutil.copytree(computers.folder, computers.root / "MacBook")

    computers.sit_at("MacBook", COPY, "hw-macbook")
    copy = until(lambda: next((machine for machine in paired() if machine.copy_of), None), "the copy is told")
    assert copy.public()["copy_of"] == "Mac" and computers.row(original)["member"] == MAC
    own = computers.pair()
    [only] = paired()
    assert only.copy_of == "" and only.id == copy.id
    assert not computers.refused(original) and not computers.refused(own)
    assert [member for _, _, member in computers.listed()] == [MAC, COPY]


def test_the_page_can_replace_the_entry_of_a_computer_that_lost_its_data(computers, monkeypatch):
    computers.sit_at("Mac", MAC, "hw-mac")
    computers.pair()
    [before] = paired()
    # Omen starts with an empty data folder: the same computer, another OpenProgram, and it knows nobody.
    for row in computers.rows():
        computers.http("DELETE", f"/api/auth/devices/{row['id']}", computers.omen.token)
    lost = {**handshake.host_identity(), "id": "e" * 32}
    monkeypatch.setattr(handshake, "host_identity", lambda: lost)
    answer = computers.ask_own_worker("connect_openprogram", link=peer.build_link([computers.omen.url], computers.code()))
    assert answer["replaces"] == {"id": before.id, "name": before.name} and len(paired()) == 2
    merged = computers.ask_own_worker("merge_machines", keep=before.id, gone=answer["id"])
    assert merged["ok"] and merged["id"] == before.id
    [only] = paired()
    assert only.also == (answer["id"],) and only.host_id == "e" * 32
    assert len(computers.rows()) == 1 and peer.reachable(only)[0] == computers.omen.url
