"""Several computers and a phone in one list: who opens whom, and what each says to the others.

Each computer has its own folder, key, list, pairings and machines. Their requests go through the real sign-in; what
they send over a connection waits in one queue and is handed on in order (``World.settle``)."""
from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import time
from collections import deque
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from starlette.testclient import TestClient

from openprogram.host import machines
from openprogram.host.machines import here, peer, proof
from openprogram.host.my_devices import key as own
from openprogram.host.my_devices import rules, store
from openprogram.interfaces.server import device_doors, handshake, my_devices_exchange
from openprogram.interfaces.server.device_access import DeviceRegistry
from openprogram.interfaces.server.my_devices_exchange import EditError, Exchange
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes.identity import devices as device_routes
from openprogram.interfaces.server.websocket_actions import machines as machine_actions
from openprogram.interfaces.server.websocket_actions import my_devices as my_devices_actions
from openprogram.interfaces.server.ws_errors import OperationError
from openprogram.runtime.permissions import authority
from openprogram.state.user.config import update_config


class Computer:
    def __init__(self, world: World, name: str, address: str, *, profile: str = "") -> None:
        self.world, self.name, self.profile = world, name, profile
        self.dir, self.address, self.ways, self.on = world.root / name, address, [address], True
        self.dir.mkdir(exist_ok=True)
        with world.at(self):
            self.devices = DeviceRegistry(self.dir / "web" / "devices.json")
            self.exchange = Exchange()
            self.exchange.devices = self.devices
            self.devices.set_lasting(lambda key: key in self.exchange.inside)
        self.move(address)

    def move(self, *ways: str) -> None:
        """It is at these addresses now, and says so."""
        self.address, self.ways = ways[0], list(ways)
        app = FastAPI()
        app.include_router(device_routes.router)
        state = app.state.owner_auth = OwnerAuthState.from_raw_token(
            bytes(range(32)), owner_principal_id="owner/install/0123456789abcdef", bind_host="0.0.0.0", port=18100,
            allowed_origins=ways)
        state.devices = self.devices
        self.exchange.left = state.renew_token
        self.app = OwnerAuthMiddleware(app, auth_state=state)
        with self.world.at(self):
            update_config(lambda config: config.update(web={"allowed_origins": list(ways)}))
            self.exchange.ways_changed(device_doors._ways())

    # ---- what the person does here

    def code(self, mine: bool | None = True, maker: str | None = None) -> str:
        with self.world.at(self):
            self.exchange.come_back()
        return peer.build_link(self.ways, self.devices.create_pairing(mine=mine, maker=maker)[0])

    def use(self, link: str, mine: bool | None = True) -> machines.Machine:
        with self.world.at(self):
            self.exchange.come_back()
            machine = peer.pair_link(link, mine=mine)
        self.exchange._refused.discard(machine.id)    # Tried again at once with the new credential.
        self.world.settle()
        return machine

    def edit(self, **cmd) -> dict:
        with self.world.at(self):
            self.exchange.edit(None, cmd)
        self.world.settle()
        return self.view()

    @property
    def key(self) -> str:
        """Its key, which is a new one once it has left its list."""
        with self.world.at(self):
            return own.public()

    # ---- what is seen here

    def view(self) -> dict:
        with self.world.at(self):
            return self.exchange.view()

    def device(self, other) -> dict:
        """What is shown of it: under its key, or under the one it had before."""
        shown = sorted(self.view()["devices"], key=lambda device: (device["key"] != other.key, not device["in"]))
        return next((device for device in shown if other.name == device["name"] or device["key"] == other.key),
                    {"in": False})

    def list(self) -> set[str]:
        """The names of the devices in the list, this one included, each once; nobody when it is in none."""
        with self.world.at(self):
            state, cards = store.load(), store.cards()
            if not store.list_part()["id"] or state.removed_by:
                return set()
            names = [cards.get(key, {"name": "?"})["name"] for key in rules.devices_in(state)]
            assert len(names) == len(set(names)), names
            return set(names)

    def opens(self, other: Computer) -> bool:
        """It has a working connection to ``other``."""
        return any(link.key == other.key and link.machine and link.alive() for link in self.exchange.links)

    def entry(self, other: Computer) -> machines.Machine:
        with self.world.at(self):
            [found] = [machine for machine in machines.list_machines() if machine.key == other.key]
            return found

    def rows(self, other) -> list[dict]:
        return self.devices.rows_of_key(other.key)


class Phone:
    """What the iPhone app does: it hands on what it does not read, and signs only for its own key and card."""

    kind = "phone"

    def __init__(self, world: World, name: str = "iPhone") -> None:
        self.world, self.name, self.private = world, name, Ed25519PrivateKey.generate()
        self.key = own.b64(self.private.public_key().public_bytes_raw())
        self.tokens: dict[str, str] = {}
        self.says: dict[str, object] = {}
        self.views: dict[str, dict] = {}
        #: The list it holds, unread, and what each computer has said.
        self.held: dict = {}
        self.told: dict[str, dict] = {}
        self.cards: dict[str, dict] = {}

    def sign(self, purpose: str, *fields: str) -> str:
        return own.b64(self.private.sign(own.signed_bytes(purpose, *fields)))

    def seal(self, type: str, body: dict) -> dict:
        text = json.dumps(body)
        return {"b": own.b64(text.encode()), "s": self.sign(type, text)}

    def card(self) -> dict:
        return self.seal("card", {"v": 1, "key": self.key, "rev": 1, "label": "c" * 32, "kind": "phone",
                                  "name": self.name, "system": "ios", "profile": "", "owner": "", "ways": []})

    def pair(self, computer: Computer, mine: bool | None = True) -> None:
        with self.world.at(computer):
            row, _ = computer.devices.redeem(computer.devices.create_pairing(mine=mine)[0])
            computer.devices.identify(row.id, "c" * 32, "phone")
        self.connect(computer, row.id)

    def connect(self, computer: Computer, row: str) -> None:
        asked = {"key": self.key, "nonce": own.b64(b"n" * 32)}
        with self.world.at(computer):
            said, ticket = computer.exchange.answer(row, asked)
            fields = (self.key, said["key"], asked["nonce"], said["nonce"], row)
            assert own.check(said["key"], said["sig"], "bind-server", *fields)
            alive = lambda: computer.on and computer.devices.row(row) is not None    # noqa: E731
            link = computer.exchange.bound(ticket, self.sign("bind-client", *fields), self._hear(computer), alive)
            self.says[computer.name] = lambda data: computer.exchange.handle(link, data)
        self.send(computer, card=self.card(), list={"id": self.held.get("id", "")})
        self.world.settle()

    def _hear(self, computer: Computer):
        def say(data: dict, action: str = "my_devices", last: bool = False) -> None:
            told = self.told.setdefault(computer.name, {})
            told.update({name: value for name, value in data.items() if name != "list"})
            if "card" in data:
                self.cards[computer.key] = data["card"]
            if got := data.get("list"):
                self.cards.update({my_devices_exchange._key_of(card): card for card in got.get("cards", ())})
                told["list"] = got["id"]
                if got.get("facts") and (not self.held or got["id"] == self.held["id"]
                                         or self.held["id"] in got.get("was", ())):
                    self.held = got
        return say

    def send(self, computer: Computer, **data) -> None:
        with self.world.at(computer):
            self.says[computer.name](data)

    def edit(self, computer: Computer, **cmd) -> dict:
        with self.world.at(computer):
            [link] = [link for link in computer.exchange.links if link.key == self.key and link.alive()]
            assert computer.exchange.may_edit(link)
            view = computer.exchange.edit(link, cmd)
        self.world.settle()
        return view

    def bring(self, computer: Computer, others: tuple[Computer, ...] = (), *, through: Computer) -> None:
        """``computer`` (and ``others``, which it has) into the phone's list: one of the list adds it."""
        cards = [self.cards[one.key] for one in (computer, *others)]
        self.send(through, list={"id": self.held["id"], "facts": [], "cards": cards})
        for one in (computer, *others):
            self.edit(through, do="add", key=one.key)
        self.offer(computer)

    def offer(self, computer: Computer) -> None:
        self.send(computer, list={**self.held, "adopt": True, "was": [self.told[computer.name].get("list", "")]})
        self.world.settle()


