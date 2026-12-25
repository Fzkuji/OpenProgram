"""This computer's key, and what is signed with it: the same bytes and rules in Python and on the iPhone."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from openprogram.host.machines import here
from openprogram.host.my_devices import facts, key

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "my_devices" / "signatures.json"


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(here, "hardware_id", lambda: "a" * 32)
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    return tmp_path / "state" / "web"


def _fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_the_key_stays_the_same_and_is_the_owners_alone(state) -> None:
    mine = key.public()
    assert key.is_key(mine) and key.public() == mine and not key.changed()
    path = state / "device-key.json"
    assert json.loads(path.read_text(encoding="utf-8"))["machine"] == "a" * 32
    if here.own_system() != "windows":
        assert path.stat().st_mode & 0o777 == 0o600


def test_a_signature_serves_one_purpose_one_text_and_one_key() -> None:
    sig = key.sign("hello", "one", "two")
    mine = key.public()
    assert key.check(mine, sig, "hello", "one", "two")
    for other in (("join", "one", "two"), ("hello", "one"), ("hello", "two", "one"), ("hello", "one", "two", "")):
        assert not key.check(mine, sig, *other)
    assert not key.check(_fixture()["key"], sig, "hello", "one", "two")
    assert not key.check(mine, sig[:-4], "hello", "one", "two")
    assert not key.check("", sig, "hello", "one", "two")
    with pytest.raises(ValueError):
        key.sign("hello", "one\ntwo", "three")
    assert not key.check(mine, sig, "hello", "one\ntwo", "three")


def test_a_key_has_one_spelling() -> None:
    mine = key.public()
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    twin = mine[:-1] + letters[letters.index(mine[-1]) ^ 1]
    assert key.unb64(twin) == key.unb64(mine) and not key.is_key(twin)
    assert not key.check(twin, key.sign("hello", "x"), "hello", "x")


def test_the_same_secret_for_every_worker_on_the_folder() -> None:
    assert key.derived("hello") == key.derived("hello") != key.derived("other")
    assert len(key.derived("hello")) == 32


def test_a_hardware_id_that_is_not_read_is_no_difference(monkeypatch) -> None:
    mine = key.public()
    monkeypatch.setattr(here, "hardware_id", lambda: "")
    assert key.public() == mine and not key.changed()


def test_a_key_made_without_a_hardware_id_belongs_to_the_first_one_read(monkeypatch) -> None:
    monkeypatch.setattr(here, "hardware_id", lambda: "")
    mine = key.public()
    monkeypatch.setattr(here, "hardware_id", lambda: "b" * 32)
    assert key.public() == mine and not key.changed()
    monkeypatch.setattr(here, "hardware_id", lambda: "c" * 32)
    assert key.public() != mine and key.changed()


@pytest.mark.parametrize("same", [True, False])
def test_a_copied_folder_gets_its_own_key_and_asks_once(monkeypatch, state, same) -> None:
    first = key.public()
    monkeypatch.setattr(here, "hardware_id", lambda: "b" * 32)
    second = key.public()
    assert second != first and key.public() == second
    assert key.changed() and key.replaced() == ""
    assert (state / "device-key.old.json").exists()
    key.answer_changed(same)
    assert not key.changed() and key.public() == second
    assert key.replaced() == (first if same else "")


def test_a_folder_copied_to_another_profile_gets_its_own_key(monkeypatch) -> None:
    first = key.public()
    monkeypatch.setenv("OPENPROGRAM_PROFILE", "dev")
    assert key.public() != first and key.changed()


def test_an_envelope_opens_as_it_was_sealed() -> None:
    body = {"v": 1, "t": "add", "list": "1" * 32, "id": key.public(), "kind": "phone", "on": key.public(),
            "by": key.public(), "at": 5, "n": "2" * 16, "re": ["3" * 32], "later": "名"}
    envelope = facts.seal("fact", body)
    number, opened = facts.open_("fact", envelope)
    assert opened == body and number == facts.number("fact", envelope) and facts.is_id(number)
    with pytest.raises(ValueError):
        facts.open_("card", envelope)
    for changed in ({"list": "1"}, {"at": True}, {"at": -1}, {"re": ["x"]}, {"id": "me"}, {"by": None}, {"kind": 1},
                    {"kind": "\ud800"}, {"on": _fixture()["key"]}):
        with pytest.raises(ValueError):
            facts.open_("fact", {**facts.seal("fact", body), "b": key.b64(json.dumps({**body, **changed}).encode())})
        if "on" not in changed:
            text = json.dumps({**body, **changed})
            with pytest.raises(ValueError):
                facts.open_("fact", {"b": key.b64(text.encode()), "s": key.sign("fact", text)})


def test_a_key_given_up_only_says_so(state) -> None:
    old = key.public()
    key.renew()
    new = key.public()
    assert new != old and not key.changed() and not key.replaced()
    said = key.given_up()
    assert [one["key"] for one in said] == [old] and key.gave_up(old, said)
    # Nobody else can say it of a key, and nothing left here signs with the old one.
    assert not key.gave_up(new, [{**said[0], "key": new}]) and not key.gave_up(new, [{"key": new, "sig": key.sign("given-up", old)}])
    assert not any(key.gave_up(old, wrong) for wrong in (None, {}, [None], [{}], [{"key": old, "sig": 1}]))
    kept = "".join(path.read_text(encoding="utf-8") for path in state.glob("device-key*") if path.is_file())
    assert old != key._public_of(key.unb64(json.loads((state / "device-key.json").read_text())["private"]))
    assert not list(state.glob("device-key*.bak")) and kept.count('"private"') == 1
    for _ in range(9):
        key.renew()
    assert len(key.given_up()) == 5


def test_what_a_later_version_wrote_opens_too() -> None:
    for body in ({"v": 2, "list": "1" * 32, "on": key.public()},
                 {"v": 1, "t": "team", "list": "1" * 32, "on": key.public(), "at": "noon"},
                 {"v": 1, "t": ["add"], "list": "1" * 32, "on": key.public()}):
        assert facts.open_("fact", facts.seal("fact", body))[1] == body
    card = {"v": 2, "key": key.public(), "rev": 1, "ways": "all"}
    assert facts.open_("card", facts.seal("card", card))[1] == card


@pytest.mark.parametrize("envelope", [None, [], {}, {"b": 1, "s": ""}, {"b": "*", "s": ""}, {"b": "", "s": ""},
                                      {"b": "eyJ2IjoxfQ", "s": None}, {"b": key.b64(b"\xff"), "s": ""},
                                      {"b": key.b64(b"[" * 100_000), "s": ""}, {"b": "A" * 300_000, "s": ""},
                                      {"b": key.b64(b"1" * 9_000), "s": ""}, {"b": key.b64(b"[1]"), "s": ""}])
def test_a_malformed_envelope_is_refused(envelope) -> None:
    for type in ("fact", "card"):
        with pytest.raises(ValueError):
            facts.open_(type, envelope)


def test_the_signatures_shared_with_the_iphone() -> None:
    fixture = _fixture()
    for case in fixture["signatures"]:
        assert key.b64(key.signed_bytes(case["purpose"], *case["fields"])) == case["bytes"]
        assert key.check(case["key"], case["sig"], case["purpose"], *case["fields"]), case["purpose"]
    for case in fixture["refused"]:
        assert not key.check(case["key"], case["sig"], case["purpose"], *case["fields"]), case["why"]
    for case in fixture["envelopes"]:
        assert facts.open_(case["type"], case["envelope"]) == (case["number"], case["body"])
