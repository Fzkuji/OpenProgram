"""Which devices are in the list: the one rule every computer applies to the facts it has heard.

Facts are only ever added to one another. A computer judges a fact when it
hears it, by who is in at that moment:

* a fact made by devices that are in counts;
* one made by a removed device that the remover knew of counts too;
* one made by a removed device that the remover had not known of becomes a
  question to the person;
* one made by a device nobody has introduced yet waits until somebody does.

What counts goes on counting. A removal names the additions it ends, so it
touches the one device it names and nothing that was added later. A removal
of this computer itself erases nothing here: it is noted in ``removed_by``.
An answer is a new fact that names the questions it settles in ``re``. It
takes effect by what it adds or ends, exactly as any other, and ``re`` only
keeps the question from being asked again: were a fact passed over because
another names it, a removed device could name its own removal.

Pure: no file, clock or signature. ``store`` holds the state, and gives a
new fact its list, time and number.
"""
from __future__ import annotations

import heapq
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

Body = dict[str, Any]

KINDS = ("computer", "phone")
#: The most facts signed by one computer, and in one list. The last fifth is for removals.
PER_WRITER, IN_ALL = 200, 2000
#: The most facts a computer has signed while it still settles questions by itself (``unasked``).
_UNASKED_LIMIT = 100


@dataclass(frozen=True)
class State:
    """What one computer holds: ``facts`` by number, the numbers that count, and those that are questions."""

    me: str
    facts: Mapping[str, Body] = field(default_factory=dict)
    good: frozenset[str] = frozenset()
    ask: frozenset[str] = frozenset()
    removed_by: str = ""


def known(fact: Body) -> bool:
    """Whether this version understands the fact. Any other is kept and passed on without effect."""
    return fact.get("v") == 1 and (fact.get("t") == "remove" or fact.get("t") == "add" and fact.get("kind") in KINDS)


def _adds(fact: Body) -> bool:
    return known(fact) and fact["t"] == "add"


def _makers(fact: Body) -> set[str]:
    return {fact["on"], fact["by"]}


class _Counted:
    """The facts that count, by the device they name."""

    def __init__(self, state: State, facts: Mapping[str, Body] | None = None) -> None:
        self.me, self.facts = state.me, state.facts if facts is None else facts
        self.live: dict[str, set[str]] = defaultdict(set)
        self.ended: dict[str, set[str]] = defaultdict(set)
        #: Of every device with a removal: the facts it had made that the removers knew.
        self.knew: dict[str, set[str]] = {}
        for number in state.good:
            self.count(number)

    def count(self, number: str) -> None:
        fact = self.facts[number]
        device = fact["id"]
        if fact["t"] == "add":
            self.live[device] |= {number} - self.ended[device]
        else:
            self.ended[device].update(fact["ends"])
            self.live[device] -= self.ended[device]
            self.knew.setdefault(device, set()).update(fact["knew"])

    def has(self, device: str) -> bool:
        return device == self.me or bool(self.live.get(device))

    def devices(self) -> set[str]:
        return {self.me, *(device for device, adds in self.live.items() if adds)}

    def judge(self, number: str) -> str:
        verdict = "good"
        for maker in _makers(self.facts[number]):
            if self.has(maker) or number in self.knew.get(maker, ()):
                continue
            if maker in self.knew:
                return "ask"
            verdict = "later"
        return verdict


def _settled(facts: Mapping[str, Body], good: Iterable[str]) -> set[str]:
    """The facts that one that counts names: none of them is a question any more."""
    return {number for name in good for number in (*facts[name]["re"], *facts[name].get("ends", ()))}


def _fit(state: State, new: Mapping[str, Body]) -> dict[str, Body]:
    """The facts with the new ones for which there is room; those without effect make room for others."""
    facts = dict(state.facts)
    written = Counter(fact["on"] for fact in facts.values())
    used = state.good | state.ask | _settled(state.facts, state.good)
    idle = [number for number in facts if number not in used]
    for number, fact in sorted(new.items(), key=lambda item: (item[1].get("t") != "remove", item[0])):
        share = 1.0 if fact.get("t") == "remove" else 0.8
        if number in facts or written[fact["on"]] >= PER_WRITER * share:
            continue
        if len(facts) >= IN_ALL * share:
            if not idle:
                continue
            written[facts.pop(idle.pop())["on"]] -= 1
        facts[number] = fact
        written[fact["on"]] += 1
    return facts


def devices_in(state: State) -> set[str]:
    """Every device in the list, this computer always included."""
    return _Counted(state).devices()


def named(state: State) -> set[str]:
    """The devices that the facts put in the list: this computer too only when somebody added it."""
    return {device for device, adds in _Counted(state).live.items() if adds}


