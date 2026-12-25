"""Which devices are in the list: computers that hear the same facts, in any order, hold the same list.

Random histories run with fixed seeds. Three computers write facts and hear one another's; a removed one also
signs whatever it likes. What is judged is the list each one ends with.
"""
from __future__ import annotations

import itertools
import random

from openprogram.host.my_devices import rules

NAMES = ("phone", "ipad", "watch")


class Computer:
    """One computer's state, with the facts it writes itself."""

    def __init__(self, me: str, numbers, state: rules.State | None = None) -> None:
        self.me, self.numbers = me, numbers
        self.state = state or rules.State(me)

    def take(self, facts) -> None:
        self.state = rules.take(self.state, facts)
        while (body := rules.unasked(self.state)) is not None:
            self.state = rules.take(self.state, {next(self.numbers): body})

    def write(self, body: dict) -> str:
        number = next(self.numbers)
        self.take({number: body})
        return number

    def add(self, device: str, by: str = "", kind: str = "phone") -> str:
        return self.write(rules.make_add(self.state, device, kind, by or self.me))

    def remove(self, device: str, by: str = "", lost: bool = False, **forged) -> str:
        return self.write({**rules.make_remove(self.state, device, by or self.me, lost), **forged})

    def answer(self, yes) -> None:
        while asked := rules.questions(self.state):
            self.write(rules.answer(self.state, asked[0], yes(), self.me))

    @property
    def devices(self) -> set[str]:
        return rules.devices_in(self.state)

    @property
    def asked(self) -> list[tuple[str, str]]:
        facts = self.state.facts
        return [(facts[n]["t"], facts[n]["id"]) for n in rules.questions(self.state)]


def world() -> tuple[Computer, Computer, Computer]:
    numbers = (f"{n:06d}" for n in itertools.count())
    mac = Computer("mac", numbers)
    for device in ("mac", "omen", "phone", "mini"):
        mac.add(device, kind="phone" if device == "phone" else "computer")
    return mac, *(Computer(me, numbers, rules.adopt(me, mac.state.facts, mac.state.good)) for me in ("omen", "mini"))


def meet(*computers: Computer, times: int = 3) -> None:
    """Each hears the others, from devices that are in only."""
    for _ in range(times):
        for hearer, teller in itertools.permutations(computers, 2):
            if teller.me in hearer.devices:
                hearer.take(teller.state.facts)


def change(rnd: random.Random, computer: Computer, lost: float = 0.0) -> None:
    """One random change by hand, which takes effect at once where it is made."""
    device = rnd.choice(NAMES)
    by = rnd.choice([computer.me, *(name for name in NAMES if name in computer.devices and name != device)])
    if device in computer.devices:
        computer.remove(device, by, lost=rnd.random() < lost)
        assert device not in computer.devices
    else:
        computer.add(device, by)
        assert device in computer.devices


def honest(seed: int, lost: float) -> int:
    """Random histories; returns in how many somebody was asked."""
    rnd, asked = random.Random(seed), 0
    for _ in range(400):
        computers = world()
        for _ in range(8):
            change(rnd, rnd.choice(computers), lost)
            if rnd.random() < 0.5:
                meet(*rnd.sample(computers, 2), times=1)
        meet(*computers)
        asked += any(computer.asked for computer in computers)
        for _ in range(6):
            for computer in computers:
                computer.answer(lambda: rnd.random() < 0.5)
            meet(*computers)
        assert len({frozenset(computer.devices) for computer in computers}) == 1
        assert not any(computer.asked for computer in computers)
        assert {"mac", "omen", "mini"} <= computers[0].devices
    return asked


def test_honest_histories_end_equal_once_the_questions_are_answered() -> None:
    assert honest(3, lost=0.0)


def test_removals_as_lost_end_equal_too() -> None:
    assert honest(4, lost=0.5)


def test_a_computer_that_heard_of_a_removal_changes_by_nothing_the_removed_one_signs() -> None:
    rnd = random.Random(9)
    signers = ("omen", "evil", "evil2")
    everybody = ("mac", "mini", "phone", "ipad", *signers)
    for _ in range(400):
        mac, omen, mini = world()
        mac.add("ipad")
        meet(mac, omen, mini)
        removal = mac.remove("omen", lost=rnd.random() < 0.3)
        if heard := rnd.random() < 0.5:
            mini.take(mac.state.facts)
        before = mac.devices
        # Omen has heard too, so it can name its own removal.
        facts = {**omen.state.facts, removal: mac.state.facts[removal]}
        for _ in range(rnd.randint(1, 8)):
            known, on, device = list(facts), rnd.choice(signers), rnd.choice(everybody)

            def some() -> list[str]:
                return rnd.sample(known, rnd.randint(0, min(4, len(known))))
            about = [n for n in known if facts[n]["id"] == device]
            facts[next(mac.numbers)] = {
                "v": 1, "t": rnd.choice(("add", "remove")), "id": device, "on": on, "kind": "computer",
                "by": rnd.choice([on, *everybody]), "re": some(), "ends": some() + about, "knew": some(),
                "lost": rnd.random() < 0.5}
        lies = {number: fact for number, fact in facts.items() if number != removal}
        if heard or rnd.random() < 0.5:
            mini.take(lies)    # Not having heard, it may believe Omen.
        mac.take(lies)
        assert mac.devices == before
        assert not heard or mini.devices == before
        mac.take(mini.state.facts)    # Whoever passes a fact on, its signer is judged.
        assert mac.devices == before


