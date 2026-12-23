"""macOS' keychain is reached for a gateway agent only with that agent's permission and as
the person asks for it: agy's sign-in and Zed's key, against a stand-in for ``security``."""
from __future__ import annotations

import base64
import json
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest

from openprogram.host._platform import keychain
from openprogram.models.gateway import address, stash
from openprogram.models.gateway.agents import (
    agy as agy_mod,
    agy_accounts,
    agy_keyring,
    agy_pick,
    engine,
    keychain as credentials,
    zed as zed_mod,
)

REF = "deepseek/deepseek-chat"


class Security:
    """macOS' ``security`` as far as the product runs it: items by service or address."""

    def __init__(self) -> None:
        self.items: dict[str, str] = {}
        self.runs: list[list[str]] = []
        self.refuse = False

    def __call__(self, args, *, input=None, **_kw):  # noqa: A002 - subprocess.run's name
        assert args[0] == keychain.PROGRAM
        words = shlex.split(input) if args[1] == "-i" else list(args[1:])
        self.runs.append(words)
        if self.refuse:
            return subprocess.CompletedProcess(args, 128, "", "User canceled the operation.")
        name = words[words.index("-s") + 1]
        out, code = "", 0
        if words[0].startswith("add-"):
            assert "-U" in words and args[1] == "-i", "a secret went on a command line"
            self.items[name] = words[words.index("-w") + 1]
        elif words[0].startswith("find-"):
            out, code = (self.items[name], 0) if name in self.items else ("", 44)
        elif words[0].startswith("delete-"):
            code = 0 if self.items.pop(name, None) is not None else 44
        return subprocess.CompletedProcess(args, code, out, "")


@pytest.fixture
def security(agent_home, monkeypatch) -> Security:
    fake = Security()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(keychain, "subprocess", SimpleNamespace(run=fake, TimeoutExpired=subprocess.TimeoutExpired))
    return fake


# The module

def test_nothing_runs_without_the_permission_and_an_act(security) -> None:
    for permitted, act in ((False, False), (True, False), (False, True)):
        def call() -> None:
            keychain.read_password("agy", "s", "a", permitted=permitted)
        with pytest.raises(keychain.NotAllowed):
            if act:
                with keychain.explicit_act():
                    call()
            else:
                call()
    with keychain.explicit_act(), pytest.raises(keychain.NotAllowed):
        keychain.read_password("another", "s", "a", permitted=True)
    with pytest.raises(keychain.NotAllowed):
        keychain.remove_url_password("zed", "http://x", "Bearer")
    assert security.runs == []


def test_an_act_ends_with_what_the_person_asked_for() -> None:
    """Neither a thread it starts nor a context copied from it goes on being the person's act."""
    import contextvars
    import threading
    seen: list[bool] = []
    with keychain.explicit_act():
        assert keychain.in_act()
        thread = threading.Thread(target=lambda: seen.append(keychain.in_act()))
        thread.start()
        thread.join()
        copied = contextvars.copy_context()
    assert seen == [False] and not keychain.in_act() and copied.run(keychain.in_act) is False


def test_a_refusal_names_no_secret(security) -> None:
    security.refuse = True
    with keychain.explicit_act(), pytest.raises(keychain.KeychainError) as raised:
        keychain.write_password("agy", "s", "a", "the-secret", permitted=True)
    assert "the-secret" not in repr(raised.value) and raised.value.__cause__ is None


def test_a_secret_that_security_would_cut_is_not_written(security) -> None:
    with keychain.explicit_act():
        with pytest.raises(keychain.KeychainError, match="too long"):
            keychain.write_password("agy", "s", "a", "x" * 4096, permitted=True)
        keychain.write_password("agy", "s", "a", "x" * 3900, permitted=True)
    assert len(security.runs) == 1


# agy's own sign-in

def _signin(email: str) -> str:
    return json.dumps({"token": {"access_token": "x", "refresh_token": "r-" + email,
                                 "expiry": "2099-01-01T00:00:00Z"}, "id_token_email": email})


@pytest.fixture
def agy(security, monkeypatch):
    monkeypatch.setattr(agy_keyring, "keyring_here", agy_keyring.MacKeychain)
    monkeypatch.setattr(agy_accounts, "CLIENT_ID", "id")
    monkeypatch.setattr(agy_accounts, "CLIENT_SECRET", "secret")
    monkeypatch.setattr(agy_accounts, "post_form", lambda _url, form: (200, {"access_token": "new", "expires_in": 3599}))
    monkeypatch.setattr(agy_pick, "family", lambda: [])
    monkeypatch.setattr(agy_pick, "app_quit_here", lambda: None)
    monkeypatch.setattr("openprogram.models.gateway.agents.all_agents", lambda: [agy_mod.agent()])
    security.items["gemini"] = "go-keyring-base64:" + base64.b64encode(_signin("a@x.com").encode()).decode()
    agy_accounts.forget_agy_on()
    yield security
    agy_pick.pick_done()
    agy_accounts.forget_agy_on()


def _person(call, *args):
    with keychain.explicit_act():
        return call(*args)


def _on(security: Security) -> str:
    raw = security.items["gemini"].removeprefix("go-keyring-base64:")
    return json.loads(base64.b64decode(raw))["id_token_email"]


def test_agys_row_never_reaches_the_keychain(agy) -> None:
    engine.status("agy")
    _person(engine.set_kept, "agy", {"effort": "high"})
    assert agy.runs == []
    [note] = [o["note"] for f in engine.status("agy")["fields"] if f["key"] == "switch_only" for o in f["options"]]
    assert "macOS' keychain" in note

    # turned on, who agy is on is read once; the row, polled and in an act, reads nothing more
    _person(engine.set_kept, "agy", {"switch_only": "on"})
    assert [run[0] for run in agy.runs] == ["find-generic-password"]
    for _ in range(5):
        assert engine.status("agy")["values"]["account"] == "a@x.com"
    _person(engine.set_kept, "agy", {"switch_only": "on", "account": "a@x.com", "effort": "low"})
    assert len(agy.runs) == 1