def take(state: State, facts: Mapping[str, Body]) -> State:
    """The state after hearing ``facts``: removals are judged first, then additions, each by number."""
    held = _fit(state, facts)
    counted = _Counted(state, held)
    good, ask, removed_by = set(state.good), set(state.ask), state.removed_by
    # What the removals of this computer end that are not carried out here.
    ended_me = {number for name in ask if held[name]["id"] == state.me for number in held[name].get("ends", ())}
    waiting: dict[str, set[str]] = defaultdict(set)
    due = [(_adds(fact), number) for number, fact in held.items()
           if known(fact) and number not in good and number not in ask]
    heapq.heapify(due)
    while due:
        _, number = heapq.heappop(due)
        if number in good or number in ask:
            continue
        fact, verdict = held[number], counted.judge(number)
        if verdict == "later":
            for maker in _makers(fact):
                waiting[maker].add(number)
            continue
        if verdict == "good" and fact["t"] == "remove" and fact["id"] == state.me != fact["on"]:
            removed_by, verdict = fact["on"], "ask"
            ended_me.update(fact["ends"])
        if verdict == "ask":
            ask.add(number)
            continue
        good.add(number)
        counted.count(number)
        for again in waiting.pop(fact["id"], ()):
            heapq.heappush(due, (_adds(held[again]), again))
    if counted.live[state.me] - ended_me:
        removed_by = ""    # An addition that the removal does not name: the others have this computer in.
    return State(state.me, held, frozenset(good), frozenset(ask - _settled(held, good)), removed_by)


def adopt(me: str, facts: Mapping[str, Body], good: Iterable[str]) -> State:
    """The state of a computer that takes over another's list with what counts there."""
    counts = frozenset(number for number in good if number in facts and known(facts[number]))
    return take(State(me, dict(facts), counts), {})


# ---- new facts -------------------------------------------------------------------


def _fact(state: State, type: str, id: str, by: str, re: Iterable[str]) -> Body:
    return {"v": 1, "t": type, "id": id, "on": state.me, "by": by, "re": sorted(set(re))}


def make_add(state: State, id: str, kind: str, by: str, re: Iterable[str] = ()) -> Body:
    """The fact that ``id`` is in, asked for by the device ``by``. ``store.write`` completes and signs it."""
    return {**_fact(state, "add", id, by, re), "kind": kind}


def make_remove(state: State, id: str, by: str, lost: bool = False, re: Iterable[str] = ()) -> Body:
    """The fact that ``id`` is out: it ends every addition of that device known here."""
    return {**_fact(state, "remove", id, by, re),
            "ends": sorted(number for number, fact in state.facts.items() if _adds(fact) and fact["id"] == id),
            "knew": sorted(number for number in state.good if id in _makers(state.facts[number])), "lost": lost}


# ---- questions -------------------------------------------------------------------


def questions(state: State) -> list[str]:
    """The numbers to ask the person about: "a removed device had added (or removed) this one; is that right?"

    One that would change nothing here, as the device is in (or out) already, stays in ``ask`` unasked."""
    inside = devices_in(state)
    return sorted(number for number in state.ask if (fact := state.facts[number])["id"] != state.me
                  and (fact["t"] == "add") != (fact["id"] in inside))


def answer(state: State, number: str, yes: bool, by: str) -> Body:
    """The fact that answers a question. It settles every question about the same device."""
    fact = state.facts[number]
    same = [other for other in state.ask if state.facts[other]["id"] == fact["id"]] + [number]
    if (fact["t"] == "add") != yes:
        return make_remove(state, fact["id"], by, re=same)
    kind = next((other["kind"] for other in state.facts.values() if _adds(other) and other["id"] == fact["id"]),
                "computer")
    return make_add(state, fact["id"], kind, by, re=same)


def unasked(state: State) -> Body | None:
    """The next removal this computer writes without a question, or None.

    It keeps out a device that was added by one removed as lost, or by one the person has said is not theirs.
    It never ends an addition by anybody else and vouches for nothing that device had made. A removal by such a
    device is still a question: elsewhere it may have been believed, and only an answer makes the lists equal."""
    counted = _Counted(state)
    distrusted = set()
    for number in state.good:
        fact = state.facts[number]
        if fact["t"] == "remove" and not counted.has(fact["id"]) and (fact["lost"] or any(
                _adds(state.facts[other]) and state.facts[other]["id"] == fact["id"]
                for other in fact["re"] if other in state.facts)):
            distrusted.add(fact["id"])
    if not distrusted or sum(fact["on"] == state.me for fact in state.facts.values()) >= _UNASKED_LIMIT:
        return None
    for number in questions(state):
        fact = state.facts[number]
        if fact["t"] == "add" and _makers(fact) & distrusted:
            found = make_remove(state, fact["id"], state.me, re=[number])
            return {**found, "ends": [other for other in found["ends"] if other in state.ask], "knew": []}
    return None


def brought_by(state: State, id: str) -> list[str]:
    """The devices in the list that ``id`` had added."""
    counted = _Counted(state)
    return sorted(device for device, adds in counted.live.items() if device not in (id, state.me)
                  and any(id in _makers(state.facts[number]) for number in adds))


def proof(facts: Mapping[str, Body], id: str) -> list[str]:
    """The facts that show whether ``id`` is in: all that name it, then all that name a device that made one."""
    naming: dict[str, set[str]] = defaultdict(set)
    for number, fact in facts.items():
        if known(fact):
            naming[fact["id"]].add(number)
    found: set[str] = set()
    names, todo = {id}, [id]
    while todo:
        for number in naming[todo.pop()] - found:
            found.add(number)
            new = _makers(facts[number]) - names
            names |= new
            todo.extend(new)
    return sorted(found)


__all__ = ["IN_ALL", "KINDS", "PER_WRITER", "State", "adopt", "answer", "brought_by", "devices_in", "known",
           "make_add", "make_remove", "named", "proof", "questions", "take", "unasked"]
