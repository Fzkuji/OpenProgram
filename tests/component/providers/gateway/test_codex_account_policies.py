"""The Codex row's policies for its ChatGPT accounts (routing, Keep Signed
In, usage caps, credits, weights, access token only, the idle look) and a
ChatGPT sign-in made in OpenProgram handed to Codex, after yetone/magpie's
``routes/drain_test.go``, ``pace_drain_test.go``, ``routes_test.go``,
``account_caps_test.go``, ``codex_credits_first_test.go``,
``codex_access_only_test.go``, ``keep_login_as_test.go``,
``codex_idle_look_test.go`` and ``signin_test.go`` (MIT).

OpenAI is faked as in ``test_codex_beside_chatgpt.py``: nothing leaves for
any host but ``chatgpt.com`` and ``auth.openai.com``."""
from __future__ import annotations

import json
import os
import time

import pytest

from openprogram.models.gateway.codex import (
    accounts as codex_accounts,
    logins as codex_logins,
    policy as codex_policy,
    store as codex_store,
)
from openprogram.models.gateway.agents import codex as codex_agent
from openprogram.models.gateway.codex.accounts import Window
from openprogram.models.gateway.kept_picks import keep

from .test_codex_beside_chatgpt import (  # noqa: F401 - fixtures
    MAIN, WORK, _auth, _jwt, _remembered, _signed_in, _spent, backend, beside_client, homes, provider,
)
from .test_codex_beside_chatgpt import _base, _turn

FAR = 4102444800.0
WEEK = 604800.0


def _policy(**picks: str) -> None:
    keep("codex", picks)


def _told(key: str, used: float, span: float = 18000.0, resets: float = FAR) -> None:
    codex_accounts.note_limits(key, [Window(used, span, resets)])


@pytest.fixture
def two(homes, backend):
    """Codex on the main account, the work one in turn."""
    _remembered(homes)
    codex_logins.set_turn([WORK])
    return homes


# Routing (routes_test.go, drain_test.go, pace_drain_test.go)

def test_quota_first_sends_turns_to_the_account_renewing_soonest(two) -> None:
    now = time.time()
    _told(MAIN, 20, WEEK, now + 6 * 86400)
    _told(WORK, 20, WEEK, now + 86400)
    assert codex_accounts.turn_order() == [WORK, MAIN]
    _policy(routing="order")
    assert codex_accounts.turn_order() == [MAIN, WORK]


def test_an_account_not_known_answers_first_once(two) -> None:
    _told(MAIN, 20)
    assert codex_accounts.turn_order() == [WORK, MAIN]
    assert codex_accounts.turn_order() == [MAIN, WORK]


def test_until_used_up_stays_on_the_next_after_the_first_renews(two) -> None:
    _policy(routing="drain")
    _told(MAIN, 100)
    _told(WORK, 10)
    assert codex_accounts.turn_order()[0] == WORK
    _told(MAIN, 5)
    assert codex_accounts.turn_order()[0] == WORK
    # refused for its quota: on from it at the next turn
    codex_accounts.note_out(WORK)
    assert codex_accounts.turn_order() == [MAIN, WORK]


def test_before_expiry_one_by_one_picks_by_pace_and_stays(two) -> None:
    now = time.time()
    _policy(routing="pace-drain")
    _told(MAIN, 10, WEEK, now + 100 * 3600)
    _told(WORK, 50, WEEK, now + 2 * 3600)
    assert codex_accounts.turn_order()[0] == WORK
    _told(WORK, 60, WEEK, now + 2 * 3600)
    _told(MAIN, 0, WEEK, now + 3600)
    assert codex_accounts.turn_order()[0] == WORK
    _told(WORK, 100, WEEK, now + 2 * 3600)
    assert codex_accounts.turn_order()[0] == MAIN


def test_use_before_expiry_goes_by_what_is_lost_per_hour(two) -> None:
    now = time.time()
    _told(MAIN, 95, WEEK, now + 3600)
    _told(WORK, 0, WEEK, now + 10 * 3600)
    assert codex_accounts.turn_order()[0] == MAIN
    _policy(routing="pace")
    assert codex_accounts.turn_order()[0] == WORK


def test_least_used_first(two) -> None:
    _policy(routing="usage")
    _told(MAIN, 50)
    _told(WORK, 10)
    assert codex_accounts.turn_order() == [WORK, MAIN]