def test_an_account_picked_goes_into_the_keychain_and_shows_without_reading_it(agy) -> None:
    _person(engine.set_kept, "agy", {"switch_only": "on"})
    agy_accounts.add_signed_in("b@x.com", _signin("b@x.com"))
    runs = len(agy.runs)
    _person(engine.set_kept, "agy", {"account": "b@x.com"})
    assert _on(agy) == "b@x.com" and len(agy.runs) > runs
    runs = len(agy.runs)
    assert engine.status("agy")["values"]["account"] == "b@x.com"
    # off: nothing is read or written any more, and on again is a new look
    _person(engine.set_kept, "agy", {"switch_only": ""})
    with pytest.raises(agy_accounts.SwitchRefused):
        _person(agy_accounts.switch, "a@x.com")
    assert len(agy.runs) == runs
    _person(engine.set_kept, "agy", {"switch_only": "on"})
    assert len(agy.runs) == runs + 1


def test_agys_account_is_not_switched_in_the_background_or_by_an_agent(agy, monkeypatch) -> None:
    with pytest.raises(engine.AgentConfigError, match="only you can turn on"):
        engine.set_kept("agy", {"switch_only": "on"})
    _person(engine.set_kept, "agy", {"switch_only": "on"})
    agy_accounts.add_signed_in("b@x.com", _signin("b@x.com"))
    runs = len(agy.runs)
    with pytest.raises(engine.AgentConfigError, match="as you ask for it yourself"):
        engine.set_kept("agy", {"account": "b@x.com"})
    assert len(agy.runs) == runs
    # held back by a turn, it isn't made later by itself: macOS could ask with nobody there
    monkeypatch.setattr(agy_accounts, "turn_under_way", lambda *_homes: "a conversation")
    with pytest.raises(engine.AgentConfigError, match="pick b@x.com again"):
        _person(engine.set_kept, "agy", {"account": "b@x.com"})
    assert agy_pick.waiting() is None and _on(agy) == "a@x.com"


def test_a_refused_prompt_is_not_put_up_again(agy) -> None:
    agy.refuse = True
    _person(engine.set_kept, "agy", {"switch_only": "on"})
    _person(engine.set_kept, "agy", {"switch_only": "on", "effort": "low"})
    engine.status("agy")
    assert len(agy.runs) == 1


# Zed's key

@pytest.fixture
def zed(security, monkeypatch):
    monkeypatch.setattr(credentials, "ALLOW_IN_TESTS", True)
    monkeypatch.setattr(zed_mod, "app_path", lambda: "/Applications/Zed Preview.app")
    monkeypatch.setattr("openprogram.models.gateway.agents.all_agents", lambda: [zed_mod.agent()])
    return security


def test_zeds_key_is_saved_with_the_permission_and_taken_out_with_it(zed, agent_home) -> None:
    from openprogram.models.gateway.keys import token_for
    url = "http://127.0.0.1:18100/gateway/openai/v1"
    with pytest.raises(engine.AgentConfigError, match="turn on Save Key in Keychain"):
        _person(engine.connect, "zed", {"model": REF})
    assert zed.runs == [] and stash.entry("zed") is None

    _person(engine.connect, "zed", {"model": REF, "keychain": "on"})
    assert zed.items == {url: token_for("zed")}
    assert zed.runs[0][zed.runs[0].index("-T") + 1] == "/Applications/Zed Preview.app"
    engine.status("zed")
    engine.sync("zed")
    engine.connect("zed", {"model": REF, "keychain": "on"})  # a re-apply in the background
    assert len(zed.runs) == 1

    _person(engine.connect, "zed", {"model": REF})
    assert zed.items == {} and "no key" in engine.status("zed")["notice"]
    _person(engine.connect, "zed", {"model": REF, "keychain": "on"})
    assert url in zed.items
    _person(engine.disconnect, "zed")
    assert zed.items == {}


def test_a_moved_gateway_saves_no_key_by_itself(zed, monkeypatch) -> None:
    values = {"model": REF, "keychain": "on"}
    _person(engine.connect, "zed", values)
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: "http://127.0.0.1:18200")
    runs = len(zed.runs)
    with pytest.raises(engine.AgentConfigError, match="as you ask for it yourself"):
        engine.connect("zed", values)
    assert len(zed.runs) == runs and "pick Zed's model again" in engine.status("zed")["notice"]
    _person(engine.connect, "zed", values)
    assert list(zed.items) == ["http://127.0.0.1:18200/gateway/openai/v1"]


def test_a_quit_leaves_zeds_key_for_the_next_start(zed) -> None:
    values = {"model": REF, "keychain": "on"}
    _person(engine.connect, "zed", values)
    engine.disconnect("zed", mark=False)
    engine.connect("zed", values)
    assert len(zed.runs) == 1 and len(zed.items) == 1


def test_the_route_is_the_persons_act(zed) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes.settings import harness_models
    app = FastAPI()
    harness_models.register(app)
    client = TestClient(app)
    body = {"harness": "zed", "model": REF, "tiers": {"keychain": "on"}}
    got = client.put("/api/harnesses/models", json=body)
    assert got.status_code == 200, got.text
    [field] = [f for f in got.json()["fields"] if f["key"] == "keychain"]
    assert field["keychain"] is True and len(zed.items) == 1
    assert client.get("/api/harnesses/models").status_code == 200 and len(zed.runs) == 1
