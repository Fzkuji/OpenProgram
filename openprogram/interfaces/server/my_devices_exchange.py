"""How the list of my devices goes from device to device, and what this computer does with it.

``host/my_devices`` holds the list and its rule. Here are the connections:
to every computer this one is paired with (``remote_machines/links.py``) and
from every paired device (``websocket_actions/my_devices.py``). Both speak
the action ``my_devices``; on each of them the two devices first prove their
keys (``question``, ``answer``, ``proved``, ``bound``). Then:

* Each sends its own **card**, and says which list it is in: the id, or ""
  when it has nobody else. The **whole list** goes to and is taken from a
  device that is in, on a pairing that is not ``mine: false``.
* A pairing that is ``mine`` with a device that is not in is **settled**
  (``_settle``): the one that has nobody else is added by the other and takes
  over its list (``adopt``); when both have others the person at the computer
  that used the code is asked. A list is taken over also when it names this
  computer's as one it took the place of (``was``). What only the list left
  behind had is written into the new one (``_carry``), so nobody is lost.
* A list this computer has left for good (``start_again``) is never taken
  over again; ``again`` in what it sends lets the others leave it too.
* Whoever leaves gets a new key and a new owner token (``_forget``), so a
  copy of this computer's files is of no use once it is paired again.
* Whoever comes in gets a **credential** from every computer (``join``), and
  who is out loses theirs (``_apply``).

After every change ``_spread`` compares what is with what should be, so a
step that was cut short, or a change another Worker or the command line made,
is caught up with at the next one. Everything here reads and writes files:
call it off the event loop. The development version takes no part.

Design: docs/reference/design/integrations/remote-openprogram.html
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from openprogram.host._platform.asyncio import run_in_background
from openprogram.host._platform.language import Both
from openprogram.host.my_devices import facts as sealed
from openprogram.host.my_devices import join as doors
from openprogram.host.my_devices import key as own
from openprogram.host.my_devices import rules, store
from openprogram.interfaces.server.handshake import apart, is_development

_log = logging.getLogger(__name__)

#: The most bytes of envelopes in one frame, which stays below 256 KB with what is around them.
PART_BYTES = 160 * 1024
_MAX_PARTS = 64
#: Seconds until a computer that no address led to is tried again: the first time, then always.
RETRY_SECONDS = (600.0, 3600.0)
#: Seconds between two looks at what another Worker or the command line changed.
CHECK_SECONDS = 60.0
#: Seconds a proof of a key may take, and the last word before a connection ends.
PROOF_SECONDS, FAREWELL_SECONDS = 60.0, 3.0

Envelope = dict[str, str]


class EditError(ValueError):
    """An edit that was not carried out: ``code`` for a program, the text for a person."""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(text)
        self.code = code


@dataclass(eq=False)
class Link:
    """One open connection on which the other device has proved its key."""

    key: str
    #: ``say(data, action="my_devices", last=False)``: send it. Of a ``last`` word it returns the future that is
    #: done when it has left.
    say: Callable[..., Any]
    #: The pairing it signed in with here, or the entry of the computer this one signed in to.
    row: str = ""
    machine: str = ""
    route: str = ""
    alive: Callable[[], bool] = lambda: True
    #: What it said: the list it is in ("" for none, None not yet), and whether the owner counts this computer
    #: among their own there (None never asked, or not said).
    group: str | None = None
    mine_there: bool | None = None
    #: It said that the owner has not been asked there.
    unasked_there: bool = False
    #: The bodies of the facts and cards it has, and the last days it knows.
    facts: set[str] = field(default_factory=set)
    cards: set[str] = field(default_factory=set)
    seen: dict[str, int] = field(default_factory=dict)
    #: Who has heard of which removal, as it was told last.
    heard: dict[str, list[str]] = field(default_factory=dict)
    #: The devices of its own list, by its cards.
    others: list[str] = field(default_factory=list)
    parts: list[dict] = field(default_factory=list)
    offer: dict | None = None
    #: The person said here that both lists are to be one.
    agreed: bool = False
    #: What was sent last: the list, the announcement, the card and ``mine``.
    sent: str = ""
    said: tuple | None = None
    card: str = ""
    told_mine: Any = "unsaid"

    def last_word(self, data: dict) -> None:
        """Send it and wait until it has left, not longer than ``FAREWELL_SECONDS``: the connection ends next."""
        with contextlib.suppress(Exception):
            self.say(data, last=True).result(FAREWELL_SECONDS)

    def close(self) -> None:
        """The connection ended: it is left out from now on, also by a ``_spread`` that is running just now."""
        self.alive = lambda: False


@dataclass
class _Try:
    basis: tuple
    failures: int = 0
    next: float = 0.0
    why: str = ""


@dataclass
class _Now:
    """What is known at one moment."""

    state: rules.State
    whole: dict[str, Any]
    cards: dict[str, dict[str, Any]]
    kept: dict[str, Any]
    rows: list[dict]
    machines: list[Any]

    @property
    def me(self) -> str:
        return self.state.me

    @property
    def id(self) -> str:
        return self.whole["id"]

    def __post_init__(self) -> None:
        self.inside = rules.devices_in(self.state) - {self.me}
        #: Who is in with this computer: nobody, once somebody removed it.
        self.others = set() if self.state.removed_by else self.inside

    def rows_of(self, key: str) -> list[dict]:
        return [row for row in self.rows if key and row.get("key") == key]

    def machines_of(self, key: str) -> list[Any]:
        return [machine for machine in self.machines if key and machine.key == key]


# ---- this computer's notes ----------------------------------------------------------


_KEPT: dict[str, Any] = {
    # Who was in when the credentials were last brought in line.
    "inside": [],
    # The lists left for good, and who was in them, to be paired again.
    "left": [], "again": [],
    # The list this computer was taken into without a question: its id, and the device that offered it.
    "joined": {},
    # The removals each computer is known to have heard, and those of which the person has closed the notice.
    "heard": {}, "closed": [],
    # The pairings made with the key this computer had before (``_forget``), here and there, by their entry: they go
    # on without a key.
    "older": [],
    # Two devices on one computer that both stay: the keys of the earlier and the later one.
    "both": [],
}


def _path():
    from openprogram.state import paths

    return paths.get_state_dir() / "web" / "my-devices-exchange.json"


def _read_kept() -> dict[str, Any]:
    from openprogram.state.files.last_good import load_json

    path = _path()
    try:
        found = load_json(path, path.read_bytes())
    except FileNotFoundError:
        found = {}
    found = found if isinstance(found, dict) else {}
    return {name: found[name] if isinstance(found.get(name), type(empty)) else type(empty)()
            for name, empty in _KEPT.items()}


def _write_kept(kept: dict[str, Any]) -> None:
    from openprogram.state.files.private import _private_atomic_write

    raw = json.dumps(kept, separators=(",", ":")).encode("utf-8")
    _private_atomic_write(_path(), lambda handle: handle.write(raw), root=_path().parent)


# ---- small readers of what others send ------------------------------------------------


def _ids(value: object) -> tuple[str, ...]:
    return tuple(item for item in value if sealed.is_id(item)) if isinstance(value, list) else ()


def _envelopes(value: object) -> list[Envelope]:
    return [item for item in value if isinstance(item, dict) and isinstance(item.get("b"), str)] \
        if isinstance(value, list) else []


def _bodies(envelopes: Iterable[Envelope]) -> set[str]:
    return {envelope["b"] for envelope in envelopes}


def _key_of(card: object) -> str:
    try:
        found = sealed.body(sealed.CARD, card).get("key")
    except ValueError:
        return ""
    return found if own.is_key(found) else ""


def _days(value: object) -> dict[str, int]:
    return {key: day for key, day in value.items() if own.is_key(key) and isinstance(day, int)} \
        if isinstance(value, dict) else {}


def _in_parts(whole: dict[str, Any]) -> list[dict[str, Any]]:
    """A list as it is sent: frames of at most ``PART_BYTES`` of envelopes, the first with everything else."""
    parts: list[dict[str, Any]] = [{**whole, "facts": [], "cards": []}]
    size = len(json.dumps(parts[0]))
    for name in ("facts", "cards"):
        for envelope in whole[name]:
            more = len(envelope["b"]) + len(envelope["s"]) + 16
            if size + more > PART_BYTES:
                parts.append({"id": whole["id"], "adopt": whole["adopt"], "facts": [], "cards": []})
                size = 0
            parts[-1][name].append(envelope)
            size += more
    return [{**part, "part": [at, len(parts)]} for at, part in enumerate(parts, 1)]


def _whole(link: Link, part: dict[str, Any]) -> dict[str, Any] | None:
    """The list once its last part is here."""
    place = part.get("part", [1, 1])
    if not (isinstance(place, list) and len(place) == 2 and all(type(n) is int for n in place)
            and 1 <= place[0] <= place[1] <= _MAX_PARTS):
        return None
    if place[0] == 1:
        link.parts = []
    if len(link.parts) != place[0] - 1 or link.parts and link.parts[0].get("id") != part.get("id"):
        link.parts = []
        return None
    link.parts.append(part)
    if place[0] < place[1]:
        return None
    parts, link.parts = link.parts, []
    return {**parts[0], **{name: [envelope for one in parts for envelope in _envelopes(one.get(name))]
                           for name in ("facts", "cards") if any(name in one for one in parts)}}


def _identity() -> dict[str, str]:
    from openprogram.interfaces.server.handshake import device_identity

    return device_identity()


class Exchange:
    """The part of one Worker. ``devices`` are the pairings with it (``device_access.DeviceRegistry``)."""

    def __init__(self) -> None:
        self.devices: Any = None
        self.links: list[Link] = []
        #: Called when the view is new, when the entries of computers changed, and when there may be one to join.
        self.show: Callable[[dict], None] = lambda _view: None
        self.machines_changed: Callable[[], None] = lambda: None
        self.wake: Callable[[], None] = lambda: None
        #: Called when this computer has left its list: what opened it until now is to open it no more.
        self.left: Callable[[], None] = lambda: None
        self.inside: frozenset[str] = frozenset()
        self._lock = threading.RLock()
        self._depth = 0
        self._ways: list[Any] | None = None
        self._card: Envelope = {}
        self._tries: dict[str, _Try] = {}
        self._refused: set[str] = set()
        self._shown: dict | None = None

    # ---- one thing at a time ----------------------------------------------------

    @contextlib.contextmanager
    def _turn(self) -> Iterator[None]:
        """Do something, then bring everything in line with it."""
        with self._lock:
            self._depth += 1
            try:
                yield
                if self._depth == 1:
                    self._spread()
            finally:
                self._depth -= 1

    def follow(self) -> None:
        """Something was changed elsewhere: by a route, another Worker, the command line."""
        with self._turn():
            pass

    def _now(self) -> _Now:
        from openprogram.host.machines import list_machines
        from openprogram.host.machines.peer import is_paired

        rows = [self.devices.row(row["id"]) for row in self.devices.list()] if self.devices is not None else []
        return _Now(store.load(), store.list_part(), store.cards(), _read_kept(), [row for row in rows if row],
                    [machine for machine in list_machines() if is_paired(machine)])

    def _spread(self) -> None:
        if apart():
            return
        for _ in range(20):
            self._card = self._own_card()
            now = self._now()
            self._apply(now)
            self.links = [link for link in self.links if link.alive()]
            if not (self._repaired(now) or any(self._settle(link, now) for link in list(self.links))):
                break
        now = self._now()
        self.inside = frozenset(now.others)
        for link in list(self.links):
            self._sync(link, now)
        self._note_heard(now)
        now = self._now()
        for link in self.links:
            self._tell_heard(link, now)
        view = self._view(now)
        if view != self._shown:
            self._shown = view
            self.show(view)
        self.wake()

    def _own_card(self) -> Envelope:
        ways = self._ways
        if ways is None:    # Not looked up yet since the start: as before.
            held = store.cards().get(own.public(), {})
            ways = [_Way(way["way"], way["url"]) for way in held.get("ways", ())]
        return store.own_card(_identity(), ways)

    # ---- proofs -----------------------------------------------------------------

    def answer(self, row: str, said: dict) -> tuple[dict, tuple | None]:
        """What this computer answers a device that names its key and a number: its own, with its signature; and
        what ``bound`` needs. Nothing to itself, and to one that knows this computer by its earlier key. ``ValueError``
        for a malformed key or number."""
        theirs, nonce = said.get("key"), said.get("nonce")
        if not own.is_key(theirs) or not own.is_key(nonce):    # Both are 32 bytes in the one spelling.
            raise ValueError("no key was named")
        fields = (theirs, own.public(), nonce, secrets.token_urlsafe(32), row)
        if fields[0] == fields[1] or row in _read_kept()["older"]:
            return {}, None
        return ({"key": fields[1], "nonce": fields[3], "sig": own.sign("bind-server", *fields)},
                (fields, time.monotonic() + PROOF_SECONDS))

    def bound(self, asked: tuple, sig: object, say: Callable[..., None], alive: Callable[[], bool]) -> Link | None:
        """The connection of a paired device that has proved its key; None for another device than the one the
        pairing was made with. ``ValueError`` when the key was not proved."""
        fields, until = asked
        if time.monotonic() > until or not own.check(fields[0], str(sig), "bind-client", *fields):
            raise ValueError("the key was not proved")
        if self.devices.bind_key(fields[4], fields[0]) == "different":
            return None
        return self._open(Link(fields[0], say, row=fields[4], alive=alive))

    def question(self, row: str = "") -> dict[str, str]:
        """What this computer asks one it is paired with, where its entry is ``row``: its own key and a number; nothing
        when it takes no part, or is known there by its earlier key."""
        return {} if apart() or row and row in _read_kept()["older"] else {"key": own.public(), "nonce": secrets.token_urlsafe(32)}

    def proved(self, machine_id: str, token: str, asked: dict[str, str], said: dict, say: Callable[..., None],
               route: str = "") -> Link | None:
        """The connection to a computer that has proved its key, once this one has proved its own; None for
        another computer than the entry's."""
        from openprogram.host.machines import change_entry, get_machine
        from openprogram.host.machines.proof import row_of

        key, fields = said.get("key"), (asked["key"], said.get("key"), asked["nonce"], said.get("nonce"), row_of(token))
        machine = get_machine(machine_id)
        if machine is None or not all(isinstance(item, str) for item in fields) \
                or not own.check(key, str(said.get("sig")), "bind-server", *fields):
            return None
        if machine.key not in ("", key):
            _log.warning("%s is another computer than before, or was repaired: pair it again", machine_id)
            return None
        if not machine.key:
            change_entry(machine_id, lambda raw: raw.update(key=key, proves=True))
        say({"bind": own.sign("bind-client", *fields)})
        self._refused.discard(machine_id)
        return self._open(Link(key, say, machine=machine_id, route=route))

    def _open(self, link: Link) -> Link:
        with self._turn():
            self.links.append(link)
            now = self._now()
            if link.key in now.inside:
                store.saw(link.key)
            # The person has said of another pairing with this device whose it is: this one is not asked about again.
            said = [one for one in (*(row["mine"] for row in now.rows_of(link.key)),
                                    *(machine.mine for machine in now.machines_of(link.key))) if one is not None]
            if said and self._mine(link, now) is None:
                self._set_mine(link.key, all(said), now, only_new=True)
        return link

    def refused(self, machine_id: str) -> None:
        """The computer no longer accepts this one's credential. One of the list gives another."""
        if machine_id not in self._refused:
            self._refused.add(machine_id)
            self.wake()

    # ---- what comes in ------------------------------------------------------------

    def handle(self, link: Link, data: dict) -> None:
        """What the device on ``link`` sent."""
        with self._turn():
            card, mine, part = data.get("card"), data.get("mine"), data.get("list")
            if card is not None and _key_of(card) == link.key:
                store.put_card(card, direct=True)
            if "mine" in data:
                link.mine_there, link.unasked_there = mine if isinstance(mine, bool) else None, mine is None
                if mine is False:
                    self._set_mine(link.key, False, self._now())
            if isinstance(part, dict) and (got := _whole(link, part)) is not None:
                self._hear(link, got)

    def _hear(self, link: Link, got: dict) -> None:
        now, id = self._now(), got.get("id") if sealed.is_id(got.get("id")) else ""
        facts, cards = _envelopes(got.get("facts")), _envelopes(got.get("cards"))
        if id != link.group:
            link.group, link.facts, link.cards, link.seen, link.sent, link.offer = id, set(), set(), {}, "", None
            link.heard = {}
        if id and id == now.id:
            self._tries.pop(link.key, None)    # What it answered before is out of date.
        link.facts |= _bodies(facts)
        link.cards |= _bodies(cards)
        link.seen.update(_days(got.get("seen")))
        mine, inside = self._mine(link, now), link.key in now.inside
        if mine is False:
            return
        if inside or mine:
            for card in cards:
                store.put_card(card)
            if not inside and cards:
                link.others = [key for key in map(_key_of, cards) if key not in ("", now.me, link.key)]
        if inside and id == now.id and isinstance(heard := got.get("heard"), dict):
            kept = _read_kept()
            _write_kept({**kept, "heard": {**kept["heard"], **{
                key: sorted({*_ids(kept["heard"].get(key)), *_ids(numbers)[:rules.IN_ALL]})
                for key, numbers in heard.items() if key in now.others}}})
        if not facts:
            return
        if id != now.id:
            link.offer = {**got, "facts": facts, "cards": cards, "seen": _days(got.get("seen"))}
        elif inside:
            store.receive(facts)
            for key, day in link.seen.items():
                if day > now.whole["seen"].get(key, 0):
                    store.saw(key, day)
        else:    # Added elsewhere, of which this is the first word, as in ``/api/auth/join``.
            with contextlib.suppress(store.PairAgain):
                store.try_join(link.key, facts)

    # ---- who belongs together -------------------------------------------------------

    @staticmethod
    def _mine(link: Link, now: _Now) -> bool | None:
        """What the owner said of this pairing; None when never asked."""
        if link.row:
            return next((row["mine"] for row in now.rows if row["id"] == link.row), False)
        return next((machine.mine for machine in now.machines if machine.id == link.machine), False)

    @staticmethod
    def _foreign(key: str, now: _Now) -> bool:
        card = now.cards.get(key, {})
        return bool(card.get("owner")) or is_development(card.get("profile"))

    def _trusted(self, link: Link, now: _Now) -> bool:
        return link.key in now.others and self._mine(link, now) is not False and not self._foreign(link.key, now)

    def _settle(self, link: Link, now: _Now) -> bool:
        """Take the next step to one list with the device on ``link``. True when something changed."""
        mine = self._mine(link, now)
        if link.key not in now.cards or self._foreign(link.key, now) or mine is False:
            return False
        if link.offer is not None and self._accepts(link, now):
            return self._adopt(link, now)
        # The person said on the phone that this computer is theirs, and here nobody has been asked: as in ``_accepts``.
        maker = next((row["maker"] for row in now.rows if row["id"] == link.row), None)
        unasked = mine is None and link.mine_there is True and not now.others \
            and now.cards[link.key]["kind"] == "phone" and maker is None
        if link.key in now.others or not (mine or unasked) or link.group is None:
            return False
        same = link.group == now.id != ""
        # A device of a list left for good comes over to the new one.
        restarted = link.group in now.kept["left"]
        free = not link.group or restarted
        if link.row:    # Whoever used the code of this computer. One that would ask first is not yet added.
            go = (free or same) and (link.mine_there is True or now.cards[link.key]["kind"] != "computer"
                                     or bool(now.machines_of(link.key)))
        else:    # Two that have nobody else: the one whose code it was starts the list, when it knows the other.
            go = link.mine_there is not False and (same or restarted or free and (
                bool(now.others) or link.mine_there is None))
        if not go or now.state.removed_by and same:
            return False    # It has its own, or this computer is the one to be added again.
        if now.state.removed_by:
            store.start_again()
        # What a device lets in with a code of this computer counts as added by it.
        by = next((row["key"] for row in now.rows if row["id"] == maker and row["key"] in now.others), "")
        added = self._add(link.key, now.cards[link.key], now, by)
        if added and unasked:
            self._note_joined(link)
        return added

    @staticmethod
    def _note_joined(link: Link) -> None:
        """This computer is in a list without having asked: the page says so, and offers to undo it."""
        _write_kept({**_read_kept(), "joined": {"of": store.list_part()["id"], "on": link.key}})

    def _add(self, key: str, card: dict, now: _Now, by: str = "") -> bool:
        state = store.load()
        if key in rules.devices_in(state):
            return False
        kind = card.get("kind") if card.get("kind") in rules.KINDS else "computer"
        try:
            store.write(rules.make_add(state, key, kind, by or now.me))
        except ValueError as exc:
            _log.warning("a device was not added to the list: %s", exc)
            return False
        return True

    def _accepts(self, link: Link, now: _Now) -> bool:
        """Whether the list offered on ``link`` takes the place of this computer's."""
        got, mine = link.offer or {}, self._mine(link, now)
        if got["id"] in now.kept["left"]:
            return False
        offered = self._offered(now.me, got)
        if not {now.me, link.key} <= offered:
            return False
        if link.key in now.others:
            # One of the list has gone over to another one. If each took the place of the other, the smaller id stays.
            theirs, ours = now.id in _ids(got.get("was")), got["id"] in now.whole["was"]
            return theirs if theirs != ours else got["id"] < now.id
        if not now.others:
            # Not asked about yet: one with a credential here can do everything here already, and the page says it.
            return mine is True or bool(link.row)
        # The person agreed here, or on the device that brings all of this computer's others with it.
        return mine is True and (link.agreed or now.others <= offered or now.id in _ids(got.get("was")))

    @staticmethod
    def _offered(me: str, got: dict) -> set[str]:
        facts = {}
        for envelope in got["facts"]:
            with contextlib.suppress(ValueError):
                number, body = sealed.open_(sealed.FACT, envelope)
                if body["list"] == got["id"]:
                    facts[number] = body
        return rules.named(rules.adopt(me, facts, _ids(got.get("good"))))

    def _adopt(self, link: Link, now: _Now) -> bool:
        got, link.offer = link.offer or {}, None
        try:
            store.adopt(got, sender=link.key)
        except ValueError as exc:
            _log.warning("the list of another device was not taken over: %s", exc)
            return False
        if self._mine(link, now) is None:
            self._note_joined(link)
        if now.others and now.id not in _ids(got.get("again")):
            self._carry(now)
        link.agreed = False
        return True

    def _carry(self, before: _Now) -> None:
        """Write into the list taken over what only the one left had: its devices, and whom it had removed."""
        state = store.load()
        inside = rules.devices_in(state)
        removed = {fact["id"] for fact in state.facts.values() if fact.get("t") == "remove"}
        for key in sorted(before.others - inside - removed):
            self._add(key, before.cards.get(key) or {"kind": self._kind(before.state, key)}, before)
        for number in sorted(before.state.good):
            fact = before.state.facts[number]
            key = fact["id"]
            if fact["t"] == "remove" and key not in before.inside | inside | removed | {before.me}:
                removed.add(key)
                with contextlib.suppress(ValueError):
                    store.write(rules.make_remove(store.load(), key, before.me, fact["lost"]))

    @staticmethod
    def _kind(state: rules.State, key: str) -> str:
        return next((fact["kind"] for number in state.good
                     if (fact := state.facts[number])["t"] == "add" and fact["id"] == key), "computer")

    def _repaired(self, now: _Now) -> bool:
        """After a repair, or once it had left, this computer has a new key: once that is in, the old one goes."""
        old = {own.replaced(), *(one["key"] for one in own.given_up())} & now.others
        if not old or now.me not in rules.named(now.state):
            return False
        try:
            store.write(rules.make_remove(now.state, min(old), now.me))
        except store.ListFull:
            return False
        return True

    # ---- what goes out ----------------------------------------------------------------

    def _list_for(self, key: str, now: _Now) -> dict[str, Any]:
        """The whole list for one device; ``join`` for a phone, which reads no facts."""
        phone = now.cards.get(key, {}).get("kind") == "phone"
        whole = store.list_part(key) if phone else now.whole
        return {**whole, "was": [*whole["was"], *now.kept["left"]], "again": now.kept["left"]}

    def _sync(self, link: Link, now: _Now, *, last: bool = False) -> None:
        """Send what the device does not have yet."""
        say = link.last_word if last else link.say
        said: dict[str, Any] = {}
        if link.card != self._card["b"]:
            link.card, said["card"] = self._card["b"], self._card
        mine, trusted = self._mine(link, now), self._trusted(link, now)
        if link.told_mine != mine:
            link.told_mine = said["mine"] = mine
        if not trusted and mine is not False:
            announced: dict[str, Any] = {"id": now.id if now.others - {link.key} else ""}
            if mine and now.others and link.group not in (None, "", now.id):
                # It has devices of its own too: the person is asked about all of them by name.
                announced["cards"] = [card for card in now.whole["cards"] if _key_of(card) in now.others | {now.me}]
            if link.said != (content := (announced["id"], *sorted(_bodies(announced.get("cards", ()))))):
                link.said, said["list"] = content, announced
        if said:
            say(said)
        if not trusted or not now.id:
            return
        facts, cards = _bodies(now.whole["facts"]), _bodies(now.whole["cards"])
        if link.sent == now.id and facts <= link.facts and cards <= link.cards and all(
                day <= link.seen.get(key, 0) for key, day in now.whole["seen"].items()):
            return
        for part in _in_parts({**self._list_for(link.key, now), "adopt": link.group != now.id}):
            say({"list": part})
        link.sent, link.said = now.id, None
        link.facts |= facts
        link.cards |= cards
        link.seen.update(now.whole["seen"])

    def _tell_heard(self, link: Link, now: _Now) -> None:
        """Tell another computer of the list who has heard of a removal: it may reach fewer of them."""
        if (link.sent == now.id != "" and self._trusted(link, now) and link.heard != now.kept["heard"]
                and now.cards.get(link.key, {}).get("kind") == "computer"):
            link.heard = now.kept["heard"]
            link.say({"list": {"id": now.id, "heard": link.heard}})

    # ---- credentials --------------------------------------------------------------------

    def _apply(self, now: _Now) -> None:
        """End what a device that is out has here, and count the pairings of those that are in as the owner's."""
        gone = set(now.kept["inside"]) - now.inside
        for key in gone:
            self._end(key, now)
        for key in now.inside:
            if any(one["mine"] is None for one in now.rows_of(key)) or any(
                    one.mine is None for one in now.machines_of(key)):
                self._set_mine(key, True, now, only_new=True)
        if sorted(now.inside) != now.kept["inside"]:
            _write_kept({**_read_kept(), "inside": sorted(now.inside)})
        for machine in now.machines:
            if machine.key in now.cards:
                self._move(machine, now.cards[machine.key])
        if gone:
            now.rows, now.machines = (fresh := self._now()).rows, fresh.machines

    def _end(self, key: str, now: _Now, *, every: bool = False) -> None:
        """End the pairings with a device: those that count as the owner's, or ``every`` one. It is told why.

        Its entry in the list of computers goes on as that of the device it has come back as, if there is one."""
        links = [link for link in self.links if link.key == key]
        if now.id and now.cards.get(key, {}).get("kind") == "computer":
            why = store.envelopes(rules.proof(now.state.facts, key))
            for link in links:
                link.last_word({"list": {"id": now.id, "facts": why, "cards": []}})
        again = {_place(machine): machine for other in now.inside - {key} for machine in now.machines_of(other)}
        self._end_pairings([row for row in now.rows_of(key) if every or row["mine"]],
                           [machine for machine in now.machines_of(key) if every or machine.mine], now, again)

    def _end_pairings(self, rows: Iterable[dict], entries: Iterable[Any], now: _Now, again: dict | None = None) -> None:
        """End these, and what was let in with the codes of ``rows``. ``again``: the entries of devices that came back,
        each by its computer (``_place``)."""
        from openprogram.host.machines import MachineError, delete_machine
        from openprogram.interfaces.server.remote_machines.links import merge

        for row in rows:
            self.devices.revoke(row["id"], keep=now.inside)
        entries, ended = list(entries), set()
        for machine in entries:
            ended.add(machine.id)
            self._refused.discard(machine.id)
            if new := (again or {}).get(_place(machine)) if _place(machine) else None:
                ended.add(new.id)
                with contextlib.suppress(MachineError):
                    merge(machine.id, new.id, credential_of=new.id)
                    continue
            delete_machine(machine.id)
        self.links = [link for link in self.links if link.machine not in ended
                      and (not link.row or self.devices.row(link.row) is not None)]
        if entries:
            self.machines_changed()

    def _set_mine(self, key: str, mine: bool, now: _Now, *, only_new: bool = False) -> None:
        from openprogram.host.machines import change_entry

        for row in now.rows_of(key):
            if row["mine"] is not mine and not (only_new and row["mine"] is not None):
                self.devices.set_mine(row["id"], mine)
                row["mine"] = mine
        for machine in now.machines_of(key):
            if machine.mine is not mine and not (only_new and machine.mine is not None):
                change_entry(machine.id, lambda raw: raw.update(mine=mine))

    def _move(self, machine: Any, card: dict) -> None:
        """Keep the addresses on a computer's card. One that is no longer on it goes once another on it has
        proved itself, which the connection now open has. The end of a tunnel here is on no card, and stays."""
        from openprogram.host.machines import change_entry, here
        from openprogram.host.machines.peer import routes_of

        held = routes_of(machine.connection.settings)
        named = routes_of({"routes": [way["url"] for way in card.get("ways", ())]})
        proved = any(link.machine == machine.id and link.route in named for link in self.links)
        routes = [route for route in held if route in named or not proved or here.is_loopback(urlsplit(route).hostname)]
        routes += [route for route in named if route not in routes]
        if routes == held:
            return

        def move(raw: dict) -> None:
            connection = {**raw["connection"], "url": routes[0], "routes": routes[1:]}
            if not routes[1:]:
                del connection["routes"]
            raw["connection"] = connection

        change_entry(machine.id, move)

    # ---- a credential from every computer of the list ----------------------------------------

    def _wanted(self, now: _Now) -> Iterator[tuple[str, tuple]]:
        """The computers of the list this one has no working credential for, each with what an attempt rests on."""
        shown = tuple(rules.proof(now.state.facts, now.me))
        for key in sorted(now.others):
            card = now.cards.get(key)
            if card is None or card["kind"] != "computer" or self._foreign(key, now):
                continue
            entries = now.machines_of(key) or [
                machine for machine in now.machines if not machine.key and machine.host_id == card["label"]
                and machine.host_profile == card["profile"].lower()]
            if any(not machine.enabled or machine.mine is False or machine.id not in self._refused for machine in entries):
                continue
            yield key, (json.dumps(card["ways"]), shown)

    def due(self) -> tuple[list[str], float]:
        """The computers to ask for a credential now, and the seconds until the next one is due."""
        if apart():
            return [], CHECK_SECONDS
        now, at, wait, keys = self._now(), time.monotonic(), CHECK_SECONDS, []
        for key, basis in self._wanted(now):
            held = self._tries.get(key)
            if held is None or held.basis != basis:
                self._tries[key] = held = _Try(basis)
            if held.why == "started_again" and held.failures > 1:
                continue    # Asked twice: the first time it may not have heard yet that this one came in.
            if held.next <= at:
                keys.append(key)
            else:
                wait = min(wait, held.next - at)
        return keys, wait

    def join(self, key: str) -> bool:
        """Get a credential from the computer ``key`` at one of the addresses on its card."""
        import httpx

        from openprogram.host.machines import peer

        with self._lock:
            now = self._now()
            basis = dict(self._wanted(now)).get(key)
            if basis is None:
                return False
            attempt = self._tries.setdefault(key, _Try(basis))
            facts, card = store.envelopes(rules.proof(now.state.facts, now.me)), self._card or self._own_card()
        ways = [way["url"] for way in now.cards[key]["ways"] if peer.routes_of({"url": way["url"]}) == [way["url"]]]
        why, heard, machine = "none", [], None
        for url in sorted(ways, key=lambda url: not url.startswith("https://")):
            try:
                machine = doors.join(doors.hello(url, key), facts, card)
                break
            except doors.JoinRefused as exc:
                why, heard = ("started_again" if exc.why == "not_in_list" else "none"), exc.heard
                break
            except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
                _log.info("%s gave no credential: %s", url, exc)
        with self._turn():
            if machine is not None:
                self._tries.pop(key, None)
                self._refused.discard(machine.id)
                if key not in self._now().inside:
                    self._end(key, self._now())    # Removed while it was asked.
            else:
                attempt.why, attempt.next = why, time.monotonic() + RETRY_SECONDS[min(attempt.failures, 1)]
                attempt.failures += 1
                if heard:
                    store.receive(_envelopes(heard))
        if machine is not None:
            self.machines_changed()
        return machine is not None

    def ways_changed(self, ways: Iterable[Any]) -> None:
        """The addresses at which other devices reach this computer now (``host/security/ways_in.py``)."""
        self._ways = list(ways)
        self.follow()

    def has(self, key: str) -> bool:
        """Whether the device is in the list with this computer."""
        return not apart() and key in self._now().others

    def come_back(self) -> None:
        """The person pairs a computer that was removed: first it leaves for good, so it comes back with a new key."""
        if not apart() and store.load().removed_by:
            self.edit(None, {"do": "leave"})

    # ---- what the person decides ----------------------------------------------------------------

    def may_edit(self, link: Link | None) -> bool:
        """Whether the device on a connection may decide about the list: it is in, or was just paired as one."""
        return link is not None and self._mine(link, self._now()) is True

    def edit(self, by: Link | None, cmd: dict) -> dict:
        """Carry out what the person decided, here (``by`` None) or on the device ``by``; returns the new view."""
        if apart():
            raise EditError("no_list", Both("The development version keeps no list of your devices.", "开发版不保存你的设备列表。"))
        do = cmd.get("do")
        with self._turn():
            now = self._now()
            if by is not None and by.key not in now.others:
                carry_out = {"connect_all": self._connect_with, "only": self._only_with}.get(str(do))
            else:
                carry_out = {"add": self._edit_add, "remove": self._edit_remove, "yes": self._edit_yes,
                             "no": self._edit_no, "connect_all": self._connect_all, "only": self._only,
                             **({} if by else {"start_again": self._start_again, "leave": self._leave})}.get(str(do))
            if carry_out is None:
                raise EditError("not_allowed", Both("Do this at the computer itself.", "请在那台电脑上操作。"))
            try:
                carry_out(cmd, now, by)
            except store.ListFull:
                raise EditError("list_full", Both("The list of your devices is full.", "你的设备列表已满。")) from None
        return self.view()

    @staticmethod
    def _named_key(cmd: dict, name: str = "key") -> str:
        if not own.is_key(cmd.get(name)):
            raise EditError("unknown_device", Both("That device is not known here.", "这里没有这台设备的信息。"))
        return cmd[name]

    def _edit_add(self, cmd: dict, now: _Now, by: Link | None) -> None:
        key = self._named_key(cmd)
        card = now.cards.get(key)
        if card is None:
            raise EditError("unknown_device", Both("That device is not known here.", "这里没有这台设备的信息。"))
        if self._foreign(key, now):
            raise EditError("not_yours", Both("That device cannot be one of yours.", "那台设备不能加入你的设备。"))
        self._set_mine(key, True, now)
        # One that is paired here is asked first whether it has others (``_settle``).
        if by is not None or not now.rows_of(key) and not now.machines_of(key):
            store.write(rules.make_add(now.state, key, card["kind"], by.key if by else now.me))

    def _edit_remove(self, cmd: dict, now: _Now, by: Link | None) -> None:
        key = self._named_key(cmd)
        if key == now.me:
            self._leave(cmd, now, by)
        elif key in now.inside:
            store.write(rules.make_remove(now.state, key, by.key if by else now.me, cmd.get("lost") is True))
        else:
            self._end(key, now, every=True)

    def _edit_yes(self, cmd: dict, now: _Now, by: Link | None, yes: bool = True) -> None:
        of = cmd.get("of") if isinstance(cmd.get("of"), str) else ""
        again = dict(self._again(now))
        news = next((item for item in store.news() if item["of"] == of), None)
        if of == "mine":
            keys = cmd.get("keys") if yes and isinstance(cmd.get("keys"), list) else ()
            for key in self._unasked(now):
                self._set_mine(key, key in keys, now)
        elif of == "moved":
            own.answer_changed(yes)
        elif of in again:
            if yes:
                store.write(rules.make_remove(now.state, of, by.key if by else now.me))
            else:
                _write_kept({**_read_kept(), "both": [*now.kept["both"], f"{of} {again[of]}"][-50:]})
        elif own.is_key(of) and of not in now.inside:    # The notice that it was removed.
            _write_kept({**_read_kept(), "closed": sorted({*now.kept["closed"], *self._removals(of, now)})[-200:]})
        elif of and of == now.kept["joined"].get("of"):
            if not yes:
                self._leave(cmd, now, by)
            _write_kept({**_read_kept(), "joined": {}})
        elif news is not None:
            if news["t"] == "added" and not yes:
                self._edit_remove({"key": news["id"]}, now, by)
            elif news["t"] == "kept_out" and yes and of in now.state.facts:
                store.write(rules.answer(now.state, of, True, by.key if by else now.me))
            store.drop_news([of])
        elif of in rules.questions(now.state):
            store.write(rules.answer(now.state, of, yes, by.key if by else now.me))
        # Anything else was answered already, here or on another device.

    def _edit_no(self, cmd: dict, now: _Now, by: Link | None) -> None:
        self._edit_yes(cmd, now, by, yes=False)

    def _connect_all(self, cmd: dict, now: _Now, by: Link | None) -> None:
        """Yes to "connect all": the computer with the other list takes this one and its devices into it."""
        key = self._named_key(cmd, "of")
        for link in self._both(now):
            if link.key == key:
                link.agreed = True
                cards = [card for card in now.whole["cards"] if _key_of(card) in now.others]
                for part in _in_parts({"id": now.id, "adopt": False, "facts": [], "cards": cards}):
                    link.say({"list": part})
                link.say({"do": "connect_all", "keys": sorted(now.others)}, action="my_devices_edit")
                return

    def _connect_with(self, cmd: dict, now: _Now, by: Link) -> None:
        """The same on the other side: the device on ``by`` and those it names come in."""
        if by.key not in now.cards or self._foreign(by.key, now):
            raise EditError("not_yours", Both("That device cannot be one of yours.", "那台设备不能加入你的设备。"))
        store.write(rules.make_add(now.state, by.key, now.cards[by.key]["kind"], now.me))
        named = cmd.get("keys") if isinstance(cmd.get("keys"), list) else ()
        for key in named:
            if own.is_key(key) and key != now.me and key in now.cards and not self._foreign(key, now):
                store.write(rules.make_add(store.load(), key, now.cards[key]["kind"], by.key))

    def _only(self, cmd: dict, now: _Now, by: Link | None) -> None:
        """Only these two: they stay paired, and neither is in the other's list."""
        key = self._named_key(cmd, "of")
        for link in self._both(now):
            if link.key == key:
                link.say({"do": "only"}, action="my_devices_edit")
                self._set_mine(key, False, now)
                return

    def _only_with(self, cmd: dict, now: _Now, by: Link) -> None:
        self._set_mine(by.key, False, now)

    def _leave(self, cmd: dict, now: _Now, by: Link | None) -> None:
        """Leave the list: the others hear it, and nobody of them can open this computer any more."""
        if now.others:
            with contextlib.suppress(store.ListFull):
                store.write(rules.make_remove(now.state, now.me, by.key if by else now.me))
            told = self._now()
            for link in list(self.links):
                self._sync(link, told, last=True)
        self._forget(now)

    def _start_again(self, cmd: dict, now: _Now, by: Link | None) -> None:
        """A new list with this computer alone. Every credential it gave ends, a browser's too."""
        kept = _read_kept()
        _write_kept({**kept, "left": sorted({*kept["left"], *([now.id] if now.id else ())})[-20:],
                     "again": sorted({*kept["again"], *now.inside})})
        self._forget(now, every=True)

    def _forget(self, now: _Now, *, every: bool = False) -> None:
        from openprogram.host.machines.peer import own_row

        store.start_again()
        self._end_pairings([row for row in now.rows if every or row["mine"] and row.get("key") in now.inside],
                           [machine for machine in now.machines if machine.mine and machine.key in now.inside], now)
        own.renew()
        # What stays is "only this computer": there it goes on under the key it was paired with, which proves nothing now.
        self.links, stays = [], self._now()
        older = [row["id"] for row in stays.rows if row["key"]] + [own_row(one) for one in stays.machines if one.key]
        _write_kept({**_read_kept(), "inside": [], "joined": {}, "heard": {}, "closed": [], "older": sorted(older)})
        self.left()

    # ---- what a screen shows ----------------------------------------------------------------------

    def _both(self, now: _Now) -> list[Link]:
        """The computers this one was just paired with by their code that have others, as it has itself."""
        return [link for link in self.links if link.machine and link.mine_there and now.others
                and self._mine(link, now) and link.key not in now.others and link.key in now.cards
                and link.group and link.group != now.id and link.group not in now.kept["left"]]

    def _unasked(self, now: _Now) -> list[str]:
        """The paired devices that could be in the list and of which nobody has said whose they are."""
        from openprogram.host.machines.peer import own_row

        older = now.kept["older"]
        found = {row["key"] for row in now.rows if row["mine"] is None and row.get("key") and row["kind"] != "browser"
                 and row["id"] not in older}
        found |= {machine.key for machine in now.machines if machine.mine is None and machine.key
                  and own_row(machine) not in older}
        return sorted(key for key in found - now.inside if key in now.cards and not self._foreign(key, now))

    def _again(self, now: _Now) -> list[tuple[str, str]]:
        """Two devices of the list that are one computer and profile, the earlier first: its data was lost, and it came
        in anew. Two accounts on one computer look the same, so the person says which it is."""
        at: dict[tuple, dict[str, int]] = {}
        for key in now.others:
            when = max((fact["at"] for number in now.state.good if (fact := now.state.facts[number])["t"] == "add"
                        and fact["id"] == key), default=0)
            for place in {_place(one) for one in now.machines_of(key)} | {
                    (row["machine"], row["profile"]) for row in now.rows_of(key) if row["machine"]}:
                if place:
                    at.setdefault(place, {})[key] = when
        found = {}
        for those in at.values():
            *earlier, last = sorted(those, key=lambda key: (those[key], key))
            found.update({key: last for key in earlier if f"{key} {last}" not in now.kept["both"]})
        return sorted(found.items())

    @staticmethod
    def _removals(key: str, now: _Now) -> set[str]:
        return {number for number in now.state.good if (fact := now.state.facts[number])["t"] == "remove"
                and fact["id"] == key}

    def _waits(self, key: str, now: _Now) -> bool:
        """The person said here that the computer is theirs, and there nobody has been asked yet: it is to be said there
        too, as this one has no other way to know."""
        return (now.cards.get(key, {}).get("kind") == "computer" and not self._foreign(key, now)
                and any(link.key == key and link.unasked_there and self._mine(link, now) for link in self.links))

    def _note_heard(self, now: _Now) -> None:
        """Keep which computers of the list have heard of each removal that still stands."""
        removals = {number: now.state.facts[number] for number in now.state.good
                    if now.state.facts[number]["t"] == "remove" and now.state.facts[number]["id"] not in now.inside}
        heard = {key: set(numbers) & set(removals) for key, numbers in now.kept["heard"].items()
                 if key in now.others and isinstance(numbers, list)}
        for (number, fact), envelope in zip(removals.items(), store.envelopes(removals), strict=False):
            for key in {fact["on"], *(link.key for link in self.links if envelope["b"] in link.facts)} & now.others:
                heard.setdefault(key, set()).add(number)
        found = {key: sorted(numbers) for key, numbers in heard.items() if numbers}
        if found != now.kept["heard"]:
            _write_kept({**_read_kept(), "heard": found})

    def view(self) -> dict[str, Any]:
        """The list as a screen shows it. Empty in the development version, which keeps none."""
        with self._lock:
            return self._view(self._now()) if not apart() else {
                "devices": [], "questions": [], "news": [], "removed_by": ""}

    def _view(self, now: _Now) -> dict[str, Any]:
        named = {now.me, *now.inside, *now.cards, *(row.get("key") for row in now.rows),
                 *(machine.key for machine in now.machines)} - {"", None}
        joined = now.kept["joined"]
        return {"devices": [self._device(key, now) for key in sorted(named, key=lambda key: (key != now.me, key))],
                "questions": self._questions(now),
                "news": [*([{"t": "joined", "of": joined["of"], "id": now.me, "on": joined["on"], "by": joined["on"]}]
                           if joined else []), *store.news()],
                "removed_by": now.state.removed_by}

    def _device(self, key: str, now: _Now) -> dict[str, Any]:
        card, rows, entries = now.cards.get(key, {}), now.rows_of(key), now.machines_of(key)
        name = str(card.get("name") or "") or next(
            (row["label"].removeprefix("OpenProgram on ") for row in rows), "") or next((one.name for one in entries), "")
        inside = key == now.me or key in now.inside
        attempt = self._tries.get(key)
        adds = [fact for number in now.state.good if (fact := now.state.facts[number])["t"] == "add" and fact["id"] == key]
        removals = self._removals(key, now) if not inside else set()
        if removals <= set(now.kept["closed"]):
            removals = set()
        unaware = [now.cards.get(other, {}).get("name") or "" for other in sorted(now.others)
                   if removals and now.cards.get(other, {}).get("kind") == "computer"
                   and not removals & set(now.kept["heard"].get(other, ()))]
        found = {
            "key": key, "name": name, "kind": card.get("kind") or next((row["kind"] for row in rows), "") or "computer",
            "system": str(card.get("system") or ""), "label": str(card.get("label") or ""),
            "here": key == now.me, "in": inside, "row_ids": [row["id"] for row in rows],
            "machine_id": entries[0].id if entries else "",
            "reach": attempt.why if attempt is not None and key in now.others else "",
            "unaware": [name for name in unaware if name], "ways": list(card.get("ways") or ()),
            "added": {name: max(adds, key=lambda fact: fact["at"])[name] for name in ("by", "on", "at")}
            if adds and inside else None}
        if not inside and key in now.kept["again"]:
            found["again"] = True
        if not inside and self._waits(key, now):
            found["waits"] = True
        return found

    def _questions(self, now: _Now) -> list[dict[str, Any]]:
        from openprogram.host.machines import here

        found: list[dict[str, Any]] = []
        if own.changed():
            found.append({"t": "moved", "of": "moved", "name": here.own_name()})
        for number in rules.questions(now.state):
            fact = now.state.facts[number]
            found.append({"t": fact["t"], "of": number, "id": fact["id"], "on": fact["on"], "by": fact["by"]})

        def name(key: str) -> str:
            return str(now.cards.get(key, {}).get("name") or "")

        found += [{"t": "again", "of": old, "id": new, "name": name(old)} for old, new in self._again(now)]
        for link in self._both(now):
            keys = dict.fromkeys([now.me, *sorted(now.others), link.key, *link.others])
            found.append({"t": "connect", "of": link.key, "id": link.key, "names": [text for text in map(name, keys) if text]})
        if keys := self._unasked(now):
            found.append({"t": "mine", "of": "mine", "devices": [{
                "key": key, "name": name(key), "kind": now.cards[key]["kind"],
                "last_used_at": max((row["last_used_at"] for row in now.rows_of(key)), default=0),
                "ticked": now.cards[key]["kind"] == "phone" or bool(now.rows_of(key) and now.machines_of(key)),
            } for key in keys]})
        return found


