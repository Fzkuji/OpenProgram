"""A device of the owner's list gets a credential without a code; anybody else gets nothing."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.testclient import TestClient

from openprogram.host.my_devices import facts, key, rules, store
from openprogram.interfaces.server import device_doors
from openprogram.interfaces.server.device_access import DeviceRegistry
from openprogram.interfaces.server.ws_protocol import REMOTE_HOP_HEADER
from tests.component.webui.owner_auth.test_device_pairing import LAN_ORIGIN, _app, _state

MAC = "b" * 32


class Other:
    """Another device: its key and what it signs."""

    def __init__(self, kind: str = "computer", name: str = "Mac") -> None:
        self.private = Ed25519PrivateKey.generate()
        self.key = key.b64(self.private.public_key().public_bytes_raw())
        self.kind, self.name = kind, name

    def sign(self, purpose: str, *fields: str) -> str:
        return key.b64(self.private.sign(key.signed_bytes(purpose, *fields)))

    def seal(self, type: str, body: dict) -> dict:
        text = json.dumps(body)
        return {"b": key.b64(text.encode()), "s": self.sign(type, text)}

    def card(self, **other) -> dict:
        return self.seal("card", {"v": 1, "key": self.key, "rev": 1, "label": MAC, "kind": self.kind,
                                  "name": self.name, "system": "macos", "profile": "", "owner": "", "ways": [], **other})

    def fact(self, type: str, id: str, **other) -> dict:
        """A fact this one signs for the list of the computer that is tested."""
        return self.seal("fact", {"v": 1, "t": type, "list": store.list_part()["id"], "id": id, "on": self.key,
                                  "by": self.key, "at": int(time.time()), "n": secrets.token_hex(8), "re": [],
                                  **({"kind": "computer"} if type == "add" else {}), **other})


@pytest.fixture
def devices(tmp_path, monkeypatch) -> DeviceRegistry:
    from openprogram.state.user.config import update_config

    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    update_config(lambda config: config.update(web={"allowed_origins": [LAN_ORIGIN]}))
    return DeviceRegistry(tmp_path / "web" / "devices.json")


@pytest.fixture
def client(devices):
    with TestClient(_app(_state(devices)), base_url=LAN_ORIGIN) as client:
        yield client


def _hello(client, device: Other, at: str = LAN_ORIGIN, **other):
    return client.post("/api/auth/hello", json={"v": 1, "key": device.key, "nonce": key.b64(b"a" * 32), "at": at, **other})


def _question(client, device: Other, **changed) -> dict:
    """What ``device`` sends to join, once it has checked whom it has reached."""
    said = _hello(client, device).json()
    fields = (device.key, said["key"], key.b64(b"a" * 32), said["nonce"], LAN_ORIGIN)
    assert key.check(said["key"], said["sig"], "hello", *fields)
    return {"v": 1, "key": device.key, "nonce": said["nonce"], "sig": device.sign("join", *fields),
            "card": device.card(), "facts": [], **changed}


def _join(client, device: Other, **changed):
    return client.post("/api/auth/join", json=_question(client, device, **changed))


def _add(device: Other) -> None:
    store.write(rules.make_add(store.load(), device.key, device.kind, key.public()))


def _refusal(response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]


def _kept() -> str:
    """All that this computer keeps about devices."""
    return json.dumps(store._read(), sort_keys=True)


def test_two_computers_that_were_never_paired_open_each_other(client, devices):
    """Omen added the Mac; the Mac shows this computer what Omen signed."""
    omen, mac = Other(name="Omen"), Other()
    _add(omen)
    assert _refusal(_join(client, mac)) == (403, "not_in_list")
    paired = _join(client, mac, facts=[omen.fact("add", mac.key)]).json()

    assert mac.key in rules.devices_in(store.load())
    assert store.cards()[mac.key]["name"] == "Mac"
    [row] = devices.rows_of_key(mac.key)
    assert (row["id"], row["mine"], row["member"], row["kind"], row["label"]) == (
        paired["device_id"], True, MAC, "computer", "OpenProgram on Mac")
    assert paired["name"] and paired["host"]["id"]
    _, card = facts.open_(facts.CARD, paired["card"])
    assert card["key"] == key.public() and [way["url"] for way in card["ways"]] == [LAN_ORIGIN]
    got = client.get("/api/x", headers={"Authorization": f"Bearer {paired['token']}"}).json()
    assert got == {"tier": "owner", "device": paired["device_id"]}


def test_a_new_credential_ends_the_earlier_ones_once_it_is_used(client, devices):
    mac, ended = Other(), []
    _add(mac)
    old, old_token = devices.redeem(devices.create_pairing()[0])
    other, other_token = devices.redeem(devices.create_pairing()[0])
    assert devices.bind_key(old.id, mac.key) == "new"
    devices.watch(old.id, lambda: ended.append(old.id))
    token = _join(client, mac).json()["token"]
    assert devices.verify(old_token) and not ended, "the answer may never have arrived"
    # Another Worker on the same folder sees the first use.
    assert DeviceRegistry(devices._path).verify(token)
    assert devices.verify(old_token) is None and ended == [old.id]
    assert devices.verify(token) and devices.verify(other_token) == other.id


def test_a_computer_that_has_left_says_that_its_earlier_key_is_given_up(client):
    device, old = Other(), key.public()
    assert "given_up" not in _hello(client, device).json()
    key.renew()
    said = _hello(client, device).json()
    assert said["key"] == key.public() != old and key.gave_up(old, said["given_up"])


def test_an_address_that_is_not_this_computers_is_refused(client, devices):
    """A computer that sits at an old address passes the question on, and is found out."""
    mac = Other()
    elsewhere = "http://192.168.1.99:18100"
    assert _refusal(_hello(client, mac, at=elsewhere)) == (421, "not_this_address")
    assert _refusal(_hello(client, mac, at="http://localhost:18100")) == (421, "not_this_address")

    row, token = devices.redeem(devices.create_pairing()[0])
    asked = {"nonce": "A" * 43, "device": row.id}

    def ask(**at):
        return client.get("/api/auth/challenge", params={**asked, **at})

    assert _refusal(ask(at=elsewhere)) == _refusal(ask(at="")) == (421, "not_this_address")
    here, before = ask(at=LAN_ORIGIN).json(), ask().json()
    assert here["device"] == before["device"] == "paired"
    secret = hashlib.sha256(token.rsplit(".", 1)[1].encode()).digest()
    message = b"openprogram-device-challenge-v1\0" + b"\0" * 32 + b"\0paired"
    for answer, bytes_ in ((before, message), (here, message + b"\0" + LAN_ORIGIN.encode())):
        proof = base64.urlsafe_b64encode(hmac.digest(secret, bytes_, "sha256")).rstrip(b"=").decode()
        assert answer["proof"] == proof
    assert client.get("/api/auth/challenge", params={**asked, "at": LAN_ORIGIN, "revision": ""}).status_code == 400


def test_a_stranger_leaves_no_trace(client, devices, monkeypatch):
    omen, mac, thief = Other(name="Omen"), Other(), Other(name="Thief")
    _add(omen)
    before = _kept()
    valid = [omen.fact("add", mac.key)]
    for changed, answer in (
        ({}, (403, "not_in_list")),
        # Somebody else's facts are good, but not about it; its own count for nothing.
        ({"facts": valid}, (403, "not_in_list")),
        ({"facts": [thief.fact("add", thief.key)]}, (403, "not_in_list")),
        # Somebody else's key, card or number.
        ({"key": mac.key, "facts": valid}, (401, "join_rejected")),
        ({"card": mac.card()}, (401, "join_rejected")),
        ({"card": thief.card(v=2)}, (401, "join_rejected")),
        ({"card": None}, (401, "join_rejected")),
        ({"nonce": _question(client, mac)["nonce"]}, (401, "join_rejected")),
        ({"nonce": "A" * 43}, (401, "join_rejected")),
        ({"nonce": 7}, (401, "join_rejected")),
        ({"sig": thief.sign("hello", "x")}, (401, "join_rejected")),
        ({"facts": {}}, (401, "join_rejected")),
        ({"v": 2}, (401, "join_rejected")),
    ):
        assert _refusal(_join(client, thief, **changed)) == answer, changed
    question = _question(client, mac, facts=valid)
    monkeypatch.setattr(device_doors.time, "time", lambda now=time.time(): now + device_doors.ANSWER_SECONDS + 5)
    assert _refusal(client.post("/api/auth/join", json=question)) == (401, "join_rejected"), "too late"
    assert _kept() == before and devices.list() == []


def test_a_number_is_used_once(client, devices):
    mac = Other()
    _add(mac)
    question = _question(client, mac)
    assert client.post("/api/auth/join", json=question).status_code == 200
    assert _refusal(client.post("/api/auth/join", json=question)) == (401, "join_rejected")
    assert len(devices.list()) == 1


def test_this_computer_does_not_join_itself(client, devices):
    me, own = key.public(), Other()
    _add(own)
    said = _hello(client, SimpleNamespace(key=me)).json()
    question = {"v": 1, "key": me, "nonce": said["nonce"], "facts": [],
                "sig": key.sign("join", me, me, key.b64(b"a" * 32), said["nonce"], LAN_ORIGIN),
                "card": store.own_card({"id": MAC, "kind": "computer", "name": "Here"}, [])}
    assert _refusal(client.post("/api/auth/join", json=question)) == (401, "join_rejected")


def test_a_phone_nobody_saw_for_a_month_pairs_again(client, devices, monkeypatch):
    # What it is, the list says: it may call itself a computer, which is never forgotten.
    phone = Other(kind="phone", name="iPhone")
    _add(phone)
    assert _join(client, phone, card=phone.card(kind="computer")).status_code == 200
    assert [row["kind"] for row in devices.list()] == ["phone"]
    before, now = _kept(), time.time() + 31 * store.DAY
    monkeypatch.setattr(store.time, "time", lambda: now)
    assert _refusal(_join(client, phone)) == (403, "pair_again")
    assert _kept() == before


def test_a_device_of_somebody_else_never_joins(client, devices):
    team = Other(name="Build server")
    _add(team)
    assert _refusal(_join(client, team, card=team.card(owner="team:1"))) == (403, "not_in_list")
    # Nor when it leaves that out of the card it shows.
    store.put_card(team.card(owner="team:1", rev=2))
    assert _refusal(_join(client, team)) == (403, "not_in_list")
    assert devices.list() == []


def test_a_removed_device_is_told_who_removed_it(client, devices):
    mac = Other()
    _add(mac)
    assert _join(client, Other()).json() == {"error": "not_in_list", "facts": []}
    store.write(rules.make_remove(store.load(), mac.key, key.public()))
    refused = _join(client, mac)
    assert _refusal(refused) == (403, "not_in_list") and devices.list() == []
    told = {facts.open_(facts.FACT, envelope)[1]["t"]: envelope for envelope in refused.json()["facts"]
            if facts.body(facts.FACT, envelope)["id"] == mac.key}
    assert facts.body(facts.FACT, told["remove"])["on"] == key.public()


def test_a_device_removed_while_it_joins_gets_nothing(client, devices, monkeypatch):
    mac = Other()
    _add(mac)
    add_row = devices.add_row

    def removed_first(*args, **named):
        store.write(rules.make_remove(store.load(), mac.key, key.public()))
        return add_row(*args, **named)

    monkeypatch.setattr(devices, "add_row", removed_first)
    assert _refusal(_join(client, mac)) == (403, "not_in_list")
    assert devices.list() == []


@pytest.mark.parametrize("path", sorted(device_doors.DOORS))
def test_the_doors_answer_only_a_device_that_asks_itself(client, path):
    asked = {"v": 1, "key": Other().key, "nonce": key.b64(b"a" * 32), "at": LAN_ORIGIN}
    assert _refusal(client.post(path, json=asked, headers={REMOTE_HOP_HEADER: "1"})) == (403, "passage_not_served")
    assert client.post(path, json=asked, headers={"origin": LAN_ORIGIN}).status_code == 400
    assert client.get(path).status_code == 400
    for body in (b"", b"[]", b'{"v":1,"v":1}', b"[" * device_doors.DOORS[path][1]):
        assert client.post(path, content=body).status_code in (400, 401)
    assert client.post(path, json={**asked, "more": "x" * device_doors.DOORS[path][1]}).status_code == 400
    for wrong in ({"key": "x"}, {"nonce": "short"}, {"at": None}, {"at": "x\ny"}, {"v": True + 1}):
        assert client.post("/api/auth/hello", json={**asked, **wrong}).status_code in (400, 421)
