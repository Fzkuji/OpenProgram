"""The iOS client's part in the one list of a person's own devices.

The client is the one ``test_ios_send`` builds, with ``MyDevices.swift`` as the app has it. The computers here keep and
judge their list with the rules the real ones have (``openprogram.host.my_devices``), each with a key of its own.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
from http import HTTPStatus

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openprogram.host.my_devices import facts, key, rules
from tests.integration.mobile.test_ios_send import (  # noqa: F401
    CREDENTIAL,
    Phone,
    Worker,
    ack,
    again,
    client_binary,
    proof,
    pytestmark,
)
from tests.support.repository import ROOT
from tests.support.waiting import wait_until

SIGNATURES = ROOT / "tests/fixtures/my_devices/signatures.json"


class Device:
    """A key, and what it signs."""

    def __init__(self, name: str, kind: str = "computer") -> None:
        self.name, self.kind = name, kind
        self.label = hashlib.sha256(name.encode()).hexdigest()[:32]
        self._private = Ed25519PrivateKey.generate()
        self.key = key.b64(self._private.public_key().public_bytes_raw())
        self.rev = 0

    def sign(self, purpose: str, *fields: str) -> str:
        return key.b64(self._private.sign(key.signed_bytes(purpose, *fields)))

    def seal(self, type: str, body: dict) -> dict:
        text = json.dumps(body)
        return {"b": key.b64(text.encode()), "s": self.sign(type, text)}

    def card(self, *ways: str) -> dict:
        self.rev += 1
        return self.seal("card", {
            "v": 1, "key": self.key, "rev": self.rev, "label": self.label, "kind": self.kind, "name": self.name, "system": "ios",
            "profile": "", "owner": "", "ways": [{"way": "wifi", "url": way} for way in ways]})


class Computer(Worker):
    """A loopback Worker with a list. ``by_hand``: the phone was just paired with it."""

    def __init__(self, name: str, by_hand: bool = True) -> None:
        self.me = Device(name)
        self.list, self.was = "", []
        self.state = rules.State(self.me.key)
        self.held: dict[str, dict] = {}
        self.cards: dict[str, dict] = {}
        self.unaware: dict[str, list[str]] = {}
        self.news: list[dict] = []
        self.asks: list[dict] = []
        # The keys it says it has given up, each with its signature.
        self.given_up: list[dict] = []
        self.phone = ""
        # Whether the person counts this phone among their own devices; None: not asked.
        self.mine: bool | None = by_hand or None
        self.said: list[dict] = []
        # What it was asked for a credential with, and what it refuses it with.
        self.joins: list[dict] = []
        self.hellos: list[dict] = []
        self.patches: list[tuple[str, dict]] = []
        self.refuses_join: dict = {}
        self.liar: Device | None = None
        self.row = CREDENTIAL.split(".")[1]
        super().__init__(lambda cmd, number: [ack(cmd)], capabilities=("repeat_send", "my_devices", "device_keys"),
                         host={"id": self.me.label, "name": name})
        self.credential, self.proves = CREDENTIAL, "paired"
        self._inner = self.origin.rpartition(":")[2]
        self.origin = self.also()
        self.cards[self.me.key] = self.me.card(self.origin)

    def also(self) -> str:
        """Another address of this computer."""
        front = asyncio.run_coroutine_threadsafe(asyncio.start_server(self._front, "127.0.0.1", 0), self._loop).result(10)
        return f"http://127.0.0.1:{front.sockets[0].getsockname()[1]}"

    async def _front(self, reader, writer) -> None:
        """The two doors for a device it never met, which are asked with POST; the rest is the Worker's."""
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except asyncio.IncompleteReadError:
            return writer.close()
        if head.startswith(b"POST"):
            named = dict(line.lower().split(b": ", 1) for line in head.split(b"\r\n")[1:] if b": " in line)
            body = json.loads(await reader.readexactly(int(named[b"content-length"])))
            status, said = self._door(head.split()[1].decode(), body, f"http://{named[b'host'].decode()}")
            text = json.dumps(said).encode()
            writer.write(f"HTTP/1.1 {status} {HTTPStatus(status).phrase}\r\nContent-Type: application/json\r\nContent-Length: {len(text)}\r\n"
                         "Connection: close\r\n\r\n".encode() + text)
            await writer.drain()
            return writer.close()
        if head.startswith(b"PATCH"):
            named = dict(line.lower().split(b": ", 1) for line in head.split(b"\r\n")[1:] if b": " in line)
            length = int(named.get(b"content-length", b"0"))
            body = json.loads(await reader.readexactly(length)) if length else {}
            self.patches.append((head.split()[1].decode(), body))
            writer.write(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return writer.close()
        within, out = await asyncio.open_connection("127.0.0.1", int(self._inner))
        out.write(head)

        async def pass_on(source, to) -> None:
            try:
                while data := await source.read(65536):
                    to.write(data)
                    await to.drain()
            except OSError:
                pass
            to.close()

        await asyncio.gather(pass_on(reader, out), pass_on(within, writer))

    def _door(self, path: str, body: dict, origin: str) -> tuple[int, dict]:
        if path == "/api/auth/hello":
            self.hellos.append(body)
            if body["at"] != origin:
                return 421, {"error": "wrong_address"}
            nonce = key.b64(secrets.token_bytes(32))
            self._hello = body["key"], self.me.key, body["nonce"], nonce, body["at"]
            return 200, {"key": self.me.key, "nonce": nonce, "sig": (self.liar or self.me).sign("hello", *self._hello), "given_up": self.given_up}
        self.joins.append(body)
        assert body["nonce"] == self._hello[3] and key.check(body["key"], body["sig"], "join", *self._hello)
        if self.refuses_join:
            return 403, self.refuses_join
        new = [facts.open_("fact", envelope) for envelope in body["facts"]]
        state = rules.take(self.state, dict(new))
        if body["key"] not in rules.devices_in(state):
            return 403, {"error": "not_in_list"}
        self.state = state
        self.held |= {facts.number("fact", envelope): envelope for envelope in body["facts"]}
        self.cards[body["key"]] = body["card"]
        self.row = self.me.label[:16]
        self.credential = f"opd1.{self.row}.{'s' * 43}"
        return 200, {"device_id": self.row, "token": self.credential, "name": self.me.name, "host": self.host, "card": self.cards[self.me.key]}

    def _challenge(self, ws, path: str):
        if self.credential.split(".")[1] not in path:
            return ws.respond(400, "")
        return ws.respond(200, json.dumps(proof(self.credential, path, self.proves)))

    # -- The list ----------------------------------------------------------

    @property
    def inside(self) -> set[str]:
        return rules.devices_in(self.state) if self.list else set()

    def sign(self, body: dict) -> None:
        whole = {**body, "list": self.list, "at": int(time.time()), "n": secrets.token_hex(8)}
        envelope = self.me.seal("fact", whole)
        number = facts.number("fact", envelope)
        self.held[number] = envelope
        self.state = rules.take(self.state, {number: whole})

    def add(self, device: Device, by: str = "") -> None:
        if not self.list:
            self.list = secrets.token_hex(16)
            self.sign(rules.make_add(self.state, self.me.key, "computer", self.me.key))
        self.sign(rules.make_add(self.state, device.key, device.kind, by or self.me.key))

    def add_with_card(self, device: Device, *ways: str) -> None:
        self.cards[device.key] = device.card(*ways)
        self.add(device)

    def remove(self, device: str, by: str = "", lost: bool = False) -> None:
        self.sign(rules.make_remove(self.state, device, by or self.me.key, lost))

    def share(self, other: Computer) -> None:
        """The other computer has this one's list, as after a connection between the two."""
        other.list, other.held, other.cards = self.list, dict(self.held), {**other.cards, **self.cards}
        other.state = rules.adopt(other.me.key, self.state.facts, self.state.good)

    def frames(self, request: str | None = None) -> list[dict]:
        """The list, to a phone in it and in two parts, and what this computer shows of it."""
        whole = {"id": self.list, "was": self.was, "facts": list(self.held.values()), "good": sorted(self.state.good),
                 "cards": list(self.cards.values()), "seen": {}, "join": rules.proof(self.state.facts, self.phone)}
        half = len(whole["facts"]) // 2
        others = self.inside - {self.me.key, self.phone}
        parts = [{**whole, "facts": whole["facts"][:half], "part": [1, 2]},
                 {"id": self.list, "facts": whole["facts"][half:], "cards": [], "part": [2, 2]}] if self.phone in self.inside else [
                     {"id": self.list if others else "", "cards": [self.cards[key] for key in self.inside if key in self.cards]}]
        return [*({"type": "my_devices", "data": {"list": part}} for part in parts), self.view(request)]

    def view(self, request: str | None = None) -> dict:
        shown = []
        for device in sorted(self.cards.keys() | self.inside):
            card = facts.body("card", self.cards[device]) if device in self.cards else {}
            added = next((fact for number in self.state.good if (fact := self.state.facts[number])["t"] == "add" and fact["id"] == device), {})
            shown.append({"key": device, "name": card.get("name", ""), "kind": card.get("kind", "computer"), "system": "", "in": device in self.inside,
                          "here": device == self.me.key, "unaware": self.unaware.get(device, []), "added": {name: added.get(name, "") for name in ("by", "on")}})
        asks = [*self.asks, *({"of": number, **{name: self.state.facts[number][name] for name in ("t", "id", "on", "by")}} for number in rules.questions(self.state))]
        return {"type": "my_devices_view", "data": {"request_id": request, "devices": shown, "questions": asks, "news": self.news, "removed_by": ""}}

    def tell(self) -> None:
        for frame in self.frames():
            self.push(frame)

    def edits(self) -> list[tuple]:
        return [(cmd["do"], cmd.get("key") or cmd.get("of")) for cmd in self.said if cmd["action"] == "my_devices_edit"]

    def _reply(self, cmd: dict):
        action = cmd.get("action")
        if action not in ("my_devices", "my_devices_view", "my_devices_edit"):
            return super()._reply(cmd)
        self.said.append(cmd)
        if action == "my_devices_view":
            return [self.view(cmd["request_id"])]
        if action == "my_devices_edit":
            return self._edit(cmd)
        if "key" in cmd:
            nonce = key.b64(secrets.token_bytes(32))
            self._bind = cmd["key"], self.me.key, cmd["nonce"], nonce, self.row
            return [{"type": "my_devices", "data": {"me": self.host, "key": self.me.key, "nonce": nonce,
                                                    "sig": (self.liar or self.me).sign("bind-server", *self._bind)}}]
        if "bind" in cmd:
            assert key.check(self._bind[0], cmd["bind"], "bind-client", *self._bind)
            self.phone = self._bind[0]
            return [{"type": "my_devices", "data": {"card": self.cards[self.me.key], "mine": self.mine}}, *(self.frames() if self.phone in self.inside else [])]
        if "mine" in cmd:
            self.mine = False if cmd["mine"] is False else self.mine
            return []
        if "card" in cmd:
            _, card = facts.open_("card", cmd["card"])
            assert card["key"] == self.phone and card["ways"] == [] and card["kind"] == "phone"
            self.cards[self.phone] = cmd["card"]
            if self.mine and cmd["list"]["id"] in ("", self.list) and self.phone not in self.inside:
                phone = Device("iPhone", "phone")
                phone.key = self.phone
                self.add(phone)
            return self.frames()
        return self._heard(cmd["list"]) if "facts" in cmd["list"] else []

    def _heard(self, part: dict) -> list[dict]:
        """As the exchange of a computer takes a list (``interfaces/server/my_devices_exchange.py``)."""
        assert part["part"] == [1, 1] and self.phone
        new = {facts.number("fact", envelope): envelope for envelope in part["facts"]}
        bodies = {number: facts.open_("fact", envelope)[1] for number, envelope in new.items()}
        if part["id"] == self.list:
            state = rules.take(self.state, bodies)
            if self.phone not in rules.devices_in(state):
                return []
            self.held, self.state = self.held | new, state
        else:
            state = rules.adopt(self.me.key, bodies, part["good"])
            others = self.inside - {self.me.key, self.phone}
            if self.mine is False or not {self.me.key, self.phone} <= rules.named(state) or (
                    others and not (self.mine and (others <= rules.named(state) or self.list in part["was"]))):
                return []
            self.was, self.list, self.held, self.state = [*self.was, self.list], part["id"], new, state
        for envelope in part["cards"]:
            self.cards[facts.open_("card", envelope)[1]["key"]] = envelope
        return self.frames()

    def _edit(self, cmd: dict) -> list[dict]:
        assert self.phone in self.inside
        if cmd["do"] == "add":
            card = facts.body("card", self.cards[cmd["key"]])
            device = Device(card["name"], card["kind"])
            device.key = cmd["key"]
            self.add(device, by=self.phone)
        elif cmd["do"] == "remove":
            self.remove(cmd["key"], self.phone, cmd.get("lost", False))
        elif not self.asks:
            self.sign(rules.answer(self.state, cmd["of"], cmd["do"] == "yes", self.phone))
        # What it shows comes before the list that has the new fact.
        *parts, _ = self.frames()
        return [self.view(cmd["request_id"]), *parts]


@pytest.fixture
def computers():
    made: list[Computer] = []

    def make(name: str, **options) -> Computer:
        made.append(Computer(name, **options))
        return made[-1]

    yield make
    for computer in made:
        computer.close()


def shown(phone: Phone) -> dict:  # noqa: F811
    phone.do("devices")
    return phone.until("devices")


def paired(phone: Phone) -> dict[str, dict]:  # noqa: F811
    phone.do("computers")
    return {computer["name"]: computer for computer in phone.until("computers")["computers"]}


def alerts(phone: Phone) -> list[str]:  # noqa: F811
    return [event["text"] for event in phone.events if event["event"] == "alert"]


def questions(phone: Phone) -> list[str]:  # noqa: F811
    shown(phone)
    return [event["text"] for event in phone.events if event["event"] == "asked"]


def settled(phone: Phone, *of: Computer) -> None:  # noqa: F811
    """Everything the phone and the computers had to say to each other was said."""
    count = sum(len(computer.said) for computer in of)
    quiet = 0
    while quiet < 2:
        shown(phone)
        time.sleep(0.015)
        now = sum(len(computer.said) for computer in of)
        if now == count:
            quiet += 1
        else:
            count, quiet = now, 0


def test_the_phone_signs_and_checks_as_the_computers_do(again, computers):  # noqa: F811
    given = json.loads(SIGNATURES.read_text(encoding="utf-8"))
    phone = again(computers("Mac").origin, credential=CREDENTIAL)
    phone.do("signatures", file=str(SIGNATURES))
    said = phone.until("signatures")
    right, refused = given["signatures"], given["refused"]
    assert said["bytes"][:len(right)] == [one["bytes"] for one in right]
    assert said["right"] == [True] * len(right) + [False] * len(refused)
    assert said["own"] and key.is_key(said["key"])
    assert [number for number, one in zip(said["numbers"], given["envelopes"]) if one["type"] == "fact"] == [
        one["number"] for one in given["envelopes"] if one["type"] == "fact"]
    assert [card[:1] for card in said["cards"]] == [[one["body"]["key"]] if one["type"] == "card" else [] for one in given["envelopes"]]


def test_the_computer_a_phone_is_paired_with_adds_it(again, computers):  # noqa: F811
    mac = computers("Mac")
    phone = again(mac.origin, credential=CREDENTIAL, retry="0.05")
    phone.do("paired", id="one")
    assert wait_until(lambda: shown(phone)["names"] == ["Mac"])
    assert mac.inside == {mac.me.key, mac.phone}
    assert wait_until(lambda: (paired(phone)["Mac"]["key"], paired(phone)["Mac"]["mine"]) == (mac.me.key, True))
    # It keeps its key and card, and says which list it is in from now on.
    first = mac.cards[mac.phone]
    phone.close()
    mac.said.clear()
    phone = again(mac.origin, credential=CREDENTIAL, retry="0.05")
    assert wait_until(lambda: any(cmd.get("list") for cmd in mac.said))
    assert [cmd["list"] for cmd in mac.said if "card" in cmd] == [{"id": mac.list}] and mac.cards[mac.phone] == first
    assert wait_until(lambda: shown(phone)["names"] == ["Mac"])
    assert not alerts(phone) and not questions(phone)


def test_a_computer_that_does_not_prove_its_key_learns_nothing(again, computers):  # noqa: F811
    mac = computers("Mac")
    mac.liar = Device("Liar")
    phone = again(mac.origin, credential=CREDENTIAL)
    phone.do("paired", id="one")
    assert wait_until(lambda: mac.said)
    settled(phone, mac)
    assert [sorted(cmd) for cmd in mac.said] == [["action", "key", "me", "nonce"]]
    assert paired(phone)["Mac"]["key"] == ""


def test_a_computer_with_another_key_than_before_is_paired_again(again, computers):  # noqa: F811
    mac = computers("Mac")
    phone = again(mac.origin, credential=CREDENTIAL, retry="0.05")
    phone.do("paired", id="one")
    assert wait_until(lambda: shown(phone)["names"] == ["Mac"])
    mac.me = Device("Mac")
    mac.said.clear()
    mac.drop()
    assert wait_until(lambda: "one" in shown(phone)["notes"])
    assert "Pair it again" in shown(phone)["notes"]["one"]
    assert not any("card" in cmd or "list" in cmd for cmd in mac.said)


def test_a_computer_from_before_is_sent_what_it_was_sent_before(again, computers, tmp_path):  # noqa: F811
    old = computers("Old")
    old.capabilities = ("repeat_send", "my_devices")
    new = computers("New")
    phone = again([old.origin, new.origin], credential=CREDENTIAL, retry="0.05")
    phone.do("paired", id="two")
    assert wait_until(lambda: shown(phone)["names"] == ["New"])
    assert [sorted(cmd) for cmd in old.said] == [["action", "me"]]
    assert shown(phone)["notes"] == {"one": "Update OpenProgram on this computer to join it to your devices."}
    # A phone that cannot keep a key says to every computer what it said before.
    phone.close()
    (tmp_path / "keychain/this-phone-key").unlink()
    (tmp_path / "keychain/full").touch()
    new.said.clear()
    phone = again([old.origin, new.origin], credential=CREDENTIAL)
    assert wait_until(lambda: new.said)
    settled(phone, new)
    assert [sorted(cmd) for cmd in new.said] == [["action", "me"]]


def test_the_phone_says_no_key_through_another_computer(again, computers):  # noqa: F811
    mac, omen = computers("Mac"), computers("Omen")
    mac.capabilities = (*mac.capabilities, "machine_passage")
    mac.linked["/via/omen-pc"] = omen
    phone = again(mac.origin, credential=CREDENTIAL)
    phone.do("paired", id="one")
    assert wait_until(lambda: shown(phone)["names"] == ["Mac"])
    assert wait_until(lambda: "Omen" in paired(phone))
    settled(phone, mac, omen)
    assert omen.said == [] and omen.introduced == []


# -- The phone in the middle ---------------------------------------------------


def both(again, computers, by_hand: bool = True, **options):  # noqa: F811
    """A phone in Omen's list, and a Mac it is paired with (``by_hand``: just now). The two computers never met."""
    omen, mac = computers("Omen"), computers("Mac", by_hand=by_hand)
    phone = again(omen.origin, credential=CREDENTIAL, retry="0.05", **options)
    phone.do("paired", id="one")
    assert wait_until(lambda: shown(phone)["names"] == ["Omen"])
    return omen, mac, phone


def scan(phone: Phone, mac: Computer, choice: str = "Yes, It Is Mine") -> None:  # noqa: F811
    """The phone, which has other devices, is paired with ``mac`` by hand: it asks first."""
    phone.do("paired", id="two")
    phone.do("computer", id="two", origin=mac.origin)
    asked = phone.until("asked")
    assert asked["text"].startswith(f"Is {mac.me.name} yours too?") and asked["guarded"] == ["Yes, It Is Mine"]
    assert mac.edits() == [] and mac.list == ""
    phone.do("say", choice=choice)


def test_a_computer_paired_with_the_phone_joins_its_other_devices(again, computers):  # noqa: F811
    omen, mac, phone = both(again, computers)
    scan(phone, mac)
    assert wait_until(lambda: mac.list == omen.list)
    assert mac.inside == omen.inside == {omen.me.key, mac.me.key, omen.phone}
    # Omen signed it, asked by the phone; the phone signs nothing.
    [added] = [fact for fact in mac.state.facts.values() if fact["id"] == mac.me.key]
    assert (added["on"], added["by"]) == (omen.me.key, omen.phone)
    assert wait_until(lambda: shown(phone)["names"] == ["Mac", "Omen"])
    assert len(questions(phone)) == 1 and not alerts(phone)


def test_a_computer_that_is_not_mine_opens_this_phone_alone(again, computers):  # noqa: F811
    omen, mac, phone = both(again, computers)
    scan(phone, mac, "Only This iPhone")
    assert wait_until(lambda: mac.mine is False)
    settled(phone, omen, mac)
    assert omen.edits() == [] and mac.list == "" and shown(phone)["names"] == ["Omen"]


def test_a_computer_that_was_here_before_is_replaced_when_the_person_says_so(again, computers):  # noqa: F811
    omen, _mac, phone = both(again, computers)
    omen.asks = [{"t": "again", "of": "O" * 43, "id": "N" * 43, "name": "Mac"}]
    omen.tell()
    asked = phone.until("asked")
    assert asked["text"].startswith("Mac was here before. Replace the old entry?") and asked["choices"] == ["Keep Both", "Replace"]
    phone.do("say", choice="Replace")
    assert wait_until(lambda: ("yes", "O" * 43) in omen.edits())


def test_it_joins_later_when_no_other_computer_answers(again, computers):  # noqa: F811
    omen, mac, phone = both(again, computers)
    omen.opens = False
    omen.drop()
    assert wait_until(lambda: omen.requests["/ws"] > 1)
    scan(phone, mac)
    later = "Mac joins your other devices as soon as this iPhone reaches one of them."
    assert wait_until(lambda: shown(phone) and alerts(phone) == [later])
    assert shown(phone)["notes"]["two"] == "It joins your other devices as soon as this iPhone reaches one of them."
    assert mac.list == ""
    # The app is opened again in between.
    phone.close()
    phone = again([omen.origin, mac.origin], credential=CREDENTIAL, retry="0.05")
    omen.opens = True
    assert wait_until(lambda: mac.list == omen.list and mac.inside == omen.inside)


@pytest.mark.parametrize("choice", ["Connect All", "Only These Two"])
def test_two_lists_become_one_only_when_the_person_says_so(again, computers, choice):  # noqa: F811
    omen, mac, phone = both(again, computers)
    mac.add_with_card(Device("iPad", "phone"))
    mac.cards[mac.me.key] = mac.me.card(mac.origin)
    phone.do("paired", id="two")
    phone.do("computer", id="two", origin=mac.origin)
    assert phone.until("asked")["text"].startswith("Is Mac yours too?")
    phone.do("say", choice="Yes, It Is Mine")
    asked = phone.until("asked")
    assert asked["choices"] == ["Connect All", "Only These Two"]
    assert "Omen, " in asked["text"] and "Mac" in asked["text"] and "iPad" in asked["text"]
    assert omen.edits() == [] and mac.list != omen.list
    phone.do("say", choice=choice)
    if choice == "Connect All":
        assert wait_until(lambda: mac.list == omen.list and len(mac.inside) == len(omen.inside) == 4)
        assert wait_until(lambda: shown(phone)["names"] == ["Mac", "Omen", "iPad"])
    else:
        settled(phone, omen, mac)
        assert omen.edits() == [] and mac.list != omen.list and paired(phone)["Mac"]["mine"] is False
        assert shown(phone)["notes"]["two"] == "Only this iPhone connects to it."


@pytest.mark.parametrize("choice", ["Yes, It Is Mine", "Only This iPhone"])
def test_a_computer_paired_before_the_update_is_asked_about_once(again, computers, choice):  # noqa: F811
    omen, mac, phone = both(again, computers, by_hand=False)
    phone.do("computer", id="two", origin=mac.origin)
    asked = phone.until("asked")
    assert asked["text"].startswith("Is Mac yours too?") and asked["guarded"] == ["Yes, It Is Mine"]
    assert omen.edits() == []
    phone.do("say", choice=choice)
    if choice == "Yes, It Is Mine":
        assert wait_until(lambda: mac.list == omen.list and mac.inside == omen.inside)
    else:
        assert wait_until(lambda: mac.mine is False)
    mac.said.clear()
    mac.drop()
    assert wait_until(lambda: any("card" in cmd for cmd in mac.said))
    settled(phone, omen, mac)
    assert len(questions(phone)) == 1 and (choice != "Only This iPhone" or omen.edits() == [])


def test_a_computer_added_elsewhere_hears_from_the_phone_that_it_is_in_too(again, computers):  # noqa: F811
    omen, mac, phone = both(again, computers, by_hand=False)
    omen.add_with_card(mac.me, mac.origin)
    omen.tell()
    assert wait_until(lambda: shown(phone)["names"] == ["Mac", "Omen"])
    phone.do("computer", id="two", origin=mac.origin)
    assert wait_until(lambda: mac.inside == omen.inside)
    assert not questions(phone)


def test_a_code_for_the_phone_alone_joins_nothing(again, computers):  # noqa: F811
    omen, mac, phone = both(again, computers, by_hand=False)
    mac.mine = False
    phone.do("paired", id="two")
    phone.do("computer", id="two", origin=mac.origin)
    assert wait_until(lambda: "Mac" in paired(phone) and paired(phone)["Mac"]["mine"] is False)
    settled(phone, omen, mac)
    assert mac.list == "" and omen.edits() == []


def test_the_phone_follows_a_computer_into_the_list_that_took_the_place_of_its_own(again, computers):  # noqa: F811
    omen, _mac, phone = both(again, computers)
    left, studio = omen.list, computers("Studio")
    studio.cards |= omen.cards
    studio.add(omen.me)
    phone_there = Device("iPhone", "phone")
    phone_there.key = omen.phone
    studio.add(phone_there)
    studio.share(omen)
    omen.was = [left]
    omen.tell()
    assert wait_until(lambda: shown(phone)["names"] == ["Omen", "Studio"])
    # A list that does not say so takes nobody's place.
    studio.list, held = "f" * 32, omen.list
    omen.list, omen.was = studio.list, []
    omen.tell()
    settled(phone, omen)
    omen.said.clear()
    omen.drop()
    assert wait_until(lambda: [cmd for cmd in omen.said if "card" in cmd])
    assert [cmd["list"]["id"] for cmd in omen.said if "card" in cmd] == [held]


# -- A computer the phone never met ----------------------------------------------


def test_the_phone_gets_a_credential_from_every_computer_of_its_list(again, computers):  # noqa: F811
    omen, mac, phone = both(again, computers)
    omen.add_with_card(mac.me, "http://127.0.0.1:9", mac.origin)
    omen.share(mac)
    omen.tell()
    assert wait_until(lambda: paired(phone).get("Mac", {}).get("key") == mac.me.key)
    assert wait_until(lambda: "card" in str(mac.said) and shown(phone)["names"] == ["Mac", "Omen"])
    assert len(mac.joins) == 1 and mac.phone == omen.phone
    # The facts it shows are those the computers name for it.
    assert {facts.number("fact", one) for one in mac.joins[0]["facts"]} == set(rules.proof(omen.state.facts, omen.phone))
    settled(phone, omen, mac)
    assert len(mac.joins) == 1 and not questions(phone) and not alerts(phone)


def test_an_address_another_computer_answers_at_gets_nothing(again, computers):  # noqa: F811
    omen, mac, phone = both(again, computers)
    other = computers("Other")
    stolen = computers("Stolen")
    stolen.me.key, stolen.liar = mac.me.key, Device("Liar")
    omen.add_with_card(mac.me, other.origin, stolen.origin)
    omen.tell()
    assert wait_until(lambda: other.hellos and stolen.hellos)
    assert wait_until(lambda: ["Mac", "Not reachable from here", "Turn on Anywhere on Mac, or come to the same Wi-Fi."] in shown(phone)["others"])
    assert other.joins == stolen.joins == [] and "Mac" not in paired(phone)


@pytest.mark.parametrize("refusal, asked, note", [
    # Twice: the first time it may not have heard yet that the phone is in.
    ({"error": "not_in_list"}, 2, "Mac has left your devices. Pair it again or remove it."),
    ({"error": "not_in_list", "facts": [{"b": "", "s": ""}]}, 1, "This iPhone was removed from your devices. Pair it with Mac again."),
    ({"error": "pair_again"}, 1, "This iPhone was not used for 30 days. Pair it with Mac again."),
])
def test_a_computer_that_does_not_let_the_phone_in_is_not_asked_again(again, computers, refusal, asked, note):  # noqa: F811
    omen, mac, phone = both(again, computers, join="0.05")
    mac.refuses_join = refusal
    omen.add_with_card(mac.me, mac.origin)
    omen.tell()
    assert wait_until(lambda: ["Mac", "Not connected", note] in shown(phone)["others"])
    phone.do("wake")
    omen.tell()
    settled(phone, omen)
    assert len(mac.joins) == asked


def test_a_computer_that_left_says_so_with_the_key_it_had(again, computers):  # noqa: F811
    omen, mac, phone = both(again, computers, join="0.05")
    old, mac.me = mac.me, Device("Mac")
    mac.given_up = [{"key": old.key, "sig": mac.me.sign("given-up", old.key)}]
    omen.add_with_card(old, mac.origin)
    omen.tell()
    assert wait_until(lambda: len(mac.hellos) > 2), "anybody can say it of a key that is not theirs"
    assert not [note for note in shown(phone)["others"] if "has left" in note[2]]
    mac.given_up = [{"key": old.key, "sig": old.sign("given-up", old.key)}]
    left = ["Mac", "Not connected", "Mac has left your devices. Pair it again or remove it."]
    assert wait_until(lambda: left in shown(phone)["others"])
    assert mac.joins == []


def test_a_computer_reached_from_anywhere_is_only_off(again, computers):  # noqa: F811
    omen, _mac, phone = both(again, computers)
    omen.add_with_card(Device("Studio"), "https://studio.invalid")
    omen.tell()
    assert wait_until(lambda: ["Studio", "Not connected", "Studio is off or cannot be reached now."] in shown(phone)["others"])


def test_the_development_version_is_not_told_to_update(again, computers):  # noqa: F811
    dev = computers("Mac (Dev)")
    dev.capabilities = ("repeat_send", "my_devices")
    phone = again(dev.origin, credential=CREDENTIAL)
    assert wait_until(lambda: "Mac (Dev)" in paired(phone))
    settled(phone, dev)
    assert shown(phone)["notes"] == {}


def test_a_computer_that_hears_of_the_phone_after_the_phone_asked_lets_it_in(again, computers):  # noqa: F811
    omen, mac, phone = both(again, computers, join="0.2")
    omen.share(mac)
    mac.refuses_join = {"error": "not_in_list"}
    omen.add_with_card(mac.me, mac.origin)
    omen.tell()
    assert wait_until(lambda: mac.joins)
    mac.refuses_join = {}
    assert wait_until(lambda: "Mac" in paired(phone))


def test_a_computer_that_is_off_is_asked_again(again, computers):  # noqa: F811
    omen, mac, phone = both(again, computers, join="0.05")
    omen.share(mac)
    mac.refuses_join = {"error": "busy"}
    omen.add_with_card(mac.me, mac.origin)
    omen.tell()
    assert wait_until(lambda: len(mac.joins) > 3)
    mac.refuses_join = {}
    assert wait_until(lambda: "Mac" in paired(phone))


def test_a_new_address_is_used_and_the_old_one_goes_once_it_answers(again, computers):  # noqa: F811
    omen, _mac, phone = both(again, computers)
    # A loopback address is asked without its name, and the client takes this one for a remote one.
    old, new = omen.origin, omen.also().replace("127.0.0.1", "localhost")
    omen.cards[omen.me.key] = omen.me.card(new)
    omen.push({"type": "my_devices", "data": {"card": omen.cards[omen.me.key]}})
    # The old one is all that has proved itself until now.
    assert wait_until(lambda: set(paired(phone)["Omen"]["addresses"]) == {old, new})
    asked = []
    find = omen._challenge

    def challenge(ws, path: str):
        is_new = ws.request.headers["Host"] == new.removeprefix("http://")
        asked.append(is_new == ("&at=" in path))
        return find(ws, path) if is_new else ws.respond(421, "")

    omen._challenge = challenge
    omen.drop()
    assert wait_until(lambda: paired(phone)["Omen"]["addresses"] == [new])
    assert asked and all(asked)


# -- Removal ----------------------------------------------------------------------


def joined(again, computers, **options):  # noqa: F811
    omen, mac, phone = both(again, computers, **options)
    scan(phone, mac)
    assert wait_until(lambda: mac.list == omen.list and shown(phone)["names"] == ["Mac", "Omen"])
    settled(phone, omen, mac)
    return omen, mac, phone


def test_a_lost_computer_is_removed_from_all_devices(again, computers):  # noqa: F811
    omen, mac, phone = joined(again, computers)
    mac.add_with_card(Device("iPad", "phone"))
    mac.tell()
    assert wait_until(lambda: len(omen.inside) == 4 and shown(phone)["names"] == ["Mac", "Omen", "iPad"])
    assert ["iPad", "Added on Mac", ""] in shown(phone)["others"]
    omen.unaware[mac.me.key] = ["Studio"]
    phone.do("remove device", name="Mac", lost=True)
    assert wait_until(lambda: mac.me.key not in omen.inside and ("remove", mac.me.key) in omen.edits())
    [removal] = [cmd for cmd in omen.said if cmd.get("do") == "remove"]
    assert removal["lost"] is True and ("remove", mac.me.key) not in mac.edits()
    assert phone.until("asked")["text"] == "Mac had added iPad. Remove iPad too?"
    phone.do("say", choice="Remove")
    assert wait_until(lambda: omen.inside == {omen.me.key, omen.phone})
    assert wait_until(lambda: shown(phone)["names"] == ["Omen"] and set(paired(phone)) == {"Omen"})
    assert alerts(phone) == ["Mac is removed. Studio has not confirmed it yet.\n\n"
                             "If someone could run something on a computer with Mac, remove that computer too and pair it again."]


def test_a_removal_waits_for_a_computer_that_can_hear_it(again, computers):  # noqa: F811
    omen, mac, phone = joined(again, computers)
    omen.opens = False
    omen.drop()
    assert wait_until(lambda: omen.requests["/ws"] > 1)
    phone.do("remove device", name="Mac")
    later = "Mac is removed from your other devices as soon as this iPhone reaches one of them."
    assert wait_until(lambda: shown(phone) and alerts(phone) == [later])
    phone.close()
    phone = again(omen.origin, credential=CREDENTIAL, retry="0.05")
    omen.opens = True
    assert wait_until(lambda: mac.me.key not in omen.inside)
    settled(phone, omen)
    assert wait_until(lambda: shown(phone)["names"] == ["Omen"])
    assert omen.edits().count(("remove", mac.me.key)) == 1


def test_a_computer_removed_elsewhere_leaves_the_phone(again, computers):  # noqa: F811
    omen, mac, phone = joined(again, computers)
    omen.remove(mac.me.key)
    omen.tell()
    assert wait_until(lambda: set(paired(phone)) == {"Omen"} and shown(phone)["names"] == ["Omen"])
    settled(phone, omen)
    assert omen.edits() == [("add", mac.me.key)] and len(questions(phone)) == 1, "only the one when it was scanned"


def test_a_phone_that_was_removed_has_no_list(again, computers):  # noqa: F811
    omen, mac, phone = joined(again, computers)
    omen.remove(omen.phone)
    omen.push(omen.view())
    assert wait_until(lambda: shown(phone)["names"] == [])


def test_a_phone_without_computers_leaves_the_list(again, computers):  # noqa: F811
    omen, _mac, phone = both(again, computers)
    phone.do("leave")
    assert phone.until("left")["told"] is True
    assert wait_until(lambda: omen.inside == {omen.me.key} and shown(phone)["names"] == [])


def test_a_computer_that_did_not_come_along_into_a_new_list_is_asked_about(again, computers):  # noqa: F811
    """Mac started again: its list took the place of the one that has Omen."""
    omen, mac, phone = joined(again, computers)
    mac.was, mac.list = [mac.list], ""
    mac.held, mac.state = {}, rules.State(mac.me.key)
    there = Device("iPhone", "phone")
    there.key = mac.phone
    mac.add(there)
    mac.tell()
    assert phone.until("asked")["text"].startswith("Is Omen yours too?")
    assert wait_until(lambda: shown(phone)["names"] == ["Mac"])
    assert set(paired(phone)) == {"Mac", "Omen"}
    phone.do("say", choice="Yes, It Is Mine")
    assert wait_until(lambda: omen.list == mac.list and omen.inside == mac.inside)
    assert wait_until(lambda: shown(phone)["names"] == ["Mac", "Omen"])


# -- Questions and news -------------------------------------------------------------


def test_what_only_the_person_can_say_is_asked(again, computers):  # noqa: F811
    omen, mac, phone = joined(again, computers)
    ipad = Device("iPad", "phone")
    omen.cards[ipad.key] = ipad.card()
    # Mac added the iPad before it heard that it was removed itself.
    mac.add(ipad)
    omen.remove(mac.me.key)
    omen.held |= mac.held
    omen.state = rules.take(omen.state, dict(mac.state.facts))
    omen.tell()
    asked = phone.until("asked")
    assert (asked["text"], asked["guarded"]) == ("Mac, which you removed, had added iPad. Is iPad yours?", ["Yes, It Is Mine"])
    phone.do("say", choice="Yes, It Is Mine")
    assert wait_until(lambda: ipad.key in omen.inside)
    assert wait_until(lambda: "iPad" in shown(phone)["names"])
    assert len(questions(phone)) == 2, "with the one when Mac was scanned"


def test_a_device_added_elsewhere_is_told_once(again, computers):  # noqa: F811
    omen, _mac, phone = both(again, computers)
    ipad = Device("iPad", "phone")
    omen.add_with_card(ipad)
    omen.news = [{"t": "added", "of": "a" * 32, "id": ipad.key, "on": omen.me.key, "by": omen.me.key}]
    omen.tell()
    asked = phone.until("asked")
    assert (asked["text"], asked["guarded"]) == ("iPad was added on Omen.", ["Not Yours? Remove"])
    # Again after the app was closed, as long as the person has not answered.
    phone.close()
    phone = again(omen.origin, credential=CREDENTIAL, retry="0.05")
    assert phone.until("asked")["text"] == asked["text"]
    phone.do("say", choice="OK")
    settled(phone, omen)
    phone.close()
    phone = again(omen.origin, credential=CREDENTIAL, retry="0.05")
    assert wait_until(lambda: "iPad" in shown(phone)["names"])
    omen.tell()
    settled(phone, omen)
    assert questions(phone) == []


def test_renaming_this_phone_resigns_card_pushes_to_peer_and_patches_label(again, computers):  # noqa: F811
    """Renaming this iPhone bumps its card revision, pushes the signed card to peers, and PATCHes the server label."""
    omen, _mac, phone = both(again, computers)
    initial_card = facts.body("card", omen.cards[omen.phone])
    initial_rev = initial_card["rev"]

    phone.do("rename phone", name="  Work iPhone 16 Pro  ")
    renamed = phone.until("renamed phone")
    assert renamed["name"] == "Work iPhone 16 Pro"
    assert renamed["custom"] == "Work iPhone 16 Pro"
    assert renamed["default"] == "iPhone 15"

    assert wait_until(lambda: facts.body("card", omen.cards[omen.phone])["name"] == "Work iPhone 16 Pro")
    updated_card = facts.body("card", omen.cards[omen.phone])
    assert updated_card["rev"] > initial_rev
    assert wait_until(lambda: any(
        path == f"/api/auth/devices/{omen.row}" and body == {"label": "Work iPhone 16 Pro"}
        for path, body in omen.patches
    ))

    # Clearing the custom name restores the hardware model default and propagates again.
    phone.do("rename phone", name="   ")
    restored = phone.until("renamed phone")
    assert restored["name"] == "iPhone 15"
    assert restored["custom"] == ""
    assert wait_until(lambda: facts.body("card", omen.cards[omen.phone])["name"] == "iPhone 15")
    restored_card = facts.body("card", omen.cards[omen.phone])
    assert restored_card["rev"] > updated_card["rev"]
    assert wait_until(lambda: any(
        path == f"/api/auth/devices/{omen.row}" and body == {"label": "iPhone 15"}
        for path, body in omen.patches
    ))

