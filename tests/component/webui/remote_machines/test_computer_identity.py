"""The permanent identity of an OpenProgram and of the computer it runs on."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from openprogram.host import machines
from openprogram.host._platform import keychain
from openprogram.host.machines import here
from openprogram.interfaces.server import handshake
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.remote_machines import links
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
        assert set(host) == {"id", "machine", "name", "system"}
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


def _pair(monkeypatch, url: str, token: str, host_id: str = ""):
    answer = {"url": url, "routes": [], "token": token, "device_id": token[-1] * 16}
    monkeypatch.setattr("openprogram.host.machines.peer.redeem",
                        lambda link, own_port=None: {**answer, "host_id": host_id} if host_id else answer)
    return actions._connect("link", "")


def test_a_computer_paired_again_at_another_address_keeps_its_entry(monkeypatch, tmp_path):
    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf-8")
    for name in ("openprogram.state.paths.get_config_path", "openprogram.state.user.config.get_config_path"):
        monkeypatch.setattr(name, lambda: Path(config))
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(machines, "_remove_instances_later", lambda machine_id: None)

    first = _pair(monkeypatch, "http://studio.local:18100", "opd1.a", "id-studio")
    links._note_host(first, {"name": "Studio", "system": "macos", "id": "id-studio"})
    assert machines.get_machine(first.id).public()["host_id"] == "id-studio"

    again = _pair(monkeypatch, "http://192.168.1.30:18100", "opd1.b", "id-studio")
    assert (again.id, again.name, again.host_id) == (first.id, "Studio", "id-studio")
    # Its old address, given to another computer since, is not taken for it.
    other = _pair(monkeypatch, "http://192.168.1.30:18100", "opd1.c", "id-omen")
    assert other.id != first.id
    # A Worker that says no identity is known by its address, as before.
    links._note_host(other, {"name": "Omen", "system": "windows", "id": "id-omen"})
    machines.delete_machine(first.id)
    assert _pair(monkeypatch, "http://192.168.1.30:18100", "opd1.d").id == other.id
