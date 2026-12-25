"""Codex beside its ChatGPT sign-in, the ChatGPT backend's model list merged
with OpenProgram's, the ChatGPT accounts OpenProgram remembers for Codex,
their turns and Codex's sign-in moved on among them, after yetone/magpie's
``codex_provider_joined_test.go``, ``codex_reconnect_joined_test.go``,
``codex_backend_test.go``, ``codex_models_auth_test.go``,
``codex_desktop_test.go``, ``codex_other_homes_test.go``,
``codex_switch_test.go``, ``codex_switch_back_test.go``,
``codex_switch_order_test.go``, ``codex_store_test.go``,
``codex_limits_test.go``, ``codex_usedup_test.go`` and
``codex_app_switch_restart_test.go`` (MIT).

OpenAI is faked by an httpx transport: every request it sees is checked to
go to ``chatgpt.com`` (a turn, a list, a usage read) or ``auth.openai.com``
(a refresh), and nowhere else."""
from __future__ import annotations

import base64
import json
import os
import time
import tomllib
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from openprogram.models.gateway.codex import (
    accounts as codex_accounts,
    app as codex_app,
    beside as codex_beside,
    logins as codex_logins,
    store as codex_store,
)
from openprogram.models.gateway.agents import codex as codex_agent

from .test_gateway_protocols import REF, _sse, provider  # noqa: F401 - fixtures

BACKEND_MODELS = [
    {"slug": "gpt-5.5", "display_name": "GPT-5.5", "priority": 1, "visibility": "list"},
    {"slug": "gpt-5.5-mini", "display_name": "GPT-5.5 mini", "priority": 3, "visibility": "list"},
]
MAIN, WORK, TEAM = "user-1|acct-1", "user-2|acct-2", "user-3|acct-3"


def _jwt(claims: dict) -> str:
    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


def _auth(token: str, user: str, account: str, email: str, plan: str = "plus", exp: float = 0) -> str:
    claims = {"email": email, "https://api.openai.com/auth": {
        "chatgpt_user_id": user, "chatgpt_account_id": account, "chatgpt_plan_type": plan}}
    access = _jwt({"exp": exp, "t": token}) if exp else token
    return json.dumps({"auth_mode": "chatgpt", "tokens": {
        "access_token": access, "refresh_token": "r-" + token, "id_token": _jwt(claims), "account_id": account}})


