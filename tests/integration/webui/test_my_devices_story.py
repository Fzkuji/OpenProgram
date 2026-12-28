"""My devices, with real Workers: pair with one, and all are joined.

Each computer is the production Worker in a process of its own
(``tests/support/computers.py``); they pair, connect and hand on the list as
they do for a person. What a single one does with odd input is in
``tests/component/webui/remote_machines/test_my_devices.py``.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openprogram.host.my_devices import key as own
from openprogram.interfaces.server.device_access import DEVICE_TOKEN_PREFIX
from tests.support import computers as _computers_mod
from tests.support.computers import Computer, Phone, computers, one_way_in_each, together
from tests.support.waiting import wait_until


# Faster test-only retry/watch intervals and no-op fsync in child Worker processes;
# all multi-process Worker IPC, auth, and protocol semantics stay real.
_FAST_WORKER_BOOTSTRAP = (
    "import os, sys\n"
    "sys.path.insert(0, os.environ['PYTHONPATH'])\n"
    "os.fsync = lambda _fd: None\n"
    "from openprogram.state import paths as _paths\n"
    "from openprogram.state.files import last_good, private\n"
    "private.sync_directory = lambda _p: None\n"
    "last_good.keep_previous = lambda _p: None\n"
    "_checked = set()\n"
    "_orig_refuse = _paths._refuse_real_state_under_test\n"
    "def _cached_refuse(c):\n"
    "    k = str(c)\n"
    "    if k not in _checked:\n"
    "        _orig_refuse(c)\n"
    "        _checked.add(k)\n"
    "_paths._refuse_real_state_under_test = _cached_refuse\n"
    "sys.argv = ['computer_worker', *sys.argv[1:]]\n"
    "import tests.support.computer_worker as cw\n"
    "_orig = cw._of_the_list\n"
    "def _fast_of_the_list():\n"
    "    _orig()\n"
    "    from openprogram.interfaces.server import my_devices_exchange\n"
    "    from openprogram.interfaces.server.routes.identity import remote_access\n"
    "    my_devices_exchange.RETRY_SECONDS = (0.05, 0.1)\n"
    "    remote_access.WATCH = 0.05\n"
    "cw._of_the_list = _fast_of_the_list\n"
    "cw.main()\n"
)


def until(ready, *seen, what: str = "") -> None:
    """Wait for ``ready`` with a tight poll interval; failure dumps current state."""
    if not wait_until(ready, timeout=60, interval=0.03):
        shown = "\n".join(f"{one.name}: {json.dumps(one.view(), ensure_ascii=False)}\n  opens {one.opens()}" for one in seen)
        raise AssertionError(f"not reached: {what}\n{shown}")


@pytest.fixture(scope="module", autouse=True)
def _fast_computer_workers():
    orig_begin = Computer.begin
    orig_until = _computers_mod.until

    def fast_begin(self) -> None:
        self._ws = None
        self._log = (self.folder / "log").open("ab")
        self._process = subprocess.Popen(
            [sys.executable, "-c", _FAST_WORKER_BOOTSTRAP, str(self.folder), self.name, str(self.port), self.profile],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._log, text=True, cwd=self.root,
            env={**os.environ, "PYTHONPATH": str(self.root)})

    Computer.begin = fast_begin
    _computers_mod.until = until
    try:
        yield
    finally:
        Computer.begin = orig_begin
        _computers_mod.until = orig_until


def _current_device(other: Computer, name: str, *, key: str = "") -> dict:
    shown = other.view()["devices"]
    if key:
        return next((device for device in shown if device["key"] == key), {"in": False})
    matching = [device for device in shown if device["name"] == name]
    return next((device for device in matching if device["in"]), matching[0] if matching else {"in": False})


def _reset_computer(one: Computer) -> None:
    if one._process.poll() is not None:
        one.on()
    one.edit(do="start_again")
    for item in one.machines():
        one.ask("delete_machine", id=item["id"])
    assert one.machines() == [] and one.rows() == [] and one.list() == set()


@pytest.fixture(scope="module")
def _story_pool(tmp_path_factory):
    root = tmp_path_factory.mktemp("my_devices_story")
    with computers(root, "Mac", "Omen", "Mini") as (_, mac, omen, mini):
        yield mac, omen, mini


@pytest.fixture
def story_computers(_story_pool):
    for one in _story_pool:
        _reset_computer(one)
    try:
        yield _story_pool
    finally:
        for one in _story_pool:
            _reset_computer(one)


def test_three_computers_with_one_off_while_joining_and_while_removing(story_computers):
    mac, omen, mini = story_computers
    mac.use(omen.code(mine=True))
    together(mac, omen)

    # Mac is off while Mini joins by Omen, and Omen is off when Mac is back: Mac and Mini never met.
    mac.off()
    mini.use(omen.code(mine=True))
    together(mini, omen, off=(mac,))
    omen.off()
    mac.on()
    together(mac, mini, off=(omen,))
    omen.on()
    together(mac, omen, mini)
    until(lambda: one_way_in_each(mac, omen, mini), what="one entry for each")
    omen_key = _current_device(mac, "Omen")["key"]
    assert [(news["t"], news["on"] == omen_key) for news in mac.view()["news"]] == [("added", True)]

    # Pairing again changes nothing, and leaves one entry on both sides.
    facts = _current_device(mac, "Omen", key=omen_key)["added"]
    mac.use(omen.code(mine=True))
    together(mac, omen, mini)
    until(lambda: one_way_in_each(mac, omen, mini), what="still one entry for each")
    assert _current_device(mac, "Omen", key=omen_key)["added"] == facts

    # Mini is off while Mac removes Omen: it lets nobody in for long once it has heard.
    mini.off()
    mac.edit(do="remove", key=omen_key)
    until(lambda: omen.view()["removed_by"] and not omen.opens(), omen, what="Omen knows that it is out")
    assert _current_device(mac, "Omen", key=omen_key)["unaware"] == ["Mini"] and mac.opens() == []
    mini.on()
    together(mac, mini)
    until(lambda: _current_device(mac, "Omen", key=omen_key)["unaware"] == [] and one_way_in_each(mac, mini), mac, mini, what="Mini has heard")
    # Omen keeps what it had until its person has read who removed it.
    assert _current_device(omen, "Mac")["key"] == omen.view()["removed_by"] and omen.opens() == []
    omen.edit(do="leave")
    assert not omen.view()["removed_by"] and omen.machines() == [] == omen.rows()

    # Paired once more by hand it is back everywhere.
    omen.use(mini.code(mine=True))
    together(mac, omen, mini)

    for one in (mac, omen, mini):
        private = json.loads((one.folder / "state" / "web" / "device-key.json").read_text())["private"]
        shown = one.log() + json.dumps(one.view()) + (one.folder / "state" / "web" / "my-devices.json").read_text()
        assert private not in shown and DEVICE_TOKEN_PREFIX not in shown


def test_two_groups_become_one_and_find_each_other_at_new_addresses(story_computers, tmp_path):
    mac, omen, mini = story_computers
    book = Computer(tmp_path, "Book")
    try:
        book._started()
        mac.use(omen.code(mine=True))
        mini.use(book.code(mine=True))
        together(mac, omen)
        together(mini, book)

        mac.use(mini.code(mine=True))
        until(lambda: [question["t"] for question in mac.view()["questions"]] == ["connect"], mac, mini, what="the question")
        [question] = mac.view()["questions"]
        assert question["names"][0] == "Mac" and set(question["names"]) == {"Mac", "Omen", "Mini", "Book"}
        assert mac.list() == {"Mac", "Omen"} and mini.list() == {"Mini", "Book"}
        mac.edit(do="connect_all", of=question["of"])
        together(mac, omen, mini, book)
        assert not any(one.view()["questions"] for one in (mac, omen, mini, book))

        # Every address changes, one after the other, while the others are connected.
        those = mac, omen, mini, book
        for one in those:
            one.move()
            until(lambda one=one: all(
                [way["url"] for way in _current_device(other, one.name)["ways"]] == one.addresses for other in those),
                *those, what=f"all know where {one.name} is")
        # A connection that is open stays; the next one is made at the new address.
        for one in those:
            one.off()
        for one in those:
            one.begin()
        together(*those)
        until(lambda: all(
            {url for item in one.machines() for url in (item["connection"]["url"], *item["connection"].get("routes", ()))} == {
                other.addresses[0] for other in those if other is not one} for one in those),
            what="the earlier addresses are forgotten")
    finally:
        if book._process.poll() is None:
            book.off()


def test_the_phone_is_the_middle_and_what_is_not_mine_stays_out(story_computers, tmp_path):
    mac, omen, _mini = story_computers
    guest = Computer(tmp_path, "Guest")
    dev = Computer(tmp_path, "Mac", profile="dev")
    try:
        guest._started()
        dev._started()
        with contextlib.closing(Phone()) as phone:
            phone.pair(omen)
            until(lambda: omen.list() == {"Omen", "iPhone"} and phone.held, omen, what="the phone is in Omen's list")
            phone.pair(mac)
            until(lambda: mac.name in phone.cards and "list" in phone.told.get(mac.name, {}), mac, what="Mac says who it is")
            assert mac.list() == set(), "it starts no list for a phone that has one"
            phone.bring(mac, through=omen)
            # The two computers never met.
            together(mac, omen)
            assert mac.list() == omen.list() == {"Omen", "Mac", "iPhone"}

            # A code for this computer only.
            guest.use(mac.code(mine=False))
            until(lambda: guest.opens() == ["Mac"] and mac.device("Guest").get("row_ids"), guest, mac, what="Guest opens Mac")
            guest_row, = [row for row in mac.rows() if row["label"] == "OpenProgram on Guest"]
            assert guest_row["mine"] is False
            assert [device["name"] for device in guest.view()["devices"] if device["name"] not in ("Guest", "Mac")] == []

            # The development version of Mac is another device, which keeps no list.
            dev.use(mac.code(mine=True))
            until(lambda: dev.opens() == ["Mac"], what="the development version opens Mac")
            assert dev.view() | {"request_id": "", "action": ""} == {
                "devices": [], "questions": [], "news": [], "removed_by": "", "request_id": "", "action": ""}
            assert mac.list() == omen.list() == {"Omen", "Mac", "iPhone"} and guest.list() == set()
            assert omen.opens() == ["Mac"], "neither of the two is known to Omen"

            # What the phone removes is out everywhere, itself included.
            phone.say(omen, "my_devices_edit", do="remove", key=phone.key)
            until(lambda: mac.list() == omen.list() == {"Omen", "Mac"}, mac, omen, what="the phone is out")
            assert not [row for one in (mac, omen) for row in one.rows() if row["kind"] == "phone"]
    finally:
        for extra in (guest, dev):
            if extra._process.poll() is None:
                extra.off()


def _joins(omen, private: str) -> int:
    """How Omen answers who has only a copy of a computer's key."""
    mine = Ed25519PrivateKey.from_private_bytes(own.unb64(private))
    me, nonce, at = own.b64(mine.public_key().public_bytes_raw()), own.b64(b"n" * 32), omen.addresses[0]

    def post(path: str, **said) -> httpx.Response:
        return httpx.post(omen.url + path, json={"v": 1, "key": me, **said}, trust_env=False, timeout=60)

    def sign(purpose: str, *fields: str) -> str:
        return own.b64(mine.sign(own.signed_bytes(purpose, *fields)))

    there = post("/api/auth/hello", nonce=nonce, at=at).json()
    card = json.dumps({"v": 1, "key": me, "rev": 1, "label": "0" * 32, "kind": "computer", "name": "Mac", "system": "",
                       "profile": "", "owner": "", "ways": []})
    return post("/api/auth/join", nonce=there["nonce"], sig=sign("join", me, there["key"], nonce, there["nonce"], at),
                card={"b": own.b64(card.encode()), "s": sign("card", card)}, facts=[]).status_code


