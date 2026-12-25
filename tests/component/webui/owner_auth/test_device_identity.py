"""A paired device says which one it is; the entry keeps it and gives it no rights."""
from __future__ import annotations

import contextlib
import hashlib
import json
from pathlib import Path

import pytest
from websockets.sync.client import connect

from openprogram.host.my_devices.key import b64
from openprogram.interfaces.server import rbac
from openprogram.interfaces.server.device_access import (
    IDLE_LIMIT_SECONDS,
    PAIRING_TTL_SECONDS,
    DeviceRegistry,
    rights_of,
)
from openprogram.interfaces.server.ws_protocol import REMOTE_HOP_HEADER
from openprogram.operations.mesh.relay_rpc import allowed_permission_for_ws_action
from tests.support.live_worker import live_worker

STUDIO, OMEN, PHONE = "a" * 32, "b" * 32, "c" * 32
KEYS = [b64(bytes([number]) * 32) for number in range(3)]


class Clock:
    now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "web" / "devices.json"


def _pair(registry: DeviceRegistry, **asked):
    return registry.redeem(registry.create_pairing()[0], **asked)


def test_the_id_is_written_once_and_ends_no_other_entry(path):
    registry = DeviceRegistry(path)
    first, second, web = _pair(registry)[0].id, _pair(registry)[0].id, _pair(registry, browser=True)[0].id
    assert registry.identify(first, STUDIO, "computer") == "new"
    written = path.read_bytes()
    assert registry.identify(first, STUDIO, "computer") == "same"
    assert registry.identify(first, OMEN, "phone") == "different"
    assert registry.identify(web, STUDIO, "computer") == "different"
    assert registry.identify("0" * 16, STUDIO, "computer") == "different"
    assert path.read_bytes() == written

    # The same device paired twice: both entries stay until it ends one itself.
    assert registry.identify(second, STUDIO, "computer") == "new"
    again = DeviceRegistry(path)
    assert [row["id"] for row in again.rows_of(STUDIO)] == [first, second]
    assert again.rows_of("") == [] and again.row("0" * 16) is None
    assert [(d["kind"], d["member"]) for d in again.list()] == [
        ("computer", STUDIO), ("computer", STUDIO), ("browser", "")]
    assert again.set_mine(first, False) and again.row(first)["mine"] is False
    assert again.row(second)["mine"] is None


def test_a_proved_key_is_written_once_and_gives_no_rights(path):
    registry = DeviceRegistry(path)
    first, second, web = _pair(registry)[0].id, _pair(registry)[0].id, _pair(registry, browser=True)[0].id
    assert registry.bind_key(first, KEYS[0]) == "new" and registry.bind_key(second, KEYS[0]) == "new"
    written = path.read_bytes()
    assert registry.bind_key(first, KEYS[0]) == "same"
    # Another key, a browser, an entry that is gone, and what is no key.
    for row, key in ((first, KEYS[1]), (web, KEYS[0]), ("0" * 16, KEYS[0]), (web, "short"), (web, "")):
        assert registry.bind_key(row, key) == "different"
    assert path.read_bytes() == written
    again = DeviceRegistry(path)
    assert [row["id"] for row in again.rows_of_key(KEYS[0])] == [first, second]
    assert again.rows_of_key("") == [] and again.row(first)["mine"] is None

    owner = {"speaker_kind": "owner"}
    assert rights_of(again.row(first), owner) == owner and rights_of(again.row("0" * 16), owner) is None


def test_the_versions_of_one_computer_are_told_apart(path):
    """1.16.1 labelled both alike; and one id when the data folder of one was made from the other's."""
    registry = DeviceRegistry(path)
    usual, dev, typed = (_pair(registry, label_hint=label)[0].id
                         for label in ("OpenProgram on Mac", "OpenProgram on Mac", "Workshop"))
    assert registry.identify(usual, STUDIO, "computer", name="Mac") == "new"
    # The credential itself was copied with the folder.
    assert registry.identify(usual, STUDIO, "computer", profile="dev", name="Mac (Dev)") == "different"
    assert registry.identify(dev, STUDIO, "computer", profile="dev", name="Mac (Dev)") == "new"
    assert registry.identify(typed, OMEN, "computer", profile="dev", name="Omen (Dev)") == "new"
    assert [(row["label"], row["profile"]) for row in DeviceRegistry(path).list()] == [
        ("OpenProgram on Mac", ""), ("OpenProgram on Mac (Dev)", "dev"), ("Workshop", "dev")]