class Backend:
    """OpenAI's ChatGPT backend and token endpoint as the tests have them answer."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []
        self.models_status = 200
        self.usage: dict[str, dict] = {}
        self.out: set[str] = set()
        self.refreshed: list[dict] = []
        self.reply = (b'event: codex.rate_limits\ndata: {"type":"codex.rate_limits","rate_limits":{"secondary":'
                      b'{"used_percent":40,"window_minutes":10080,"reset_at":4102444800}}}\n\n'
                      b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_up"}}\n\n'
                      b'event: response.completed\ndata: {"type":"response.completed","response":'
                      b'{"id":"resp_up","output":[{"type":"message","role":"assistant","content":'
                      b'[{"type":"output_text","text":"from OpenAI"}]}]}}\n\n')

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        assert request.url.scheme == "https"
        assert request.url.host in ("chatgpt.com", "auth.openai.com")
        path = request.url.path
        if request.url.host == "auth.openai.com":
            assert path == "/oauth/token"
            body = json.loads(request.content)
            assert body["client_id"] == codex_logins.CLIENT_ID and body["grant_type"] == "refresh_token"
            self.refreshed.append(body)
            return httpx.Response(200, json={"access_token": "fresh-" + body["refresh_token"],
                                             "refresh_token": body["refresh_token"] + "-2"})
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if path == "/backend-api/codex/models":
            if self.models_status != 200:
                return httpx.Response(self.models_status, json={"detail": "token expired"})
            return httpx.Response(200, json={"models": BACKEND_MODELS}, headers={"ETag": '"up-1"'})
        if path == "/backend-api/codex/responses":
            if token in self.out:
                return httpx.Response(429, json={"error": {"type": "usage_limit_reached",
                                                           "message": "The usage limit has been reached"}},
                                      headers={"x-codex-primary-used-percent": "100",
                                               "x-codex-primary-window-minutes": "300"})
            return httpx.Response(200, content=self.reply, headers={
                "content-type": "text/event-stream", "x-codex-primary-used-percent": "12",
                "x-codex-primary-window-minutes": "300", "x-codex-primary-reset-after-seconds": "600",
                "x-codex-credits-has-credits": "false", "x-codex-credits-unlimited": "false", "set-cookie": "a=b"})
        if path == "/backend-api/wham/usage":
            return httpx.Response(200, json=self.usage.get(token, {"rate_limit": {"allowed": True}}))
        return httpx.Response(404, json={"detail": "not here"})

    def tokens(self, path: str) -> list[str]:
        return [r.headers["authorization"].removeprefix("Bearer ") for r in self.seen if r.url.path == path]


@pytest.fixture
def backend(monkeypatch) -> Backend:
    fake = Backend()
    monkeypatch.setattr(codex_beside, "_client", lambda: httpx.Client(transport=httpx.MockTransport(fake)))
    monkeypatch.setattr(codex_beside, "_async_client",
                        lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake)))
    monkeypatch.setattr(codex_logins, "_token_client", lambda: httpx.Client(transport=httpx.MockTransport(fake)))
    codex_beside.forget_lists()
    codex_accounts.forget_readings()
    return fake


@pytest.fixture
def homes(tmp_path, monkeypatch):
    user = tmp_path / "user"
    (user / ".codex").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CODEX_HOME", str(user / ".codex"))
    monkeypatch.setattr("openprogram.models.gateway.address.worker_base_url",
                        lambda stable=False: "http://127.0.0.1:18100")
    monkeypatch.setattr(codex_app, "base_instructions", lambda _versions: "You are Codex.")
    monkeypatch.setattr(codex_app, "restart_app", lambda home, *a: None)
    monkeypatch.setattr(codex_app, "move_history", lambda *a: 0)
    monkeypatch.setattr(codex_app, "account_switched", lambda home, now=None: None)
    monkeypatch.setattr(codex_app, "processes", lambda: [])
    monkeypatch.setattr("openprogram.models.gateway.conversion.enabled_model_refs", lambda: [
        {"id": "deepseek/deepseek-chat", "name": "DeepSeek Chat", "provider": "deepseek", "context_window": 128000},
    ])
    monkeypatch.setattr(codex_agent, "codex_readers", lambda: [codex_agent.CodexReader("cli", "0.170.0")])
    monkeypatch.setattr(codex_agent, "app_here", lambda: True)
    monkeypatch.setattr(codex_logins, "LOOK_EVERY", 0.0)
    monkeypatch.setattr(codex_agent, "_next_look", 0.0)
    monkeypatch.setattr(codex_accounts, "_switched_at", 0.0)
    return user


def _signed_in(home: Path, token: str = "tok-main", user: str = "user-1", account: str = "acct-1",
               email: str = "me@example.com", exp: float = 0) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text(_auth(token, user, account, email, exp=exp))


def _remembered(homes: Path) -> None:
    """Codex seen on the work account, then on the main one: both remembered."""
    _signed_in(homes / ".codex", "tok-work", "user-2", "acct-2", "work@example.com")
    codex_logins.remember(force=True)
    _signed_in(homes / ".codex")
    codex_logins.remember(force=True)


def _toml(path: Path) -> dict:
    return tomllib.loads(path.read_text())


# Wiring beside the sign-in (codex_provider_joined_test.go, codex_desktop_test.go)

def test_beside_is_the_default_and_lists_both(homes, backend) -> None:
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.keys import path_key, token_for
    codex = homes / ".codex"
    _signed_in(codex)
    config = codex / "config.toml"
    config.write_text('model = "gpt-5.5"\n')
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    doc = _toml(config)
    assert "model_provider" not in doc and doc["model"] == "deepseek/deepseek-chat"
    assert doc["openai_base_url"] == (f"http://127.0.0.1:18100/gateway/agent/{path_key(token_for('codex'))}"
                                      "/backend-api/codex")
    # the table stays for the threads started on OpenProgram as a provider
    assert doc["model_providers"]["openprogram"]["base_url"].endswith("/gateway/openai/v1")
    desk = codex / "openprogram-desktop-models.json"
    assert doc["model_catalog_json"] == str(desk)
    listed = json.loads(desk.read_text())["models"]
    assert [m["slug"] for m in listed] == ["gpt-5.5", "gpt-5.5-mini", "deepseek/deepseek-chat"]
    assert listed[-1]["priority"] > 3
    # the list was asked of OpenAI with Codex's own sign-in, nothing of OpenProgram's
    asked = backend.seen[0]
    assert asked.headers["authorization"] == "Bearer tok-main" and asked.headers["chatgpt-account-id"] == "acct-1"
    assert "openprogram" not in json.dumps(dict(asked.headers)).lower()
    status = engine.status("codex")
    assert "beside its ChatGPT models" in status["notice"]
    login = next(f for f in status["fields"] if f["key"] == "login")
    assert [o["value"] for o in login["options"]] == ["chatgpt", "api", "gateway"]
    assert all(o.get("note") for o in login["options"])
    engine.disconnect("codex")
    doc = _toml(config)
    assert doc["model"] == "gpt-5.5" and "openai_base_url" not in doc and not desk.exists()


def test_not_signed_in_is_wired_as_a_provider(homes, backend) -> None:
    from openprogram.models.gateway.agents import engine
    config = homes / ".codex" / "config.toml"
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    doc = _toml(config)
    assert doc["model_provider"] == "openprogram" and "openai_base_url" not in doc
    assert "isn't signed in to ChatGPT" in engine.status("codex")["notice"]
    assert not backend.seen


def test_a_provider_of_the_users_is_not_taken_down(homes, backend) -> None:
    from openprogram.models.gateway.agents import engine
    codex = homes / ".codex"
    _signed_in(codex)
    (codex / "config.toml").write_text('model_provider = "relay"\n[model_providers.relay]\nbase_url = "https://r"\n')
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "login": "chatgpt"})
    assert _toml(codex / "config.toml")["model_provider"] == "openprogram"


def test_api_and_gateway_sign_ins_and_back(homes, backend, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine
    codex = homes / ".codex"
    _signed_in(codex)
    moves = []
    monkeypatch.setattr(codex_app, "move_history", lambda home, to, frm: moves.append((to, frm)) or 0)
    config = codex / "config.toml"
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "login": "api"})
    doc = _toml(config)
    # OpenProgram API: the provider, the app keeping its ChatGPT account
    assert doc["model_provider"] == "openprogram" and doc["model_providers"]["openprogram"]["requires_openai_auth"]
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "login": "gateway"})
    doc = _toml(config)
    # OpenProgram gateway: the app on no ChatGPT account at all
    assert doc["model_provider"] == "openprogram"
    assert "requires_openai_auth" not in doc["model_providers"]["openprogram"]
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    doc = _toml(config)
    assert "model_provider" not in doc and codex_beside.is_join_url(doc["openai_base_url"])
    # the gateway's threads went where Codex lists them now
    assert moves[-1] == ("openai", "openprogram")
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "login": "api"})
    assert moves[-1] == ("openprogram", "openai")
    engine.disconnect("codex")
    assert "model_provider" not in _toml(config)


KEYRING = 'cli_auth_credentials_store = "keyring"\n[features]\nsecret_auth_storage = false\n'
ENCRYPTED = 'cli_auth_credentials_store = "keyring"\n[features]\nsecret_auth_storage = true\n'
#: Where a Codex keeps a sign-in that isn't read, and what a message calls the place.
ELSEWHERE = pytest.mark.parametrize(("kept", "place"), [(KEYRING, "keychain"), (ENCRYPTED, "encrypted auth storage")])


@ELSEWHERE
def test_a_codex_whose_sign_in_is_not_read_stays_beside_and_is_put_there_by_always_chatgpt(
        homes, backend, kept, place) -> None:
    """Its sign-in isn't read, so not known: a new connect by default makes OpenProgram its provider and
    says why; the user's own word puts it beside the sign-in, and a re-apply leaves it there."""
    from openprogram.models.gateway.agents import engine
    config = homes / ".codex" / "config.toml"
    config.write_text(kept)
    row = engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    assert _toml(config)["model_provider"] == "openprogram"
    assert place in row["notice"].partition(", which OpenProgram doesn't read")[0]
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "login": "chatgpt"})
    assert codex_beside.is_join_url(_toml(config)["openai_base_url"])
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    assert codex_beside.is_join_url(_toml(config)["openai_base_url"])