class World:
    """The computers, where they are, and what is on its way between them."""

    def __init__(self, root, monkeypatch, http_client: TestClient, active_app: list) -> None:
        self.root, self.patch, self.now = root, monkeypatch, None
        self._http_client, self._active_app = http_client, active_app
        self.everybody: list = []
        self.queue: deque = deque()
        self.connections: list = []
        #: (method, address, path, status), and everything that was said over a connection.
        self.asked: list[tuple] = []
        self.said: list[tuple[str, str, dict]] = []
        #: A computer that passes requests to another one: address -> the address behind it.
        self.relays: dict[str, str] = {}
        #: A name in place of a computer's own for its hardware; and two computers that do not reach each other.
        self.hardware: dict[str, str] = {}
        self.blocked: set[Computer] = set()
        for method in ("get", "post", "delete"):
            monkeypatch.setattr(httpx, method, self._request(method.upper()))
        monkeypatch.setattr(here, "is_this_computer", lambda host: False)
        monkeypatch.setattr(here, "_system_id", lambda: f"hardware of {self.hardware.get(self.now.name, self.now.name)}")
        monkeypatch.setattr(here, "own_name", lambda: self.now.name if self.now else "")
        monkeypatch.setattr("openprogram.state.paths.get_active_profile", lambda: self.now.profile or None)
        monkeypatch.setattr(machines, "_remove_instances_later", lambda machine_id: None)

    @contextlib.contextmanager
    def at(self, computer: Computer):
        """Do something on this computer."""
        def turn(to) -> None:
            self.now = to
            if to is not None:
                self.patch.setenv("OPENPROGRAM_DATA_DIR", str(to.dir))
            authority._owner_cache.clear()
            here.hardware_id.cache_clear()

        before = self.now
        turn(computer)
        try:
            yield
        finally:
            turn(before)

    def computer(self, name: str, address: str = "", **more) -> Computer:
        made = Computer(self, name, address or f"http://192.168.1.{len(self.everybody) + 10}:18100", **more)
        self.everybody.append(made)
        return made

    def phone(self) -> Phone:
        self.everybody.append(made := Phone(self))
        return made

    def _where(self, address: str) -> Computer | None:
        found = next((one for one in self.everybody if isinstance(one, Computer) and one.on and address in one.ways), None)
        return None if found is not None and self.now is not found and {self.now, found} <= self.blocked else found

    def _hardware(self, computer: Computer) -> str:
        with self.at(computer):
            return here.hardware_id()

    def _request(self, method: str):
        def request(url: str, **sent) -> httpx.Response:
            address, _, path = url.partition("/api/")
            behind = self.relays.get(address, address)
            computer = self._where(behind)
            if computer is None:
                raise httpx.ConnectError("off")
            with self.at(computer):
                previous = self._active_app[0]
                self._active_app[0] = computer.app
                try:
                    self._http_client.cookies.clear()
                    got = self._http_client.request(method, f"{behind}/api/{path}", **{
                        name: value for name, value in sent.items() if name in ("json", "params", "headers")})
                finally:
                    self._active_app[0] = previous
            self.asked.append((method, address, path, got.status_code, sent))
            return httpx.Response(got.status_code, content=got.content)
        return request

    # ---- connections, as ``remote_machines/links.py`` makes them

    def _connect(self, here_: Computer, machine: machines.Machine) -> None:
        routes, token = peer.credential(machine)
        for route in routes:
            with contextlib.suppress(httpx.HTTPError):
                if not proof.admits(route, token):
                    continue
                there = self._where(self.relays.get(route, route))
                row = there.devices.verify(token)
                if row is None:
                    here_.exchange.refused(machine.id)
                    return
                break
        else:
            return
        way = SimpleNamespace(client=here_, machine=machine.id, server=there, row=row, token=token, up=True)
        self.connections.append(way)
        here_.exchange._refused.discard(machine.id)
        asked = here_.exchange.question(row)
        if not asked:
            return
        with self.at(there):
            there.devices.identify(row, here_.name.encode().hex().ljust(32, "0")[:32], "computer", name=here_.name,
                                   machine=self._hardware(here_))
            if (there.devices.row(row)["key"] or asked["key"]) != asked["key"]:
                way.copy = True
                return
            said, ticket = there.exchange.answer(row, asked)
        if not said:
            return

        def alive() -> bool:
            if way.up and here_.on and there.on and there.devices.row(row) is not None:
                with self.at(here_):
                    held = machines.get_machine(way.machine)
                    way.up = held is not None and peer.credential(held)[1] == token
            else:
                way.up = False
            return way.up

        links: dict[Computer, object] = {}

        def to(receiver: Computer, sender: Computer):
            def say(data: dict, action: str = "my_devices", last: bool = False) -> None:
                text = json.dumps(data)
                self.said.append((sender.name, receiver.name, {"do": action, **json.loads(text)}))
                if last:
                    self._hand_over(receiver, sender, way, links, action, json.loads(text), ticket, to)
                else:
                    self.queue.append((receiver, sender, way, links, action, json.loads(text), ticket, to))
            return say

        way.alive = alive
        way.links = links
        links[here_] = here_.exchange.proved(machine.id, token, asked, said, to(there, here_), route)
        if links[here_] is not None:
            links[here_].alive = alive

    def _hand_over(self, receiver, sender, way, links, action, data, ticket, to) -> None:
        with self.at(receiver):
            if not (receiver.on and sender.on):
                return
            if "bind" in data:
                links[receiver] = receiver.exchange.bound(ticket, data["bind"], to(sender, receiver), way.alive)
            elif action == "my_devices_edit":
                link = links[receiver]
                if receiver.exchange.may_edit(link):
                    with contextlib.suppress(EditError):
                        receiver.exchange.edit(link, data)
            elif links.get(receiver) is not None:
                receiver.exchange.handle(links[receiver], data)

    def settle(self) -> None:
        """Until nothing is on its way and nobody has anything left to do."""
        def done() -> tuple:    # An address where another one answers now is asked again and again.
            return len(self.said), sum("auth/challenge" not in path for _, _, path, _, _ in self.asked), [
                sorted(one.exchange._refused) for one in self.everybody if isinstance(one, Computer)]

        for _ in range(60):
            while self.queue:
                self._hand_over(*self.queue.popleft())
            before = done()
            for one in [one for one in self.everybody if isinstance(one, Computer) and one.on]:
                with self.at(one):
                    one.exchange.follow()
                    for key in one.exchange.due()[0]:
                        one.exchange.join(key)
                    self.connections = [way for way in self.connections if not hasattr(way, "alive") or way.alive()]
                    for machine in machines.list_machines():
                        open_ = any(way.client is one and way.machine == machine.id for way in self.connections)
                        if peer.is_paired(machine) and machine.enabled and not open_ and (
                                machine.id not in one.exchange._refused):
                            self._connect(one, machine)
            if not self.queue and before == done():
                return
        raise AssertionError("the devices never come to rest")

    def switch(self, computer: Computer, on: bool) -> None:
        computer.on = on
        if not on:
            for way in self.connections:
                if computer in (way.client, way.server):
                    way.up = False
        else:
            with self.at(computer):    # Started anew.
                computer.exchange.links.clear()
                computer.exchange._tries.clear()
        for one in self.everybody:
            if isinstance(one, Computer):
                for attempt in one.exchange._tries.values():
                    attempt.next = 0.0
        self.settle()