def test_no_device_is_out_unless_a_removal_names_it() -> None:
    mac, omen, mini = world()
    everything = list(mac.state.facts)
    omen.remove("phone", ends=everything)
    mac.take(omen.state.facts)
    assert mac.devices == {"mac", "omen", "mini"}
    assert not mac.state.removed_by and not mac.asked


def test_a_removed_computer_cannot_settle_its_own_removal() -> None:
    mac, omen, mini = world()
    removal = mac.remove("omen")
    omen.write({**rules.make_add(omen.state, "evil", "computer", "omen"), "re": [removal]})
    mini.take(omen.state.facts)
    assert "evil" in mini.devices
    mini.take(mac.state.facts)
    assert "omen" not in mini.devices


def test_a_removed_omen_strikes_later() -> None:
    mac, omen, mini = world()
    mac.remove("omen")
    mac.add("ipad")
    meet(mac, mini)
    for device in ("mac", "mini", "phone"):
        omen.remove(device, knew=[])
    for computer in (mac, mini):
        computer.take(omen.state.facts)
        assert computer.devices == {"mac", "mini", "phone", "ipad"}
        assert not computer.state.removed_by
    assert ("remove", "phone") in mac.asked


def test_two_removals_by_people_keep_what_the_removed_one_had_added() -> None:
    mac, omen, mini = world()
    omen.add("ipad", "phone")
    mac.take(omen.state.facts)
    mac.remove("phone")
    mini.remove("phone")
    meet(mac, omen, mini)
    assert mac.devices == omen.devices == mini.devices == {"mac", "omen", "mini", "ipad"}


def test_the_first_computer_can_be_sold() -> None:
    mac, omen, mini = world()
    omen.remove("mac")
    mini.take(omen.state.facts)
    mac.take(omen.state.facts)
    mini.add("ipad")
    meet(omen, mini)
    assert omen.devices == mini.devices == {"omen", "mini", "phone", "ipad"}
    # It is told, and nothing is erased there.
    assert mac.state.removed_by == "omen"
    assert mac.devices == {"mac", "omen", "mini", "phone"} and not mac.asked


def test_the_only_computer_dies_and_the_phone_brings_the_next() -> None:
    mac, omen, mini = world()
    # The phone carries what the Mac signed; the new computer was named by a computer of the list.
    mac.add("new", "phone", "computer")
    new = Computer("new", mac.numbers, rules.adopt("new", mac.state.facts, mac.state.good))
    assert new.devices == mac.devices and "new" in rules.named(new.state)


def test_removed_on_one_and_paired_again_on_another_is_in() -> None:
    mac, omen, mini = world()
    mac.remove("phone")
    omen.remove("phone")
    omen.add("phone")
    meet(mac, omen, mini)
    assert all("phone" in computer.devices for computer in (mac, omen, mini))


def test_a_removed_computer_that_is_added_again_is_no_longer_removed() -> None:
    mac, omen, mini = world()
    omen.remove("mac")
    mac.take(omen.state.facts)
    assert mac.state.removed_by == "omen"
    omen.add("mac", kind="computer")
    mac.take(omen.state.facts)
    assert mac.state.removed_by == ""


def test_a_stolen_phone_that_added_a_device_is_asked_about() -> None:
    mac, omen, mini = world()
    mac.remove("phone")
    omen.add("evil", "phone", "computer")
    mac.take(omen.state.facts)
    assert mac.asked == [("add", "evil")] and "evil" not in mac.devices
    mac.answer(lambda: False)
    meet(mac, omen, mini)
    assert all(computer.devices == {"mac", "omen", "mini"} for computer in (mac, omen, mini))


def test_what_a_lost_phone_added_is_kept_out_unasked_and_can_be_taken_back() -> None:
    mac, omen, mini = world()
    mac.remove("phone", lost=True)
    omen.add("ipad", "phone")
    meet(mac, omen, mini)
    for computer in (mac, omen, mini):
        assert computer.devices == {"mac", "omen", "mini"} and not computer.asked
    late = next(n for n, fact in mac.state.facts.items() if fact["t"] == "add" and fact["id"] == "ipad")
    mac.write(rules.answer(mac.state, late, True, "mac"))    # "It is mine"
    meet(mac, omen, mini)
    assert all("ipad" in computer.devices for computer in (mac, omen, mini))