def test_only_a_file_is_read_and_a_keychain_is_said_as_it_is(homes) -> None:
    codex = homes / ".codex"
    (codex / "config.toml").write_text('cli_auth_credentials_store = "auto"\n')
    _signed_in(codex)
    # auto with a file: Codex takes it away when it saves to the keychain
    assert json.loads(codex_store.read(codex))["tokens"] and not codex_store.kept_elsewhere(codex)
    (codex / "auth.json").unlink()
    assert codex_store.kept_elsewhere(codex) and codex_store.known(codex) == (None, False)
    for config, said in ((KEYRING, "keychain"), (ENCRYPTED, "encrypted"),
                         ('cli_auth_credentials_store = "ephemeral"\n', "memory")):
        (codex / "config.toml").write_text(config)
        with pytest.raises(codex_store.StoreError, match=said):
            codex_store.read(codex)
        with pytest.raises(codex_store.StoreError, match=said):
            codex_store.save(codex, b"{}")
    assert not (codex / "auth.json").exists()


@ELSEWHERE
def test_a_saved_account_is_not_renewed_while_codex_may_be_on_it(homes, backend, monkeypatch, kept, place) -> None:
    """Two holders of a refresh token sign each other out: a copy Codex may hold elsewhere is left."""
    _signed_in(homes / ".codex")
    codex_logins.remember(force=True)
    (homes / ".codex" / "auth.json").unlink()
    (homes / ".codex" / "config.toml").write_text(kept)
    monkeypatch.setattr(codex_logins, "refreshed", lambda *_a: pytest.fail("renewed"))
    [login] = codex_logins.logins()
    token, _ = codex_logins.sign(login.key)
    with pytest.raises(RuntimeError, match=place):
        codex_logins.sign(login.key, token)
    assert not codex_logins.saved(login.key).lapsed