def _place(machine: Any) -> tuple[str, str] | None:
    """The computer and profile of an entry, which stay when the data there is lost; None when it does not say."""
    return (machine.host_machine, machine.host_profile) if machine.host_machine else None


@dataclass(frozen=True)
class _Way:
    way: str
    url: str


# ---- this Worker's ------------------------------------------------------------------------------


exchange = Exchange()
_task: asyncio.Task | None = None
_due = asyncio.Event()
_changed = False
_joining: set[str] = set()


def start(app: Any) -> None:
    """Take part, for as long as the event loop this is called on runs. Asked again, it changes nothing."""
    global exchange, _task, _due
    loop, devices = asyncio.get_running_loop(), app.state.owner_auth.devices
    if _task is not None and not _task.done() and _task.get_loop() is loop:
        if exchange.devices is devices:
            return
        _task.cancel()
    if _task is None:
        store.on_change(_followed)
    _due, exchange = asyncio.Event(), Exchange()
    exchange.devices = devices
    devices.set_lasting(lambda key: key in exchange.inside)
    exchange.show, exchange.machines_changed, exchange.wake = _show, _machines_changed, _wake
    exchange.left = app.state.owner_auth.renew_token
    _task = loop.create_task(_keep_up(_due), name="my-devices")


def _wake() -> None:
    if _task is not None and not (loop := _task.get_loop()).is_closed():
        loop.call_soon_threadsafe(_due.set)