@pytest.fixture(scope="module")
def _asgi_client():
    active_app: list = [None]

    async def dispatch(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        app = active_app[0]
        assert app is not None, "no active ASGI app mounted"
        await app(scope, receive, send)

    with TestClient(dispatch) as client:
        yield client, active_app


@pytest.fixture
def world(tmp_path, monkeypatch, _asgi_client):
    import os
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from openprogram.state import paths as _paths
    from openprogram.state.files import last_good as _last_good
    from openprogram.state.files import private as _private_files

    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    proof._recent.clear()
    # Skip APFS disk barrier flushes, .bak copies, and cross-process flock syscalls
    # in this single-process component harness; atomic temp write + rename semantics stay active.
    monkeypatch.setattr(os, "fsync", lambda _fd: None)
    monkeypatch.setattr(_private_files, "sync_directory", lambda _path: None)
    monkeypatch.setattr(_last_good, "keep_previous", lambda _path: None)
    monkeypatch.setattr(_private_files, "_private_file_lock", lambda *_a, **_kw: contextlib.nullcontext())
    # Memoize _refuse_real_state_under_test per canonical path (called 20k+ times per test,
    # triggering 185k+ lstat syscalls inside os.path.realpath for the exact same tmp_path dirs).
    _checked_paths: set[str] = set()
    _orig_refuse = _paths._refuse_real_state_under_test

    def cached_refuse(canonical):
        key = str(canonical)
        if key not in _checked_paths:
            _orig_refuse(canonical)
            _checked_paths.add(key)

    monkeypatch.setattr(_paths, "_refuse_real_state_under_test", cached_refuse)
    # Reuse immutable Ed25519 key objects / derived public keys across repeated protocol calls.
    private_keys: dict[bytes, Ed25519PrivateKey] = {}
    public_keys_b64: dict[bytes, str] = {}
    public_key_objs: dict[bytes, Ed25519PublicKey] = {}
    raw_from_bytes = Ed25519PrivateKey.from_private_bytes
    raw_pub_from_bytes = Ed25519PublicKey.from_public_bytes

    def cached_from_bytes(data: bytes) -> Ed25519PrivateKey:
        key = private_keys.get(data)
        if key is None:
            key = private_keys[data] = raw_from_bytes(data)
        return key

    def cached_pub_from_bytes(data: bytes) -> Ed25519PublicKey:
        key = public_key_objs.get(data)
        if key is None:
            key = public_key_objs[data] = raw_pub_from_bytes(data)
        return key

    def cached_public_of(data: bytes) -> str:
        pub = public_keys_b64.get(data)
        if pub is None:
            pub = public_keys_b64[data] = own.b64(cached_from_bytes(data).public_key().public_bytes_raw())
        return pub

    monkeypatch.setattr(Ed25519PrivateKey, "from_private_bytes", cached_from_bytes)
    monkeypatch.setattr(Ed25519PublicKey, "from_public_bytes", cached_pub_from_bytes)
    monkeypatch.setattr(own, "_public_of", cached_public_of)
    http_client, active_app = _asgi_client
    try:
        yield World(tmp_path, monkeypatch, http_client, active_app)
    finally:
        proof._recent.clear()
        authority._owner_cache.clear()
        here.hardware_id.cache_clear()


def _all_open_each_other(*computers: Computer) -> bool:
    return all(one.opens(other) for one in computers for other in computers if one is not other)


# ---- pairing ---------------------------------------------------------------------------


def test_two_computers_paired_by_hand_share_a_list_and_open_each_other(world):
    mac, omen = world.computer("Mac"), world.computer("Omen")
    mac.use(omen.code())
    assert mac.list() == omen.list() == {"Mac", "Omen"}
    assert _all_open_each_other(mac, omen)
    assert [len(mac.rows(omen)), len(omen.rows(mac))] == [1, 1]
    [device] = [device for device in mac.view()["devices"] if not device["here"]]
    assert (device["name"], device["kind"], device["in"], device["reach"], device["ways"][0]["url"]) == (
        "Omen", "computer", True, "", omen.address)
    assert device["added"]["on"] == device["added"]["by"] == omen.key


def test_a_third_computer_opens_the_first_while_the_one_between_is_off(world):
    mac, omen, mini = world.computer("Mac"), world.computer("Omen"), world.computer("mini")
    mac.use(omen.code())
    mini.on = False
    world.switch(mini, True)
    mini.use(omen.code())
    assert mac.list() == omen.list() == mini.list() == {"Mac", "Omen", "mini"}
    assert _all_open_each_other(mac, omen, mini)

    # The same when the other one was off until the one between went off for good.
    book = world.computer("Book")
    world.switch(mac, False)
    book.use(omen.code())
    world.switch(omen, False)
    assert book.opens(mini) and not book.opens(mac) and book.device(mac)["reach"] == "none"
    world.switch(mac, True)
    assert _all_open_each_other(mac, mini, book)


def test_the_one_that_has_others_adds_the_other_whoever_used_the_code(world):
    mac, omen, mini = world.computer("Mac"), world.computer("Omen"), world.computer("mini")
    omen.use(mini.code())
    omen.use(mac.code())
    assert mac.list() == omen.list() == mini.list() == {"Mac", "Omen", "mini"}
    assert _all_open_each_other(mac, omen, mini)
    assert not omen.view()["questions"]


def test_the_news_say_who_was_added_elsewhere(world):
    mac, omen, mini = world.computer("Mac"), world.computer("Omen"), world.computer("mini")
    mac.use(omen.code())
    mini.use(omen.code())
    [news] = mac.view()["news"]
    assert (news["t"], news["id"], news["on"], news["by"]) == ("added", mini.key, omen.key, omen.key)
    assert omen.view()["news"] == []
    # "Not yours? Remove", and it is gone everywhere.
    assert mac.edit(do="no", of=news["of"])["news"] == []
    assert mac.list() == omen.list() == {"Mac", "Omen"} and not mini.opens(omen) and not mac.rows(mini)


def test_pairing_again_changes_nothing_in_the_list(world):
    mac, omen = world.computer("Mac"), world.computer("Omen")
    mac.use(omen.code())
    with world.at(omen):
        before = store.list_part()["facts"]
    mac.use(omen.code())
    with world.at(omen):
        assert store.list_part()["facts"] == before
    assert _all_open_each_other(mac, omen) and len(omen.rows(mac)) == 1


# ---- two groups --------------------------------------------------------------------------


@pytest.fixture
def groups(world):
    """Mac and mini, Omen and Book; then the Mac used the code of Omen."""
    mac, mini, omen, book = (world.computer(name) for name in ("Mac", "mini", "Omen", "Book"))
    mac.use(mini.code())
    omen.use(book.code())
    mac.use(omen.code())
    return SimpleNamespace(mac=mac, mini=mini, omen=omen, book=book, all={"Mac", "mini", "Omen", "Book"})


def test_two_groups_are_one_after_the_question(world, groups):
    [question] = groups.mac.view()["questions"]
    assert (question["t"], question["id"], question["names"][0], set(question["names"])) == (
        "connect", groups.omen.key, "Mac", groups.all)
    assert groups.mac.list() == {"Mac", "mini"} and groups.omen.list() == {"Omen", "Book"}
    assert not groups.omen.view()["questions"]

    assert groups.mac.edit(do="connect_all", of=question["of"])["questions"] == []
    for one in (groups.mac, groups.mini, groups.omen, groups.book):
        assert one.list() == groups.all
    assert _all_open_each_other(groups.mac, groups.mini, groups.omen, groups.book)


def test_only_these_two_stay_paired_and_share_no_list(world, groups):
    view = groups.mac.edit(do="only", of=groups.omen.key)
    assert view["questions"] == [] and groups.mac.opens(groups.omen)
    assert groups.mac.list() == {"Mac", "mini"} and groups.omen.list() == {"Omen", "Book"}
    [row] = groups.omen.rows(groups.mac)
    assert row["mine"] is False
    said = len(world.said)
    groups.mac.use(world.computer("New").code())
    assert not any(data.get("list") for sender, to, data in world.said[said:] if {sender, to} == {"Mac", "Omen"})


def test_what_one_group_had_removed_stays_removed(world):
    mac, mini, omen, book, old = (world.computer(name) for name in ("Mac", "mini", "Omen", "Book", "Old"))
    mac.use(mini.code())
    mac.use(old.code())
    mac.edit(do="remove", key=old.key, lost=True)
    omen.use(book.code())
    mac.use(omen.code())
    mac.edit(do="connect_all", of=omen.key)
    with world.at(omen):
        state = store.load()
        assert any(fact["t"] == "remove" and fact["id"] == old.key and fact["lost"] for fact in state.facts.values())
    assert mac.list() == book.list() == {"Mac", "mini", "Omen", "Book"}


# ---- the phone is the middle ------------------------------------------------------------------


def test_two_computers_that_only_the_phone_has_met_open_each_other(world):
    mac, omen, phone = world.computer("Mac"), world.computer("Omen"), world.phone()
    phone.pair(omen)
    assert omen.list() == {"Omen", "iPhone"} and phone.held["join"]
    world.switch(omen, False)
    phone.pair(mac)
    assert mac.list() == set() and phone.told["Mac"]["list"] == ""    # It waits until the phone reaches Omen.
    world.switch(omen, True)
    phone.connect(omen, omen.rows(phone)[0]["id"])
    phone.bring(mac, through=omen)
    assert mac.list() == omen.list() == {"Mac", "Omen", "iPhone"}
    assert _all_open_each_other(mac, omen)
    with world.at(omen):
        assert next(fact["by"] for fact in store.load().facts.values() if fact["id"] == mac.key) == phone.key


def test_the_phone_joins_two_groups(world):
    mac, mini, omen, book, phone = *(world.computer(name) for name in ("Mac", "mini", "Omen", "Book")), world.phone()
    mac.use(mini.code())
    omen.use(book.code())
    phone.pair(omen)
    phone.pair(mac)
    # The Mac says whom it has, for the question on the phone, and does nothing by itself.
    assert mini.key in phone.cards and mac.list() == {"Mac", "mini"}
    phone.bring(mac, (mini,), through=omen)
    everybody = {"Mac", "mini", "Omen", "Book", "iPhone"}
    assert mac.list() == mini.list() == omen.list() == book.list() == everybody
    assert _all_open_each_other(mac, mini, omen, book)


def test_a_phone_may_answer_and_remove_and_a_stranger_may_not(world):
    mac, omen, phone = world.computer("Mac"), world.computer("Omen"), world.phone()
    mac.use(omen.code())
    phone.pair(mac)
    assert omen.list() == {"Mac", "Omen", "iPhone"}
    with world.at(mac):
        [link] = [link for link in mac.exchange.links if link.key == phone.key]
        with pytest.raises(EditError, match="at the computer itself"):
            mac.exchange.edit(link, {"do": "start_again"})
        assert not mac.exchange.may_edit(None)
    phone.edit(mac, do="remove", key=omen.key)
    assert mac.list() == {"Mac", "iPhone"} and not mac.rows(omen)
    guest = Phone(world, "Guest")
    guest.pair(mac, mine=False)
    with world.at(mac):
        assert not mac.exchange.may_edit(next(link for link in mac.exchange.links if link.key == guest.key))


# ---- removal ---------------------------------------------------------------------------------


def test_a_removed_computer_loses_every_way_in_and_says_who_removed_it(world):
    mac, omen, mini = (world.computer(name) for name in ("Mac", "Omen", "mini"))
    mac.use(omen.code())
    mini.use(omen.code())
    omen.edit(do="remove", key=mini.key)
    assert mac.list() == omen.list() == {"Mac", "Omen"}
    assert not any(one.rows(mini) or one.opens(mini) for one in (mac, omen))
    assert mini.view()["removed_by"] == omen.key and not mini.opens(mac)
    # "OK": it forgets the others, and can be paired again.
    assert mini.edit(do="leave")["removed_by"] == ""
    with world.at(mini):
        assert machines.list_machines() == [machine for machine in machines.list_machines() if not peer.is_paired(machine)]
    mini.use(mac.code())
    assert mini.list() == omen.list() == {"Mac", "Omen", "mini"} and _all_open_each_other(mac, omen, mini)


def test_a_computer_that_was_off_hears_of_a_removal_later(world):
    mac, omen, mini = (world.computer(name) for name in ("Mac", "Omen", "mini"))
    mac.use(omen.code())
    mini.use(omen.code())
    world.switch(omen, False)
    mac.edit(do="remove", key=mini.key)
    assert mac.device(mini)["unaware"] == ["Omen"] and mini.opens(omen) is False
    world.switch(omen, True)
    assert mac.device(mini)["unaware"] == [] and omen.list() == {"Mac", "Omen"} and not omen.rows(mini)


def test_who_has_heard_of_a_removal_is_passed_on_and_the_notice_can_be_closed(world):
    mac, omen, mini, book = (world.computer(name) for name in ("Mac", "Omen", "mini", "Book"))
    for one in (mac, mini, book):
        one.use(omen.code())
    world.switch(mini, False)
    mac.edit(do="remove", key=book.key)
    assert mac.device(book)["unaware"] == omen.device(book)["unaware"] == ["mini"]
    # The mini comes back where only Omen reaches it: the Mac hears of it from Omen.
    world.blocked = {mac, mini}
    world.switch(mini, True)
    assert not mac.opens(mini) and not mini.opens(mac)
    assert mac.device(book)["unaware"] == omen.device(book)["unaware"] == []

    world.switch(mini, False)
    mac.edit(do="remove", key=omen.key)
    assert mac.device(omen)["unaware"] == ["mini"]
    mac.edit(do="yes", of=omen.key)
    assert mac.device(omen)["unaware"] == []


def test_a_computer_removed_while_it_was_off_learns_who_did_it(world):
    mac, omen, mini = (world.computer(name) for name in ("Mac", "Omen", "mini"))
    mac.use(omen.code())
    mini.use(omen.code())
    world.switch(mini, False)
    mac.edit(do="remove", key=mini.key)
    world.switch(mini, True)
    assert mini.view()["removed_by"] == mac.key and mini.list() == set()
    assert not mac.rows(mini) and not omen.rows(mini)
    # Paired again with one of them before it has said OK: it is back everywhere.
    omen.use(mini.code())
    assert mini.view()["removed_by"] == "" and mini.list() == mac.list() == {"Mac", "Omen", "mini"}
    assert _all_open_each_other(mac, omen, mini)


def test_removing_a_computer_from_the_machine_list_removes_it_everywhere(world, monkeypatch):
    mac, omen, mini = (world.computer(name) for name in ("Mac", "Omen", "mini"))
    mac.use(omen.code())
    mini.use(omen.code())
    monkeypatch.setattr(my_devices_exchange, "exchange", mac.exchange)
    with world.at(mac):
        [entry] = [machine for machine in machines.list_machines() if machine.key == mini.key]
        assert machine_actions._delete_machine(entry.id) is True
    world.settle()
    assert mac.list() == omen.list() == {"Mac", "Omen"} and not omen.rows(mini)


def test_what_a_removed_device_let_in_ends_with_it(world):
    mac, omen, mini, phone = *(world.computer(name) for name in ("Mac", "Omen", "mini")), world.phone()
    mac.use(omen.code())
    phone.pair(mac)
    [row] = mac.rows(phone)
    # With codes it asked the Mac for: a browser, a phone with another key, and by that one a third entry.
    browser, _ = mac.devices.redeem(mac.devices.create_pairing(maker=row["id"], mine=True)[0], browser=True)
    second, _ = mac.devices.redeem(mac.devices.create_pairing(maker=row["id"], mine=True)[0])
    third, _ = mac.devices.redeem(mac.devices.create_pairing(maker=second.id, mine=True)[0])
    # A computer that came in this way counts as added by the phone, and stays: the person is shown it by name.
    mini.use(mac.code(maker=row["id"]))
    assert mac.device(mini)["added"]["by"] == phone.key
    omen.edit(do="remove", key=phone.key, lost=True)
    assert not {browser.id, second.id, third.id} & {one["id"] for one in mac.devices.list()}
    assert mac.list() == omen.list() == {"Mac", "Omen", "mini"} and _all_open_each_other(mac, omen, mini)


def test_a_device_whose_maker_is_gone_is_asked_about_before_it_comes_in(world):
    mac, omen, first, second = world.computer("Mac"), world.computer("Omen"), world.phone(), Phone(world, "Other")
    mac.use(omen.code())
    first.pair(mac)
    [row] = mac.rows(first)
    made, _ = mac.devices.redeem(mac.devices.create_pairing(maker=row["id"], mine=True)[0])
    mac.devices.identify(made.id, "d" * 32, "phone")
    mac.devices._drop(row["id"])    # As when it was not used for too long.
    second.connect(mac, made.id)
    second.send(mac, mine=True)
    world.settle()
    assert "Other" not in mac.list()
    [question] = mac.view()["questions"]
    assert [device["key"] for device in question["devices"]] == [second.key]
    mac.edit(do="yes", of="mine", keys=[second.key])
    assert "Other" in mac.list()


def test_a_computer_that_left_has_a_new_key_and_the_old_one_opens_nothing(world):
    mac, omen, mini, guest = (world.computer(name) for name in ("Mac", "Omen", "mini", "Guest"))
    mac.use(omen.code())
    guest.use(mac.code(mine=False))
    old, token = mac.key, mac.app.auth_state.token
    mac.edit(do="start_again")
    assert mac.key != old and mac.app.auth_state.token != token
    mac.use(omen.code())
    assert mac.list() == omen.list() == {"Mac", "Omen"} and _all_open_each_other(mac, omen)
    old = mac.key
    guest.use(mac.code(mine=False))
    mini.use(omen.code())
    omen.edit(do="remove", key=mac.key, lost=True)
    assert mac.view()["removed_by"] == omen.key
    # Paired again without a word to the notice: a new key too.
    mac.use(omen.code())
    assert mac.key != old and mac.list() == omen.list() == mini.list() == {"Mac", "Omen", "mini"}
    with world.at(omen):
        assert old not in rules.devices_in(store.load())
    # "Only this computer" is no part of it and goes on, under the key it knows.
    assert [row["mine"] for row in mac.rows(guest)] == [False]
    world.switch(guest, False)
    world.switch(guest, True)
    assert any(way.client is guest and way.server is mac and way.up for way in world.connections if hasattr(way, "up"))
    assert mac.view()["questions"] == guest.view()["questions"] == [] and guest.list() == set()


def test_a_computer_that_left_alone_is_in_once_when_it_comes_back(world):
    mac, omen, mini = (world.computer(name) for name in ("Mac", "Omen", "mini"))
    mac.use(omen.code())
    mini.use(omen.code())
    for one in (omen, mini):
        world.switch(one, False)
    mac.edit(do="leave")    # Nobody hears of it.
    for one in (omen, mini):
        world.switch(one, True)
    assert omen.device(mac)["reach"] == mini.device(mac)["reach"] == "started_again"
    mac.use(omen.code())
    assert mac.list() == omen.list() == mini.list() == {"Mac", "Omen", "mini"}
    assert _all_open_each_other(mac, omen, mini)


def test_starting_again_ends_every_credential_and_the_others_can_follow(world):
    mac, omen, mini = (world.computer(name) for name in ("Mac", "Omen", "mini"))
    mac.use(omen.code())
    mini.use(omen.code())
    browser, _ = mac.devices.redeem(mac.devices.create_pairing()[0], browser=True)
    mac.edit(do="start_again")
    assert mac.devices.list() == [] and mac.list() == set()
    assert all(mac.device(one)["again"] and not mac.device(one)["in"] for one in (omen, mini))
    assert omen.device(mac)["reach"] == "started_again" and omen.list() == {"Mac", "Omen", "mini"}

    omen.use(mac.code())
    # Omen came over to the new list; the mini, not paired again, stays with nobody of it.
    assert mac.list() == omen.list() == {"Mac", "Omen"} and _all_open_each_other(mac, omen)
    assert not mac.rows(mini) and mini.device(omen)["reach"] == "started_again"
    mini.use(mac.code())
    assert mac.list() == omen.list() == mini.list() == {"Mac", "Omen", "mini"}
    assert "again" not in mac.device(mini)


def _reinstalled(world, omen: Computer) -> Computer:
    """Omen after its data was lost: the same computer, address and name."""
    world.switch(omen, False)
    world.everybody.remove(omen)
    shutil.rmtree(omen.dir)
    return world.computer("Omen", omen.address)


@pytest.mark.parametrize("its_code", [True, False])
def test_a_computer_that_lost_its_data_is_in_once(world, monkeypatch, its_code):
    mac, omen, mini = (world.computer(name) for name in ("Mac", "Omen", "mini"))
    mac.use(omen.code())
    mini.use(mac.code())
    entry, old = mac.entry(omen), omen.key
    omen = _reinstalled(world, omen)
    # Facts carry integer Unix seconds; ensure the reinstalled device's add fact
    # is strictly newer even when the test runs both pairings within one second.
    real_time = time.time
    monkeypatch.setattr(store, "time", SimpleNamespace(time=lambda: real_time() + 2))
    monkeypatch.setattr(my_devices_exchange, "exchange", mac.exchange)
    if its_code:    # The dialog that added it asks, and merges the two entries.
        link = omen.code()
        with world.at(mac):
            new, before = machine_actions._connect_new(link, "")
            assert before.id == entry.id
            machine_actions._merge_machines(before.id, new.id)
        mac.exchange._refused.clear()
        world.settle()
    else:
        omen.use(mac.code())
        [question] = mac.view()["questions"]
        assert question == {"t": "again", "of": old, "id": omen.key, "name": "Omen"}
        mac.edit(do="yes", of=old)
    assert mac.list() == mini.list() == omen.list() == {"Mac", "Omen", "mini"}
    assert not any(one.view()["questions"] for one in (mac, mini, omen))
    assert _all_open_each_other(mac, omen, mini)
    # What was written down under the entry still finds it.
    assert mac.entry(omen).id == entry.id


def test_two_accounts_on_one_computer_both_stay(world):
    mac, omen, second = world.computer("Mac"), world.computer("Omen"), world.computer("Second")
    world.hardware["Second"] = "Omen"
    mac.use(omen.code())
    second.use(mac.code())
    [question] = mac.view()["questions"]
    assert question["t"] == "again"
    mac.edit(do="no", of=question["of"])
    assert mac.view()["questions"] == [] and mac.list() == {"Mac", "Omen", "Second"}


def test_leaving_leaves_the_others_together(world):
    mac, omen, mini = (world.computer(name) for name in ("Mac", "Omen", "mini"))
    mac.use(omen.code())
    mini.use(omen.code())
    omen.edit(do="leave")
    assert omen.list() == set() and mac.list() == mini.list() == {"Mac", "mini"}
    assert _all_open_each_other(mac, mini) and not omen.devices.list()


# ---- after the update ----------------------------------------------------------------------


@pytest.fixture
def updated(world):
    """Mac and Omen paired in both directions, and the mini with the Mac, before there was a list."""
    mac, omen, mini = (world.computer(name) for name in ("Mac", "Omen", "mini"))
    exchanges = [one.exchange.question for one in (mac, omen, mini)]
    for one in (mac, omen, mini):
        one.exchange.question = lambda _row: {}
    mac.use(omen.code(mine=None))
    omen.use(mac.code(mine=None))
    mini.use(mac.code(mine=None))
    for one in (mac, omen, mini):
        with world.at(one):
            for machine in machines.list_machines():
                if peer.is_paired(machine):
                    machines.change_entry(machine.id, lambda raw: [raw.pop(name, None) for name in ("mine", "key")])
    for one, question in zip((mac, omen, mini), exchanges, strict=True):
        one.exchange.question = question
    world.connections.clear()
    world.settle()
    return SimpleNamespace(mac=mac, omen=omen, mini=mini)


def test_after_the_update_the_paired_devices_are_asked_about_once(world, updated):
    mac, omen, mini = updated.mac, updated.omen, updated.mini
    assert mac.list() == omen.list() == mini.list() == set()
    [question] = mac.view()["questions"]
    assert question["t"] == question["of"] == "mine"
    assert {device["name"]: device["ticked"] for device in question["devices"]} == {"Omen": True, "mini": False}

    mac.edit(do="add", key=omen.key)
    view = mac.edit(do="no", of="mine")
    assert view["questions"] == [] and mac.list() == omen.list() == {"Mac", "Omen"} and mini.list() == set()
    [row] = mac.rows(mini)
    assert row["mine"] is False
    # Omen was not asked: it is told, and can undo it.
    [news] = omen.view()["news"]
    assert (news["t"], news["on"]) == ("joined", mac.key)
    assert omen.view()["questions"] == []
    omen.edit(do="leave")
    assert omen.list() == set() and "Omen" not in mac.list() and omen.view()["news"] == []


def test_an_ok_to_the_news_keeps_the_list(world, updated):
    updated.mac.edit(do="yes", of="mine", keys=[updated.omen.key, updated.mini.key])
    # The Mac holds no credential of the mini, so somebody must say it there too.
    assert updated.omen.list() == {"Mac", "Omen"} and updated.mini.list() == set()
    updated.mini.edit(do="yes", of="mine", keys=[updated.mac.key])
    assert updated.omen.list() == updated.mini.list() == {"Mac", "Omen", "mini"}
    assert _all_open_each_other(updated.mac, updated.omen, updated.mini)
    [news] = [item for item in updated.omen.view()["news"] if item["t"] == "joined"]
    assert not [item for item in updated.omen.edit(do="yes", of=news["of"])["news"] if item["t"] == "joined"]
    assert updated.omen.list() == {"Mac", "Omen", "mini"}


def test_after_the_update_the_phone_says_which_computer_is_its_own(world):
    mac, omen, phone = world.computer("Mac"), world.computer("Omen"), world.phone()
    phone.pair(mac, mine=None)
    phone.pair(omen, mine=None)
    assert mac.list() == omen.list() == set()
    phone.send(mac, mine=True)
    world.settle()
    assert mac.list() == {"Mac", "iPhone"} and mac.view()["questions"] == []
    assert [(news["t"], news["on"]) for news in mac.view()["news"]] == [("joined", phone.key)]
    phone.send(omen, mine=True, list={"id": phone.held["id"]})
    phone.bring(omen, through=mac)
    assert omen.list() == mac.list() == {"Mac", "Omen", "iPhone"} and _all_open_each_other(mac, omen)
    # "Not right? Undo."
    [news] = [news for news in omen.view()["news"] if news["t"] == "joined"]
    omen.edit(do="no", of=news["of"])
    assert omen.list() == set() and mac.list() == {"Mac", "iPhone"}


def test_the_person_is_told_to_say_yes_on_the_other_computer_too(world):
    mac, omen = world.computer("Mac"), world.computer("Omen")
    mac.use(omen.code(mine=None), mine=None)
    assert "waits" not in omen.device(mac)
    omen.edit(do="yes", of="mine", keys=[mac.key])
    # Omen holds no credential of the Mac, so somebody must say it there too.
    assert omen.device(mac)["waits"] is True and omen.view()["questions"] == [] and omen.list() == set()
    mac.edit(do="yes", of="mine", keys=[omen.key])
    assert mac.list() == omen.list() == {"Mac", "Omen"} and "waits" not in omen.device(mac)


def test_no_on_the_other_computer_ends_the_waiting(world):
    mac, omen = world.computer("Mac"), world.computer("Omen")
    mac.use(omen.code(mine=None), mine=None)
    omen.edit(do="yes", of="mine", keys=[mac.key])
    mac.edit(do="no", of="mine")
    assert "waits" not in omen.device(mac) and omen.view()["questions"] == mac.view()["questions"] == []


@pytest.mark.parametrize("yes", [True, False])
def test_an_answer_counts_for_a_pairing_that_proves_its_key_later(world, yes):
    mac, omen = world.computer("Mac"), world.computer("Omen")
    mac.use(omen.code(mine=None), mine=None)
    omen.edit(do="yes" if yes else "no", of="mine", keys=[mac.key])
    omen.use(mac.code(mine=None), mine=None)    # The other direction binds only now.
    assert omen.view()["questions"] == []
    assert omen.list() == ({"Mac", "Omen"} if yes else set())


# ---- who gets no list ------------------------------------------------------------------------


def test_a_computer_for_this_one_only_gets_no_list(world):
    mac, omen, guest = (world.computer(name) for name in ("Mac", "Omen", "Guest"))
    mac.use(omen.code())
    said = len(world.said)
    guest.use(omen.code(mine=False))
    assert guest.opens(omen) and guest.list() == set() and mac.list() == {"Mac", "Omen"}
    assert not any(name in data.get("list", {}) for _, to, data in world.said[said:] if to == "Guest"
                   for name in ("facts", "cards"))
    assert omen.device(guest)["in"] is False and not mac.rows(guest)
    assert omen.view()["questions"] == guest.view()["questions"] == []


def test_a_computer_with_a_copied_folder_gets_no_list(world):
    mac, omen = world.computer("Mac"), world.computer("Omen")
    mac.use(omen.code())
    shutil.copytree(mac.dir, world.root / "Copy")
    copy = world.computer("Copy")
    assert copy.key != mac.key and copy.list() == set()
    world.settle()
    assert omen.list() == {"Mac", "Omen"} and not omen.rows(copy)
    [question] = [question for question in copy.view()["questions"] if question["t"] == "moved"]
    # A second computer: nothing of the first one changes.
    copy.edit(do="no", of=question["of"])
    assert copy.view()["questions"] == [] and omen.list() == {"Mac", "Omen"}


def test_a_repaired_computer_takes_the_place_of_what_it_was(world):
    mac, omen = world.computer("Mac"), world.computer("Omen")
    mac.use(omen.code())
    world.switch(mac, False)
    world.everybody.remove(mac)
    shutil.copytree(mac.dir, world.root / "Mac2")
    repaired = world.computer("Mac2")
    repaired.edit(do="yes", of="moved")
    repaired.use(omen.code())
    assert omen.list() == repaired.list() == {"Mac2", "Omen"}
    with world.at(omen):
        assert mac.key not in rules.devices_in(store.load())


def test_the_development_version_stays_apart(world):
    mac, dev = world.computer("Mac"), world.computer("Dev", profile="dev")
    mac.use(dev.code())
    dev.use(mac.code())
    assert mac.list() == dev.list() == set()
    assert dev.view() == {"devices": [], "questions": [], "news": [], "removed_by": ""}
    for one, named in ((mac, True), (dev, False)):    # A phone does not wait for a proof that never comes.
        with world.at(one):
            assert ("device_keys" in handshake.server_identity()["capabilities"]) is named
    with world.at(dev), pytest.raises(EditError, match="development"):
        dev.exchange.edit(None, {"do": "start_again"})


def test_a_device_of_somebody_else_is_never_added(world, monkeypatch):
    mac, omen = world.computer("Mac"), world.computer("Omen")
    whole = store.own_card

    def card(me, ways):
        if world.now is not omen:
            return whole(me, ways)
        from openprogram.host.my_devices import facts
        body = facts.body(facts.CARD, whole(me, ways))
        return facts.seal(facts.CARD, {**body, "owner": "somebody"})

    monkeypatch.setattr(store, "own_card", card)
    mac.use(omen.code())
    assert mac.list() == set() and mac.opens(omen)
    with world.at(mac), pytest.raises(EditError):
        mac.exchange.edit(None, {"do": "add", "key": omen.key})


# ---- addresses --------------------------------------------------------------------------------


def test_a_new_address_reaches_everybody_and_the_old_one_goes_after_proof(world):
    mac, omen = world.computer("Mac"), world.computer("Omen")
    mac.use(omen.code())
    old, new = omen.address, "http://192.168.7.7:18100"

    def routes() -> list[str]:
        with world.at(mac):
            [machine] = [machine for machine in machines.list_machines() if machine.key == omen.key]
            return peer.routes_of(machine.connection.settings)

    omen.ways = [new, old]    # Both answer while it changes, as the connection of now goes on.
    omen.move(new)
    omen.ways = [new, old]
    world.settle()
    assert set(routes()) == {old, new}
    omen.ways = [new]
    world.switch(omen, False)
    world.switch(omen, True)
    assert mac.opens(omen) and routes() == [new]


def test_a_computer_at_an_old_address_that_passes_the_question_on_gets_no_credential(world):
    mac, omen = world.computer("Mac"), world.computer("Omen")
    mac.use(omen.code())
    old = omen.address
    world.switch(omen, False)
    omen.move("http://192.168.7.7:18100")
    world.relays[old] = omen.address
    before = len(world.asked)
    world.switch(omen, True)
    through = [(path, status) for method, address, path, status, _ in world.asked[before:] if address == old]
    assert through and all(status in (400, 421) for _, status in through)
    # Omen itself reached the Mac, and its card said where it is now.
    assert mac.opens(omen)


# ---- what is sent ---------------------------------------------------------------------------------


def test_a_long_list_goes_in_parts_and_is_not_sent_twice(world, monkeypatch):
    monkeypatch.setattr(my_devices_exchange, "PART_BYTES", 1500)
    mac, omen, mini = (world.computer(name) for name in ("Mac", "Omen", "mini"))
    mac.use(omen.code())
    mini.use(omen.code())
    parts = [data["list"]["part"] for _, to, data in world.said if to == "mini" and "part" in data.get("list", {})]
    assert parts and max(of for _, of in parts) > 1
    assert mini.list() == mac.list() == {"Mac", "Omen", "mini"}
    said = len(world.said)
    world.settle()
    assert len(world.said) == said


def test_malformed_input_changes_nothing(world):
    mac, omen = world.computer("Mac"), world.computer("Omen")
    mac.use(omen.code())
    with world.at(mac):
        [link] = [link for link in mac.exchange.links if link.key == omen.key and link.machine]
        whole = store.list_part()
        for part in ({"id": 7}, {"id": whole["id"], "facts": "x", "cards": [1, {"b": 3}], "seen": {"a": "b"}},
                     {"id": whole["id"], "part": [2, 2]}, {"id": whole["id"], "part": [0, 99]}, {"id": "", "was": 5},
                     {"id": "f" * 32, "facts": whole["facts"], "good": [None], "cards": [], "adopt": True},
                     {"id": "0" * 32, "facts": whole["facts"], "seen": [1], "was": [whole["id"]]}, [], None):
            mac.exchange.handle(link, {"list": part, "card": {"b": "x", "s": 1}, "mine": "yes"})
        for cmd in ({}, {"do": "add"}, {"do": "add", "key": own.b64(b"k" * 32)}, {"do": "remove", "key": 5}):
            with pytest.raises(EditError):
                mac.exchange.edit(None, cmd)
        for cmd in ({"do": "yes"}, {"do": "no", "of": "f" * 32}, {"do": "yes", "of": ["x"]}):
            mac.exchange.edit(None, cmd)
    world.settle()
    assert mac.list() == omen.list() == {"Mac", "Omen"} and _all_open_each_other(mac, omen)


def test_a_wrong_signature_or_an_old_number_binds_nothing(world):
    mac, omen = world.computer("Mac"), world.computer("Omen")
    row, _ = mac.devices.redeem(mac.devices.create_pairing(mine=True)[0])
    asked = {"key": omen.key, "nonce": own.b64(b"n" * 32)}
    with world.at(mac):
        said, (fields, until) = mac.exchange.answer(row.id, asked)
        for ticket, sig in (((fields, until), "x"), ((fields, until), own.sign("bind-client", *fields)),
                            ((fields, time.monotonic() - 1), "")):
            with pytest.raises(ValueError):
                mac.exchange.bound(ticket, sig, lambda *_a, **_k: None, lambda: True)
        for bad in ({}, {"key": omen.key}, {"key": "short", "nonce": asked["nonce"]}):
            with pytest.raises(ValueError):
                mac.exchange.answer(row.id, bad)
        assert mac.devices.row(row.id)["key"] == "" and mac.exchange.links == []


# ---- the frames themselves ---------------------------------------------------------------------------


class Socket:
    """A connection to this Worker, as its actions see it."""

    def __init__(self, auth, device_id: str | None, **state) -> None:
        self.scope = {"state": {"device_id": device_id, "authority": auth.authority, **state}, "headers": [],
                      "app": SimpleNamespace(state=SimpleNamespace(owner_auth=auth))}
        self.frames: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.frames.append(json.loads(text))

    async def said(self, kind: str, field: str) -> dict:
        """The first answer of this kind with this field, once it is there."""
        while True:
            for frame in self.frames:
                if frame["type"] == kind and field in frame["data"]:
                    return frame["data"]
            await asyncio.sleep(0.002)


@pytest.fixture
def worker(world, monkeypatch):
    """The Mac as this Worker: the real actions with its own exchange."""
    mac = world.computer("Mac")
    sockets: list[Socket] = []
    monkeypatch.setattr("openprogram.interfaces.server.server._ws_connections", sockets)
    monkeypatch.setattr(my_devices_actions, "limited_access", lambda _scope: False)

    async def tell(device_id: str | None, *commands: dict, socket: Socket | None = None) -> Socket:
        monkeypatch.setattr("openprogram.interfaces.server.server._loop", asyncio.get_running_loop())
        if socket is None:
            socket = Socket(mac.app.auth_state, device_id)
            sockets.append(socket)
        for command in commands:
            await {**my_devices_actions.ACTIONS, **machine_actions.ACTIONS}[command["action"]](socket, command)
        return socket

    with world.at(mac):
        yield SimpleNamespace(mac=mac, tell=tell, run=lambda story: asyncio.run(asyncio.wait_for(story, 30)))


ME = {"id": "c" * 32, "kind": "phone", "name": "iPhone"}


def test_an_older_device_gets_exactly_the_answer_it_got_before(worker):
    row, _ = worker.mac.devices.redeem(worker.mac.devices.create_pairing(mine=True)[0])

    async def story() -> list[dict]:
        socket = await worker.tell(row.id, {"action": "my_devices", "me": ME})
        # Only a page that asked for the view hears of changes to it.
        await worker.tell(None, {"action": "my_devices_view", "request_id": "r"})
        my_devices_exchange._show({"devices": []})
        await asyncio.sleep(0.05)
        return socket.frames

    [answer] = worker.run(story())
    assert answer["type"] == "my_devices" and set(answer["data"]) == {"me"}


def test_a_phone_proves_its_key_and_the_page_hears_of_it(world, worker):
    phone, mac = world.phone(), worker.mac
    row, _ = mac.devices.redeem(mac.devices.create_pairing(mine=True)[0])
    asked = {"key": phone.key, "nonce": own.b64(b"n" * 32)}

    async def story() -> None:
        page = await worker.tell(None, {"action": "my_devices_view", "request_id": "r"})
        assert (await page.said("my_devices_view", "request_id"))["request_id"] == "r"
        socket = await worker.tell(row.id, {"action": "my_devices", "me": ME, **asked})
        said = await socket.said("my_devices", "sig")
        # Before the proof nothing it sends counts, and it may decide nothing.
        await worker.tell(None, {"action": "my_devices", "card": phone.card()},
                          {"action": "my_devices_edit", "do": "leave", "request_id": "e"}, socket=socket)
        refused = await socket.said("my_devices_view", "error_code")
        assert (refused["error_code"], refused["request_id"]) == ("not_allowed", "e")
        assert phone.key not in store.cards()

        fields = (phone.key, said["key"], asked["nonce"], said["nonce"], row.id)
        assert own.check(said["key"], said["sig"], "bind-server", *fields)
        await worker.tell(None, {"action": "my_devices", "bind": phone.sign("bind-client", *fields)},
                          {"action": "my_devices", "card": phone.card(), "list": {"id": ""}},
                          {"action": "my_devices", "mine": True}, socket=socket)
        assert (await socket.said("my_devices", "mine"))["mine"] is True
        assert (await socket.said("my_devices", "card"))["card"]
        while not any("join" in frame["data"].get("list", {}) for frame in socket.frames):
            await asyncio.sleep(0.002)
        while not any(device["key"] == phone.key and device["in"] for frame in page.frames
                      for device in frame["data"]["devices"]):
            await asyncio.sleep(0.002)
        # The same proof does not serve twice.
        with pytest.raises(OperationError):
            await worker.tell(None, {"action": "my_devices", "bind": phone.sign("bind-client", *fields)}, socket=socket)

    worker.run(story())
    assert mac.list() == {"Mac", "iPhone"}


def test_a_paired_browser_sees_the_list_and_changes_nothing(worker):
    row, _ = worker.mac.devices.redeem(worker.mac.devices.create_pairing(mine=True)[0], browser=True)

    async def story() -> dict:
        socket = await worker.tell(row.id, {"action": "my_devices_view"}, {"action": "my_devices_edit", "do": "start_again"})
        assert (await socket.said("my_devices_view", "devices"))["devices"][0]["here"]
        return await socket.said("my_devices_view", "error")

    assert worker.run(story())["error"] == "Do this at a computer or in the iPhone app."
    assert worker.mac.devices.row(row.id)


@pytest.fixture
def asking(world, worker, monkeypatch):
    """The Mac with Omen in its list, and what a machine command of a device is answered: the owner, a phone of the
    list, a browser, a computer that is only the Mac's, and a device of an earlier version."""
    mac, omen, phone = worker.mac, world.computer("Omen"), world.phone()
    mac.use(omen.code())
    phone.pair(mac)
    guest, _ = mac.devices.redeem(mac.devices.create_pairing(mine=False)[0])
    browser, _ = mac.devices.redeem(mac.devices.create_pairing(mine=True)[0], browser=True)
    older, _ = mac.devices.redeem(mac.devices.create_pairing(mine=True)[0])
    rows = {"owner": None, "phone": mac.rows(phone)[0]["id"], "browser": browser.id, "guest": guest.id, "older": older.id}
    monkeypatch.setattr(my_devices_exchange, "exchange", mac.exchange)
    monkeypatch.setattr(machine_actions, "_machines_changed", lambda: None)

    def ask(who: str, action: str, **fields) -> dict:
        async def story() -> dict:
            link = next((link for link in mac.exchange.links if link.key == phone.key), None) if who == "phone" else None
            socket = Socket(mac.app.auth_state, rows[who], my_devices=link)
            await worker.tell(None, {"action": action, "request_id": "r", **fields}, socket=socket)
            return socket.frames[-1]["data"]

        answer = worker.run(story())
        world.settle()
        return answer

    return SimpleNamespace(mac=mac, omen=omen, ask=ask)


@pytest.mark.parametrize("who, may", [("owner", True), ("phone", True), ("browser", False), ("guest", False), ("older", False)])
def test_only_who_decides_about_the_list_removes_a_computer_of_it(world, asking, monkeypatch, who, may):
    entry = asking.mac.entry(asking.omen)
    if not may:    # Nor by saying that it is another one now.
        with world.at(asking.mac):
            other = machines.save_machine({"name": "Other", "enabled": False, "connection": {
                "kind": "openprogram", "url": "http://192.168.1.99:18100", "device_id": "9" * 16, "token": "t"}})
        monkeypatch.setattr(peer, "may_be_one", lambda _before, _new: True)
        assert asking.ask(who, "merge_machines", keep=entry.id, gone=other.id)["error"] == my_devices_actions.NOT_HERE
    answer = asking.ask(who, "delete_machine", id=entry.id)
    assert answer["ok"] is may and ("Omen" not in asking.mac.list()) is may
    if not may:
        assert answer["error"] == "Do this at a computer or in the iPhone app."
        assert asking.mac.entry(asking.omen).id == entry.id


@pytest.mark.parametrize("who, mine", [("owner", True), ("phone", True), ("browser", None), ("guest", False), ("older", None)])
def test_a_computer_added_by_a_device_is_no_more_than_that_device_is(world, asking, who, mine):
    new = world.computer("New")
    assert asking.ask(who, "connect_openprogram", link=new.code())["ok"] is True
    assert asking.mac.entry(new).mine is mine
    assert ("New" in asking.mac.list()) is (mine is True)
    assert [question["t"] for question in asking.mac.view()["questions"]] == ([] if mine is not None else ["mine"])


def test_the_page_that_leaves_the_list_gets_the_new_token_and_nobody_else(asking):
    before = asking.mac.app.auth_state.token
    assert "token" not in asking.ask("owner", "my_devices_edit", do="no", of="mine")
    assert "token" not in asking.ask("phone", "my_devices_edit", do="remove", key=asking.mac.key)
    renewed = asking.mac.app.auth_state.token
    assert renewed != before
    answer = asking.ask("owner", "my_devices_edit", do="leave")
    assert answer["token"] == asking.mac.app.auth_state.token != renewed
