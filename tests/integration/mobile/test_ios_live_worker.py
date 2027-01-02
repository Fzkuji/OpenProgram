"""The iOS client against a real Worker: what of a conversation reaches it, when, and at what cost.

The Worker is the production one with a scripted model (``tests.support.live_worker``), reached
through a relay that can be cut, refuses connections meanwhile and notes the frames of the
socket. The phone is the client ``test_ios_send`` builds from the app's own files.

At the end: its part in the list of the person's devices, with a Worker for each computer.
"""
from __future__ import annotations

import contextlib
import itertools
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import uuid

import pytest
from websockets.sync.client import connect as open_socket

from tests.integration.mobile.test_ios_send import (  # noqa: F401
    Phone,
    client_binary,
    kept,
    pytestmark,
    texts,
)
from tests.support import computers as _computers_mod
from tests.support.computers import Computer, computers, one_way_in_each, together
from tests.support.live_worker import Call, Hold, Say, live_worker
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


class Relay:
    """The way from the phone to the Worker. ``cut`` ends it, ``open`` gives it back."""

    def __init__(self, port: int) -> None:
        self._port = port
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.own = self._listener.getsockname()[1]
        self.origin = f"http://127.0.0.1:{self.own}"
        self._open = True
        self._pairs: list[socket.socket] = []
        # Every message of the phone's sockets since ``forget``: what the phone sent, what it got.
        self.sent: list[dict] = []
        self.got: list[tuple[dict, int]] = []
        # The first bytes of each connection.
        self.heads: list[bytes] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def cut(self) -> None:
        self._open = False
        pairs, self._pairs = self._pairs, []
        for end in pairs:
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)

    def open(self) -> None:
        self._open = True

    def forget(self) -> None:
        self.sent, self.got = [], []

    def bytes_of(self, *kinds: str) -> int:
        return sum(size for frame, size in self.got if frame.get("type") in kinds)

    def close(self) -> None:
        self.cut()
        self._listener.close()

    def _accept(self) -> None:
        while True:
            try:
                phone, _ = self._listener.accept()
            except OSError:
                return
            if not self._open:
                phone.close()
                continue
            worker = socket.create_connection(("127.0.0.1", self._port))
            self._pairs += [phone, worker]
            for source, target, note in ((phone, worker, self._note_sent), (worker, phone, self._note_got)):
                threading.Thread(target=self._carry, args=(source, target, note), daemon=True).start()

    def _note_sent(self, data: bytes) -> None:
        if data != b"ping":
            self.sent.append(json.loads(data))

    def _note_got(self, data: bytes) -> None:
        frame = json.loads(data)
        if frame.get("type") != "pong":
            self.got.append((frame, len(data)))

    def _carry(self, source: socket.socket, target: socket.socket, note) -> None:
        # The Worker answers those who name it by its own address. Compression is not offered to it: the frames are read here.
        names = f"127.0.0.1:{self.own}".encode(), f"127.0.0.1:{self._port}".encode()
        held, frames, begun = b"", False, note == self._note_got
        with contextlib.suppress(OSError):
            while data := source.recv(65536):
                if not begun:
                    self.heads.append(data)
                    begun = True
                target.sendall(data.replace(*names).replace(b"Sec-WebSocket-Extensions", b"X-Not-Offered"))
                held += data
                if not frames and b"\r\n\r\n" in held:
                    head, _, rest = held.partition(b"\r\n\r\n")
                    frames = b"upgrade: websocket" in head.lower()
                    held = rest if frames else b""
                while frames and (read := self._message(held)):
                    message, held = read
                    if message:
                        note(message)
        for end in (source, target):
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)

    def _message(self, held: bytes) -> tuple[bytes, bytes] | None:
        """The first whole message of a socket's bytes, empty for one without text, and what follows it."""
        at, text, words = 0, b"", False
        while len(held) >= at + 2:
            first, second = held[at], held[at + 1]
            size, begin = second & 127, at + 2
            if size > 125:
                wide = 2 if size == 126 else 8
                size, begin = int.from_bytes(held[begin:begin + wide], "big"), begin + wide
            key = held[begin:begin + 4] if second & 128 else b""
            begin += len(key)
            if len(held) < begin + size:
                return None
            part = held[begin:begin + size]
            if key:
                part = bytes(byte ^ key[place % 4] for place, byte in enumerate(part))
            words = words or first & 15 == 1
            text, at = text + part, begin + size
            if first & 128:
                return (text if words else b""), held[at:]
        return None


class Desk:
    """Another device of the same person, which writes in the conversations as well."""

    def __init__(self, worker) -> None:
        self._worker = worker
        # This scripted peer can stay idle for a whole phone conversation.
        # Keep accepting the worker's events so the close frame can get through.
        self._socket = open_socket(worker.url.replace("http", "ws", 1) + "/ws", max_size=None, max_queue=None,
                                   proxy=None, ping_interval=None, additional_headers={"Authorization": f"Bearer {worker.token}"})

    def ask(self, **command) -> None:
        self._socket.send(json.dumps({"request_id": uuid.uuid4().hex, **command}))

    def write(self, chat: str, text: str) -> None:
        self.ask(action="chat", session_id=chat, text=text, history_version=3, client_request_id=uuid.uuid4().hex)

    def until(self, kind: str, chat: str, **fields) -> None:
        while True:
            frame = json.loads(self._socket.recv(timeout=20))
            data = frame.get("data") or frame
            if frame["type"] == kind and chat in (data.get("session_id"), data.get("id")) and data.items() >= fields.items():
                return

    def talk(self, chat: str, text: str, answer: str) -> None:
        """A turn from its question to its end."""
        self._worker.model.reply(Say(answer))
        self.write(chat, text)
        self.until("running_task_clear", chat)
        self._worker.wait_idle(chat)

    def close(self) -> None:
        self._socket.close()


CHAT = "local_a"
# A picture of one point.
DOT = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"


