"""Several computers, each a real Worker in a process of its own (``computer_worker.py``), and a phone.

``Computer`` does what the person does there, over the WebSocket and the
routes the page uses, and tells what is seen there.
"""
from __future__ import annotations

import contextlib
import itertools
import json
import os
import socket
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import httpx
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from tests.support.waiting import wait_until

ROOT = Path(__file__).resolve().parents[2]
_addresses = itertools.count(1)


def _port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _socket(port: int, token: str):
    return connect(f"ws://127.0.0.1:{port}/ws", max_size=None, proxy=None, open_timeout=30,
                   additional_headers={"Authorization": f"Bearer {token}"})


class Computer:
    """``loopback``: the others reach it at the loopback address, as the client of the iPhone app does, which is a
    program of its own."""

    def __init__(self, folder: Path, name: str, *, profile: str = "", root: Path = ROOT, loopback: bool = False) -> None:
        self.name, self.port, self.root, self.folder = name, _port(), root, folder / f"{name}{profile}"
        self.folder.mkdir(parents=True)
        self.profile, self.addresses = profile, [f"http://127.0.0.1:{self.port}" if loopback else self._address()]
        self._process = self._ws = None
        (self.folder / "state").mkdir()
        (self.folder / "state" / "config.json").write_text(json.dumps({"web": {"allowed_origins": self.addresses}}))
        self.begin()

    # ---- the computer

    def _address(self) -> str:
        return f"http://10.254.254.{next(_addresses)}:{self.port}"

    def begin(self) -> None:
        """Switch it on, without waiting for it."""
        self._ws = None
        self._log = (self.folder / "log").open("ab")
        self._process = subprocess.Popen(
            [sys.executable, "-m", "tests.support.computer_worker", str(self.folder), self.name, str(self.port), self.profile],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._log, text=True, cwd=self.root,
            env={**os.environ, "PYTHONPATH": str(self.root)})

    def _started(self) -> None:
        if self._ws is not None:
            return
        for line in self._process.stdout:
            if line.startswith("{"):
                break
        else:
            raise AssertionError(f"{self.name} did not start:\n{self.log()[-4000:]}")
        self.url, self.token = json.loads(line).values()
        # What it prints from now on is read by nobody: the pipe must not fill up.
        threading.Thread(target=self._process.stdout.read, daemon=True).start()
        self._ws = _socket(self.port, self.token)

    def log(self) -> str:
        return (self.folder / "log").read_text(errors="replace")

    def off(self) -> None:
        """Switch it off, as a computer that loses its power."""
        if self._ws is not None:
            self._ws.close()
        self._ws = None
        self._process.kill()
        self._process.wait()
        self._process.stdin.close()
        self._log.close()

    def on(self) -> None:
        self.begin()
        self._started()

    def move(self) -> None:
        """It is at another address now."""
        self._started()
        self.addresses = [self._address()]
        print(json.dumps(self.addresses), file=self._process.stdin, flush=True)

    # ---- the page

    def ask(self, action: str, **fields) -> dict:
        self._started()
        number = uuid.uuid4().hex
        self._ws.send(json.dumps({"action": action, "request_id": number, **fields}))
        while True:
            data = json.loads(self._ws.recv(timeout=60)).get("data")
            if isinstance(data, dict) and data.get("request_id") == number:
                return self._renewed(data)

    def _renewed(self, answer: dict) -> dict:
        """The page signs in anew when it is given a new token."""
        if answer.get("token", self.token) != self.token:
            self.token = answer["token"]
            self._ws.close()
            self._ws = _socket(self.port, self.token)
        return answer

    def http(self, method: str, path: str, **sent) -> httpx.Response:
        self._started()
        return httpx.request(method, self.url + path, headers={"Authorization": f"Bearer {self.token}"},
                             trust_env=False, timeout=60, **sent)

    def code(self, **fields) -> str:
        """A link another computer uses. The page of this version says whose the device is."""
        made = self._renewed(self.http("POST", "/api/auth/pairings", json=fields).json())
        return made["links"][self.addresses[0]]

    def let_in(self) -> dict:
        """What a phone gets that uses a code of this computer."""
        code = self.http("POST", "/api/auth/pairings", json={"mine": True}).json()["code"]
        return httpx.post(self.url + "/api/auth/pair", json={"code": code}, trust_env=False, timeout=60).json()

    def use(self, link: str) -> dict:
        answer = self.ask("connect_openprogram", link=link)
        assert answer["ok"], answer
        return answer

    def edit(self, **cmd) -> dict:
        answer = self.ask("my_devices_edit", **cmd)
        assert answer.get("status") != "error", answer
        return answer

    # ---- what is seen there

    def view(self) -> dict:
        return self.ask("my_devices_view")

    def device(self, name: str) -> dict:
        return next((device for device in self.view()["devices"] if device["name"] == name), {"in": False})

    def list(self) -> set[str]:
        """The names of my devices, as this computer lists them; empty when it has nobody else."""
        view = self.view()
        names = {device["name"] for device in view["devices"] if device["in"]}
        return set() if view["removed_by"] or names == {self.name} else names

    def machines(self) -> list[dict]:
        return [item for item in self.ask("list_machines")["items"] if item["connection"]["kind"] == "openprogram"]

    def opens(self) -> list[str]:
        """The computers it has a working connection to, each entry by its name."""
        return sorted(item["name"] for item in self.machines() if item["status"]["state"] == "connected")

    def rows(self) -> list[dict]:
        """The devices that may sign in here."""
        return self.http("GET", "/api/auth/devices").json()["devices"]