def test_in_turn_moves_on_each_message_not_each_tool_call(two) -> None:
    _policy(routing="rotate")
    _told(MAIN, 10)
    _told(WORK, 10)
    first = codex_accounts.turn_order(new_turn=True)[0]
    assert codex_accounts.turn_order(new_turn=False)[0] == first
    assert codex_accounts.turn_order(new_turn=True)[0] != first


def test_by_weight_spreads_turns_by_each_accounts_weight(two) -> None:
    _policy(routing="weight", weights=f"{WORK}=3")
    _told(MAIN, 10)
    _told(WORK, 10)
    firsts = [codex_accounts.turn_order()[0] for _ in range(8)]
    assert firsts.count(WORK) == 6 and firsts.count(MAIN) == 2


def test_free_first_sends_the_auto_review_to_a_paid_plan(two) -> None:
    saved = codex_logins._read()
    for s in saved:
        if s.key == MAIN:
            s.auth = json.loads(_auth("tok-main", "user-1", "acct-1", "me@example.com", plan="free"))
    codex_logins._write(saved)
    codex_store.forget()
    (two / ".codex" / "auth.json").write_text(_auth("tok-main", "user-1", "acct-1", "me@example.com", plan="free"))
    _policy(routing="free")
    _told(MAIN, 10)
    _told(WORK, 10)
    assert codex_accounts.turn_order(model="codex-auto-review") == [WORK, MAIN]
    assert codex_accounts.turn_order(model="gpt-5.5") == [MAIN, WORK]


def test_speed_first_goes_by_time_to_first_token(two) -> None:
    _policy(routing="fast")
    _told(MAIN, 10)
    _told(WORK, 10)
    codex_accounts.note_speed(MAIN, "gpt-5.5", 900)
    codex_accounts.note_speed(WORK, "gpt-5.5", 150)
    assert codex_accounts.turn_order(model="gpt-5.5") == [WORK, MAIN]


def test_in_order_moves_the_sign_in_only_once_used_up(two, backend) -> None:
    backend.usage["tok-main"] = {"rate_limit": {"allowed": True, "primary_window": {
        "used_percent": 99, "limit_window_seconds": 18000, "reset_at": FAR}}}
    _policy(routing="order")
    assert codex_accounts.next_login() is None
    _policy(routing="")
    assert codex_accounts.switch_when_spent() == WORK


def test_until_used_up_never_signs_codex_back_in_to_the_first(two, backend) -> None:
    _policy(routing="drain")
    _spent(backend, "tok-main")
    assert codex_accounts.switch_when_spent() == WORK
    backend.usage["tok-main"] = {"rate_limit": {"allowed": True}}
    codex_accounts.forget_readings()
    assert codex_accounts.next_login() is None


# Usage caps (account_caps_test.go)

def test_an_account_at_its_cap_is_spent_for_turns_and_the_sign_in(two, backend) -> None:
    _policy(caps=f"{MAIN}=70")
    backend.usage["tok-main"] = {"rate_limit": {"allowed": True, "primary_window": {
        "used_percent": 75, "limit_window_seconds": 18000, "reset_at": FAR}}}
    assert codex_accounts.switch_when_spent() == WORK
    # back in turn in Codex's place, and left out of turns till the window renews
    assert codex_logins.turn() == [MAIN]
    assert codex_accounts.turn_order() == [WORK]
    q = codex_accounts.known(MAIN)
    assert codex_accounts.room_left(q, 98, line=70) == -5 and codex_accounts.cap_near(MAIN, q)


def test_every_account_at_its_cap_is_answered_with_why(beside_client, two) -> None:
    _policy(caps=f"{MAIN}=50\n{WORK}=50")
    _told(MAIN, 60)
    _told(WORK, 60)
    reply = beside_client.post(_base() + "/responses", json=_turn("gpt-5.5"))
    assert reply.status_code == 429 and "usage cap" in reply.text


# Credits (codex_credits_first_test.go)

def _on_credits(backend, token: str) -> None:
    backend.usage[token] = {"rate_limit": {"allowed": True, "primary_window": {
        "used_percent": 100, "limit_window_seconds": 18000, "reset_at": FAR}},
        "credits": {"has_credits": True, "unlimited": False, "balance": "12"}}


def test_credits_first_keeps_codex_on_its_account(two, backend) -> None:
    _on_credits(backend, "tok-main")
    _policy(credits=f"{MAIN}=first")
    assert codex_accounts.next_login() is None
    _policy(credits="")
    codex_accounts.forget_readings()
    assert codex_accounts.switch_when_spent() == WORK


