"""Switching agy's own Google sign-in among Antigravity CLI's accounts, after
yetone/magpie's ``agy_switch_test.go``, ``agy_pick_test.go``,
``agy_switches_test.go`` and ``agy_outside_test.go``: Google's token endpoint
and the keyring are stand-ins, never the real ones."""
from __future__ import annotations

import json
import os
import stat
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest


def _signin(email: str, refresh: str, access: str = "old-access", hours: float = -1.0) -> str:
    expiry = (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return json.dumps({"token": {"access_token": access, "token_type": "Bearer", "refresh_token": refresh,
                                 "expiry": expiry}, "auth_method": "consumer", "id_token_email": email})


class FakeKeyring:
    """agy's keyring entry: ``value`` ("" for none); ``fail_read`` and ``keep``
    (False: a write isn't kept) stand for a store that misbehaves."""

    def __init__(self, value: str = "") -> None:
        self.value = value
        self.writes: list[str] = []
        self.fail_read = False
        self.keep = True

    def where(self) -> str:
        return "the test keyring"

    def read(self) -> str:
        from openprogram.models.gateway.agents.agy_keyring import KeyringError, NoEntry
        if self.fail_read:
            raise KeyringError("locked")
        if not self.value:
            raise NoEntry("none")
        return self.value

    def write(self, value: str) -> None:
        self.writes.append(value)
        if self.keep:
            self.value = value


class FakeGoogle:
    """Google's token and tokeninfo endpoints: each refresh token answers a new
    access token, one in ``refused`` a 400, and with ``down`` nothing answers."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.refused: set[str] = set()
        self.down = False
        self.codes: dict[str, tuple[str, str]] = {}

    def __call__(self, url: str, form: dict[str, str]):
        from openprogram.models.gateway.agents import agy_accounts, agy_signin
        self.calls.append((url, dict(form)))
        if self.down:
            raise OSError("unreachable")
        assert url in (agy_accounts.TOKEN_URL, agy_signin.TOKENINFO_URL)
        if url == agy_signin.TOKENINFO_URL:
            for access, (email, _) in ((f"access-{code}", v) for code, v in self.codes.items()):
                if form["access_token"] == access:
                    return 200, {"email": email}
            return 400, {"error": "invalid_token"}
        assert form["client_id"] == agy_accounts.CLIENT_ID and form["client_secret"] == agy_accounts.CLIENT_SECRET
        if form["grant_type"] == "authorization_code":
            email, refresh = self.codes[form["code"]]
            assert form["code_verifier"]
            return 200, {"access_token": f"access-{form['code']}", "refresh_token": refresh, "expires_in": 3599}
        if form["refresh_token"] in self.refused:
            return 400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."}
        return 200, {"access_token": "fresh-" + form["refresh_token"], "expires_in": 3599, "token_type": "Bearer"}


@pytest.fixture
def agy(agent_home, monkeypatch):
    """agy's accounts with Only switch agy's sign-in on, a stand-in keyring
    holding a@x.com, a stand-in Google and no process running."""
    from openprogram.models.gateway import kept_picks
    from openprogram.models.gateway.agents import agy_accounts, agy_keyring, agy_pick
    monkeypatch.setattr(agy_accounts, "CLIENT_ID", "test-agy-client-id")
    monkeypatch.setattr(agy_accounts, "CLIENT_SECRET", "test-agy-client-secret")
    keyring = FakeKeyring(_signin("a@x.com", "rt-a"))
    google = FakeGoogle()
    monkeypatch.setattr(agy_keyring, "keyring_here", lambda: keyring)
    monkeypatch.setattr(agy_accounts, "post_form", google)
    monkeypatch.setattr(agy_pick, "family", lambda: [])
    monkeypatch.setattr(agy_pick, "app_quit_here", lambda: None)
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_ADC_AUTH", "GOOGLE_GENAI_USE_VERTEXAI"):
        monkeypatch.delenv(name, raising=False)
    kept_picks.keep("agy", {"switch_only": "on"})
    agy_accounts.forget_agy_on()
    agy_pick.pick_done()
    yield keyring, google
    agy_pick.pick_done()
    agy_accounts.forget_agy_on()


def _add(email: str, refresh: str) -> None:
    from openprogram.models.gateway.agents import agy_accounts
    agy_accounts.add_signed_in(email, _signin(email, refresh))


def _emails() -> list[tuple[str, bool]]:
    from openprogram.models.gateway.agents import agy_accounts
    return [(a.email, bool(a.home)) for a in agy_accounts.accounts()]


# The keyring (magpie agy_keyring.go)

def test_keyring_value_is_decoded_and_the_file_store_is_owner_only(tmp_path) -> None:
    import base64
    from openprogram.models.gateway.agents import agy_keyring
    body = _signin("a@x.com", "rt")
    assert agy_keyring.decode("go-keyring-base64:" + base64.b64encode(body.encode()).decode()) == body
    assert agy_keyring.decode("go-keyring-encoded:" + body.encode().hex()) == body
    store = agy_keyring.FileStore(agy_keyring.token_file(tmp_path))
    with pytest.raises(agy_keyring.NoEntry):
        store.read()
    store.write(body)
    assert store.read() == body
    if sys.platform != "win32":
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


def test_the_keyring_agy_uses_here(agent_home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import agy_keyring
    for name in agy_keyring.ENV_SIGN_INS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")
    found = agy_keyring.system_keyring()
    assert isinstance(found, agy_keyring.FileStore)
    assert found.path == agent_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    with pytest.raises(agy_keyring.KeyringError, match="GEMINI_API_KEY"):
        agy_keyring.system_keyring()
    monkeypatch.delenv("GEMINI_API_KEY")
    # the developer's own keychain is never reached from a test
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(agy_keyring.KeyringError, match="tests"):
        agy_keyring.system_keyring()


def test_mac_keychain_is_written_in_place_on_securitys_stdin(agent_home, monkeypatch) -> None:
    import base64
    import subprocess
    from openprogram.host._platform import keychain
    from openprogram.models.gateway import kept_picks
    from openprogram.models.gateway.agents import agy_keyring
    kept_picks.keep("agy", {"switch_only": "on"})
    seen = []

    def run(args, **kw):
        seen.append((args, kw.get("input")))
        if args[:2] == [keychain.PROGRAM, "find-generic-password"]:
            return subprocess.CompletedProcess(args, 44, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")
    monkeypatch.setattr(subprocess, "run", run)
    with keychain.explicit_act():
        with pytest.raises(agy_keyring.NoEntry):
            agy_keyring.MacKeychain().read()
        agy_keyring.MacKeychain().write("secret-json")
    args, stdin = seen[-1]
    assert args == [keychain.PROGRAM, "-i"] and "secret-json" not in " ".join(args)
    enc = base64.b64encode(b"secret-json").decode()
    assert stdin == f"add-generic-password -U -s gemini -a antigravity -w go-keyring-base64:{enc}\n"


# A switch trades the two sign-ins (magpie TestAgySwitchTradesSignIns)

def test_switch_trades_sign_ins(agy) -> None:
    from openprogram.models.gateway.agents import agy_accounts
    keyring, google = agy
    assert agy_accounts.agy_on() == ("a@x.com", "the test keyring")
    assert _emails() == [("a@x.com", False)]  # agy's own, listed as it reads
    _add("b@x.com", "rt-b")
    agy_accounts.switch("B@x.com")
    on = json.loads(keyring.value)
    assert on["id_token_email"] == "b@x.com" and on["token"]["refresh_token"] == "rt-b"
    assert on["token"]["access_token"] == "fresh-rt-b"  # renewed through Antigravity's client
    assert google.calls[-1][1]["refresh_token"] == "rt-b"
    listed = agy_accounts.accounts()
    assert [(a.email, bool(a.home), a.first) for a in listed] == [("a@x.com", True, False), ("b@x.com", False, True)]
    home = agy_accounts.home_of(listed[0].home)
    assert json.loads((home / ".gemini/antigravity-cli/antigravity-oauth-token").read_text())["id_token_email"] == "a@x.com"
    backup = agy_accounts.backup_path()
    assert json.loads(backup.read_text())["id_token_email"] == "a@x.com"
    if sys.platform != "win32":
        assert stat.S_IMODE(backup.stat().st_mode) == 0o600
        assert stat.S_IMODE(agy_accounts._store_path().stat().st_mode) == 0o600
    record = agy_accounts.switches()
    assert [(s.frm, s.to) for s in record] == [("a@x.com", "b@x.com")]
    assert agy_accounts.switched_at() is not None
    # and back again
    agy_accounts.switch("a@x.com")
    assert json.loads(keyring.value)["id_token_email"] == "a@x.com"
    assert sorted(_emails()) == [("a@x.com", False), ("b@x.com", True)]
    assert [(s.frm, s.to) for s in agy_accounts.switches()] == [("a@x.com", "b@x.com"), ("b@x.com", "a@x.com")]


def test_switch_off_leaves_the_keyring(agy) -> None:
    from openprogram.models.gateway import kept_picks
    from openprogram.models.gateway.agents import agy_accounts
    keyring, _ = agy
    _add("b@x.com", "rt-b")
    kept_picks.keep("agy", {"switch_only": ""})
    assert agy_accounts.agy_on() == ("", "")
    with pytest.raises(agy_accounts.SwitchRefused, match="Only switch"):
        agy_accounts.switch("b@x.com")
    assert keyring.writes == []


def test_switch_refusals_change_nothing(agy, agent_home) -> None:
    from openprogram.models.gateway.agents import agy_accounts, agy_pick
    keyring, google = agy
    _add("b@x.com", "rt-b")
    before = keyring.value
    # Google turns the refresh token away: signed out
    google.refused.add("rt-b")
    with pytest.raises(agy_accounts.SwitchRefused, match="sign in to it again"):
        agy_accounts.switch("b@x.com")
    google.refused.clear()
    # Google can't be reached and the access token has run out
    google.down = True
    with pytest.raises(agy_accounts.SwitchRefused, match="run out"):
        agy_accounts.switch("b@x.com")
    google.down = False
    # a keyring that can't be read is unknown, not empty
    keyring.fail_read = True
    with pytest.raises(agy_accounts.SwitchRefused, match="doesn't know who"):
        agy_accounts.switch("b@x.com")
    keyring.fail_read = False
    # a turn under way
    wal = agent_home / ".gemini" / "antigravity-cli" / "conversations" / "c.db-wal"
    wal.parent.mkdir(parents=True)
    wal.write_bytes(b"x")
    with pytest.raises(agy_accounts.TurnUnderWay):
        agy_accounts.switch("b@x.com")
    # an empty -wal, or one written long ago, is no turn
    wal.write_bytes(b"")
    old = time.time() - 3600
    os.utime(wal, (old, old))
    assert agy_accounts.turn_under_way() == ""
    assert keyring.writes == [] and keyring.value == before
    assert _emails() == [("a@x.com", False), ("b@x.com", True)]


def test_switch_refused_while_agy_runs(agy, monkeypatch) -> None:
    from openprogram.models.gateway.agents import agy_accounts, agy_pick
    keyring, _ = agy
    _add("b@x.com", "rt-b")
    monkeypatch.setattr(agy_pick, "family", lambda: [
        agy_pick.Proc(4242, 1, "/usr/local/bin/agy chat"),
        agy_pick.Proc(4243, 1, "/usr/local/bin/agy --bg-updater"),
        agy_pick.Proc(4244, 1, "/opt/agy remote"),
    ])
    monkeypatch.setattr(agy_pick, "env_of", lambda pid, name: {"SSH_CONNECTION": "1 2 3 4"} if pid == 4244 else {})
    with pytest.raises(agy_pick.Running) as caught:
        agy_accounts.switch("b@x.com")
    assert caught.value.pids == [4242] and "agy (pid 4242)" in str(caught.value)
    monkeypatch.setattr(agy_pick, "family", lambda: (_ for _ in ()).throw(OSError("ps")))
    with pytest.raises(agy_pick.Unlisted):
        agy_accounts.switch("b@x.com")
    assert keyring.writes == []


def test_a_keyring_that_does_not_keep_it_is_put_back(agy) -> None:
    from openprogram.models.gateway.agents import agy_accounts
    keyring, _ = agy
    _add("b@x.com", "rt-b")
    before = keyring.value
    keyring.keep = False
    with pytest.raises(agy_accounts.SwitchRefused, match="didn't keep"):
        agy_accounts.switch("b@x.com")
    assert keyring.writes[-1] == before
    assert _emails() == [("a@x.com", False), ("b@x.com", True)]


def test_google_unreachable_takes_a_token_that_still_runs(agy) -> None:
    from openprogram.models.gateway.agents import agy_accounts
    keyring, google = agy
    agy_accounts.add_signed_in("b@x.com", _signin("b@x.com", "rt-b", access="still-good", hours=1))
    google.down = True
    agy_accounts.switch("b@x.com")
    assert json.loads(keyring.value)["token"]["access_token"] == "still-good"


# agy signed in outside OpenProgram (magpie TestAgySwitchKeepsTheOwnAccountAgyLeft, #1762)

def test_settle_gives_the_account_agy_left_a_home(agy) -> None:
    from openprogram.models.gateway.agents import agy_accounts
    keyring, _ = agy
    agy_accounts.agy_on()  # a@x.com listed as agy's own, its sign-in copied aside
    _add("b@x.com", "rt-b")
    _add("c@x.com", "rt-c")
    keyring.value = _signin("b@x.com", "rt-b")  # signed in to b outside OpenProgram
    agy_accounts.forget_agy_on()
    agy_accounts.switch("c@x.com")
    on = json.loads(keyring.value)
    assert on["id_token_email"] == "c@x.com"
    listed = {a.email: a for a in agy_accounts.accounts()}
    assert set(listed) == {"a@x.com", "b@x.com", "c@x.com"}
    assert listed["a@x.com"].home and listed["b@x.com"].home and not listed["c@x.com"].home
    # a@x.com kept its own sign-in, and can be switched back to
    agy_accounts.switch("a@x.com")
    assert json.loads(keyring.value)["token"]["refresh_token"] == "rt-a"


def test_own_account_agy_no_longer_holds_is_refused(agy) -> None:
    from openprogram.models.gateway.agents import agy_accounts
    keyring, _ = agy
    agy_accounts.agy_on()
    keyring.value = _signin("z@x.com", "rt-z")  # unlisted, signed in outside OpenProgram
    agy_accounts.forget_agy_on()
    with pytest.raises(agy_accounts.SwitchRefused, match="signed in outside OpenProgram"):
        agy_accounts.switch("a@x.com")


# The record of switches (magpie agy_switches_test.go)

def test_signed_in_at_by_the_record() -> None:
    from openprogram.models.gateway.agents import agy_accounts
    t = datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc)
    lines = [json.dumps({"at": agy_accounts.go_time(t), "from": "a", "to": "b"}),
             json.dumps({"at": agy_accounts.go_time(t + timedelta(hours=1)), "from": "b", "to": "c"}),
             json.dumps({"at": agy_accounts.go_time(t + timedelta(hours=2)), "from": "x", "to": "d"}),
             '{"at": "2026-11-30T11:0']
    record = agy_accounts.parse_switches("\n".join(lines).encode())
    assert agy_accounts.signed_in_at(record, t - timedelta(minutes=1)) == ""
    assert agy_accounts.signed_in_at(record, t + timedelta(minutes=30)) == "b"
    # the next switch found agy on another account: unknown between
    assert agy_accounts.signed_in_at(record, t + timedelta(minutes=90)) == ""
    # a torn last line makes everything after it unknown
    assert agy_accounts.signed_in_at(record, t + timedelta(hours=3)) == ""


def test_note_switch_starts_after_a_cut_line(agent_home) -> None:
    from openprogram.models.gateway.agents import agy_accounts
    path = agy_accounts.switches_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{"at": "cut')
    agy_accounts.note_switch(datetime.now(timezone.utc), "a", "b")
    record = agy_accounts.switches()
    assert [(s.frm, s.to, s.after_gap) for s in record] == [("a", "b", True)]


# The user's pick held back (magpie agy_pick_test.go)

def test_pick_around_the_idle_app(agy, monkeypatch) -> None:
    from openprogram.models.gateway.agents import agy_pick
    keyring, _ = agy
    _add("b@x.com", "rt-b")
    state = {"app": True, "quit": 0, "open": 0}
    monkeypatch.setattr(agy_pick, "family", lambda: [agy_pick.Proc(
        77, 1, "/Applications/Antigravity.app/Contents/MacOS/Electron")] if state["app"] else [])

    def quit_app():
        state["quit"] += 1
        state["app"] = False

        def reopen():
            state["open"] += 1
        return reopen
    monkeypatch.setattr(agy_pick, "app_quit_here", lambda: quit_app)
    pick = agy_pick.switch_how("b@x.com")
    assert pick is not None and pick.restarted and pick.reopened
    assert state == {"app": False, "quit": 1, "open": 1}
    assert json.loads(keyring.value)["id_token_email"] == "b@x.com"


def test_pick_waits_for_agy_and_is_made_after(agy, monkeypatch) -> None:
    from openprogram.models.gateway.agents import agy_pick
    keyring, _ = agy
    _add("b@x.com", "rt-b")
    running = {"on": True}
    monkeypatch.setattr(agy_pick, "family", lambda: [agy_pick.Proc(4242, 1, "agy")] if running["on"] else [])
    monkeypatch.setattr(agy_pick, "env_of", lambda pid, name: {})
    monkeypatch.setattr(agy_pick, "_keep_looking", lambda: None)
    pick = agy_pick.switch_how("b@x.com")
    assert pick is not None and pick.waiting and pick.pids == [4242]
    assert "once agy (pid 4242) has finished" in pick.said()
    assert agy_pick.waiting() is not None
    agy_pick.retry()  # still running
    assert agy_pick.waiting() is not None and keyring.writes == []
    running["on"] = False
    agy_pick.retry()
    assert agy_pick.waiting() is None
    assert json.loads(keyring.value)["id_token_email"] == "b@x.com"


def test_pick_ends_idle_acp_servers(agy, agent_home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import agy_pick
    keyring, _ = agy
    _add("b@x.com", "rt-b")
    logs = agent_home / ".gemini" / "antigravity-cli" / "log"
    logs.mkdir(parents=True)
    (logs / "acp-server-20261201-555.log").write_text("")
    alive = {"on": True}
    monkeypatch.setattr(agy_pick, "family", lambda: [agy_pick.Proc(
        555, 1, "agy.exe acp --dangerously-skip-permissions")] if alive["on"] else [])
    monkeypatch.setattr(agy_pick, "env_of", lambda pid, name: {})
    monkeypatch.setattr(agy_pick, "acp_end", lambda pid: alive.update(on=False))
    assert agy_pick.switch_how("b@x.com") is None
    assert json.loads(keyring.value)["id_token_email"] == "b@x.com"


def test_proc_kinds() -> None:
    from openprogram.models.gateway.agents import agy_pick
    assert agy_pick.proc_kind("/usr/local/bin/agy") == "agy"
    assert agy_pick.proc_kind('"C:\\Users\\me\\AppData\\Local\\agy\\agy.exe" acp') == "agy"
    assert agy_pick.proc_kind("/usr/local/bin/agy --bg-updater") == ""
    assert agy_pick.proc_kind("/Applications/Antigravity.app/Contents/MacOS/Electron") == "app"
    assert agy_pick.proc_kind("/Applications/Antigravity.app/Contents/MacOS/Electron --type=renderer") == ""
    assert agy_pick.proc_kind("C:\\Users\\me\\AppData\\Local\\Programs\\antigravity\\Antigravity.exe") == "app"
    assert agy_pick.own_acp("agy acp --dangerously-skip-permissions")
    assert not agy_pick.own_acp("agy acp --gemini-dir /tmp/x")
    assert not agy_pick.own_acp("agy chat")


# Adding an account with Google's sign-in (magpie startGoogleSignIn, googleExchange)

def test_sign_in_adds_an_account(agy) -> None:
    from openprogram.models.gateway.agents import agy_accounts, agy_signin
    keyring, google = agy
    google.codes["code-1"] = ("b@x.com", "rt-b")
    flow = agy_signin.start()
    query = parse_qs(urlsplit(flow["url"]).query)
    assert query["client_id"] == [agy_accounts.CLIENT_ID] and query["code_challenge_method"] == ["S256"]
    assert query["access_type"] == ["offline"] and "https://www.googleapis.com/auth/cclog" in query["scope"][0]
    redirect = query["redirect_uri"][0]
    assert redirect.startswith("http://localhost:") and redirect.endswith("/oauth-callback")
    port = urlsplit(redirect).port
    # a link not from this sign-in is turned away
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/oauth-callback?code=code-1&state=other") as answer:
        assert b"from OpenProgram&#x27;s sign-in" in answer.read()
    state = query["state"][0]
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/oauth-callback?code=code-1&state={state}") as answer:
        assert b"signed in" in answer.read()
    done = agy_signin.status(flow["id"])
    assert done["state"] == "done" and done["user"] == "b@x.com"
    listed = {a.email: a for a in agy_accounts.accounts()}
    assert listed["b@x.com"].home
    stored = json.loads(agy_accounts.FileStore(
        agy_accounts.token_file(agy_accounts.home_of(listed["b@x.com"].home))).read())
    assert stored["token"]["refresh_token"] == "rt-b" and stored["id_token_email"] == "b@x.com"
    # the token went only to Google's own endpoints
    assert {url for url, _ in google.calls} <= {agy_accounts.TOKEN_URL, agy_signin.TOKENINFO_URL}
    assert keyring.writes == []


def test_sign_in_from_a_pasted_address(agy) -> None:
    from openprogram.models.gateway.agents import agy_accounts, agy_signin
    _, google = agy
    google.codes["code-2"] = ("c@x.com", "rt-c")
    flow = agy_signin.start()
    query = parse_qs(urlsplit(flow["url"]).query)
    redirect, state = query["redirect_uri"][0], query["state"][0]
    with pytest.raises(agy_accounts.SwitchRefused, match="isn't from this sign-in"):
        agy_signin.paste(flow["id"], f"{redirect}?code=code-2&state=nope")
    done = agy_signin.paste(flow["id"], f"{redirect}?code=code-2&state={state}")
    assert done["state"] == "done" and done["user"] == "c@x.com"
    assert "c@x.com" in [a.email for a in agy_accounts.accounts()]
    with pytest.raises(agy_accounts.SwitchRefused, match="over"):
        agy_signin.paste(flow["id"], f"{redirect}?code=code-2&state={state}")


def test_forget_takes_the_home_out(agy) -> None:
    from openprogram.models.gateway.agents import agy_accounts
    _add("b@x.com", "rt-b")
    home = agy_accounts.home_of(next(a for a in agy_accounts.accounts() if a.email == "b@x.com").home)
    assert home.is_dir()
    assert agy_accounts.forget("B@x.com")
    assert not home.exists() and "b@x.com" not in [a.email for a in agy_accounts.accounts()]


# On agy's row

def test_agy_row_offers_and_switches_accounts(agy, monkeypatch) -> None:
    from openprogram.models.gateway import kept_picks
    from openprogram.models.gateway.agents import agy as agy_mod, agy_signin, engine
    keyring, _ = agy
    monkeypatch.setattr("openprogram.models.gateway.agents.all_agents", lambda: [agy_mod.agent()])
    _add("b@x.com", "rt-b")
    row = engine.status("agy")
    fields = {f["key"]: f for f in row["fields"]}
    assert fields["switch_only"]["options"][0]["note"].startswith("Picking one of the Google accounts")
    values = [o["value"] for o in fields["account"]["options"]]
    assert values == ["a@x.com", "b@x.com", agy_mod.ADD]
    notes = {o["value"]: o.get("note", "") for o in fields["account"]["options"]}
    assert "signed in to it" in notes["a@x.com"] and "Google may suspend" in notes[agy_mod.ADD]
    assert row["values"]["account"] == "a@x.com"
    # picking an account switches agy, connected or not
    engine.set_kept("agy", {"account": "b@x.com"})
    assert json.loads(keyring.value)["id_token_email"] == "b@x.com"
    assert kept_picks.kept("agy").get("account") is None
    assert engine.status("agy")["values"]["account"] == "b@x.com"
    # another kept choice sent with the account agy is on switches nothing
    writes = len(keyring.writes)
    engine.set_kept("agy", {"account": "b@x.com", "fasttools": ""})
    assert len(keyring.writes) == writes
    # Add another Google account opens Google's sign-in
    started = []
    monkeypatch.setattr(agy_signin, "start", lambda open_browser=False: started.append(open_browser) or {})
    engine.set_kept("agy", {"account": agy_mod.ADD})
    assert started == [True]
    # off, no account is offered
    engine.set_kept("agy", {"switch_only": ""})
    assert "account" not in {f["key"] for f in engine.status("agy")["fields"]}


def test_agy_row_says_a_refusal(agy, monkeypatch) -> None:
    from openprogram.models.gateway.agents import agy as agy_mod, engine
    _, google = agy
    monkeypatch.setattr("openprogram.models.gateway.agents.all_agents", lambda: [agy_mod.agent()])
    _add("b@x.com", "rt-b")
    google.refused.add("rt-b")
    with pytest.raises(engine.AgentConfigError, match="sign in to it again"):
        engine.set_kept("agy", {"account": "b@x.com"})


def test_sign_in_route(agy) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes.settings import harness_models
    app = FastAPI()
    harness_models._register_agy_accounts(app)
    client = TestClient(app)
    started = client.post("/api/harnesses/agy/sign-in", json={})
    assert started.status_code == 200 and started.json()["state"] == "waiting"
    flow_id = started.json()["id"]
    assert client.get(f"/api/harnesses/agy/sign-in/{flow_id}").json()["state"] == "waiting"
    assert client.delete(f"/api/harnesses/agy/sign-in/{flow_id}").json()["state"] == "canceled"
    assert client.get("/api/harnesses/agy/sign-in/nope").status_code == 404
    assert client.request("DELETE", "/api/harnesses/agy/accounts", json={"email": "nobody@x.com"}).status_code == 404


def test_missing_agy_oauth_credentials_fail_cleanly(monkeypatch, tmp_path) -> None:
    from openprogram.models.gateway.agents import agy_accounts, agy_signin

    monkeypatch.setattr(agy_accounts, "CLIENT_ID", "")
    monkeypatch.setattr(agy_accounts, "CLIENT_SECRET", "")
    monkeypatch.delenv("OPENPROGRAM_AGY_CLIENT_ID", raising=False)
    monkeypatch.delenv("OPENPROGRAM_AGY_CLIENT_SECRET", raising=False)
    agy_accounts._discover_agy_oauth_for_path.cache_clear()
    monkeypatch.setattr(agy_accounts.shutil, "which", lambda _cmd: None)

    with pytest.raises(agy_accounts.SwitchRefused, match="OPENPROGRAM_AGY_CLIENT_ID"):
        agy_signin.start()

    expired = _signin("a@x.com", "rt-a")
    with pytest.raises(agy_accounts.Renewal, match="OPENPROGRAM_AGY_CLIENT_ID"):
        agy_accounts.renew(expired)