def test_a_copy_of_a_computer_is_of_no_use_once_it_has_left_the_list(story_computers):
    mac, omen, _mini = story_computers

    def key_file() -> str:
        return json.loads((mac.folder / "state" / "web" / "device-key.json").read_text())["private"]

    def signs_in(token: str) -> int:
        return httpx.get(mac.url + "/api/auth/devices", headers={"Authorization": f"Bearer {token}"},
                         trust_env=False).status_code

    mac.use(omen.code(mine=True))
    together(mac, omen)
    copied = [(key_file(), mac.token)]
    assert _joins(omen, copied[0][0]) == 200, "until then a copy is as good as the computer"
    mac.edit(do="start_again")
    mac.use(omen.code(mine=True))
    together(mac, omen)
    copied.append((key_file(), mac.token))
    # Removed and paired again, without a word to the notice on it.
    omen.edit(do="remove", key=mac.device("Mac")["key"], lost=True)
    until(lambda: mac.view()["removed_by"], mac, what="Mac knows that it is out")
    omen.use(mac.code(mine=True))
    together(mac, omen)
    assert [(_joins(omen, private), signs_in(token)) for private, token in copied] == [(403, 401)] * 2
    assert signs_in(mac.token) == 200


@pytest.mark.parametrize("its_link", [True, False])
def test_a_computer_whose_data_was_lost_is_in_once_when_it_is_paired_again(story_computers, its_link):
    mac, omen, mini = story_computers
    mac.use(omen.code(mine=True))
    mini.use(omen.code(mine=True))
    together(mac, omen, mini)
    [entry] = [item["id"] for item in mac.machines() if item["name"] == "Omen"]
    old = _current_device(mac, "Omen")["key"]

    omen.off()
    settings = (omen.folder / "state" / "config.json").read_text()
    shutil.rmtree(omen.folder / "state")
    (omen.folder / "state").mkdir()
    # Its settings are restored in one of the two, with the computers it had and without their credentials.
    (omen.folder / "state" / "config.json").write_text(
        json.dumps({"web": {"allowed_origins": omen.addresses}}) if its_link else settings)
    omen.on()
    if its_link:    # The dialog leaves the question to the list, which asks it once.
        assert "replaces" not in mac.use(omen.code(mine=True))
    else:
        omen.use(mac.code(mine=True))
    until(lambda: [question["t"] for question in mac.view()["questions"]] == ["again"], mac, omen, what="the question")
    [question] = mac.view()["questions"]
    assert (question["of"], question["name"]) == (old, "Omen")
    mac.edit(do="yes", of=old)
    together(mac, omen, mini)
    until(lambda: one_way_in_each(mac, omen, mini), what="one entry for each")
    assert [item["id"] for item in mac.machines() if item["name"] == "Omen"] == [entry]
    assert not any(one.view()["questions"] for one in (mac, omen, mini))