def test_credits_off_holds_an_account_at_a_used_up_window(two) -> None:
    _told(MAIN, 100)
    codex_accounts.note_credits(MAIN, True)
    _told(WORK, 10)
    assert MAIN in codex_accounts.turn_order()
    _policy(credits=f"{MAIN}=off")
    assert codex_accounts.turn_order() == [WORK]


def test_credits_last_spends_them_after_every_other_account(two) -> None:
    _told(MAIN, 100)
    codex_accounts.note_credits(MAIN, True)
    _told(WORK, 99)
    assert codex_accounts.turn_order() == [MAIN, WORK]
    _policy(credits=f"{MAIN}=last")
    assert codex_accounts.turn_order() == [WORK, MAIN]


# Keep Signed In (keep_login_as_test.go, codex_switch_test.go)

def test_kept_on_the_account_it_is_on_codex_stays_whatever_it_has_left(two, backend) -> None:
    _policy(keep="on")
    _spent(backend, "tok-main")
    assert codex_accounts.switch_when_spent() is None
    assert codex_policy.returns_to_first()


def test_kept_on_an_account_codex_is_signed_in_to_it_and_back(two, backend) -> None:
    from openprogram.models.gateway.agents import engine
    engine.set_kept("codex", {"keep": WORK})
    assert codex_logins.live().key == WORK
    codex_accounts.switch(MAIN)
    assert codex_accounts.switch_when_spent() == WORK
    # a pick of the user's own while kept on another keeps it on the one picked
    engine.set_kept("codex", {"account": MAIN})
    assert codex_logins.live().key == MAIN and codex_policy.kept_as() == MAIN


def test_only_switch_keeps_turns_on_the_account_codex_is_on(beside_client, two, backend) -> None:
    _policy(keep="only")
    assert not codex_policy.returns_to_first() and not codex_policy.keeps_login()
    backend.out.add("tok-main")
    reply = beside_client.post(_base() + "/responses", json=_turn("gpt-5.5"))
    assert reply.status_code == 429
    assert backend.tokens("/backend-api/codex/responses") == ["tok-main"]


# Access token only (codex_access_only_test.go)

def _expire(key: str) -> str:
    token = _jwt({"exp": time.time() - 10, "t": key})
    saved = codex_logins._read()
    for s in saved:
        if s.key == key:
            s.auth = {**s.auth, "tokens": {**s.auth["tokens"], "access_token": token}}
    codex_logins._write(saved)
    return token


def test_an_access_only_account_is_never_renewed_and_lapses(two, backend) -> None:
    _policy(access_only=WORK)
    assert codex_logins.sign(WORK)[0] == "tok-work"
    _expire(WORK)
    with pytest.raises(codex_logins.SignedOutError, match="access token only"):
        codex_logins.sign(WORK)
    assert not backend.refreshed
    assert codex_logins.saved(WORK).lapsed
    with pytest.raises(codex_logins.SwitchRefused, match="access token only"):
        codex_accounts.switch(WORK)
    # let go of, it is renewed again
    from openprogram.models.gateway.agents import engine
    engine.set_kept("codex", {"access_only": ""})
    assert not codex_logins.saved(WORK).lapsed


def test_the_account_codex_is_on_is_never_kept_access_only(two) -> None:
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.agents.engine import AgentConfigError
    with pytest.raises(AgentConfigError, match="renews its sign-in itself"):
        engine.set_kept("codex", {"access_only": MAIN})
    assert not codex_policy.access_only(MAIN)
    keys = [o["value"] for f in engine.status("codex")["fields"] if f["key"] == "access_only" for o in f["options"]]
    assert keys == [WORK]


# The idle look (codex_idle_look_test.go)

def test_codex_idle_is_looked_at_every_half_hour(two) -> None:
    assert codex_accounts.every_at(codex_accounts.LOOK_EVERY) == (codex_accounts.IDLE_EVERY, True)
    assert codex_accounts.every_at(codex_accounts.NEAR_EVERY) == (codex_accounts.NEAR_EVERY, False)
    session = two / ".codex" / "sessions" / "2026" / "rollout.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text("{}\n")
    assert codex_accounts.every_at(codex_accounts.LOOK_EVERY) == (codex_accounts.LOOK_EVERY, False)