def _followed(_changes: Any) -> None:
    global _changed
    _changed = True
    _wake()


async def _keep_up(due: asyncio.Event) -> None:
    """Follow the changes made elsewhere, and ask the computers of the list for credentials."""
    global _changed

    async def join(key: str) -> None:
        try:
            await asyncio.to_thread(exchange.join, key)
        finally:
            _joining.discard(key)

    _joining.clear()
    _changed = True
    while True:
        due.clear()
        wait = CHECK_SECONDS
        try:
            if _changed:
                _changed = False
                await asyncio.to_thread(exchange.follow)
            keys, wait = await asyncio.to_thread(exchange.due)
            for key in keys:
                if key not in _joining:
                    _joining.add(key)
                    run_in_background(join(key), what="asking a computer of the list for a credential")
        except Exception:
            _log.exception("the list of devices was not looked through")
        try:
            await asyncio.wait_for(due.wait(), max(1.0, wait))
        except asyncio.TimeoutError:
            _changed = True


def _machines_changed() -> None:
    from openprogram.interfaces.server.websocket_actions.machines import _machines_changed as changed

    changed()


def _show(view: dict) -> None:
    """Send the view to the pages and phones that have asked for it; no other client knows the frame."""
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.ws_delivery import send_to_connection

    text = json.dumps({"type": "my_devices_view", "data": view})
    for ws in list(_s._ws_connections):
        if ((getattr(ws, "scope", None) or {}).get("state") or {}).get("my_devices_view"):
            send_to_connection(ws, text, _s._loop)


def view() -> dict[str, Any]:
    return exchange.view()


def edit(by: Link | None, cmd: dict) -> dict[str, Any]:
    return exchange.edit(by, cmd)


def ways_changed(ways: Iterable[Any]) -> None:
    exchange.ways_changed(ways)


__all__ = ["EditError", "Exchange", "Link", "apart", "edit", "exchange", "start", "view", "ways_changed"]