def test_the_command_lists_a_device_once_and_revokes_it_whole(monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.background_processes import web_devices

    def row(name, used, **more):
        return {"id": name * 16, "label": "OpenProgram on Mac", "last_used_at": used, "member": "", **more}

    rows = [row("1", 1, member=STUDIO, profile=""), row("2", 2, member=STUDIO, profile=""),
            row("3", 3, member=STUDIO, profile="dev"), row("4", 4), row("5", 5)]
    asked = []

    def request(_endpoint, method, path, body=None):
        asked.append((method, path.rpartition("/")[2]))
        return (200, {"devices": rows}) if method == "GET" else (204, None)

    monkeypatch.setattr(web_devices.worker_client, "require_backend_endpoint", lambda: "worker")
    monkeypatch.setattr(web_devices.worker_client, "request", request)
    assert web_devices.cmd_web_devices(None, None, as_json=False) == 0
    assert [line[0] for line in capsys.readouterr().out.splitlines()[1:]] == ["5", "4", "3", "2"]
    assert web_devices.cmd_web_devices("revoke", "2" * 16, as_json=False) == 0
    assert [target for method, target in asked if method == "DELETE"] == ["1" * 16, "2" * 16]
    asked.clear()
    assert web_devices.cmd_web_devices("revoke", "4" * 16, as_json=False) == 0
    assert [target for method, target in asked if method == "DELETE"] == ["4" * 16]
    assert "all your devices" not in capsys.readouterr().out

    # One of my devices is removed from all with its first entry; the others are gone by then.
    rows[:] = [row("1", 1, member=STUDIO, mine=True), row("2", 2, member=STUDIO, mine=True)]
    left = [(204, None), (404, None)]
    monkeypatch.setattr(web_devices.worker_client, "request", lambda _endpoint, method, _path, body=None: (
        (200, {"devices": rows}) if method == "GET" else left.pop(0)))
    assert web_devices.cmd_web_devices("revoke", "2" * 16, as_json=False) == 0
    assert "removed from all your devices" in capsys.readouterr().out
    left[:] = [(409, None), (409, None)]
    assert web_devices.cmd_web_devices("revoke", "2" * 16, as_json=False) == 1
    assert "full" in capsys.readouterr().err


def test_an_entry_with_a_malformed_optional_field_keeps_its_place(path):
    registry = DeviceRegistry(path)
    device, credential = _pair(registry)
    assert "member" not in path.read_text(encoding="utf-8"), "an entry that said nothing is stored as before"
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["devices"][0].update(kind=["computer"], member="short", mine="yes", maker=7, profile=3, key="short",
                                joined=1, unknown={})
    path.write_text(json.dumps(stored), encoding="utf-8")
    read = DeviceRegistry(path)
    assert read.verify(credential) == device.id
    row = read.row(device.id)
    assert (row["kind"], row["member"], row["mine"], row["maker"], row["key"]) == ("", "", None, None, "")


def test_only_a_computer_that_lasts_is_kept_while_it_is_off(path):
    clock = Clock()
    registry = DeviceRegistry(path, clock=clock)
    credentials = {}
    # "copy" says the id of the Studio and has another key: the id is only a statement.
    for name, member, kind, key in (("old", STUDIO, "computer", KEYS[0]), ("studio", STUDIO, "computer", KEYS[0]),
                                    ("copy", STUDIO, "computer", KEYS[1]), ("omen", OMEN, "computer", ""),
                                    ("phone", PHONE, "phone", KEYS[2])):
        device, credentials[name] = _pair(registry)
        registry.identify(device.id, member, kind)
        assert registry.bind_key(device.id, key) == ("new" if key else "different")
        clock.now += 1
    registry.set_lasting(lambda key: key in (KEYS[0], KEYS[2], ""))
    clock.now += 2 * IDLE_LIMIT_SECONDS
    nonce = "A" * 43
    assert {name: registry.prove(token.split(".")[1], nonce)[0] for name, token in credentials.items()} == {
        "old": "revoked", "studio": "paired", "copy": "revoked", "omen": "revoked", "phone": "revoked"}
    assert registry.verify(credentials["studio"])
    assert [row["id"] for row in registry.list()] == [credentials["studio"].split(".")[1]]


def test_what_a_code_did_is_undone_by_its_hash_for_ten_minutes(path):
    clock = Clock()
    registry = DeviceRegistry(path, clock=clock)
    codes = [registry.create_pairing()[0] for _ in range(3)]
    made, late = registry.redeem(codes[0])[0], registry.redeem(codes[1])[0]
    hashes = [hashlib.sha256(code.encode()).hexdigest() for code in codes]
    assert registry.undo_code(hashes[0]) is True and registry.row(made.id) is None
    assert registry.undo_code(hashes[0]) is False
    assert registry.undo_code(hashes[2]) is True and registry.redeem(codes[2]) is None
    clock.now += PAIRING_TTL_SECONDS
    assert registry.undo_code(hashes[1]) is False and registry.row(late.id)


def test_a_paired_device_says_who_it_is_to_a_worker(tmp_path):
    with live_worker(tmp_path) as worker:
        registry = DeviceRegistry(worker.state_dir / "web" / "devices.json")

        def say(token: str, member: str, kind: str, headers: dict | None = None) -> tuple[dict, dict | None]:
            """The ``host`` of the Worker, and its answer when it gives one."""
            with contextlib.closing(connect(
                    worker.url.replace("http", "ws", 1) + "/ws", max_size=None, proxy=None,
                    additional_headers={"Authorization": f"Bearer {token}", **(headers or {})})) as socket:
                server = json.loads(socket.recv(timeout=20))["server"]
                assert "my_devices" in server["capabilities"]
                socket.send(json.dumps({"action": "my_devices", "request_id": "r1", "later": {},
                                        "me": {"id": member, "kind": kind, "name": "Omen", "later": 1}}))
                # Answered in order: what follows the answer to this read is not coming.
                socket.send(json.dumps({"action": "list_machines", "request_id": "r2"}))
                while True:
                    frame = json.loads(socket.recv(timeout=20))
                    if frame["type"] == "machines" and frame["data"].get("request_id") == "r2":
                        return server["host"], None
                    if frame["type"] in ("my_devices", "operation_error"):
                        return server["host"], frame

        omen, token = _pair(registry)
        through_a_passage = {REMOTE_HOP_HEADER: "1"}
        host, answer = say(token, OMEN, "computer", through_a_passage)
        assert answer == {"type": "my_devices", "data": {
            "me": {**host, "kind": "computer"}, "request_id": "r1", "action": "my_devices"}}
        assert registry.row(omen.id)["member"] == OMEN

        # A phone's frame that came through a computer says nothing about the pairing of that computer.
        between, token = _pair(registry)
        assert say(token, PHONE, "phone", through_a_passage)[1]["data"]["code"] == "unauthorized"
        for member, kind in (("short", "phone"), (PHONE, "browser")):
            assert say(token, member, kind)[1]["data"]["code"] == "invalid_request"
        assert registry.row(between.id)["member"] == ""
        assert say(token, PHONE, "phone")[1]["type"] == "my_devices"
        assert registry.row(between.id)["kind"] == "phone"

        # The owner at this computer is no paired device.
        assert say(worker.token, STUDIO, "computer")[1] is None
        assert registry.rows_of(STUDIO) == []

        key, _ = rbac.get_api_key_store().issue_key("ci", role="owner", scopes=("*",))
        assert say(key, STUDIO, "computer")[1]["data"]["code"] == "unauthorized"


def test_a_mesh_peer_has_no_part_in_the_list_of_my_devices():
    for action in ("my_devices", "my_devices_edit", "my_devices_view"):
        assert allowed_permission_for_ws_action(action) is None


def test_a_worker_says_its_profile(monkeypatch):
    from openprogram.interfaces.server import handshake

    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    assert handshake.host_identity()["profile"] == handshake.device_identity()["profile"] == ""
    monkeypatch.setenv("OPENPROGRAM_PROFILE", "dev")
    assert handshake.host_identity()["profile"] == handshake.device_identity()["profile"] == "dev"
