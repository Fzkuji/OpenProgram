"""The list of devices as each computer keeps it: signed facts in a file that several Workers may change.

Each computer here is a state folder of its own, so its key is its own too.
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from openprogram.host.machines import here
from openprogram.host.my_devices import facts, key, rules, store

DAY = store.DAY


class Device:
    """A computer, or a phone whose key is only read here."""

    def __init__(self, place, name: str) -> None:
        self.place, self.folder = place, place.root / name
        with self:
            self.key = key.public()

    def __enter__(self) -> None:
        self.before, self.place.folder = getattr(self.place, "folder", None), self.folder

    def __exit__(self, *_exc) -> None:
        self.place.folder = self.before

    def do(self, function, *arguments, **named):
        with self:
            return function(*arguments, **named)

    @property
    def devices(self) -> set[str]:
        return self.do(lambda: rules.devices_in(store.load()))

    @property
    def facts(self) -> list[dict]:
        return self.do(store.list_part)["facts"]

    def add(self, other: "Device", kind: str = "computer", by: str = "") -> store.Changes:
        with self:
            return store.write(rules.make_add(store.load(), other.key, kind, by or self.key))

    def remove(self, other: "Device", lost: bool = False) -> store.Changes:
        with self:
            return store.write(rules.make_remove(store.load(), other.key, self.key, lost))

    def hear(self, other: "Device") -> store.Changes:
        return self.do(store.receive, other.facts)


@pytest.fixture
def device(tmp_path, monkeypatch):
    place = SimpleNamespace(root=tmp_path)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: place.folder)
    monkeypatch.setattr(here, "hardware_id", lambda: "a" * 32)
    monkeypatch.setattr(store, "_listeners", [])
    return lambda name: Device(place, name)


@pytest.fixture
def three(device):
    mac, omen, phone = device("mac"), device("omen"), device("phone")
    mac.add(omen)
    mac.add(phone, "phone")
    omen.do(store.adopt, mac.do(store.list_part), mac.key)
    return mac, omen, phone


def test_the_first_addition_starts_the_list(device) -> None:
    mac, omen = device("mac"), device("omen")
    assert mac.devices == {mac.key} and mac.do(store.list_part)["id"] == ""
    assert mac.remove(omen) == store.Changes() and mac.facts == []
    changes = mac.add(omen)
    assert changes == store.Changes(joined={omen.key})
    assert mac.devices == {mac.key, omen.key} and facts.is_id(mac.do(store.list_part)["id"])
    # The one that starts it stands in it too, or the next could not take it over.
    assert mac.do(lambda: rules.named(store.load())) == {mac.key, omen.key}
    held = mac.facts
    assert mac.add(omen) == store.Changes() and mac.facts == held    # Pairing again writes nothing.


def test_what_is_kept_is_what_was_signed(three) -> None:
    mac, omen, _ = three
    assert sorted(omen.facts, key=str) == sorted(mac.facts, key=str)
    path = mac.folder / "web" / "my-devices.json"
    if here.own_system() != "windows":
        assert path.stat().st_mode & 0o777 == 0o600
    private = json.loads((mac.folder / "web" / "device-key.json").read_text(encoding="utf-8"))["private"]
    assert private not in path.read_text(encoding="utf-8")


def test_a_removal_is_heard_everywhere_and_told_once(three) -> None:
    mac, omen, phone = three
    told = []
    store.on_change(told.append)
    assert mac.remove(phone).left == {phone.key}
    assert omen.hear(mac).left == {phone.key}
    assert omen.devices == {mac.key, omen.key}
    assert [changes.left for changes in told] == [{phone.key}, {phone.key}]
    assert omen.hear(mac) == store.Changes() and len(told) == 2    # Nothing new, nobody is told.


def test_a_listener_that_fails_stops_nothing(three) -> None:
    mac, _, phone = three
    store.on_change(lambda _changes: 1 / 0)
    assert mac.remove(phone).left == {phone.key}


def test_an_addition_elsewhere_is_news_until_it_was_shown(three, device) -> None:
    mac, omen, phone = three
    ipad = device("ipad")
    assert omen.add(ipad, "phone", by=phone.key).news == []
    (item,) = mac.hear(omen).news
    assert (item["t"], item["id"], item["on"], item["by"]) == ("added", ipad.key, omen.key, phone.key)
    assert mac.do(store.news) == [item]
    mac.do(store.drop_news, [item["of"]])
    assert mac.do(store.news) == [] and ipad.key in mac.devices


def test_an_addition_is_no_news_once_the_device_is_removed(three, device) -> None:
    mac, omen, phone = three
    ipad = device("iPad")
    omen.add(ipad, "phone", by=phone.key)
    mac.hear(omen)
    mac.remove(ipad)
    assert mac.do(store.news) == []


def test_facts_that_are_not_right_are_passed_over(three, device) -> None:
    mac, omen, phone = three
    stranger = device("stranger")
    stranger.add(phone, "phone")
    assert mac.hear(stranger) == store.Changes()    # Of another list.
    with stranger:
        forged = {**rules.make_add(store.load(), stranger.key, "computer", mac.key), "on": mac.key, "at": 1, "n": "0" * 16,
                  "list": mac.do(store.list_part)["id"]}
        signed_by_another = facts.seal("fact", forged)
        own = facts.seal("fact", {**forged, "on": stranger.key})
    changed = {**omen.facts[0], "b": omen.facts[0]["b"][:-2] + "AA"}
    assert mac.do(store.receive, [None, {}, changed, signed_by_another]) == store.Changes()
    mac.do(store.receive, [own])
    assert mac.devices == {mac.key, omen.key, phone.key}


def test_what_a_later_version_wrote_is_passed_on(three) -> None:
    mac, omen, _ = three
    with omen:
        later = facts.seal("fact", {"v": 1, "t": "team", "list": store.list_part()["id"], "on": omen.key})
    before = mac.devices
    mac.do(store.receive, [later])
    assert later in mac.facts and mac.devices == before


def test_a_removed_computer_is_told_and_loses_nothing(three) -> None:
    mac, omen, phone = three
    mac.remove(omen)
    changes = omen.hear(mac)
    assert changes == store.Changes()
    assert omen.do(store.load).removed_by == mac.key
    assert omen.devices == {mac.key, omen.key, phone.key}
    assert omen.do(store.start_again).left == {mac.key, phone.key}
    assert omen.devices == {omen.key} and omen.do(store.load).removed_by == "" and omen.facts == []


def test_a_question_is_asked_and_the_answer_settles_it_everywhere(three, device) -> None:
    mac, omen, phone = three
    ipad = device("ipad")
    omen.add(ipad, "phone", by=phone.key)
    mac.remove(phone)
    (asked,) = mac.hear(omen).asked
    with mac:
        store.write(rules.answer(store.load(), asked, True, mac.key))
        assert rules.questions(store.load()) == []
    omen.hear(mac)
    assert mac.devices == omen.devices == {mac.key, omen.key, ipad.key}


def test_what_a_lost_phone_adds_later_is_kept_out_and_told(three, device) -> None:
    mac, omen, phone = three
    ipad = device("ipad")
    omen.add(ipad, "phone", by=phone.key)
    mac.remove(phone, lost=True)
    changes = mac.hear(omen)
    assert changes.asked == [] and [item["t"] for item in changes.news] == ["kept_out"]
    assert omen.hear(mac).left == {phone.key, ipad.key}
    with mac:    # "It is mine"
        store.write(rules.answer(store.load(), changes.news[0]["of"], True, mac.key))
    omen.hear(mac)
    assert ipad.key in mac.devices and ipad.key in omen.devices


def test_a_removal_ends_what_is_known_when_it_is_written(three) -> None:
    mac, omen, phone = three
    with mac:
        body = rules.make_remove(store.load(), phone.key, mac.key)
    omen.remove(phone)
    omen.add(phone, "phone")
    mac.hear(omen)
    assert mac.do(store.write, body).left == {phone.key}


def test_a_device_of_somebody_else_is_never_added(three, device) -> None:
    mac, _, phone = three
    guest = device("guest")
    with guest:
        card = {**facts.body("card", store.own_card({"id": "1" * 32}, [])), "owner": "team:1"}
        envelope = facts.seal("card", card)
    assert mac.do(store.put_card, envelope, direct=True)
    with pytest.raises(ValueError):
        mac.add(guest)
    with pytest.raises(ValueError):
        mac.add(device("other"), by=guest.key)    # Asked for by a device that is not in.
    assert guest.key not in mac.devices


def test_join_with_the_short_proof_while_the_introducer_is_off(three, device) -> None:
    mac, omen, _ = three
    new = device("new")
    mac.add(new)
    new.do(store.adopt, mac.do(store.list_part), mac.key)
    with new:
        shown = store.envelopes(store.proof_of(new.key))
    assert mac.do(store.list_part, new.key)["join"] == new.do(store.proof_of, new.key)
    held = omen.facts
    assert omen.do(store.try_join, new.key, []) is None
    assert omen.do(store.try_join, device("stranger").key, shown) is None
    assert omen.facts == held    # Nothing is kept of a refused one.
    assert omen.do(store.try_join, new.key, shown).joined == {new.key}
    assert new.key in omen.devices
    assert omen.do(store.try_join, new.key, []) == store.Changes()    # In already.
    assert device("alone").do(store.try_join, new.key, shown) is None


def test_a_phone_nobody_has_seen_for_a_month_pairs_again(three, monkeypatch) -> None:
    mac, omen, phone = three
    now = time.time()
    at = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(store, "time", at)
    assert mac.do(store.try_join, phone.key, []) is not None
    now += (store.IDLE_DAYS + 1) * DAY
    with pytest.raises(store.PairAgain):
        mac.do(store.try_join, phone.key, [])
    assert mac.do(store.try_join, omen.key, []) is not None    # A computer does not expire.
    omen.do(store.saw, phone.key)
    seen = omen.do(store.list_part)["seen"][phone.key]
    mac.do(store.saw, phone.key, seen)    # Seen by one of the list is seen.
    mac.do(store.saw, phone.key, seen - 5)
    mac.do(store.saw, phone.key, seen + 500)
    assert mac.do(store.list_part)["seen"][phone.key] == seen
    assert mac.do(store.try_join, phone.key, []) is not None


def test_two_lists_become_one(three, device) -> None:
    mac, omen, phone = three
    mini, ipad = device("mini"), device("ipad")
    mini.add(ipad, "phone")
    old = mini.do(store.list_part)["id"]
    with pytest.raises(ValueError):
        mini.do(store.adopt, mac.do(store.list_part), mac.key)    # Mini is not in it.
    mac.add(mini)
    with pytest.raises(ValueError):
        mini.do(store.adopt, mac.do(store.list_part), ipad.key)    # Offered by one that is not in it.
    assert mini.do(store.list_part)["id"] == old
    changes = mini.do(store.adopt, mac.do(store.list_part), mac.key)
    assert changes.joined == {mac.key, omen.key, phone.key} and changes.left == {ipad.key}
    part = mini.do(store.list_part)
    assert part["id"] == mac.do(store.list_part)["id"] and part["was"] == [old]


def test_taking_over_the_same_list_keeps_ones_own_facts(three, device) -> None:
    mac, omen, phone = three
    ipad = device("ipad")
    omen.add(ipad, "phone")
    omen.do(store.adopt, mac.do(store.list_part), mac.key)
    assert omen.devices == {mac.key, omen.key, phone.key, ipad.key}
    assert omen.do(store.list_part)["was"] == []


def test_a_copied_folder_leaves_the_list(three, monkeypatch) -> None:
    mac, omen, phone = three
    with mac:
        store.own_card({"id": "1" * 32, "name": "Mac"}, [])
    with omen:
        store.put_card(mac.do(store.list_part)["cards"][0])
        store.own_card({"id": "2" * 32, "name": "Omen"}, [])
        monkeypatch.setattr(here, "hardware_id", lambda: "b" * 32)
        assert key.public() != omen.key
        assert rules.devices_in(store.load()) == {key.public()}
        assert store.list_part()["facts"] == []
        assert [card["name"] for card in store.cards().values()] == ["Mac"]


def _way(url: str) -> SimpleNamespace:
    return SimpleNamespace(way="wifi", url=url)


def test_the_newest_card_of_a_device_counts(three) -> None:
    mac, omen, _ = three
    me = {"id": "1" * 32, "kind": "computer", "name": "Mac", "system": "macos", "profile": "", "machine": "m"}
    first = mac.do(store.own_card, me, [_way("http://192.168.1.2:1")])
    assert mac.do(store.own_card, me, [_way("http://192.168.1.2:1")]) == first    # Nothing changed.
    second = mac.do(store.own_card, me, [_way("http://192.168.1.3:1")])
    assert omen.do(store.put_card, second) and not omen.do(store.put_card, first)
    card = omen.do(store.cards)[mac.key]
    assert card["rev"] == 2 and card["ways"] == [{"way": "wifi", "url": "http://192.168.1.3:1"}]
    assert "m" not in card.values()
    # From the device itself an earlier one counts: its folder was put back.
    assert omen.do(store.put_card, first, direct=True)
    assert not omen.do(store.put_card, first, direct=True)
    altered = {**second, "s": first["s"]}
    assert not omen.do(store.put_card, altered, direct=True)


def test_a_computer_put_back_writes_the_next_card(three) -> None:
    mac, omen, _ = three
    me = {"id": "1" * 32, "name": "Mac"}
    early = mac.do(store.own_card, me, [])
    path = mac.folder / "web" / "my-devices.json"
    backup = path.read_bytes()
    mac.do(store.own_card, me, [_way("https://a.example")])
    late = mac.do(store.own_card, me, [_way("https://b.example")])
    path.write_bytes(backup)
    assert mac.do(store.own_card, me, []) == early
    assert mac.do(store.put_card, late)
    assert facts.body("card", mac.do(store.own_card, me, []))["rev"] == 4


def test_a_file_that_is_cut_off_gives_the_one_before(three, device) -> None:
    mac, omen, phone = three
    mac.add(device("ipad"), "phone")
    path = mac.folder / "web" / "my-devices.json"
    path.write_bytes(path.read_bytes()[:100])
    assert mac.devices == {mac.key, omen.key, phone.key}


def test_a_full_list_says_so_and_still_removes(three, monkeypatch, device) -> None:
    mac, omen, phone = three
    monkeypatch.setattr(rules, "PER_WRITER", 5)
    mac.add(device("one"))
    with pytest.raises(store.ListFull):
        mac.add(device("two"))
    assert mac.remove(phone).left == {phone.key}


def test_a_number_is_good_once(device) -> None:
    mac = device("mac")
    until = time.time() + 60
    with mac:
        assert store.spend("nonce", until)
        assert not store.spend("nonce", until)
        assert store.spend("other", until)
        assert not store.spend("late", time.time() - 1)
