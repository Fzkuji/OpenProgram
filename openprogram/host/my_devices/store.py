"""Where this computer keeps the list: ``<state>/web/my-devices.json``, and every change to it.

The file holds the signed facts and cards as they came, beside what is this
computer's own judgement: ``good`` and ``ask`` (``rules``), ``removed_by``
and ``news``. It holds no secret. ``me`` is the key it was judged for: with
another key (a copied data folder, a repair) this computer has left the
list and only the cards remain.

Every function reads the file and every change is made under its lock, so
several Workers on one state folder agree. Only the process that made a
change tells its listeners (``on_change``).

A signature is checked once, when a fact or card arrives.
"""
from __future__ import annotations

import copy
import json
import logging
import secrets
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openprogram.host.my_devices import facts as sealed
from openprogram.host.my_devices import key, rules
from openprogram.host.my_devices.rules import State

_log = logging.getLogger(__name__)

DAY = 24 * 60 * 60
#: A phone that no computer of the list has seen for so many days pairs again by hand.
IDLE_DAYS = 30
_MAX_CARDS = 500
_MAX_NEWS = 50
_MAX_WAS = 20
_EMPTY: dict[str, Any] = {"version": 1, "me": "", "list": "", "was": [], "facts": {}, "good": [], "ask": [],
                          "cards": {}, "seen": {}, "removed_by": "", "news": []}

Envelope = dict[str, str]


class ListFull(ValueError):
    """This computer or the list has no room for the fact; "Start again from this computer" is the way on."""


class PairAgain(ValueError):
    """A phone of the list that no computer has seen for ``IDLE_DAYS``."""


@dataclass
class Changes:
    """What a change did: the devices that came in and went out, the new questions (numbers of facts), the news.

    News are ``{"t", "of", "id", "on", "by"}``: ``t`` is ``added`` (another computer added ``id``) or ``kept_out``
    (this one keeps out what a lost or foreign device had added). ``of`` is the number of the fact that added
    ``id``: ``rules.answer(state, of, True, by)`` is "It is mine", ``rules.make_remove`` is "Remove"."""

    joined: set[str] = field(default_factory=set)
    left: set[str] = field(default_factory=set)
    asked: list[str] = field(default_factory=list)
    news: list[dict[str, str]] = field(default_factory=list)


_listeners: list[Callable[[Changes], None]] = []


def on_change(cb: Callable[[Changes], None]) -> None:
    """Have ``cb`` called after every change of the facts, outside the lock. A change may be empty: a new fact
    that changes nothing here must still be passed on."""
    _listeners.append(cb)


def _tell(changes: Changes) -> Changes:
    for listener in list(_listeners):
        try:
            listener(changes)
        except Exception:
            _log.exception("a listener to the list of devices failed")
    return changes


# ---- the file ------------------------------------------------------------------


def _path(name: str = "my-devices.json") -> Path:
    from openprogram.state import paths

    return paths.get_state_dir() / "web" / name


def _content(path: Path) -> dict[str, Any] | None:
    from openprogram.state.files.last_good import load_json

    try:
        found = load_json(path, path.read_bytes())
    except FileNotFoundError:
        return None
    return found if isinstance(found, dict) else None


def _read() -> dict[str, Any]:
    me = key.public()
    data = {**copy.deepcopy(_EMPTY), **(_content(_path()) or {})}
    return data if data["me"] == me else _alone(data, me)


def _alone(data: dict[str, Any], me: str) -> dict[str, Any]:
    """No list. The cards stay: they name the devices to pair again."""
    cards = {name: card for name, card in data["cards"].items() if name == me or name != data["me"]}
    return {**copy.deepcopy(_EMPTY), "me": me, "cards": cards}


def _write(path: Path, content: Any) -> None:
    from openprogram.state.files.private import _private_atomic_write

    raw = json.dumps(content, separators=(",", ":")).encode("utf-8")
    _private_atomic_write(path, lambda handle: handle.write(raw), root=path.parent)


@contextmanager
def _locked() -> Iterator[dict[str, Any]]:
    """The content of the file, to be changed and saved (``_write``) before the lock ends."""
    from openprogram.state.files.private import _private_file_lock

    path = _path()
    with _private_file_lock(path, root=path.parent):
        yield _read()


def _state(data: dict[str, Any]) -> State:
    return State(data["me"], {number: sealed.body(sealed.FACT, envelope) for number, envelope in data["facts"].items()},
                 frozenset(data["good"]), frozenset(data["ask"]), data["removed_by"])


