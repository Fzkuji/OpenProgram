"""Services that take an OAuth client the user registers with their maker. The
metadata documents are the makers' own, as their servers publish them; no
request leaves the computer."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
from mcp.shared.auth import OAuthToken
import pytest

from openprogram.extensions.mcp import oauth_flow, registry
from openprogram.extensions.mcp.client import MCPClient
from openprogram.extensions.mcp.config import MCPServerConfig, load_configs, parse_entry, save_configs
from openprogram.extensions.mcp.connectors import CONNECTORS
from openprogram.extensions.mcp.token_storage import FileTokenStorage, refresh_expiring_mcp_token
from openprogram.interfaces.server.routes.catalog import mcp as routes

OWN = {entry["name"]: entry for entry in CONNECTORS if "client" in entry}

GOOGLE = {
    "issuer": "https://accounts.google.com",
    "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
    "token_endpoint": "https://oauth2.googleapis.com/token",
    "response_types_supported": ["code"],
    "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic"],
    "code_challenge_methods_supported": ["plain", "S256"],
}
#: What each maker's hosts answer to a GET, by address.
PUBLISHED = {
    "gmail": {
        "https://gmailmcp.googleapis.com/.well-known/oauth-protected-resource/mcp/v1": {
            "resource": "https://gmailmcp.googleapis.com/mcp/v1",
            "authorization_servers": ["https://accounts.google.com/"],
            "scopes_supported": ["https://mail.google.com/", "https://www.googleapis.com/auth/gmail.readonly"]},
        "https://accounts.google.com/.well-known/oauth-authorization-server": GOOGLE,
    },
    "slack": {
        "https://mcp.slack.com/.well-known/oauth-protected-resource": {
            "resource": "https://mcp.slack.com", "authorization_servers": ["https://mcp.slack.com"],
            "scopes_supported": ["chat:write", "todos:write"]},
        "https://mcp.slack.com/.well-known/oauth-authorization-server": {
            "issuer": "https://mcp.slack.com",
            "authorization_endpoint": "https://slack.com/oauth/v2_user/authorize",
            "token_endpoint": "https://slack.com/api/oauth.v2.user.access",
            "response_types_supported": ["code"], "token_endpoint_auth_methods_supported": ["client_secret_post"]},
    },
    "microsoft-365": {
        "https://workiq.svc.cloud.microsoft/.well-known/oauth-protected-resource/mcp": {
            "resource": "https://workiq.svc.cloud.microsoft/mcp",
            "authorization_servers": ["https://login.microsoftonline.com/organizations/v2.0"],
            "scopes_supported": ["fdcc1f02-fc51-4226-8753-f668596af7f7/WorkIQAgent.Ask"]},
        "https://login.microsoftonline.com/organizations/v2.0/.well-known/openid-configuration": {
            "issuer": "https://login.microsoftonline.com/{tenantid}/v2.0",
            "authorization_endpoint": "https://login.microsoftonline.com/organizations/oauth2/v2.0/authorize",
            "token_endpoint": "https://login.microsoftonline.com/organizations/oauth2/v2.0/token",
            "response_types_supported": ["code"],
            "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic"]},
    },
}


@pytest.fixture
def state(tmp_path, monkeypatch):
    from openprogram.state import paths

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path)
    monkeypatch.setattr(registry, "_clients", {})
    monkeypatch.setattr(registry, "_registered_tool_names", {})
    monkeypatch.setattr(oauth_flow, "_can_open_browser", lambda: False)
    return tmp_path


class _Maker:
    """The hosts of one service: its MCP server and its sign-in."""

    def __init__(self, name: str, *, answers_all: bool = False, token=None) -> None:
        self.name, self.answers_all = name, answers_all
        self.token = token or (200, {"access_token": "at", "token_type": "Bearer", "refresh_token": "rt",
                                     "expires_in": 3600})
        self.posted: list[tuple[str, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            document = PUBLISHED[self.name].get(str(request.url))
            return httpx.Response(404) if document is None else httpx.Response(200, json=document)
        if str(request.url) == OWN[self.name]["url"]:
            accepted = self.answers_all or request.headers.get("Authorization") == "Bearer at"
            return httpx.Response(200 if accepted else 401, json={"signed_in": "Authorization" in request.headers})
        self.posted.append((str(request.url), {key: values[0] for key, values in parse_qs(
            request.content.decode()).items()}))
        return httpx.Response(self.token[0], json=self.token[1])


def _signed_in(name: str, maker: _Maker, auth: dict, monkeypatch, *, address=None) -> tuple[dict, httpx.Response]:
    """Sign in to the service as the App does; the query of the sign-in page and
    the answer to the request that needed it."""
    entry = OWN[name]
    client = MCPClient(parse_entry(name, {**entry, "auth": {**entry["auth"], **auth}}))
    client._starting = True
    transport = httpx.MockTransport(maker)

    async def elsewhere(self, request):
        async with httpx.AsyncClient(transport=transport) as http:
            return await http.request(request.method, str(request.url), headers=request.headers,
                                      content=request.content)

    monkeypatch.setattr(MCPClient, "_send_sign_in_request", elsewhere)
    page: dict = {}

    async def user():
        while client.sign_in_url is None or client._sign_in_answer is None:
            await asyncio.sleep(0.01)
        page.update({key: values[0] for key, values in parse_qs(urlsplit(client.sign_in_url).query).items()},
                    host=urlsplit(client.sign_in_url).hostname)
        client.answer_sign_in((address or "{redirect_uri}?code=c&state={state}").format(**page))

    async def run():
        _headers, provider = await client._build_remote_auth()
        signing_in = asyncio.create_task(user())
        async with httpx.AsyncClient(transport=transport, auth=provider) as http:
            answer = await asyncio.wait_for(http.post(entry["url"], json={}), 20)
        await signing_in
        return answer

    return page, asyncio.run(run())


def test_each_service_says_where_its_client_is_made():
    assert set(OWN) == {"gmail", "google-calendar", "google-drive", "slack", "microsoft-365"}
    for entry in OWN.values():
        client, cfg = entry["client"], routes._parse_body(entry)
        assert cfg.oauth.redirect_address == client["redirect_address"] and cfg.oauth.scope
        assert client["page"].startswith("https://") and client["secret"] in {"required", "optional", "none"}
        assert all(step["en"] and step["zh"] for step in client["steps"])
    manifest = json.loads(parse_qs(urlsplit(OWN["slack"]["client"]["page"]).query)["manifest_json"][0])
    assert manifest["oauth_config"]["redirect_urls"] == [OWN["slack"]["client"]["redirect_address"]]
    assert " ".join(manifest["oauth_config"]["scopes"]["user"]) == OWN["slack"]["auth"]["scope"]


def test_google_is_signed_in_to_although_its_server_answers_without(state, monkeypatch):
    maker = _Maker("gmail", answers_all=True)
    page, answer = _signed_in("gmail", maker, {"client_id": "cid", "client_secret": "sec"}, monkeypatch)
    assert answer.json() == {"signed_in": True}
    assert page["host"] == "accounts.google.com" and page["client_id"] == "cid"
    assert page["scope"] == OWN["gmail"]["auth"]["scope"], "not every scope the server lists"
    assert (page["access_type"], page["prompt"]) == ("offline", "select_account consent")
    assert page["redirect_uri"] == OWN["gmail"]["client"]["redirect_address"]
    ((endpoint, form),) = maker.posted
    assert endpoint == "https://oauth2.googleapis.com/token"
    assert (form["client_id"], form["client_secret"], form["code"]) == ("cid", "sec", "c") and form["code_verifier"]
    assert FileTokenStorage("gmail").has_tokens()


def test_slack_needs_no_secret(state, monkeypatch):
    maker = _Maker("slack")
    page, answer = _signed_in("slack", maker, {"client_id": "1.2"}, monkeypatch)
    assert answer.json() == {"signed_in": True} and page["host"] == "slack.com"
    assert page["redirect_uri"].startswith("http://localhost:") and page["code_challenge_method"] == "S256"
    assert "client_secret" not in maker.posted[0][1]


def test_microsoft_names_no_resource_and_its_shared_metadata_is_taken(state, monkeypatch):
    maker = _Maker("microsoft-365")
    page, answer = _signed_in("microsoft-365", maker, {"client_id": "app"}, monkeypatch)
    assert answer.json() == {"signed_in": True} and page["host"] == "login.microsoftonline.com"
    assert "resource" not in page and "resource" not in maker.posted[0][1]
    assert page["scope"].endswith("WorkIQAgent.Ask offline_access") and page["prompt"] == "select_account"
    asked: list[dict] = []

    def endpoint(request):
        asked.append(parse_qs(request.content.decode()))
        return httpx.Response(200, json={"access_token": "new", "expires_in": 3600})

    renewed = refresh_expiring_mcp_token("microsoft-365", margin_s=1e9, transport=httpx.MockTransport(endpoint))
    assert renewed["refreshed"] and asked[0]["client_id"] == ["app"] and "resource" not in asked[0]


@pytest.mark.parametrize(("token", "reason"), [
    ((401, {"error": "invalid_client"}), "the client ID or client secret was not accepted"),
    ((400, {"error": "redirect_uri_mismatch"}), "the redirect address is not the one registered with the client"),
    ((200, {"ok": False, "error": "invalid_code"}), "the sign-in was not accepted (invalid_code)"),
])
def test_a_refused_client_is_named(state, monkeypatch, token, reason):
    from openprogram.extensions.mcp.token_storage import ClientRefused

    with pytest.raises(ClientRefused) as refused:
        _signed_in("slack", _Maker("slack", token=token), {"client_id": "1.2"}, monkeypatch)
    assert refused.value.shown_reason == reason
    assert not FileTokenStorage("slack").has_tokens()


def test_a_secret_goes_the_way_the_authorization_server_takes(state, monkeypatch):
    basic = {**PUBLISHED["slack"]["https://mcp.slack.com/.well-known/oauth-authorization-server"],
             "token_endpoint_auth_methods_supported": ["client_secret_basic"]}
    monkeypatch.setitem(PUBLISHED["slack"], "https://mcp.slack.com/.well-known/oauth-authorization-server", basic)
    maker = _Maker("slack")
    _signed_in("slack", maker, {"client_id": "1.2", "client_secret": "sec"}, monkeypatch)
    assert "client_secret" not in maker.posted[0][1]
    info = asyncio.run(FileTokenStorage("slack").get_client_info())
    assert info.token_endpoint_auth_method == "client_secret_basic"


def _built(entry: dict):
    client = MCPClient(parse_entry("svc", {"type": "http", **entry}))
    asyncio.run(client._build_remote_auth())
    storage = FileTokenStorage("svc")
    return storage, asyncio.run(storage.get_client_info())


def test_a_sign_in_belongs_to_one_address_and_one_client(state):
    first = {"url": "https://a.example/mcp", "auth": {"kind": "oauth", "client_id": "one", "client_secret": "s1"}}
    storage, _info = _built(first)
    asyncio.run(storage.set_tokens(OAuthToken(access_token="at", refresh_token="rt")))
    # The same sign-in with another secret or a trailing slash.
    storage, info = _built({"url": "https://a.example/mcp/", "auth": {**first["auth"], "client_secret": "s2"}})
    assert storage.has_tokens() and info.client_secret == "s2"
    for changed in ({**first, "url": "https://b.example/mcp"}, {**first, "auth": {"kind": "oauth", "client_id": "two"}},
                    {**first, "auth": {"kind": "oauth"}}):
        _built(first)
        asyncio.run(storage.set_tokens(OAuthToken(access_token="at")))
        storage, info = _built(changed)
        assert not storage.has_tokens() and (info is None or info.client_id == "two" or "b.example" in changed["url"])


def test_a_sign_in_stored_before_its_address_was_kept(state):
    asyncio.run(FileTokenStorage("svc").set_tokens(OAuthToken(access_token="at")))
    entry = {"url": "https://a.example/mcp", "auth": {"kind": "oauth"}}
    assert _built(entry)[0].has_tokens()
    assert not _built({**entry, "url": "https://b.example/mcp"})[0].has_tokens()


def _callback(expected="s"):
    callback = oauth_flow.LocalhostCallback(port=0, timeout=5)
    callback.expected_state = expected
    return callback


@pytest.mark.parametrize("pasted", [
    "http://127.0.0.1:18190/callback?code=c&state=s", " 127.0.0.1:18190/callback?state=s&code=c#x ", "code=c&state=s",
    "http://localhost:18190/callback?code=c\n&state=s"])
def test_the_pasted_address_finishes_the_sign_in(pasted):
    callback = _callback()
    assert callback.take(oauth_flow.answer_query(pasted)) is None
    assert asyncio.run(callback.wait()) == ("c", "s")
    assert callback.take("code=c&state=s") == oauth_flow.ALREADY_ENDED


@pytest.mark.parametrize(("pasted", "reason"), [
    ("", oauth_flow.NO_ANSWER), ("https://accounts.google.com/", oauth_flow.NO_ANSWER),
    ("http://127.0.0.1:1/callback?state=s", oauth_flow.NO_ANSWER), ("?code=c", oauth_flow.NO_ANSWER),
    ("http://127.0.0.1:1/callback?code=c&state=other", oauth_flow.ANOTHER_SIGN_IN)])
def test_an_address_that_is_no_answer_ends_nothing(pasted, reason):
    callback = _callback()
    assert callback.take(oauth_flow.answer_query(pasted)) == reason
    assert not callback._result_event.is_set()


def test_a_refusal_without_a_state_ends_the_sign_in():
    callback = _callback()
    assert callback.take("error=access_denied") is None
    with pytest.raises(RuntimeError, match="access_denied"):
        asyncio.run(callback.wait())


def test_sign_ins_with_one_redirect_address_wait_at_the_same_time():
    """Every Google service has the redirect address of the one client."""
    async def run():
        first, second = _callback("one"), oauth_flow.LocalhostCallback(timeout=5)
        await first.start()
        second._requested_port, second.expected_state = first.port, "two"
        await second.start()
        assert second.redirect_uri == first.redirect_uri
        chinese = {"Accept-Language": "zh-CN,zh;q=0.9"}
        async with httpx.AsyncClient(trust_env=False) as http:
            unknown = await http.get(first.redirect_uri, params={"code": "c", "state": "three"}, headers=chinese)
            assert unknown.status_code == 400 and "这个地址属于另一次登录" in unknown.text
            answered = await http.get(first.redirect_uri, params={"code": "2", "state": "two"}, headers=chinese)
            assert answered.status_code == 200 and "已收到登录结果" in answered.text
            assert await second.wait() == ("2", "two") and not first._result_event.is_set()
            await second.close()
            refused = await http.get(first.redirect_uri, params={"error": "access_denied"})
            assert refused.status_code == 400 and "access_denied" in refused.text
            with pytest.raises(RuntimeError, match="access_denied"):
                await first.wait()
            await first.close()
            with pytest.raises(httpx.ConnectError):
                await http.get(first.redirect_uri)
        assert not oauth_flow._listeners

    asyncio.run(run())


def test_a_connection_that_sends_nothing_holds_no_sign_in_up():
    import socket

    async def run():
        callback = oauth_flow.LocalhostCallback(timeout=10)
        callback.expected_state = "s"
        await callback.start()
        with socket.create_connection(("127.0.0.1", callback.port)):
            await asyncio.sleep(0.1)  # the listener has accepted it
            async with httpx.AsyncClient(trust_env=False, timeout=5) as browser:
                assert (await browser.get(callback.redirect_uri, params={"code": "c", "state": "s"})).status_code == 200
            assert await callback.wait() == ("c", "s")
            await asyncio.wait_for(callback.close(), 5)
        assert not oauth_flow._listeners

    asyncio.run(run())


def test_the_pending_page_of_one_sign_in_ends_with_it_alone(monkeypatch):
    monkeypatch.setattr(oauth_flow, "_pending_auth_urls", {})
    for state in ("one", "two"):
        oauth_flow._set_pending_auth_url(18190, f"https://a.example/auth?state={state}")
    callback = oauth_flow.LocalhostCallback(port=18190)
    callback.expected_state = "one"
    assert callback.take("code=c&state=one") is None
    assert list(oauth_flow.get_all_pending_auth().items()) == [("https://a.example/auth?state=two", 18190)]


# -- the routes ------------------------------------------------------

@pytest.fixture
def app(state, monkeypatch):
    """The routes over the real registry; connecting waits for the user."""
    from openprogram.extensions.mcp import client as client_module

    async def run_http(self):
        _headers, provider = await self._build_remote_auth()
        if FileTokenStorage(self.config.name).has_tokens():
            self._session, self.error = object(), None
            self._ready.set()
            return await self._shutdown.wait()
        await provider.context.redirect_handler("https://auth.example.com/authorize?state=s")
        await provider.context.callback_handler()
        await FileTokenStorage(self.config.name).set_tokens(OAuthToken(access_token="new"))
        self._session, self.error = object(), None
        self._ready.set()
        await self._shutdown.wait()

    async def nothing():
        return None

    monkeypatch.setattr(client_module.MCPClient, "_run_http", run_http)
    monkeypatch.setattr(registry, "_sync_prompts", nothing)
    app = FastAPI()
    routes.register(app)
    return app


def _with(app, work):
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as http:
            try:
                return await asyncio.wait_for(work(http), 30)
            finally:
                await registry.shutdown_mcp_servers()
    return asyncio.run(run())


async def _waiting(name: str) -> None:
    while (client := registry.get_client(name)) is None or client._sign_in_answer is None:
        await asyncio.sleep(0.01)


def _entry(name="svc", **auth) -> dict:
    return {"name": name, "type": "http", "url": f"https://{name}.example/mcp", "auth": {"kind": "oauth", **auth}}


def test_a_sign_in_is_finished_with_the_address_of_another_device(app):
    async def work(http):
        adding = asyncio.create_task(http.post("/api/mcp/servers", json=_entry()))
        await _waiting("svc")
        path = "/api/mcp/servers/svc/auth/callback"
        wrong = await http.post(path, json={"address": "http://127.0.0.1:1/callback?code=c&state=x"})
        assert wrong.status_code == 400 and wrong.json()["detail"] == oauth_flow.ANOTHER_SIGN_IN
        assert (await http.post(path, json={"address": "http://127.0.0.1:1/callback?code=c&state=s"})).status_code == 200
        assert (await adding).json()["ready"]
        assert (await http.post(path, json={"address": "code=c&state=s"})).status_code == 400
        assert (await http.post("/api/mcp/servers/none/auth/callback", json={})).status_code == 404

    _with(app, work)


@pytest.mark.parametrize(("auth", "stays"), [({}, False), ({"client_id": "cid", "client_secret": "sec"}, True)])
def test_cancelling_a_first_sign_in_takes_the_service_away_but_no_entered_client(app, auth, stays):
    async def work(http):
        adding = asyncio.create_task(http.post("/api/mcp/servers", json=_entry(**auth)))
        await _waiting("svc")
        cancelled = await http.post("/api/mcp/servers/svc/auth/cancel")
        assert cancelled.status_code == 200
        if stays:
            assert cancelled.json()["error_kind"] == "needs_reauth"
        else:
            assert cancelled.json() == {"removed": "svc"} and (await adding).status_code == 409
        assert (await http.post("/api/mcp/servers/other/auth/cancel")).status_code == 404

    _with(app, work)
    assert [cfg.oauth.client_secret for cfg in load_configs()] == (["sec"] if stays else [])


def test_cancelling_a_later_sign_in_keeps_the_configured_service(app):
    save_configs([parse_entry("svc", _entry())])

    async def work(http):
        again = asyncio.create_task(http.post("/api/mcp/servers/svc/restart"))
        await _waiting("svc")
        status = (await http.post("/api/mcp/servers/svc/auth/cancel")).json()
        assert (status["enabled"], status["error_detail"]) == (True, "a sign-in in the browser is needed")
        await again

    _with(app, work)
    assert [cfg.name for cfg in load_configs()] == ["svc"]


def test_a_service_takes_the_client_entered_for_another_of_its_maker(state, monkeypatch):
    save_configs([
        MCPServerConfig(name="mail", type="http", url=OWN["gmail"]["url"], auth_kind="oauth",
                        oauth=parse_entry("x", {**OWN["gmail"], "auth": {**OWN["gmail"]["auth"], "client_id": "cid",
                                                                         "client_secret": "sec"}}).oauth)])
    added = []

    async def loaded():
        return SimpleNamespace()

    async def add(cfg, **_named):
        added.append(cfg)
        return {"name": cfg.name}

    monkeypatch.setattr(routes, "_loaded_registry", loaded)
    monkeypatch.setattr(routes, "add_server", add)
    app = FastAPI()
    routes.register(app)
    http = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1))

    def connect(name):
        entry = OWN[name]
        return http.post("/api/mcp/servers", json={
            **{key: entry[key] for key in ("name", "type", "url")}, "auth": {**entry["auth"], "client_of": "mail"}})

    assert connect("google-drive").status_code == 201
    (drive,) = added
    assert (drive.oauth.client_id, drive.oauth.client_secret) == ("cid", "sec")
    assert drive.oauth.scope == OWN["google-drive"]["auth"]["scope"]
    assert connect("slack").status_code == 400, "another maker's service"


def _token(name="svc") -> str | None:
    tokens = asyncio.run(FileTokenStorage(name).get_tokens())
    return tokens and tokens.access_token


def _with_a_connected_server(app, work):
    """``work`` with a configured server whose stored sign-in is ``old``, from
    a version that did not keep what the sign-in was made for."""
    save_configs([parse_entry("svc", _entry())])
    asyncio.run(FileTokenStorage("svc").set_tokens(OAuthToken(access_token="old", refresh_token="rt")))

    async def connected(http):
        assert (await http.post("/api/mcp/servers/svc/restart")).json()["ready"]
        return await work(http)

    return _with(app, connected)


@pytest.mark.parametrize("ending", ["finished", "cancelled", "refused"])
def test_another_account_replaces_the_sign_in_only_when_it_is_finished(app, ending):
    async def work(http):
        path = "/api/mcp/servers/svc/auth"
        again = asyncio.create_task(http.post(f"{path}/reauth"))
        await _waiting("svc")
        if ending == "cancelled":
            assert (await http.post(f"{path}/cancel")).json()["ready"]
            assert (await again).status_code == 409
            return
        query = "code=c&state=s" if ending == "finished" else "error=access_denied&state=s"
        await http.post(f"{path}/callback", json={"address": query})
        status = (await again).json()
        assert status["ready"] and status.get("sign_in_error") == (
            "the sign-in was refused" if ending == "refused" else None)

    _with_a_connected_server(app, work)
    assert _token() == ("new" if ending == "finished" else "old")
    assert "former" not in FileTokenStorage("svc")._read()


@pytest.mark.parametrize("ending", ["cancelled", "refused"])
def test_a_new_sign_in_of_a_server_that_is_not_connected_keeps_the_stored_one(app, ending):
    """The server or its token endpoint may only be out of reach."""
    async def work(http):
        client = registry.get_client("svc")
        client._session, client.error, client.error_kind = None, "mcp_circuit_open", "circuit_open"
        path = "/api/mcp/servers/svc/auth"
        again = asyncio.create_task(http.post(f"{path}/reauth"))
        await _waiting("svc")
        if ending == "cancelled":
            await http.post(f"{path}/cancel")
        else:
            await http.post(f"{path}/callback", json={"address": "error=access_denied&state=s"})
        await again

    _with_a_connected_server(app, work)
    assert _token() == "old" and "former" not in FileTokenStorage("svc")._read()


def test_a_sign_in_the_server_no_longer_accepts_is_not_said_to_stay_in_use(app, monkeypatch):
    from openprogram.extensions.mcp.client import MCPClient
    from openprogram.extensions.mcp.token_storage import SignInNeeded

    connect = MCPClient._run_http

    async def run_http(self):
        await self._build_remote_auth()  # Takes up the sign-in from before.
        if FileTokenStorage(self.config.name).has_tokens() and dead:
            raise SignInNeeded(SignInNeeded.shown_reason)
        await connect(self)

    dead = []
    monkeypatch.setattr(MCPClient, "_run_http", run_http)

    async def work(http):
        dead.append(True)
        path = "/api/mcp/servers/svc/auth"
        again = asyncio.create_task(http.post(f"{path}/reauth"))
        await _waiting("svc")
        await http.post(f"{path}/callback", json={"address": "error=access_denied&state=s"})
        status = (await again).json()
        assert status["error_kind"] == "needs_reauth" and status["error_detail"] == "the sign-in was refused"
        assert "sign_in_error" not in status

    _with_a_connected_server(app, work)


@pytest.mark.parametrize("ending", ["cancelled", "refused"])
def test_a_sign_in_asked_for_twice_still_gives_the_former_one_back(app, ending):
    async def work(http):
        path = "/api/mcp/servers/svc/auth"
        first = asyncio.create_task(http.post(f"{path}/reauth"))
        await _waiting("svc")
        waited = registry.get_client("svc")
        second = asyncio.create_task(http.post(f"{path}/reauth"))
        while registry.get_client("svc") is waited:
            await asyncio.sleep(0.01)
        await _waiting("svc")
        if ending == "cancelled":
            assert (await http.post(f"{path}/cancel")).json()["ready"]
        else:
            await http.post(f"{path}/callback", json={"address": "error=access_denied&state=s"})
            status = (await second).json()
            assert status["ready"] and status["sign_in_error"] == "the sign-in was refused"
        await asyncio.gather(first, second)

    _with_a_connected_server(app, work)
    assert _token() == "old" and "former" not in FileTokenStorage("svc")._read()


def test_an_address_changed_twice_and_cancelled_keeps_the_sign_in(app):
    async def work(http):
        moves = []
        for place in ("one", "two"):
            moves.append(asyncio.create_task(http.patch("/api/mcp/servers/svc", json={"url": f"https://{place}.example/mcp"})))
            while (client := registry.get_client("svc")).config.url != f"https://{place}.example/mcp":
                await asyncio.sleep(0.01)
            await _waiting("svc")
        assert (await http.post("/api/mcp/servers/svc/auth/cancel")).json()["ready"]
        assert client is not registry.get_client("svc")
        assert [answer.status_code for answer in await asyncio.gather(*moves)] == [409, 409]

    _with_a_connected_server(app, work)
    assert _token() == "old"


def test_a_sign_in_left_open_by_a_restart_gives_the_former_one_back(state):
    storage = FileTokenStorage("svc")
    entry = {"url": "https://a.example/mcp", "auth": {"kind": "oauth"}}
    asyncio.run(storage.set_tokens(OAuthToken(access_token="old")))
    storage.set_aside("https://a.example/mcp", "registered")
    assert _token() is None
    token = oauth_flow.unattended.set(True)
    try:
        _built(entry)
        assert _token() == "old"
        storage.set_aside("https://a.example/mcp", "registered")
        _built({**entry, "url": "https://b.example/mcp"})
        assert _token() is None and "former" not in storage._read(), "not for another address"
    finally:
        oauth_flow.unattended.reset(token)


def test_a_cancelled_change_of_the_address_keeps_the_sign_in(app):
    async def work(http):
        moving = asyncio.create_task(http.patch("/api/mcp/servers/svc", json={"url": "https://new.example/mcp"}))
        await _waiting("svc")
        cancelled = (await http.post("/api/mcp/servers/svc/auth/cancel")).json()
        assert cancelled["ready"] and cancelled["url"] == "https://svc.example/mcp"
        assert (await moving).status_code == 409

    _with_a_connected_server(app, work)
    assert _token() == "old" and load_configs()[0].url == "https://svc.example/mcp"


@pytest.mark.parametrize("switched_off", [False, True])
def test_a_change_that_is_not_saved_keeps_the_sign_in(app, monkeypatch, switched_off):
    """Another client changed another server while this one connected to its new address."""
    save = routes.save_configs_revision

    def changed_meanwhile(configs, *, expected_revision):
        monkeypatch.setattr(routes, "save_configs_revision", save)
        save_configs([*load_configs(include_disabled=True), parse_entry("other", {**_entry("other"), "enabled": False})])
        return save(configs, expected_revision=expected_revision)

    monkeypatch.setattr(routes, "save_configs_revision", changed_meanwhile)

    async def work(http):
        path, body = "/api/mcp/servers/svc", {"url": "https://new.example/mcp"}
        moving = asyncio.create_task(http.patch(path, json={**body, "enabled": False} if switched_off else body))
        if not switched_off:
            await _waiting("svc")
            await http.post(f"{path}/auth/callback", json={"address": "code=c&state=s"})
        assert (await moving).status_code == 409
        assert (await http.post(f"{path}/restart")).json()["ready"]

    _with_a_connected_server(app, work)
    assert load_configs()[0].url == "https://svc.example/mcp"
    assert _token() == "old" and "former" not in FileTokenStorage("svc")._read()


def test_a_change_of_the_address_forgets_the_sign_in(app):
    async def work(http):
        moving = asyncio.create_task(http.patch("/api/mcp/servers/svc", json={"url": "https://new.example/mcp"}))
        await _waiting("svc")
        await http.post("/api/mcp/servers/svc/auth/callback", json={"address": "error=access_denied&state=s"})
        assert (await moving).json()["error_detail"] == "the sign-in was refused"

    _with_a_connected_server(app, work)
    assert _token() is None and "old" not in json.dumps(FileTokenStorage("svc")._read())


def test_a_test_opens_no_sign_in_and_leaves_the_stored_one(app, state):
    async def work(http):
        for body in ({"stored": "svc", "url": "https://new.example/mcp"}, {**_entry("fresh")}):
            answer = (await http.post("/api/mcp/test", json=body)).json()
            assert (answer["ok"], answer["sign_in_needed"]) == (False, True)
        assert (await http.post("/api/mcp/test", json={"stored": "svc"})).json()["ok"]

    _with_a_connected_server(app, work)
    assert _token() == "old"
    assert [path.name for path in (state / "mcp_tokens").glob("*.json")] == ["svc.json"]


@pytest.mark.parametrize(("failure", "said"), [
    ("Registration failed: 404 Not Found", "the server registers no clients by itself"),
    ("Registration failed: 503 busy", "HTTP 503 Service Unavailable"),
])
def test_a_server_that_registers_no_clients_says_what_it_needs(failure, said):
    from mcp.client.auth import OAuthRegistrationError

    from openprogram.extensions.mcp.disclosure import sign_in_detail

    assert sign_in_detail(OAuthRegistrationError(failure)).startswith(said)