@contextlib.contextmanager
def computers(folder: Path, *names: str, **alike):
    """A function that switches on a computer more, and those of ``names``."""
    started: list[Computer] = []

    def one(name: str, **more) -> Computer:
        started.append(Computer(folder, name, **alike, **more))
        return started[-1]

    try:
        first = [one(name) for name in names]
        for computer in first:
            computer._started()
        yield one, *first
    finally:
        for computer in started:
            if computer._process.poll() is None:
                computer.off()


def until(ready, *seen, what: str = "") -> None:
    """Wait for ``ready``; the failure says what every computer of ``seen`` shows then."""
    if not wait_until(ready, timeout=60, interval=0.2):
        shown = "\n".join(f"{one.name}: {json.dumps(one.view(), ensure_ascii=False)}\n  opens {one.opens()}" for one in seen)
        raise AssertionError(f"not reached: {what}\n{shown}")


def together(*those: Computer, off: tuple[Computer, ...] = ()) -> None:
    """Wait until these and those that are ``off`` are one list, and each of these opens every other through one entry."""
    names, everybody = {one.name for one in those}, {one.name for one in (*those, *off)}

    def ready() -> bool:
        return all({name for name in one.list() if one.device(name).get("kind") == "computer"} == everybody
                   and one.opens() == sorted(names - {one.name}) for one in those)

    until(ready, *those, what=f"{sorted(names)} are together")


def one_way_in_each(*those) -> bool:
    """Every other computer has one entry here, and no more."""
    return all(sorted(row["label"] for row in one.rows()) == sorted(
        f"OpenProgram on {other.name}" for other in those if other is not one) for one in those)


class Phone:
    """What the iPhone app does with the list: it hands on what it does not read, and signs for its own key only."""

    def __init__(self, name: str = "iPhone") -> None:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from openprogram.host.my_devices import key

        self._own, self._private, self.name, self.id = key, Ed25519PrivateKey.generate(), name, uuid.uuid4().hex
        self.key = key.b64(self._private.public_key().public_bytes_raw())
        self.sockets: dict[str, object] = {}
        self.told: dict[str, dict] = {}
        self.cards: dict[str, dict] = {}
        self.held: dict = {}

    def _sign(self, purpose: str, *fields: str) -> str:
        return self._own.b64(self._private.sign(self._own.signed_bytes(purpose, *fields)))

    def _card(self) -> dict:
        text = json.dumps({"v": 1, "key": self.key, "rev": 1, "label": self.id, "kind": "phone", "name": self.name,
                           "system": "ios", "profile": "", "owner": "", "ways": []})
        return {"b": self._own.b64(text.encode()), "s": self._sign("card", text)}

    def pair(self, computer: Computer) -> None:
        """Use a code of that computer, and prove the key on the connection."""
        got = computer.let_in()
        ws = self.sockets[computer.name] = _socket(computer.port, got["token"])
        nonce, me = self._own.b64(os.urandom(32)), {"id": self.id, "kind": "phone", "name": self.name, "system": "ios",
                                                   "machine": "", "profile": ""}
        self.say(computer, me=me, key=self.key, nonce=nonce)
        said = self.hear(computer, lambda data: "sig" in data)
        fields = (self.key, said["key"], nonce, said["nonce"], got["device_id"])
        assert self._own.check(said["key"], said["sig"], "bind-server", *fields)
        self.say(computer, bind=self._sign("bind-client", *fields))
        threading.Thread(target=self._listen, args=(computer, ws), daemon=True).start()
        self.say(computer, card=self._card(), list={"id": self.held.get("id", "")})
        self.keys = {**getattr(self, "keys", {}), computer.name: said["key"]}

    def say(self, computer: Computer, action: str = "my_devices", **data) -> None:
        self.sockets[computer.name].send(json.dumps({"action": action, **data}))

    def hear(self, computer: Computer, wanted) -> dict:
        while True:
            frame = json.loads(self.sockets[computer.name].recv(timeout=60))
            if frame["type"] == "my_devices" and wanted(frame["data"]):
                return frame["data"]

    def _listen(self, computer: Computer, ws) -> None:
        told = self.told.setdefault(computer.name, {})
        with contextlib.suppress(ConnectionClosed, OSError):
            for text in ws:
                frame = json.loads(text)
                data = frame.get("data")
                if frame["type"] == "my_devices_view":
                    told["view"] = data
                if frame["type"] != "my_devices":
                    continue
                if "card" in data:
                    self.cards[computer.name] = data["card"]
                    self._hand_on(data["card"], to=[name for name in self.told if name != computer.name])
                if got := data.get("list"):
                    told["list"] = got["id"]
                    if got.get("facts") and (not self.held or got["id"] == self.held["id"]
                                             or self.held["id"] in got.get("was", ())):
                        self.held = got

    def _hand_on(self, card: dict, *, to: list[str]) -> None:
        if self.held:
            for name in to:
                self.sockets[name].send(json.dumps({
                    "action": "my_devices", "list": {"id": self.held["id"], "facts": [], "cards": [card]}}))

    def bring(self, computer: Computer, *, through: Computer) -> None:
        """``computer`` into the phone's list: one of the list adds it, and it takes over what it is handed."""
        key = self.keys[computer.name]
        self.say(through, list={"id": self.held["id"], "facts": [], "cards": [self.cards[computer.name]]})
        self.say(through, "my_devices_edit", do="add", key=key)
        facts = len(self.held["facts"])
        assert wait_until(lambda: len(self.held["facts"]) > facts)
        self.say(computer, list={**self.held, "adopt": True, "was": [self.told[computer.name].get("list", "")]})
        self._hand_on(self.cards[through.name], to=[computer.name])

    def close(self) -> None:
        for ws in self.sockets.values():
            ws.close()