def _opened(list_id: str, envelopes: Iterable[Any], known: Iterable[str] = ()) -> dict[str, tuple[Envelope, rules.Body]]:
    """The envelopes that hold a rightly signed fact of this list, by number, without the known ones."""
    found = {}
    for envelope in envelopes:
        try:
            if sealed.number(sealed.FACT, envelope) in known:
                continue
            number, body = sealed.open_(sealed.FACT, envelope)
        except ValueError as exc:
            _log.warning("a fact about a device was not accepted: %s", exc)
            continue
        if body["list"] == list_id:
            found[number] = {"b": envelope["b"], "s": envelope["s"]}, body
    return found


def _settle(data: dict[str, Any], before: State, after: State, new: dict[str, tuple[Envelope, rules.Body]],
            *, quiet: bool = False) -> Changes:
    """Write what this computer decides unasked, put the state into ``data`` and say what changed."""
    held = {**data["facts"], **{number: envelope for number, (envelope, _) in new.items()}}
    news = []
    while (body := rules.unasked(after)) is not None:
        number, envelope, body = _sealed(data["list"], body)
        after = rules.take(after, {number: body})
        if number not in after.good:
            break
        held[number] = envelope
        news.append(_news("kept_out", body["re"][0], after))
    inside, outside = rules.devices_in(after), rules.devices_in(before)
    joined = inside - outside
    if not quiet:
        told = {after.facts[number]["id"]: number for number in sorted(after.good - before.good)
                if after.facts[number]["t"] == "add" and after.facts[number]["on"] != after.me}
        news += [_news("added", told[device], after) for device in sorted(joined) if device in told]
    # A device removed since, or taken back, is no news any more.
    kept = [item for item in data["news"] if (item["t"] == "added") == (item["id"] in inside)]
    asked = rules.questions(before)
    data.update(facts={number: held[number] for number in after.facts}, good=sorted(after.good), ask=sorted(after.ask),
                removed_by=after.removed_by, news=[*kept, *news][-_MAX_NEWS:])
    return Changes(joined, outside - inside, [number for number in rules.questions(after) if number not in asked], news)


def _news(type: str, number: str, state: State) -> dict[str, str]:
    fact = state.facts[number]
    return {"t": type, "of": number, "id": fact["id"], "on": fact["on"], "by": fact["by"]}


def _sealed(list_id: str, body: rules.Body) -> tuple[str, Envelope, rules.Body]:
    whole = {**body, "list": list_id, "at": int(time.time()), "n": secrets.token_hex(8)}
    envelope = sealed.seal(sealed.FACT, whole)
    return sealed.number(sealed.FACT, envelope), envelope, whole


# ---- facts -----------------------------------------------------------------------


def load() -> State:
    return _state(_read())


def receive(envelopes: Iterable[Any]) -> Changes:
    """Hear facts of this list; those of another list and those not rightly signed are passed over."""
    with _locked() as data:
        new = _opened(data["list"], envelopes, data["facts"]) if data["list"] else {}
        if not new:
            return Changes()
        before = _state(data)
        after = rules.take(before, {number: body for number, (_, body) in new.items()})
        changes = _settle(data, before, after, new)
        _write(_path(), data)
    return _tell(changes)


def write(body: rules.Body) -> Changes:
    """Sign and keep a fact made with ``rules.make_add``, ``make_remove`` or ``answer``.

    The first addition starts the list. Adding a device that is in writes nothing. A removal ends what is known
    when it is written, not when it was made. ``ValueError`` for a device that belongs to somebody else (a card
    with an ``owner``) and for one asked for by a device that is not in; ``ListFull`` when there is no room."""
    with _locked() as data:
        before = after = _state(data)
        new: dict[str, tuple[Envelope, rules.Body]] = {}
        adds = body["t"] == "add"
        if adds and not body["re"] and body["id"] in rules.devices_in(before) or not adds and not data["list"]:
            return Changes()
        if adds and _bodies(data["cards"]).get(body["id"], {}).get("owner"):
            raise ValueError("the device belongs to somebody else")
        if not data["list"]:
            data["list"] = secrets.token_hex(16)
            bodies = [rules.make_add(before, data["me"], "computer", data["me"]), body]
        else:
            bodies = [body if adds else rules.make_remove(before, body["id"], body["by"], body["lost"], body["re"])]
        for one in bodies:
            number, envelope, one = _sealed(data["list"], one)
            new[number] = envelope, one
            after = rules.take(after, {number: one})
            if number not in after.facts:
                raise ListFull("the list of devices is full")
            if number not in after.good:
                raise ValueError("the device that asks for it is not in the list")
        changes = _settle(data, before, after, new)
        _write(_path(), data)
    return _tell(changes)