class Setting:
    def __init__(self, worker, binary, home) -> None:
        self.worker, self.model = worker, worker.model
        self._binary, self._home = binary, home
        self.desk = Desk(worker)
        self._things: list = [self.desk]

    def phone(self, name: str = "one") -> tuple[Phone, Relay]:
        """A phone that has read its lists and no conversation. One that was closed is there with what it kept."""
        relay = Relay(int(self.worker.url.rsplit(":", 1)[1]))
        home = self.home(name)
        home.mkdir(exist_ok=True)
        paired = self._ask("/api/auth/pair", {"code": self._ask("/api/auth/pairings", {}, self.worker.token)["code"]})
        self.device = paired["device_id"]
        phone = Phone(self._binary, relay.origin, home, retry="0.1,0.2,0.4", credential=paired["token"])
        self._things += [phone, relay]
        phone.until("ready")
        return phone, relay

    def home(self, name: str) -> Path:
        return self._home / name

    def _ask(self, path: str, body: dict | None, token: str | None = None, method: str = "POST") -> dict:
        request = Request(self.worker.url + path, method=method, data=None if body is None else json.dumps(body).encode(), headers={
            "Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})})
        with urlopen(request, timeout=20) as answer:
            return json.loads(answer.read() or b"{}")

    def revoke(self) -> None:
        self._ask(f"/api/auth/devices/{self.device}", None, self.worker.token, "DELETE")

    def begin(self, *answer) -> None:
        """The other device asks, and the answer is written up to its first ``Hold``."""
        self.model.reply(*answer)
        self.model.held.clear()
        self.desk.write(CHAT, "second question")

    def last_question(self) -> str:
        """The id of what the person wrote last."""
        self.desk.ask(action="load_session", session_id=CHAT, history_version=3)
        while (frame := json.loads(self.desk._socket.recv(timeout=20)))["type"] != "session_loaded":
            pass
        return frame["data"]["turns"][-1]["rows"][0]["id"]

    def close(self) -> None:
        self.model.release()
        for thing in reversed(self._things):
            thing.close()


_CHAT_SEQ = itertools.count(1)


@pytest.fixture(scope="module")
def _shared_worker(tmp_path_factory):
    from openprogram.state import paths

    with live_worker(tmp_path_factory.mktemp("live-worker")) as worker:
        yield worker, paths.get_run_state_path()


def _reset_shared_worker(worker, before_projects: set[str], before_devices: set[str]) -> None:
    from openprogram.state.store.project import project_store, registry
    from openprogram.state.store.session.session_store import shared as _ss_shared

    worker.model.release()
    store = _ss_shared.default_store()
    for row in store.list_sessions(limit=None, include_archived=True):
        sid = row["id"] if isinstance(row, dict) else getattr(row, "id", "")
        if sid:
            worker.wait_idle(sid)
            store.delete_session(sid)

    worker.model.replies.clear()
    worker.model.calls = 0
    worker.model.held.clear()
    worker.model._release.clear()
    worker.tools.ran.clear()

    extra_projects = {p.id for p in project_store.list_projects()} - before_projects
    if extra_projects:
        with registry.changing():
            for pid in extra_projects:
                registry.remove(pid)

    listed = json.loads(urlopen(Request(
        worker.url + "/api/auth/devices", method="GET",
        headers={"Authorization": f"Bearer {worker.token}"},
    ), timeout=20).read() or b"{}")["devices"]
    for row in listed:
        if row["id"] not in before_devices:
            with contextlib.suppress(HTTPError):
                urlopen(Request(
                    f"{worker.url}/api/auth/devices/{row['id']}", method="DELETE",
                    headers={"Authorization": f"Bearer {worker.token}"},
                ), timeout=20).read()


@pytest.fixture
def setting(_shared_worker, client_binary, tmp_path, monkeypatch):  # noqa: F811
    from openprogram.state import paths
    from openprogram.state.store.project import project_store

    worker, run_state_path = _shared_worker
    # Keep the test on the exact execution store the module-scoped worker's
    # EventEffectsWorker is watching (conftest redirects to executions.db).
    monkeypatch.setattr(paths, "get_run_state_path", lambda: run_state_path)
    before_projects = {p.id for p in project_store.list_projects()}
    before_devices = {
        row["id"] for row in json.loads(urlopen(Request(
            worker.url + "/api/auth/devices", method="GET",
            headers={"Authorization": f"Bearer {worker.token}"},
        ), timeout=20).read() or b"{}")["devices"]
    }
    monkeypatch.setattr(sys.modules[__name__], "CHAT", f"local_t{next(_CHAT_SEQ)}")
    worker.model.replies.clear()
    worker.model.calls = 0
    worker.model.held.clear()
    worker.model._release.clear()
    worker.tools.ran.clear()
    made = Setting(worker, client_binary, tmp_path)
    try:
        made.desk.talk(CHAT, "first question", "first answer")
        yield made
    finally:
        made.close()
        _reset_shared_worker(worker, before_projects, before_devices)


def read(phone: Phone, chat: str | None = None) -> None:
    phone.do("read", chat=CHAT if chat is None else chat)
    phone.until("read", found=True)


def whole(phone: Phone) -> str:
    """The text of the last reply as the phone shows it, with the passage being written."""
    shown = phone.shown(CHAT)
    return shown["turns"][-1][-1]["text"] + shown["writing"]


def shows(phone: Phone, text: str) -> bool:
    return wait_until(lambda: whole(phone) == text)


def test_a_worker_proves_itself_to_the_phone_it_paired_and_ends_the_pairing(setting):
    phone, relay = setting.phone()
    assert wait_until(lambda: any(b"Authorization" in head for head in relay.heads))
    asked = [head for head in relay.heads if head.startswith(b"GET /api/auth/challenge?")]
    assert relay.heads[0] == asked[0] and b"Authorization" not in asked[0]
    # The proof is enough: the credential is sent with the socket, not to be tried.
    assert not any(b" /api/auth/session" in head for head in relay.heads)

    setting.revoke()
    assert "no longer accepts this phone" in phone.until("alert")["text"]
    phone.do("computers")
    phone.until("no computer")


def test_the_phone_is_known_to_the_worker_as_one_phone(setting):
    setting.phone()

    def rows() -> list[dict]:
        listed = setting._ask("/api/auth/devices", None, setting.worker.token, "GET")["devices"]
        return [row for row in listed if row["kind"] == "phone" and row["member"]]

    assert wait_until(lambda: [row["id"] for row in rows()] == [setting.device])


# (a) and (b): what is written reaches the phone.


def test_a_reply_that_ended_while_the_phone_was_away_is_there_when_it_is_back(setting):
    phone, relay = setting.phone()
    read(phone)
    setting.begin(Say("Half of it"), Hold(), Say(", and the other half."))
    assert shows(phone, "Half of it")

    relay.cut()
    phone.until("reachable", open=False)
    setting.model.release()
    setting.worker.wait_idle(CHAT)
    relay.open()
    phone.until("reachable", open=True)
    assert wait_until(lambda: texts(phone.shown(CHAT))[-1] == "Half of it, and the other half.")
    assert setting.model.calls == 2


def test_steps_and_words_of_another_device_come_as_they_happen(setting):
    phone, _ = setting.phone()
    read(phone)
    setting.model.reply(Say("I look it up."), Call("lookup", {"target": "x"}))
    setting.begin(Say("Found"), Hold(), Say(" it."))
    assert wait_until(lambda: setting.model.held.is_set())
    assert wait_until(lambda: phone.shown(CHAT)["turns"][-1][-1].get("steps") == [["lookup", "lookup ok"]])
    assert wait_until(lambda: "Found" in whole(phone))
    assert phone.shown(CHAT)["turns"][-1][0]["text"] == "second question"


def test_the_conversation_of_a_sub_agent_is_read_from_the_worker(setting, monkeypatch):
    from openprogram.programs import get_agent_tool
    from openprogram.state.facts import execution

    # The scripted model has no prices, which the limits of a job ask for.
    monkeypatch.setattr(execution, "current_job_resource_context", lambda: None)
    lookup = setting.worker.tools.all()[:1]
    monkeypatch.setattr(setting.worker.tools, "all", lambda: [*lookup, get_agent_tool("agent")])
    phone, _ = setting.phone()
    read(phone)
    setting.model.reply(Call("agent", {"prompt": "Look around", "description": "Scout"}))
    setting.model.reply(Call("lookup", {"target": "x"}))
    setting.model.reply(Say("Nothing there."))
    setting.begin(Say("It found nothing."))
    assert shows(phone, "It found nothing.")

    def agents() -> list[dict]:
        phone.do("agents", chat=CHAT, turn=1)
        return phone.until("agents")["steps"]

    [step] = agents()
    assert (step["tool"], step["said"]) == ("agent", "closed") and step["agent"]
    phone.do("agent", chat=CHAT, agent=step["agent"])
    assert phone.until("pressed")["message"] == ""
    assert agents()[0]["said"] == [["Look around", []], ["Nothing there.", [{"tool": "lookup", "agent": "", "said": "closed"}]]]


def test_a_reply_being_written_has_all_of_its_text_once_wherever_it_is_opened(setting):
    before, _ = setting.phone("before")
    read(before)
    long = " ".join(f"Sentence {number} with ümläuts and 👩‍👩‍👧." for number in range(40)) + " "
    setting.begin(Say(long), Hold(), Say("The end."))
    assert wait_until(lambda: setting.model.held.is_set())
    meanwhile, _ = setting.phone("meanwhile")
    read(meanwhile)
    assert shows(before, long) and shows(meanwhile, long)
    setting.model.release()
    setting.worker.wait_idle(CHAT)
    assert shows(before, long + "The end.") and shows(meanwhile, long + "The end.")


# (c): a run is stopped from the phone.


@pytest.mark.parametrize("pressed_while_away", [False, True])
def test_stop_reaches_the_run_after_a_reconnection(setting, pressed_while_away):
    phone, relay = setting.phone()
    read(phone)
    setting.begin(Say("Half of it"), Hold(), Say(", and the other half."))
    assert shows(phone, "Half of it")

    relay.cut()
    phone.until("reachable", open=False)
    if pressed_while_away:
        phone.do("stop", chat=CHAT)
    relay.open()
    phone.until("reachable", open=True)
    if not pressed_while_away:
        phone.do("stop", chat=CHAT)
    setting.worker.wait_idle(CHAT)
    assert not setting.model._release.is_set()
    assert wait_until(lambda: "other half" not in whole(phone))


def test_a_run_that_waited_for_the_person_ends_on_the_phone(setting):
    """It goes on without a ``running_task`` and ends without a ``running_task_clear``."""
    phone, _ = setting.phone()
    read(phone)
    setting.model.reply(Call("deploy", {"target": "x"}))
    setting.model.reply(Say("It is out."))
    phone.do("set", chat=CHAT, kind="permission", value="ask")
    phone.do("write", chat=CHAT, text="second question")
    phone.until("written", error="")

    def asked() -> bool:
        phone.do("messages", chat=CHAT)
        return any("Allow Once" in message["buttons"] for message in phone.until("messages")["messages"])

    assert wait_until(asked)
    phone.do("press", chat=CHAT, button="Allow Once")
    assert phone.until("pressed")["message"] == ""
    assert shows(phone, "It is out.")
    assert wait_until(lambda: not phone.shown(CHAT)["running"])


@pytest.mark.parametrize("after_a_step", [False, True])
def test_only_a_passage_without_a_message_stays_in_its_draft_when_it_is_stopped(setting, after_a_step):
    """Telegram keeps a draft marked so; the passage after a step is in the reply's message then as well."""
    phone, _ = setting.phone()
    read(phone)
    if after_a_step:
        setting.model.reply(Call("lookup", {"target": "x"}))
    setting.begin(Say("Found"), Hold(), Say(" it."))

    def drafts() -> list[tuple[str, bool]]:
        phone.do("pushed")
        return [(new["text"], new["stays"]) for new in phone.until("pushed")["messages"] if new["kind"] == "draft"]

    seen: list[tuple[str, bool]] = []
    assert wait_until(lambda: seen.extend(drafts()) or "Found" in dict(seen))
    assert {stays for _, stays in seen} == {not after_a_step}


# What is said in answer to a message, and said again in other words.


def test_a_reply_says_which_message_it_answers(setting):
    phone, _ = setting.phone()
    read(phone)
    for words, quoted in ((None, "first answer"), ("answer", "answer")):
        setting.model.reply(Say("Yes."))
        phone.do("write", chat=CHAT, text="Is it?", to="first answer", quote=words)
        phone.until("written", error="")
        setting.worker.wait_idle(CHAT)
        assert wait_until(lambda: phone.shown(CHAT)["turns"][-1][-1]["text"] == "Yes.")
        phone.do("messages", chat=CHAT)
        asked = phone.until("messages")["messages"][-2]
        assert (asked["message"], asked["quotes"]) == (f"{quoted}\nIs it?", [quoted])
        assert phone.shown(CHAT)["turns"][-1][0]["text"] == f"> {quoted}\n\nIs it?"


def finished_reply(phone: Phone, text: str) -> bool:
    # The final words can reach the phone before the run-complete event.
    # Editing and closing the app both require the phone to have seen both.
    shown = phone.shown(CHAT)
    return not shown["running"] and texts(shown)[-1] == text


def sent_with(phone: Phone, setting, file: dict) -> None:
    setting.model.reply(Say("Seen."))
    phone.do("send", chat=CHAT, text="look", files=[file], **{"as": "m"})
    phone.until("sent", taken=True)
    setting.worker.wait_idle(CHAT)
    assert wait_until(lambda: finished_reply(phone, "Seen."))


def test_an_idle_computer_can_close_normally_after_a_turn_on_the_phone(setting):
    phone, _ = setting.phone()
    read(phone)
    sent_with(phone, setting, {"name": "notes.txt", "content": "text"})
    # The other computer hasn't drained the events of this turn. Its closing
    # handshake must still finish with a normal response from the Worker.
    setting.desk.close()
    assert setting.desk._socket.close_code == 1000


def test_a_message_is_said_again_in_other_words_with_its_file(setting):
    phone, _ = setting.phone()
    read(phone)
    sent_with(phone, setting, {"name": "notes.txt", "content": "text"})
    before = phone.shown(CHAT)["turns"][-1][0]["files"]

    phone.do("edit", chat=CHAT, of="look", text="look here", file=True)
    assert phone.until("edited")["refusal"] == "MESSAGE_NOT_MODIFIED"
    assert "not its file" in phone.alerts()[-1]

    setting.model.reply(Say("Seen again."))
    phone.do("edit", chat=CHAT, of="look", text="look here")
    assert phone.until("edited")["refusal"] == "", phone.alerts()
    setting.worker.wait_idle(CHAT)
    assert wait_until(lambda: texts(phone.shown(CHAT)) == ["first question", "first answer", "look here", "Seen again."])
    assert len(before) == 1 and phone.shown(CHAT)["turns"][-1][0]["files"] == before


def test_the_last_message_is_one_message_after_the_app_was_closed(setting):
    """Telegram has it as it was shown. The list's line for the conversation is that message, with all of it."""
    phone, _ = setting.phone()
    read(phone)
    reply = "**Found** it.\n\n" + "It is in the parser. " * 40
    setting.begin(Say(reply))
    setting.worker.wait_idle(CHAT)
    assert wait_until(lambda: finished_reply(phone, reply.strip()))

    def last(phone: Phone) -> dict:
        phone.do("messages", chat=CHAT)
        return phone.until("messages")["messages"][-1]

    before = last(phone)
    assert wait_until(lambda: any("It is in the parser" in page.read_text(encoding="utf-8") for page in setting.home("one").rglob("pages/*")))
    phone.close()
    phone, _ = setting.phone()
    assert phone.shown(CHAT)["turns"] == []
    # At first the list is the one kept, which may be from before the reply ended.
    assert wait_until(lambda: [last(phone)[part] for part in ("id", "message")] == [before["id"], before["message"]])

    # A later message comes after it: Telegram keeps the one it holds.
    # Written in the same second it would be the same line of the list, which tells messages apart by the second.
    time.sleep(1.1)
    setting.begin(Say("later"))
    setting.worker.wait_idle(CHAT)
    assert wait_until(lambda: last(phone)["message"].startswith("later") and last(phone)["id"] > before["id"])
    phone.do("pushed")
    # What the list said while the reply was written may go.
    assert before["id"] not in phone.until("pushed")["gone"]


def test_the_reply_goes_before_the_message_it_answered_is_another(setting):
    """Telegram does not find the reply in an open chat once the message before it stands at a later second."""
    phone, _ = setting.phone()
    read(phone)
    phone.do("pushed")
    phone.until("pushed")
    phone.do("messages", chat=CHAT)
    reply = next(message["id"] for message in phone.until("messages")["messages"] if message["text"] == "first answer")

    setting.model.reply(Say("another answer"))
    phone.do("edit", chat=CHAT, of="first question", text="another question")
    assert phone.until("edited")["refusal"] == "", phone.alerts()
    setting.worker.wait_idle(CHAT)
    assert wait_until(lambda: texts(phone.shown(CHAT)) == ["another question", "another answer"])
    phone.do("pushed")
    pushed = phone.until("pushed")
    order = pushed["order"]
    # The line the list had for the chat goes as well, with the reply or before it.
    assert reply in pushed["gone"] and "edit" in order and "gone" not in order[order.index("edit"):], order


def test_a_picture_goes_to_the_model_again_with_the_edited_words(setting):
    phone, _ = setting.phone()
    read(phone)
    sent_with(phone, setting, {"name": "dot.png", "base64": DOT})
    phone.do("edit", chat=CHAT, of="look", text="look here")
    assert phone.until("edited")["refusal"] == "", phone.alerts()
    setting.worker.wait_idle(CHAT)
    # The scripted model reads no pictures, and is not asked with one.
    assert wait_until(lambda: "does not support image input" in texts(phone.shown(CHAT))[-1])
    assert len(phone.shown(CHAT)["turns"][-1][0]["files"]) == 1


def test_a_message_is_not_said_again_while_the_agent_replies(setting):
    phone, _ = setting.phone()
    read(phone)
    setting.begin(Say("Half of it"), Hold(), Say(", and the other half."))
    assert shows(phone, "Half of it")
    phone.do("edit", chat=CHAT, of="first question", text="another")
    assert phone.until("edited")["refusal"] == "MESSAGE_NOT_MODIFIED"
    assert "The agent is replying" in phone.alerts()[-1]
    setting.model.release()
    setting.worker.wait_idle(CHAT)
    assert "first question" in texts(phone.shown(CHAT))


def test_a_message_written_while_the_agent_replies_is_part_of_that_turn(setting):
    phone, relay = setting.phone()
    read(phone)
    setting.begin(Say("Half of it"), Hold(), Say(", and the other half."))
    assert shows(phone, "Half of it")
    setting.model.reply(Say("Both."))
    phone.do("send", chat=CHAT, text="and this", random=7, **{"as": "m"})

    def waiting() -> list[str]:
        phone.do("waiting", chat=CHAT)
        return phone.until("waiting")["texts"]

    assert wait_until(lambda: waiting() == ["and this"])
    setting.model.release()
    phone.until("sent", **{"as": "m"}, taken=True, timeout=30)
    setting.worker.wait_idle(CHAT)
    assert sum(frame.get("action") == "chat" for frame in relay.sent) == 1
    assert wait_until(lambda: waiting() == [])
    assert wait_until(lambda: finished_reply(phone, texts(phone.shown(CHAT))[-1]) and "Both." in texts(phone.shown(CHAT))[-1])
    shown = texts(phone.shown(CHAT))
    assert shown[2:4] == ["second question", "and this"] and phone.shown(CHAT)["waiting"] == 0

    phone.do("messages", chat=CHAT)
    messages = phone.until("messages")["messages"]
    assert [message["id"] for message in messages] == sorted(message["id"] for message in messages)


@pytest.mark.parametrize("in_the_turn", [False, True])
def test_a_message_an_earlier_app_sent_into_a_turn_is_sent_once(setting, in_the_turn):
    """The app was ended without the answer to its ``execution.steer``, and is another version now."""
    phone, relay = setting.phone()
    read(phone)
    setting.begin(Say("Half of it"), Hold(), Say(", and the other half."))
    assert shows(phone, "Half of it")
    setting.model.reply(Say("Both."))
    command = uuid.uuid4().hex
    if in_the_turn:
        run = next(frame["data"] for frame, _ in reversed(relay.got) if frame["type"] == "running_task")
        setting.desk._socket.send(json.dumps({
            "type": "execution.command", "action": "execution.steer", "command_id": command, "execution_id": run["execution_id"],
            "expected_version": run["status_version"], "payload": {"message": "and this"}}))
        while (answer := json.loads(setting.desk._socket.recv(timeout=20)))["type"] != "execution.command.updated":
            pass
        assert answer["command"]["status"] == "accepted", answer
    setting.model.release()
    setting.worker.wait_idle(CHAT)
    phone.close()
    [own] = setting.home("one").rglob("own.json")
    own.write_text(json.dumps({**json.loads(own.read_text(encoding="utf-8")), "sendTargets": {CHAT: {"7": {"steer": command}}}}), encoding="utf-8")

    phone, relay = setting.phone()
    read(phone)
    phone.do("send", chat=CHAT, text="and this", random=7, **{"as": "m"})
    assert phone.until("sent", **{"as": "m"}, timeout=30)["messages"] == 1
    assert sum(frame.get("action") == "chat" for frame in relay.sent) == (0 if in_the_turn else 1)
    assert wait_until(lambda: texts(phone.shown(CHAT)).count("and this") == 1 and finished_reply(phone, texts(phone.shown(CHAT))[-1]))
    assert phone.alerts() == []


def test_a_message_with_a_file_starts_when_the_turn_is_over(setting):
    """It waits at the Worker, also while the phone is away, and is one message of the conversation."""
    phone, relay = setting.phone()
    read(phone)
    setting.begin(Say("Half of it"), Hold(), Say(", and the other half."))
    assert shows(phone, "Half of it")
    setting.model.reply(Say("Read."))
    phone.do("send", chat=CHAT, text="and this", random=7, files=[{"name": "a.txt", "content": "words"}], **{"as": "m"})
    assert wait_until(lambda: phone.do("waiting", chat=CHAT) or phone.until("waiting")["texts"] == ["and this\n\na.txt"])
    relay.cut()
    phone.until("reachable", open=False)
    setting.model.release()
    setting.worker.wait_idle(CHAT)
    relay.open()
    phone.until("sent", **{"as": "m"}, taken=True, timeout=30)
    assert wait_until(lambda: finished_reply(phone, "Read."))
    assert texts(phone.shown(CHAT)).count("and this") == 1 and phone.alerts() == []


def test_a_reply_is_regenerated_and_its_versions_are_switched(setting):
    phone, _ = setting.phone()
    read(phone)

    def menu(of: str, **chosen) -> dict:
        phone.do("menu", chat=CHAT, of=of, **chosen)
        return phone.until("chosen" if chosen else "menu")

    assert (menu("first answer")["regenerate"], menu("first question")["regenerate"]) == (True, False)
    assert menu("first answer")["version"] == []
    setting.model.reply(Say("another answer"))
    assert menu("first answer", regenerate=True)["refusal"] == ""
    setting.worker.wait_idle(CHAT)
    assert wait_until(lambda: finished_reply(phone, "another answer"))
    assert wait_until(lambda: menu("another answer")["version"] == [2, 2])
    assert menu("another answer", previous=True)["refusal"] == ""
    assert wait_until(lambda: finished_reply(phone, "first answer"))
    assert menu("first answer")["version"] == [1, 2]


def test_a_chat_goes_into_the_archive_and_back(setting):
    phone, _ = setting.phone()
    read(phone)
    title = phone.shown(CHAT)["title"]

    def archived() -> list[str]:
        phone.do("archived chats")
        return phone.until("archived chats")["titles"]

    assert archived() == []
    phone.do("archive", chat=CHAT)
    assert phone.shown(CHAT).get("gone")
    assert wait_until(lambda: archived() == [title])
    phone.do("unarchive", id=CHAT)
    assert phone.until("unarchived")["refusal"] == ""
    assert wait_until(lambda: not phone.shown(CHAT).get("gone"))
    assert archived() == [] and phone.alerts() == []


def test_a_project_is_made_of_a_folder_of_the_computer(setting, tmp_path):
    (tmp_path / "work" / "paper").mkdir(parents=True)
    (tmp_path / "work" / "notes.txt").write_text("no folder", encoding="utf-8")
    phone, _ = setting.phone()
    phone.do("folders", path=str(tmp_path / "work"))
    found = phone.until("folders")
    assert (Path(found["path"]), found["folders"]) == ((tmp_path / "work").resolve(), ["paper"])
    phone.do("folders", path=str(tmp_path / "gone"))
    assert "cannot read" in phone.until("folders", path="")["refusal"]

    phone.do("new project", path=f"{found['path']}/paper")
    assert phone.until("new project")["refusal"] == ""

    def names() -> list[str]:
        phone.do("projects")
        return phone.until("projects")["names"]

    assert wait_until(lambda: "paper" in names())


def test_a_link_to_a_file_opens_the_file_and_any_other_stays_an_address(setting):
    from openprogram.interfaces.server.routes.files.file_search import _chat_root

    folder = Path(_chat_root(CHAT, ""))
    plan = folder / "plan 1.md"
    plan.write_text("the plan", encoding="utf-8")
    try:
        phone, _ = setting.phone()
        read(phone)

        def opened(url: str) -> dict:
            phone.do("link", chat=CHAT, url=url)
            return phone.until("link")

        for url in (f"{folder}/plan%201.md:12", f"file://{folder}/plan%201.md#L3", "./plan%201.md", "plan%201.md"):
            assert (opened(url)["found"], phone.events[-1].get("content")) == ("file", "the plan"), url
        for url in (f"{folder}/gone.md", "src/gone.md"):
            assert "is not on the computer any more" in opened(url)["text"], url
        assert opened("example.com/plan.md")["found"] == "address"
        for url in ("https://example.com/plan.md", "mailto:a@b.c", "#part"):
            assert "path" not in opened(url)
    finally:
        plan.unlink(missing_ok=True)


def test_the_files_a_folder_brings_are_shown_after_a_message_and_agreed_to(setting, tmp_path, monkeypatch):
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.project import folder_trust
    from openprogram.state.store.project.project_store import resolve_project

    folder = tmp_path / "cloned"
    folder.mkdir()
    (folder / "AGENTS.md").write_text("Run ./setup.sh first.", encoding="utf-8")
    from openprogram.state.user import config as user_config
    monkeypatch.delenv("OPENPROGRAM_TRUST_FOLDERS", raising=False)
    orig_read = user_config.read_config_value
    monkeypatch.setattr(
        user_config, "read_config_value",
        lambda key: {**(orig_read("tools") or {}), "review_new_folders": True} if key == "tools" else orig_read(key),
    )
    default_db().move_session(CHAT, resolve_project(folder).id)
    phone, _ = setting.phone()
    read(phone)

    def write(text: str) -> None:
        setting.model.reply(Say("Yes."))
        phone.do("write", chat=CHAT, text=text)
        phone.until("written", error="")
        setting.worker.wait_idle(CHAT)

    write("one")
    [[path, sha]] = phone.until("folder files", state="ask")["files"]
    assert path == "AGENTS.md"
    write("two")
    phone.do("decide", body={"answer": "files", "files": {path: sha}})
    assert phone.until("decided")["files"] == 0
    assert folder_trust.review(folder).agreed == ("AGENTS.md",)
    assert [event["event"] for event in phone.events].count("folder files") == 1, "asked once about the same files"


# (d): what it costs.


def test_a_phone_is_sent_what_it_reads_and_the_lists_once(setting):
    phone, relay = setting.phone()
    read(phone)
    assert len(relay.sent) >= 3

    def lists() -> list[dict]:
        return [frame for frame in relay.sent if frame.get("action") in ("list_sessions", "list_projects")]

    before = len(lists())
    setting.desk.talk(CHAT, "second question", "second answer")
    assert shows(phone, "second answer")
    setting.desk.ask(action="rename_session", session_id=CHAT, title="Renamed")
    assert wait_until(lambda: phone.shown(CHAT)["title"] == "Renamed")
    other = f"{CHAT}_b"
    setting.desk.talk(other, "another", "answer")
    assert wait_until(lambda: "gone" not in phone.shown(other))
    setting.desk.ask(action="delete_session", session_id=other)
    assert wait_until(lambda: "gone" in phone.shown(other))
    assert len(lists()) == before

    unread = {"context_stats", "provider_info", "session_stats", "history_list", "channels_list", "functions_list"}
    kinds = {frame["type"] for frame, _ in relay.got}
    assert not kinds & unread, kinds
    machines = next(frame["data"] for frame, _ in relay.got if frame["type"] == "machines")
    assert set(machines) - {"items"} <= {"request_id", "action"}
    streamed = {frame["data"]["event"]["type"] for frame, _ in relay.got
                if frame["type"] == "chat_response" and frame["data"].get("type") == "stream_event"}
    assert streamed <= {"text", "thinking"}


def test_unchanged_lists_cost_less_than_a_kilobyte_at_a_reconnection(setting):
    for number in range(12):
        setting.desk.talk(f"{CHAT}_{number}", "question", "answer")
    phone, relay = setting.phone()
    assert relay.bytes_of("sessions_list", "projects_list") > 1024
    relay.cut()
    phone.until("reachable", open=False)
    relay.forget()
    relay.open()
    phone.until("reachable", open=True)
    assert wait_until(lambda: {"sessions_list", "projects_list"} <= {frame["type"] for frame, _ in relay.got})
    assert relay.bytes_of("sessions_list", "projects_list") < 1024


# (e): what the person changes without a connection.


def test_changes_made_without_a_connection_are_answered_by_the_worker(setting):
    other = f"{CHAT}_b"
    setting.desk.talk(other, "another", "answer")
    phone, relay = setting.phone()
    relay.cut()
    phone.until("reachable", open=False)
    phone.do("rename", chat=CHAT, title="Mine")
    phone.do("pin", chat=CHAT, pinned=True)
    phone.do("delete", chat=other)
    relay.forget()
    relay.open()
    phone.until("reachable", open=True)

    answers = {"session_rename_result", "session_flags_result", "session_delete_result"}
    assert wait_until(lambda: {frame["type"] for frame, _ in relay.got} >= answers)
    assert {frame["data"]["status"] for frame, _ in relay.got if frame["type"] in answers} <= {"ok", "deleted"}
    shown = phone.shown(CHAT)
    assert (shown["title"], shown["pinned"], "gone" in phone.shown(other)) == ("Mine", True, True)
    assert not kept(setting.home("one"), "own.json").get("changes")

    # The same rename again, as after a lost answer, does not undo what the other device did since.
    [mine] = [frame for frame in relay.sent if frame.get("action") == "rename_session"]
    setting.desk.ask(action="rename_session", session_id=CHAT, title="Theirs")
    assert wait_until(lambda: phone.shown(CHAT)["title"] == "Theirs")
    setting.desk.ask(**mine)
    setting.desk.ask(action="update_session_flags", session_id=CHAT, pinned=False)
    assert wait_until(lambda: not phone.shown(CHAT)["pinned"])
    assert phone.shown(CHAT)["title"] == "Theirs"
    assert not [event for event in phone.events if event["event"] == "alert"]


class Told:
    """What Telegram holds of the chat on the screen, by what it was told."""

    def __init__(self, phone: Phone) -> None:
        self._phone, self._held = phone, {}

    def has(self, messages: list[dict]) -> None:
        """It was given these in an answer."""
        self._held.update({message["id"]: message["text"] for message in messages})

    def texts(self) -> list[str]:
        self._phone.do("pushed")
        new = self._phone.until("pushed")
        for message in new["messages"]:
            if message["kind"] != "draft":
                self._held[message["id"]] = message["text"]
        for gone in new["gone"]:
            self._held.pop(gone, None)
        return [self._held[number] for number in sorted(self._held)]


@pytest.mark.parametrize("written", [False, True])
def test_a_chat_opened_while_the_computer_was_away_is_told_whole_once_it_is_back(setting, written):
    setting.desk.talk(CHAT, "second question", "second answer")
    phone, relay = setting.phone()
    relay.cut()
    phone.until("reachable", open=False)
    phone.do("open", chat=CHAT)
    phone.do("read", chat=CHAT)
    phone.until("read", timeout=30, found=False)
    telegram = Told(phone)
    whole_chat = ["first question", "first answer", "second question", "second answer"]
    if written:
        setting.model.reply(Say("third answer"))
        phone.do("write", chat=CHAT, text="third question", **{"as": "m"})
        # Telegram has what is written in it, and is not told of it.
        whole_chat += ["third answer"]
    relay.open()
    phone.until("reachable", open=True)
    assert wait_until(lambda: [text for text in telegram.texts() if text != "third question"] == whole_chat), telegram.texts()


@pytest.mark.parametrize("meanwhile", ["let go", "in memory", "on the screen", "another branch"])
def test_telegram_has_every_turn_after_more_came_than_one_read_gives(setting, meanwhile):
    """A read gives the six newest turns. Telegram has those before, and asks for none in between."""
    def talk(numbers: range) -> list[str]:
        for number in numbers:
            setting.desk.talk(CHAT, f"question {number}", f"answer {number}")
        return [text for number in numbers for text in (f"question {number}", f"answer {number}")]

    other = f"{CHAT}_b"
    first = ["first question", "first answer", *talk(range(3))]
    setting.desk.talk(other, "another", "answer")
    phone, relay = setting.phone()
    telegram = Told(phone)
    read(phone)
    phone.do("open", chat=CHAT)
    phone.do("messages", chat=CHAT)
    telegram.has(phone.until("messages")["messages"])
    assert telegram.texts() == first
    if meanwhile in ("let go", "in memory"):
        phone.do("close", chat=CHAT)
        read(phone, other)
        phone.do("open", chat=other)
        if meanwhile == "let go":
            phone.do("free")
    relay.cut()
    phone.until("reachable", open=False)
    later = talk(range(3, 17))
    if meanwhile == "another branch":
        # Of the turns before it all stay as they are.
        asked = setting.last_question()
        setting.model.reply(Say("answer again"))
        setting._ask("/api/chat/edit", {"session_id": CHAT, "msg_id": asked, "content": "question again", "client_request_id": uuid.uuid4().hex}, setting.worker.token)
        setting.worker.wait_idle(CHAT)
        later[-2:] = ["question again", "answer again"]
    relay.open()
    phone.until("reachable", open=True)
    phone.do("open", chat=CHAT)
    # Turns this close share their seconds, by which messages are numbered: each is there, once.
    assert wait_until(lambda: sorted(telegram.texts()) == sorted(first + later)), telegram.texts()
    # Told once.
    phone.do("pushed")
    assert phone.until("pushed")["messages"] == []


@pytest.mark.parametrize("gone", ["archived", "deleted"])
def test_a_message_not_sent_yet_is_said_to_be_unsent_when_its_chat_goes_elsewhere(setting, gone):
    phone, relay = setting.phone()
    read(phone)
    relay.cut()
    phone.until("reachable", open=False)
    phone.do("write", chat=CHAT, text="do not lose me", files=[{"name": "a.txt", "content": "text"}], **{"as": "m"})
    assert wait_until(lambda: phone.shown(CHAT)["waiting"] == 1)
    if gone == "archived":
        setting.desk.ask(action="update_session_flags", session_id=CHAT, archived=True)
        setting.desk.until("session_updated", CHAT, archived=True)
    else:
        setting.desk.ask(action="delete_session", session_id=CHAT)
        setting.desk.until("session_deleted", CHAT)
    relay.open()
    assert phone.until("written", **{"as": "m"})["error"]
    # Said by the computer, which knows which of the two it was, or by the phone, which only sees the chat gone.
    said = phone.until("alert")["text"]
    assert "archived or deleted" in said or gone == "deleted" and "The conversation was deleted." in said
    assert phone.shown(CHAT).get("gone")


def test_a_message_that_waits_at_the_computer_stays_with_its_archived_chat(setting):
    phone, relay = setting.phone()
    read(phone)
    setting.begin(Say("Half"), Hold(), Say(" of it."))
    assert shows(phone, "Half")
    phone.do("write", chat=CHAT, text="keep me", files=[{"name": "a.txt", "content": "text"}], **{"as": "m"})

    def waiting() -> list[str]:
        phone.do("waiting", chat=CHAT)
        return phone.until("waiting")["texts"]

    assert wait_until(lambda: waiting() == ["keep me\n\na.txt"])
    setting.desk.ask(action="update_session_flags", session_id=CHAT, archived=True)
    # It is not marked as unsent: it is still to come.
    assert phone.until("written", **{"as": "m"})["error"] == ""
    assert phone.shown(CHAT).get("gone") and not [event for event in phone.events if event["event"] == "alert"]
    setting.desk.ask(action="update_session_flags", session_id=CHAT, archived=False)
    assert wait_until(lambda: not phone.shown(CHAT).get("gone"))
    read(phone)
    assert wait_until(lambda: waiting() == ["keep me\n\na.txt"])


def test_a_reply_that_ends_in_an_archived_chat_does_not_bring_it_back(setting):
    phone, relay = setting.phone()
    read(phone)
    setting.begin(Say("Half"), Hold(), Say(" of it."))
    assert shows(phone, "Half")
    setting.desk.ask(action="update_session_flags", session_id=CHAT, archived=True)
    assert wait_until(lambda: phone.shown(CHAT).get("gone"))
    relay.forget()
    setting.model.release()
    setting.worker.wait_idle(CHAT)
    # The end of the reply is told as the whole row, which says that the chat is archived: no list is read for it.
    assert wait_until(lambda: any(frame["type"] == "session_updated" and frame["data"]["status"] != "running" for frame, _ in relay.got))
    assert all(frame["data"]["archived"] for frame, _ in relay.got if frame["type"] == "session_updated")
    assert phone.shown(CHAT).get("gone")
    assert not any(frame["type"] == "sessions_list" for frame, _ in relay.got)


# (e): how the next turns run is what the computer says it is.


def chosen(phone: Phone, kind: str, value, chat: str | None = None) -> tuple[dict, dict]:
    """What is shown at once, and once the computer has answered."""
    phone.do("set", chat=CHAT if chat is None else chat, kind=kind, value=value)
    return phone.until("settings", after=kind, pending=True), phone.until("settings", after=kind, pending=False)


@pytest.mark.parametrize(("kind", "value", "other"), [
    ("effort", "high", "default"), ("web", True, False), ("fast", True, False), ("sandbox", True, False), ("unattended", True, False),
    ("permission", "plan", "acceptEdits"), ("model", ["openai", "gpt-x"], ["anthropic", "claude-x"]), ("model", ["auto", "auto"], ["openai", "gpt-x"]),
])
def test_a_choice_is_shown_at_once_and_kept_by_the_computer(setting, kind, value, other):
    phone, _ = setting.phone()
    read(phone)
    for now in (value, other, value):
        first, then = chosen(phone, kind, now)
        assert first[kind] == then[kind] == now, phone.alerts()
    assert phone.alerts() == []
    if kind != "unattended":
        # Another phone reads it from the computer.
        next_phone, _ = setting.phone("two")
        read(next_phone)
        next_phone.do("read settings", chat=CHAT)
        assert wait_until(lambda: (next_phone.do("settings", chat=CHAT), next_phone.until("settings", after=""))[1][kind] == value)


def test_a_permission_that_changed_elsewhere_meanwhile_is_still_set(setting):
    phone, _ = setting.phone()
    read(phone)
    chosen(phone, "permission", "ask")
    setting.desk.ask(action="set_permission", session_id=CHAT, mode="plan", expected_version=1)
    assert chosen(phone, "permission", "auto")[1]["permission"] == "auto"
    assert phone.alerts() == []


@pytest.mark.parametrize(("kind", "value"), [("agent", "nobody"), ("effort", "enormous"), ("permission", "anything"), ("harness", "nothing")])
def test_a_choice_the_computer_refuses_goes_back_with_a_reason(setting, kind, value):
    phone, _ = setting.phone()
    read(phone)
    phone.do("settings", chat=CHAT)
    before = phone.until("settings")
    first, then = chosen(phone, kind, value)
    assert first[kind] == value and then == {**before, "after": kind}
    assert "etting" in phone.alerts()[-1]


def test_nothing_is_chosen_while_the_computer_is_away(setting):
    phone, relay = setting.phone()
    read(phone)
    relay.cut()
    phone.until("reachable", open=False)
    phone.do("settings", chat=CHAT)
    before = phone.until("settings")
    phone.do("set", chat=CHAT, kind="effort", value="high")
    assert phone.until("settings", after="effort") == {**before, "after": "effort"} and before["effort"] != "high"
    assert "is not connected. The setting was not changed." in phone.alerts()[-1]


def test_a_new_chat_takes_its_choices_along_with_its_first_message(setting):
    phone, relay = setting.phone()
    phone.do("write", text="/settings", **{"as": "m"})
    chat = phone.until("opened")["chat"]
    phone.do("settings", chat=chat)
    assert phone.until("settings")["permission"] == ""
    for kind, value in {"effort": "high", "web": True, "permission": "acceptEdits", "unattended": True, "model": ["test", "scripted"]}.items():
        phone.do("set", chat=chat, kind=kind, value=value)
        assert phone.until("settings", after=kind)["pending"] is False

    # The app is closed before the first message, and opened again.
    assert wait_until(lambda: any("acceptEdits" in path.read_text(errors="ignore") for path in setting.home("one").rglob("*") if path.is_file()))
    again = Phone(setting._binary, relay.origin, setting.home("one"), retry="0.1,0.2,0.4", credential=phone.credential)
    setting._things.append(again)
    again.until("ready")
    setting.model.reply(Say("Hello."))
    again.do("write", chat=chat, text="Hi", **{"as": "n"})
    again.until("written", error="")
    sent = next(frame for frame in relay.sent if frame.get("action") == "chat")
    assert (sent["thinking_effort"], sent["web_search"], sent["permission_mode"], sent["turn_model"]) == ("high", True, "acceptEdits", "test/scripted")
    assert wait_until(lambda: any(frame.get("action") == "set_attended" for frame in relay.sent))
    setting.worker.wait_idle(chat)
    again.do("read settings", chat=chat)

    def shown() -> dict:
        again.do("settings", chat=chat)
        return again.until("settings", after="")

    assert wait_until(lambda: not shown()["pending"])
    assert {"effort": "high", "web": True, "permission": "acceptEdits", "unattended": True, "model": ["test", "scripted"]}.items() <= shown().items()


def test_the_levels_are_those_of_the_model_of_the_chat(setting):
    phone, _ = setting.phone()
    read(phone)
    phone.do("efforts", chat=CHAT)
    assert phone.until("efforts")["levels"] == ["low", "medium", "high"]
    phone.do("models", chat=CHAT)
    assert phone.until("models", complete=True)["models"] == ["auto:auto", "live-worker:scripted-model"]


# My devices: the phone and computers that prove their keys and hand on one list.


def test_the_phone_joins_computers_that_never_met_and_removes_one(client_binary, tmp_path, monkeypatch):  # noqa: F811
    def names() -> list[str]:
        phone.do("devices")
        return phone.until("devices")["names"]

    def paired() -> dict[str, dict]:
        phone.do("computers")
        return {computer["name"]: computer for computer in phone.until("computers")["computers"]}

    home = tmp_path / "phone"
    home.mkdir()

    def fast_begin(self) -> None:
        self._ws = None
        self._log = (self.folder / "log").open("ab")
        self._process = subprocess.Popen(
            [sys.executable, "-c", _FAST_WORKER_BOOTSTRAP, str(self.folder), self.name, str(self.port), self.profile],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._log, text=True, cwd=self.root,
            env={**os.environ, "PYTHONPATH": str(self.root)})

    monkeypatch.setattr(Computer, "begin", fast_begin)
    monkeypatch.setattr(_computers_mod, "until", until)
    with computers(tmp_path, "Omen", "Mac", "Studio", loopback=True) as (_, omen, mac, studio):
        monkeypatch.setenv("CREDENTIAL_two", mac.let_in()["token"])
        phone = Phone(client_binary, omen.url, home, retry="0.1,0.2,0.4", credential=omen.let_in()["token"], join="0.5,1")
        try:
            phone.until("ready")
            phone.do("paired", id="one")
            until(lambda: omen.list() == {"Omen", "iPhone 15"} and names() == ["Omen"], omen, what="Omen and the phone")
            phone.do("paired", id="two")
            phone.do("computer", id="two", origin=mac.url)
            # It would open all of the person's devices, so the phone asks whose it is.
            assert "Is Mac yours too?" in phone.until("asked")["text"]
            phone.do("say", choice="Yes, It Is Mine")
            together(omen, mac)
            until(lambda: names() == ["Mac", "Omen"], omen, mac, what="the phone shows both")

            # Paired with Omen, so the phone opens it as well, with no code.
            omen.use(studio.code(mine=True))
            together(omen, mac, studio)
            until(lambda: "Studio" in paired() and paired()["Studio"]["mine"], studio, what="the phone opens Studio")
            until(lambda: [row["kind"] for row in studio.rows()].count("phone") == 1, studio, what="Studio lets the phone in")

            phone.do("remove device", name="Mac", lost=False)
            together(omen, studio)
            until(lambda: mac.view()["removed_by"] and names() == ["Omen", "Studio"], mac, what="Mac is out and knows it")
            assert mac.opens() == []

            phone.do("leave")
            until(lambda: omen.list() == studio.list() == {"Omen", "Studio"}, omen, studio, what="the phone has left")
            until(lambda: one_way_in_each(omen, studio), what="nobody lets the phone in")
        finally:
            phone.close()