def test_a_device_that_is_not_mine_brings_nothing_more() -> None:
    mac, omen, mini = world()
    mac.remove("phone")
    omen.add("evil", "phone", "computer")
    evil = Computer("evil", mac.numbers, rules.adopt("evil", omen.state.facts, omen.state.good))
    evil.add("evil2", kind="computer")
    evil.add("evil3", "evil2")
    omen.take(evil.state.facts)
    mac.take(omen.state.facts)
    mac.write(rules.answer(mac.state, next(iter(rules.questions(mac.state))), False, "mac"))
    assert not mac.asked and mac.devices == {"mac", "omen", "mini"}
    meet(mac, omen, mini)
    assert omen.devices == mini.devices == mac.devices


def test_an_addition_by_anybody_else_is_not_ended_with_that_of_a_lost_phone() -> None:
    mac, omen, mini = world()
    mac.remove("phone", lost=True)
    omen.add("ipad", "phone")
    mac.take(omen.state.facts)
    mini.add("ipad")
    meet(mac, omen, mini)
    assert all("ipad" in computer.devices for computer in (mac, omen, mini))


def test_contradicting_answers_leave_every_list_equal() -> None:
    mac, omen, mini = world()
    omen.add("ipad", "phone")
    mac.remove("phone")
    mini.remove("phone")
    for computer in (mac, mini):
        computer.take(omen.state.facts)
        assert computer.asked == [("add", "ipad")]
    mac.answer(lambda: True)
    mini.answer(lambda: False)
    meet(mac, omen, mini)
    assert mac.devices == omen.devices == mini.devices
    assert not any(computer.asked for computer in (mac, omen, mini))


def test_the_devices_a_removed_one_had_added_are_shown() -> None:
    mac, omen, mini = world()
    omen.add("ipad", "phone")
    omen.add("watch")
    assert rules.brought_by(omen.state, "phone") == ["ipad"]
    omen.remove("phone")
    assert rules.brought_by(omen.state, "phone") == ["ipad"]


def test_facts_of_a_later_version_have_no_effect_and_stay() -> None:
    mac, omen, mini = world()
    strange = {"900001": {"v": 2, "t": "add", "on": "omen", "list": ""},
               "900002": {"v": 1, "t": "team", "on": "omen", "list": ""},
               "900003": {**rules.make_add(omen.state, "tv", "screen", "omen")}}
    mac.take(strange)
    assert strange.keys() <= mac.state.facts.keys()
    assert mac.devices == {"mac", "omen", "mini", "phone"} and not mac.asked


def test_the_short_proof_lets_in_exactly_whom_the_whole_list_would() -> None:
    rnd = random.Random(5)
    short = whole = 0
    for _ in range(400):
        computers = world()
        for _ in range(8):
            change(rnd, rnd.choice(computers))
            if rnd.random() < 0.4:
                meet(*rnd.sample(computers, 2), times=1)
        teller, hearer = rnd.sample(computers, 2)
        teller.add("new", rnd.choice([teller.me, *(name for name in NAMES if name in teller.devices)]))
        facts = teller.state.facts
        proof = {number: facts[number] for number in rules.proof(facts, "new")}
        assert ("new" in rules.devices_in(rules.take(hearer.state, facts))) == (
            "new" in rules.devices_in(rules.take(hearer.state, proof)))
        short, whole = short + len(proof), whole + len(facts)
    assert short < whole


def test_a_full_list_still_takes_a_removal() -> None:
    mac, omen, mini = world()
    many = {f"a{n:05d}": rules.make_add(mac.state, f"device{n}", "phone", "mac") for n in range(rules.PER_WRITER)}
    mac.take(many)
    assert sum(fact["on"] == "mac" for fact in mac.state.facts.values()) == rules.PER_WRITER * 4 // 5
    before = mac.devices
    mac.add("one-more")
    assert mac.devices == before
    mac.remove("phone")
    assert mac.devices == before - {"phone"}


def test_facts_without_effect_make_room_for_the_others() -> None:
    mac, omen, mini = world()
    strangers = {f"s{n:05d}": {**rules.make_add(mac.state, "x", "phone", f"stranger{n // 100}"),
                               "on": f"stranger{n // 100}"} for n in range(rules.IN_ALL)}
    mac.take(strangers)
    assert len(mac.state.facts) == rules.IN_ALL * 4 // 5
    mac.add("ipad")
    mac.remove("phone")
    assert mac.devices == {"mac", "omen", "mini", "ipad"}