def try_join(key: str, envelopes: Iterable[Any]) -> Changes | None:
    """Hear the facts a device shows for itself. Kept only if it is in then; None, and nothing kept, otherwise.

    ``PairAgain``, and nothing kept, for a phone that no computer has seen for too long. One that is let in counts
    as seen today."""
    with _locked() as data:
        if not data["list"]:
            return None
        before = _state(data)
        new = _opened(data["list"], envelopes, data["facts"])
        after = rules.take(before, {number: body for number, (_, body) in new.items()})
        if key not in rules.devices_in(after):
            return None
        if _idle(data, after, key):
            raise PairAgain("the phone was not seen for too long")
        changes = _settle(data, before, after, new)
        data["seen"][key] = _today()
        _write(_path(), data)
    return _tell(changes) if new else changes


def _idle(data: dict[str, Any], state: State, device: str) -> bool:
    adds = [fact for number in state.good if (fact := state.facts[number])["t"] == "add" and fact["id"] == device]
    last = max([data["seen"].get(device, 0), *(fact["at"] // DAY for fact in adds)])
    return any(fact["kind"] == "phone" for fact in adds) and _today() - last > IDLE_DAYS


def adopt(list_part: dict[str, Any], sender: str = "") -> Changes:
    """Take over the list another device offers (``list_part``), with what counts there.

    ``ValueError`` unless it contains this computer, and ``sender`` when given. The id of the list left goes into
    ``was``, so that the devices left there can follow. The devices of the list left that are not in the new one
    are in ``left``."""
    list_id, sent, sent_cards = (list_part.get(name) for name in ("id", "facts", "cards"))
    if not sealed.is_id(list_id) or not isinstance(sent, list) or len(sent) > rules.IN_ALL:
        raise ValueError("no list is offered")
    with _locked() as data:
        before = _state(data)
        offered = _opened(list_id, sent)
        state = rules.adopt(data["me"], {number: body for number, (_, body) in offered.items()},
                            _ids(list_part.get("good")))
        if data["list"] == list_id:    # Its own facts of the same list are heard as any other.
            offered = {**{n: (envelope, before.facts[n]) for n, envelope in data["facts"].items()}, **offered}
            state = rules.take(state, before.facts)
        inside = rules.named(state)
        if data["me"] not in inside or sender and sender not in inside:
            raise ValueError("the offered list does not contain this computer and the one that offers it")
        was = {name: None for name in (*data["was"], data["list"], *_ids(list_part.get("was"))) if name}
        was.pop(list_id, None)
        data.update(list=list_id, was=list(was)[-_MAX_WAS:], facts={}, news=[])
        changes = _settle(data, before, state, offered, quiet=True)
        for envelope in sent_cards if isinstance(sent_cards, list) else ():
            _put_card(data, envelope)
        for device, day in dict(list_part.get("seen") or {}).items():
            _saw(data, inside, device, day)
        _write(_path(), data)
    return _tell(changes)


def start_again() -> Changes:
    """Leave the list and forget it. The cards stay, to name the devices to pair again."""
    with _locked() as data:
        left = rules.devices_in(_state(data)) - {data["me"]}
        _write(_path(), _alone(data, data["me"]))
    return _tell(Changes(left=left))


def proof_of(key: str) -> list[str]:
    """The numbers of the facts that show ``key`` is in: what it hands over when it joins."""
    return rules.proof(load().facts, key)


def envelopes(numbers: Iterable[str]) -> list[Envelope]:
    held = _read()["facts"]
    return [held[number] for number in numbers if number in held]


def list_part(key: str = "") -> dict[str, Any]:
    """The whole list as it is sent, and as ``adopt`` takes it; for a phone ``key``, with its ``join``."""
    data = _read()
    part = {"id": data["list"], "was": data["was"], "facts": list(data["facts"].values()), "good": data["good"],
            "cards": list(data["cards"].values()), "seen": data["seen"]}
    return {**part, "join": rules.proof(_state(data).facts, key)} if key else part


# ---- news and last use --------------------------------------------------------------


def news() -> list[dict[str, str]]:
    return _read()["news"]


def drop_news(of: Iterable[str]) -> None:
    """Forget the news about these facts: they were shown."""
    shown = set(of)
    with _locked() as data:
        kept = [item for item in data["news"] if item["of"] not in shown]
        if kept != data["news"]:
            _write(_path(), {**data, "news": kept})


def _today() -> int:
    return int(time.time()) // DAY


def _ids(value: object) -> list[str]:
    return [item for item in value if sealed.is_id(item)] if isinstance(value, list) else []


def _saw(data: dict[str, Any], inside: set[str], device: str, day: Any) -> bool:
    if device not in inside or not isinstance(day, int) or not data["seen"].get(device, 0) < day <= _today() + 1:
        return False
    data["seen"][device] = day
    return True


def saw(key: str, day: int | None = None) -> None:
    """A device of the list was here today, or on ``day`` as another computer says; the later day counts."""
    with _locked() as data:
        if _saw(data, rules.devices_in(_state(data)), key, _today() if day is None else day):
            _write(_path(), data)


# ---- cards --------------------------------------------------------------------------


def _bodies(held: dict[str, Envelope]) -> dict[str, dict[str, Any]]:
    opened = {name: sealed.body(sealed.CARD, envelope) for name, envelope in held.items()}
    return {name: body for name, body in opened.items() if body.get("v") == 1}


def cards() -> dict[str, dict[str, Any]]:
    """The newest card of every device, by key, this computer's included."""
    return _bodies(_read()["cards"])


def _put_card(data: dict[str, Any], envelope: Any, direct: bool = False) -> bool:
    try:
        _, body = sealed.open_(sealed.CARD, envelope)
    except ValueError as exc:
        _log.warning("a card was not accepted: %s", exc)
        return False
    name, held = body["key"], data["cards"]
    if name in held:
        old = sealed.body(sealed.CARD, held[name])
        # This computer's own from elsewhere counts from an equal ``rev``: ``own_card`` then writes the next one.
        if body == old or not direct and body["rev"] < old["rev"] + (name != data["me"]):
            return False
    elif len(held) >= _MAX_CARDS:
        return False
    held[name] = {"b": envelope["b"], "s": envelope["s"]}
    return True


def put_card(envelope: Any, *, direct: bool = False) -> bool:
    """Keep a device's card if it is newer than the one held; ``direct`` when it comes from the device itself.

    True when it was kept. If it was this computer's own, ``own_card`` has a new one to send."""
    with _locked() as data:
        kept = _put_card(data, envelope, direct)
        if kept:
            _write(_path(), data)
    return kept


def own_card(me: dict[str, str], ways: Iterable[Any]) -> Envelope:
    """This computer's card: ``me`` as it says who it is (``handshake.device_identity``) and its ``ways`` in.

    The same envelope as before while nothing on it changed."""
    with _locked() as data:
        body = {"v": 1, "key": data["me"], "rev": 1, "label": me["id"],
                **{name: me.get(name, "") for name in ("kind", "name", "system", "profile")}, "owner": "",
                "ways": [{"way": way.way, "url": way.url} for way in ways][:sealed.MAX_WAYS]}
        if held := data["cards"].get(data["me"]):
            old = sealed.body(sealed.CARD, held)
            if {**old, "rev": 1} == body:
                return held
            body["rev"] = old["rev"] + 1
        data["cards"][data["me"]] = envelope = sealed.seal(sealed.CARD, body)
        _write(_path(), data)
    return envelope


# ---- numbers used once --------------------------------------------------------------


def spend(nonce: str, until: float) -> bool:
    """Use up a number that is good for one join, until ``until`` (seconds since 1970).

    True the first time, in whichever Worker on this state folder it is asked; False for one already used or past
    its time. Used numbers are kept in ``<state>/web/used-nonces.json`` until their time is over. Asked once the
    join is accepted, so a stranger can fill nothing here."""
    from openprogram.state.files.private import _private_file_lock

    path, now = _path("used-nonces.json"), time.time()
    with _private_file_lock(path, root=path.parent):
        used = {name: end for name, end in (_content(path) or {}).items() if end > now}
        if nonce in used or until <= now:
            return False
        _write(path, {**used, nonce: until})
    return True


__all__ = ["Changes", "ListFull", "PairAgain", "adopt", "cards", "drop_news", "envelopes", "list_part", "load", "news",
           "on_change", "own_card", "proof_of", "put_card", "receive", "saw", "spend", "start_again", "try_join",
           "write"]