def test_a_session_written_again_has_the_next_look_read_at_once(two, monkeypatch) -> None:
    looks = []
    monkeypatch.setattr(codex_accounts, "switch_when_spent", lambda now=None: looks.append(1))
    monkeypatch.setattr(codex_agent, "_idle_checked", 0.0)
    record = {"values": {"model": "deepseek/deepseek-chat", "login": "chatgpt"}}
    codex_agent._look(record, now=1000.0)
    assert looks == [1] and codex_agent._idle_look
    codex_agent._look(record, now=1100.0)
    assert looks == [1]
    session = two / ".codex" / "sessions" / "rollout.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text("{}\n")
    # its sessions are looked at once a minute
    codex_agent._look(record, now=1110.0)
    assert looks == [1]
    codex_agent._look(record, now=1200.0)
    assert looks == [1, 1]


# The row's fields

def test_the_policies_are_quiet_kept_fields_of_the_codex_row(two) -> None:
    from openprogram.models.gateway.agents import engine
    fields = {f["key"]: f for f in engine.status("codex")["fields"]}
    for key in ("routing", "keep", "caps", "credits", "weights", "access_only"):
        assert fields[key]["quiet"] and fields[key]["kept"], key
    assert [o["value"] for o in fields["routing"]["options"]] == [
        "order", "drain", "pace-drain", "rotate", "usage", "pace", "weight", "free", "fast"]
    assert {o["value"] for o in fields["keep"]["options"]} == {"on", "only", MAIN, WORK}
    assert f"{WORK}=70" in {o["value"] for o in fields["caps"]["options"]}
    assert fields["caps"]["multi"] and fields["credits"]["multi"]


# A ChatGPT sign-in made in OpenProgram (signin.go addLogin)

def test_a_new_sign_in_signs_codex_in_when_it_has_none(homes, backend) -> None:
    auth = json.loads(_auth("tok-new", "user-9", "acct-9", "new@example.com"))
    assert codex_logins.add(auth)
    path = homes / ".codex" / "auth.json"
    assert json.loads(path.read_text())["tokens"]["access_token"] == "tok-new"
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    # signed in to another now: Codex keeps its own
    assert not codex_logins.add(json.loads(_auth("tok-other", "user-8", "acct-8", "o@example.com")))
    assert json.loads(path.read_text())["tokens"]["access_token"] == "tok-new"
    # the same account again: the new tokens in place of the old
    assert codex_logins.add(json.loads(_auth("tok-again", "user-9", "acct-9", "new@example.com")))
    assert json.loads(path.read_text())["tokens"]["access_token"] == "tok-again"


def test_an_api_key_sign_in_is_left_as_it_is(homes, backend) -> None:
    path = homes / ".codex" / "auth.json"
    path.write_text(json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": "sk-test"}))
    assert not codex_logins.add(json.loads(_auth("tok-new", "user-9", "acct-9", "new@example.com")))
    assert json.loads(path.read_text())["OPENAI_API_KEY"] == "sk-test"


def test_a_new_sign_in_goes_to_the_keychain_where_codex_keeps_it(homes, backend, keychain) -> None:
    codex = homes / ".codex"
    (codex / "config.toml").write_text('cli_auth_credentials_store = "keyring"\n')
    assert codex_logins.add(json.loads(_auth("tok-new", "user-9", "acct-9", "new@example.com")))
    item = keychain.items[(codex_store.SERVICE, codex_store.keychain_account(codex))]
    assert json.loads(item)["tokens"]["access_token"] == "tok-new"
    assert not (codex / "auth.json").exists()


def test_the_provider_hands_a_chatgpt_sign_in_to_codex(homes, backend) -> None:
    from openprogram.models.auth import provider_port
    from openprogram.models.auth.types import Credential, CredentialData
    access = _jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acct-9"}})
    id_token = _jwt({"email": "new@example.com", "https://api.openai.com/auth": {
        "chatgpt_user_id": "user-9", "chatgpt_account_id": "acct-9", "chatgpt_plan_type": "pro"}})
    cred = Credential(provider_id="openai-codex", kind="oauth", identity={"account_id": "acct-9"},
                      payload=CredentialData(kind="oauth", auth_value=access,
                                             data={"refresh_token": "r-new", "id_token": id_token}),
                      source="web")
    provider_port.signed_in(cred)
    tokens = json.loads((homes / ".codex" / "auth.json").read_text())["tokens"]
    assert tokens == {"id_token": id_token, "access_token": access, "refresh_token": "r-new", "account_id": "acct-9"}