# The gateway's Codex path (codex_backend_test.go, codex_models_auth_test.go)

@pytest.fixture
def beside_client(homes, backend, provider):  # noqa: F811 - the fixture
    from openprogram.interfaces.server.routes import gateway
    from openprogram.models.gateway.attribution import take_agent_path
    _signed_in(homes / ".codex")
    inner = FastAPI()
    gateway.register(inner)

    async def app(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            take_agent_path(scope)
        await inner(scope, receive, send)
    with TestClient(app) as client:
        yield client


def _base() -> str:
    from openprogram.models.gateway.keys import path_key, token_for
    return f"/gateway/agent/{path_key(token_for('codex'))}/backend-api/codex"


def _turn(model: str, text: str = "hi") -> dict:
    return {"model": model, "stream": True, "input": [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}]}


def test_chatgpt_turn_goes_to_openai_on_codex_signin(beside_client, backend) -> None:
    import zstandard
    raw = json.dumps(_turn("gpt-5.5")).encode()
    sent = zstandard.ZstdCompressor(level=3).compress(raw)
    reply = beside_client.post(_base() + "/responses", content=sent, headers={
        "Authorization": "Bearer something-else", "Content-Encoding": "zstd", "originator": "codex_cli_rs",
        "session_id": "s-1", "x-api-key": "op-key"})
    assert reply.status_code == 200
    assert [e["type"] for _, e in _sse(reply.text)] == ["codex.rate_limits", "response.created",
                                                         "response.completed"]
    assert reply.headers["x-codex-primary-used-percent"] == "12" and "set-cookie" not in reply.headers
    up = backend.seen[-1]
    assert up.url == "https://chatgpt.com/backend-api/codex/responses"
    assert up.headers["authorization"] == "Bearer tok-main" and up.headers["chatgpt-account-id"] == "acct-1"
    assert up.headers["content-encoding"] == "zstd" and up.content == sent
    assert up.headers["session_id"] == "s-1" and "x-api-key" not in up.headers
    # what the reply said of the account is kept: its headers' five hours, its event's week
    q = codex_accounts.known(MAIN)
    assert sorted((w.span, w.used) for w in q.windows) == [(18000.0, 12.0), (604800.0, 40.0)]
    assert q.credits is False


@ELSEWHERE
def test_a_turn_of_a_codex_whose_sign_in_is_not_read_goes_on_as_it_sent_it(
        beside_client, homes, backend, kept, place) -> None:
    """On the account Codex is on alone, whose sign-in it sends itself; no other bearer goes to OpenAI."""
    from openprogram.models.gateway.keys import token_for
    _remembered(homes)
    codex_logins.set_turn([WORK])
    (homes / ".codex" / "auth.json").unlink()
    (homes / ".codex" / "config.toml").write_text(kept)
    token = _jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acct-1"}})
    url = _base() + "/responses"
    assert beside_client.post(url, json=_turn("gpt-5.5"), headers={"Authorization": f"Bearer {token}"}).status_code == 200
    up = backend.seen[-1]
    assert up.headers["authorization"] == f"Bearer {token}" and up.headers["chatgpt-account-id"] == "acct-1"
    slugs = beside_client.get(_base() + "/models", headers={"Authorization": f"Bearer {token}"}).json()["models"]
    assert [m["slug"] for m in slugs][:2] == ["gpt-5.5", "gpt-5.5-mini"]
    with beside_client.websocket_connect(url, headers={"Authorization": f"Bearer {token}"}) as socket:
        socket.send_text(json.dumps({"type": "response.create", **_turn("gpt-5.5")}))
        assert json.loads(socket.receive_text())["type"] == "codex.rate_limits"
    assert set(backend.tokens("/backend-api/codex/responses")) == {token}
    asked = len(backend.seen)
    for bearer in ("sk-api-key", token_for("codex")):
        got = beside_client.get(_base() + "/other", headers={"Authorization": f"Bearer {bearer}"})
        assert got.status_code == 401
    assert len(backend.seen) == asked


def test_openprogram_model_is_served_here(beside_client, backend, provider) -> None:  # noqa: F811
    provider.replies.append([("text", "from OpenProgram")])
    reply = beside_client.post(_base() + "/responses", json=_turn(REF))
    assert reply.status_code == 200
    events = [e for _, e in _sse(reply.text)]
    assert events[-1]["type"] == "response.completed" and provider.calls
    assert not backend.seen


def test_models_are_chatgpts_then_openprograms(beside_client, backend, monkeypatch) -> None:
    from openprogram.models.gateway import model_information
    monkeypatch.setattr(model_information, "shown_rows", lambda agent, rows: rows)
    reply = beside_client.get(_base() + "/models?client_version=0.170.0")
    assert reply.status_code == 200 and reply.headers["etag"] == '"up-1"'
    slugs = [m["slug"] for m in reply.json()["models"]]
    assert slugs == ["gpt-5.5", "gpt-5.5-mini", "deepseek/deepseek-chat"]
    assert backend.seen[-1].url.params["client_version"] == "0.170.0"
    # a sign-in to renew is Codex's to see
    codex_beside.forget_lists()
    backend.models_status = 401
    assert beside_client.get(_base() + "/models").status_code == 401


def test_backend_unreached_falls_back_to_codexs_last_list(beside_client, homes, monkeypatch) -> None:
    from openprogram.models.gateway import model_information
    monkeypatch.setattr(model_information, "shown_rows", lambda agent, rows: rows)

    def down(request):
        raise httpx.ConnectError("offline")
    monkeypatch.setattr(codex_beside, "_async_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(down)))
    (homes / ".codex" / "models_cache.json").write_text(json.dumps({"models": [{"slug": "gpt-5.4", "priority": 2}]}))
    slugs = [m["slug"] for m in beside_client.get(_base() + "/models").json()["models"]]
    assert slugs == ["gpt-5.4", "deepseek/deepseek-chat"]


def test_only_codexs_own_address_reaches_the_signin(beside_client, backend) -> None:
    reply = beside_client.post("/gateway/backend-api/codex/responses", json=_turn("gpt-5.5"))
    assert reply.status_code == 403 and not backend.seen


def test_socket_turn_on_chatgpt_model_is_passed_on(beside_client, backend) -> None:
    with beside_client.websocket_connect(_base() + "/responses") as socket:
        socket.send_text(json.dumps({"type": "response.create", **_turn("gpt-5.5")}))
        frames = [json.loads(socket.receive_text()) for _ in range(3)]
    assert [f["type"] for f in frames] == ["codex.rate_limits", "response.created", "response.completed"]
    up = backend.seen[-1]
    assert up.url.path == "/backend-api/codex/responses" and up.headers["authorization"] == "Bearer tok-main"
    assert json.loads(up.content)["model"] == "gpt-5.5" and "type" not in json.loads(up.content)


def _names_the_key(backend: Backend, monkeypatch):
    """ChatGPT answers with the placeholder it was sent, cut in two."""
    import re

    def answer(request: httpx.Request) -> httpx.Response:
        backend.seen.append(request)
        shown = re.search(rb"\[\[SECRET_[0-9a-f]{8}\]\]", request.content).group(0).decode()
        events = [{"type": "response.output_text.delta", "item_id": "m", "delta": part} for part in (shown[:9], shown[9:])]
        events.append({"type": "response.completed", "response": {"id": "r", "output": [
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": shown}]}]}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"".join(
            f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode() for event in events))
    monkeypatch.setattr(codex_beside, "_async_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(answer)))


@pytest.mark.parametrize("socket", [False, True])
def test_chatgpts_own_model_gets_a_placeholder_and_codex_the_key(beside_client, backend, monkeypatch, socket) -> None:
    import zstandard
    key = "ghp_" + "q7Wm2Zx9Lr4Tn8Kd5Vb1" * 2
    _names_the_key(backend, monkeypatch)
    body = _turn("gpt-5.5", f"use {key}")
    if socket:
        with beside_client.websocket_connect(_base() + "/responses") as ws:
            ws.send_text(json.dumps({"type": "response.create", **body}))
            events = [json.loads(ws.receive_text()) for _ in range(3)]
    else:
        reply = beside_client.post(_base() + "/responses", content=zstandard.ZstdCompressor().compress(
            json.dumps(body).encode()), headers={"Content-Encoding": "zstd"})
        events = [event for _, event in _sse(reply.text)]
    up = backend.seen[-1]
    sent = json.loads(up.content)
    assert key not in up.content.decode() and "content-encoding" not in up.headers
    assert sent["input"][0]["role"] == "developer" and "placeholders" in sent["input"][0]["content"][0]["text"]
    assert "".join(event["delta"] for event in events if event["type"].endswith("delta")) == key
    assert events[-1]["response"]["output"][0]["content"][0]["text"] == key


# Turns on the accounts in turn (codex_backend_test.go: codexAccounts)

def test_a_turn_the_account_is_out_for_goes_on_to_the_next(beside_client, homes, backend) -> None:
    _remembered(homes)
    codex_logins.set_turn([WORK])
    backend.out.add("tok-main")
    reply = beside_client.post(_base() + "/responses", json=_turn("gpt-5.5"))
    assert reply.status_code == 200
    assert backend.tokens("/backend-api/codex/responses") == ["tok-main", "tok-work"]
    assert codex_accounts.known(MAIN).held
    # known spent now: the next turn goes to the account with room first
    beside_client.post(_base() + "/responses", json=_turn("gpt-5.5"))
    assert backend.tokens("/backend-api/codex/responses")[-1] == "tok-work"
    assert codex_accounts.turn_order() == [WORK, MAIN]


def test_every_account_out_hands_back_the_refusal(beside_client, homes, backend) -> None:
    _remembered(homes)
    codex_logins.set_turn([WORK])
    backend.out.update({"tok-main", "tok-work"})
    reply = beside_client.post(_base() + "/responses", json=_turn("gpt-5.5"))
    assert reply.status_code == 429 and reply.json()["error"]["type"] == "usage_limit_reached"


def test_an_account_not_in_turn_is_never_used(beside_client, homes, backend) -> None:
    _remembered(homes)
    backend.out.add("tok-main")
    reply = beside_client.post(_base() + "/responses", json=_turn("gpt-5.5"))
    assert reply.status_code == 429
    assert backend.tokens("/backend-api/codex/responses") == ["tok-main"]


def test_a_saved_token_about_to_expire_is_renewed_at_openai(homes, backend) -> None:
    _signed_in(homes / ".codex", "tok-work", "user-2", "acct-2", "work@example.com", exp=time.time() + 60)
    codex_logins.remember(force=True)
    _signed_in(homes / ".codex")
    codex_logins.remember(force=True)
    token, account = codex_logins.sign(WORK)
    assert token == "fresh-r-tok-work" and account == "acct-2"
    assert backend.refreshed[0]["refresh_token"] == "r-tok-work"
    # the rotated sign-in is kept, readable by the user alone, its refresh token the new one
    path = Path(homes.parent / "state" / "gateway" / "codex-logins.json")
    assert os.name == "nt" or oct(path.stat().st_mode & 0o777) == "0o600"
    kept = codex_logins.saved(WORK).auth["tokens"]
    assert kept["access_token"] == "fresh-r-tok-work" and kept["refresh_token"] == "r-tok-work-2"
    # Codex's own sign-in is left to Codex while it is good
    assert codex_logins.sign(MAIN)[0] == "tok-main" and len(backend.refreshed) == 1


# The accounts (codex_other_homes_test.go, codex_switch_test.go)

def test_accounts_remembered_and_other_folders(homes) -> None:
    _remembered(homes)
    _signed_in(homes / ".codex-profiles" / "team", "tok-team", "user-3", "acct-3", "team@example.com")
    _signed_in(homes / ".codex-dup", "tok-dup", "user-1", "acct-1", "me@example.com")
    (homes / "notcodex").mkdir()
    found = codex_logins.logins()
    assert [(l.email, l.active, bool(l.home)) for l in found] == [
        ("me@example.com", True, False), ("team@example.com", False, True), ("work@example.com", False, False)]
    options = codex_agent._account_options()
    assert [o[0] for o in options] == [MAIN, TEAM, WORK]
    assert options[0][1] == "me@example.com (plus)" and "now" in options[0][2]
    assert "codex-profiles" in options[1][2]
    assert [o[0] for o in codex_agent._turn_options()] == [TEAM, WORK]


def test_switch_signs_codex_in_to_a_remembered_account(homes, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.kept_picks import kept
    switched = []
    monkeypatch.setattr(codex_app, "account_switched", lambda home, now=None: switched.append(home))
    _remembered(homes)
    engine.set_kept("codex", {"turn": WORK})
    engine.set_kept("codex", {"account": WORK})
    auth = json.loads((homes / ".codex" / "auth.json").read_text())
    assert auth["tokens"]["access_token"] == "tok-work"
    assert os.name == "nt" or oct((homes / ".codex" / "auth.json").stat().st_mode & 0o777) == "0o600"
    assert switched == [homes / ".codex"]
    status = engine.status("codex")
    # the one it replaced is saved, and in turn in its place
    assert status["values"]["account"] == WORK and status["values"]["turn"] == MAIN
    assert codex_logins.saved(MAIN).auth["tokens"]["access_token"] == "tok-main"
    # the pick itself is not kept: Codex's own sign-in says where it is
    assert "account" not in kept("codex")


def test_a_codex_that_uses_the_keychain_is_not_switched(homes) -> None:
    _remembered(homes)
    codex = homes / ".codex"
    (codex / "auth.json").unlink()
    (codex / "config.toml").write_text(KEYRING)
    with pytest.raises(codex_accounts.SwitchRefused, match="nothing was changed"):
        codex_accounts.switch(WORK)
    assert not (codex / "auth.json").exists()


def test_an_account_in_another_folder_is_not_switched_to(homes) -> None:
    from openprogram.models.gateway.agents import engine
    _signed_in(homes / ".codex")
    _signed_in(homes / ".codex-work", "tok-work", "user-2", "acct-2", "work@example.com")
    codex_logins.remember(force=True)
    before = (homes / ".codex" / "auth.json").read_bytes()
    with pytest.raises(engine.AgentConfigError, match="run Codex there"):
        engine.set_kept("codex", {"account": WORK})
    assert (homes / ".codex" / "auth.json").read_bytes() == before


def test_app_back_after_a_switch(homes, monkeypatch) -> None:
    _remembered(homes)
    codex_accounts.switch(WORK)
    monkeypatch.setattr(codex_app, "app_servers", lambda home: [77])
    monkeypatch.setattr(codex_app, "started", lambda pid: codex_accounts.switched_at() - 60)
    codex_app._behind_cache.clear()
    assert codex_accounts.app_back(homes / ".codex")
    assert codex_agent._server_behind("")
    monkeypatch.setattr(codex_app, "started", lambda pid: codex_accounts.switched_at() + 5)
    codex_app._behind_cache.clear()
    assert not codex_accounts.app_back(homes / ".codex")


def test_account_switched_marks_the_apps_servers(monkeypatch) -> None:
    marked = []
    monkeypatch.setattr(codex_app, "_mark_stale", lambda home, now, why: marked.append(why) or True)
    monkeypatch.setattr(codex_app, "ensure_watching", lambda home: None)
    codex_app.account_switched(Path("/nowhere"))
    assert marked == ["Codex's ChatGPT account changed"]


# Allowances (codex_usedup_test.go, codex_limits_test.go)

def test_held_is_allowed_false_with_no_credits() -> None:
    assert not codex_accounts.held({"rate_limit": {"allowed": True}})
    assert codex_accounts.held({"rate_limit": {"allowed": False}})
    assert not codex_accounts.held({"rate_limit": {"allowed": False}, "credits": {"has_credits": True}})
    assert codex_accounts.held({"rate_limit": {"allowed": False},
                                "credits": {"has_credits": True, "balance": "0"}})
    assert not codex_accounts.held({"rate_limit": {"allowed": False}, "credits": {"unlimited": True}})
    workspace = {"plan_type": "business", "rate_limit": {"allowed": False},
                 "credits": {"has_credits": False, "overage_limit_reached": False}}
    assert not codex_accounts.held(workspace)
    assert codex_accounts.held({**workspace, "spend_control": {"reached": True}})
    assert codex_accounts.held({**workspace, "plan_type": "team"})
    assert not codex_accounts.held(None)


def test_reply_limits_read_as_codex_reads_them() -> None:
    now = 1000.0
    windows = codex_accounts.header_limits({"x-codex-primary-used-percent": "55.5",
                                            "x-codex-primary-window-minutes": "300",
                                            "x-codex-primary-reset-at": "5000",
                                            "x-codex-secondary-used-percent": "3",
                                            "x-codex-secondary-window-minutes": "0"}, now)
    assert [(w.used, w.span, w.resets) for w in windows] == [(55.5, 18000.0, 5000.0)]
    # the image allowance's headers are not the account's
    assert not codex_accounts.header_limits({"x-codex-active-limit": "image_gen",
                                             "x-codex-primary-used-percent": "100",
                                             "x-codex-primary-window-minutes": "300"})
    assert codex_accounts.header_credits({"x-codex-credits-has-credits": "1", "x-codex-credits-unlimited": "0",
                                          "x-codex-credits-balance": "4.5"}) is True
    assert codex_accounts.header_credits({"x-codex-credits-has-credits": "true",
                                          "x-codex-credits-unlimited": "false",
                                          "x-codex-credits-balance": "0"}) is False
    event = {"type": "codex.rate_limits", "rate_limits": {"primary": {"used_percent": 99, "window_minutes": 300,
                                                                      "reset_after_seconds": 60}},
             "credits": {"has_credits": False, "unlimited": False}}
    windows, on = codex_accounts.event_limits(event, now)
    assert [(w.used, w.resets) for w in windows] == [(99.0, 1060.0)] and on is False
    assert codex_accounts.event_limits({**event, "metered_limit_name": "gpt-5.5-pro"}) == ([], None)


# Moving the sign-in on (codex_switch_test.go, codex_switch_back_test.go, codex_switch_order_test.go)

def _spent(backend: Backend, token: str) -> None:
    backend.usage[token] = {"rate_limit": {"allowed": True, "primary_window": {
        "used_percent": 100, "limit_window_seconds": 18000, "reset_at": 4102444800}}}


def test_spent_account_moves_to_the_next_in_turn_and_back(homes, backend, monkeypatch) -> None:
    switched = []
    monkeypatch.setattr(codex_app, "account_switched", lambda home, now=None: switched.append(home))
    _remembered(homes)
    _signed_in(homes / ".codex-alt", "tok-alt", "user-4", "acct-4", "alt@example.com")
    codex_logins.remember(force=True)
    alt = "user-4|acct-4"
    # in the user's order: the spent one passed over, the first with room taken
    _signed_in(homes / ".codex", "tok-third", "user-5", "acct-5", "third@example.com")
    codex_logins.remember(force=True)
    _signed_in(homes / ".codex")
    codex_logins.remember(force=True)
    third = "user-5|acct-5"
    codex_logins.set_turn([third, WORK, alt])
    assert codex_accounts.switch_when_spent() is None  # room left: stays
    _spent(backend, "tok-main")
    _spent(backend, "tok-third")
    codex_accounts.forget_readings()
    assert codex_accounts.switch_when_spent() == WORK
    assert codex_logins.live().key == WORK and switched
    # an account in another folder is never signed in to
    assert "tok-alt" not in backend.tokens("/backend-api/wham/usage")
    # the first has room again: Codex goes back to it
    backend.usage["tok-main"] = {"rate_limit": {"allowed": True}}
    codex_accounts.forget_readings()
    assert codex_accounts.switch_when_spent() == MAIN
    assert codex_logins.live().key == MAIN and not codex_accounts.return_of(MAIN)


def test_a_switch_the_user_makes_ends_the_return(homes, backend) -> None:
    _remembered(homes)
    codex_logins.set_turn([WORK])
    _spent(backend, "tok-main")
    assert codex_accounts.switch_when_spent() == WORK
    assert codex_accounts.return_of(WORK) == MAIN
    codex_accounts.switch(MAIN)
    codex_accounts.switch(WORK)
    assert not codex_accounts.return_of(WORK)


def test_every_spare_spent_moves_to_the_one_with_most_room(homes, backend) -> None:
    _remembered(homes)
    codex_logins.set_turn([WORK])
    _spent(backend, "tok-main")
    backend.usage["tok-work"] = {"rate_limit": {"allowed": True, "primary_window": {
        "used_percent": 98.5, "limit_window_seconds": 18000, "reset_at": 4102444800}}}
    # 98.5 is past 98, but has more room than 100 by more than the margin
    assert codex_accounts.switch_when_spent() == WORK


def test_held_account_with_none_to_move_to_is_taken_over_and_given_back(homes, backend) -> None:
    from openprogram.models.gateway.agents import engine
    _signed_in(homes / ".codex")
    config = homes / ".codex" / "config.toml"
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    assert "model_provider" not in _toml(config)
    backend.usage["tok-main"] = {"rate_limit": {"allowed": False}}
    codex_agent._look(codex_agent._record(), now=1e9)
    doc = _toml(config)
    # OpenProgram is the provider, the app on no ChatGPT account, so it sends
    assert doc["model_provider"] == "openprogram" and "openai_base_url" not in doc
    assert "requires_openai_auth" not in doc["model_providers"]["openprogram"]
    assert "out of its allowance" in engine.status("codex")["notice"]
    backend.usage["tok-main"] = {"rate_limit": {"allowed": True}}
    codex_accounts.forget_readings()
    codex_agent._look(codex_agent._record(), now=2e9)
    doc = _toml(config)
    assert "model_provider" not in doc and codex_beside.is_join_url(doc["openai_base_url"])


def test_held_account_with_one_in_turn_moves_instead_of_taking_over(homes, backend) -> None:
    from openprogram.models.gateway.agents import engine
    _remembered(homes)
    config = homes / ".codex" / "config.toml"
    # the row hands its kept choices back with a connect
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "turn": WORK})
    backend.usage["tok-main"] = {"rate_limit": {"allowed": False}}
    codex_agent._look(codex_agent._record(), now=1e9)
    assert codex_logins.live().key == WORK
    assert "model_provider" not in _toml(config)


def test_always_chatgpt_never_takes_over(homes, backend) -> None:
    from openprogram.models.gateway.agents import engine
    _signed_in(homes / ".codex")
    config = homes / ".codex" / "config.toml"
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "login": "chatgpt"})
    backend.usage["tok-main"] = {"rate_limit": {"allowed": False}}
    codex_agent._look(codex_agent._record(), now=1e9)
    assert "model_provider" not in _toml(config)
    assert not any(r.url.path == "/backend-api/wham/usage" for r in backend.seen)
