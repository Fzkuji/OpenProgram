"""Services connected with one button, and the browser sign-in they wait for."""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
from mcp.shared.auth import OAuthClientMetadata, OAuthToken
import pytest

from openprogram.extensions.mcp import client as client_module, oauth_flow
from openprogram.extensions.mcp.client import MCPClient
from openprogram.extensions.mcp.config import MCPServerConfig, parse_entry, save_configs
from openprogram.extensions.mcp.connectors import CONNECTORS
from openprogram.extensions.mcp.token_storage import FileTokenStorage, PersistentOAuthProvider, SignInEnded
from openprogram.interfaces.server.routes.catalog import mcp as routes


@pytest.fixture
def state(tmp_path, monkeypatch):
    from openprogram.state import paths

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path)
    return tmp_path


def _app() -> TestClient:
    app = FastAPI()
    routes.register(app)
    return TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1))


def test_every_service_is_a_complete_entry_the_install_route_takes():
    offered = _app().get("/api/mcp/catalog/suggested").json()["connectors"]
    assert [c["name"] for c in offered] == [c["name"] for c in CONNECTORS]
    assert len({c["name"] for c in offered}) == len({c["url"] for c in offered}) == len(offered)
    for entry in offered:
        assert entry["url"].startswith("https://") and entry["homepage"].startswith("https://")
        assert entry["description"]["en"] and entry["description"]["zh"] and entry["title"] and entry["icon"]
        cfg = routes._parse_body(entry)
        assert (cfg.type, cfg.url, cfg.auth_kind) == ("http", entry["url"], entry["auth"]["kind"])
        # A service without a browser sign-in says where its token comes from.
        assert (cfg.auth_kind == "bearer") == bool(entry.get("token_page")) == bool(entry.get("token_help"))


def _oauth_client(seconds: float = 0.2) -> MCPClient:
    return MCPClient(parse_entry("svc", {
        "type": "http", "url": "https://mcp.example.com/mcp", "timeout_seconds": seconds,
        "auth": {"kind": "oauth", "client_id": "cid"},
    }))


def _with_callback(monkeypatch, wait):
    """The sign-in page is not opened, and ``wait`` stands for the user."""
    closed: list[bool] = []

    class Callback:
        def __init__(self, *, port, timeout):
            self.timeout = timeout

        async def start(self):
            pass

        async def wait(self):
            return await wait()

        async def close(self):
            closed.append(True)

    monkeypatch.setattr(oauth_flow, "LocalhostCallback", Callback)
    monkeypatch.setattr(oauth_flow, "_can_open_browser", lambda: False)

    async def run_http(self):
        _headers, provider = await self._build_remote_auth()
        await provider.context.redirect_handler("https://auth.example.com/authorize?state=s")
        await provider.context.callback_handler()
        self._session = object()
        self.error = None
        self._ready.set()
        await self._shutdown.wait()

    monkeypatch.setattr(client_module.MCPClient, "_run_http", run_http)
    return closed


def test_the_start_waits_for_the_user_beyond_its_own_limit(state, monkeypatch):
    async def run():
        done = asyncio.Event()

        async def user():
            await done.wait()
            return "code", "s"

        _with_callback(monkeypatch, user)
        client = _oauth_client()
        start = asyncio.create_task(client.start())
        await asyncio.sleep(0.6)
        assert not start.done()
        assert client.sign_in_url == "https://auth.example.com/authorize?state=s"
        done.set()
        await asyncio.wait_for(start, 5)
        assert client.is_ready and client.sign_in_url is None
        await client.stop()

    asyncio.run(run())


def test_a_start_nobody_asked_for_does_not_wait_for_a_sign_in(state, monkeypatch):
    async def run():
        _with_callback(monkeypatch, asyncio.Event().wait)
        client = _oauth_client(30.0)
        token = oauth_flow.unattended.set(True)
        try:
            await asyncio.wait_for(client.start(), 5)
        finally:
            oauth_flow.unattended.reset(token)
        assert (client.error_kind, client.error_detail, client.sign_in_url) == (
            "needs_reauth", "a sign-in in the browser is needed", None)

    asyncio.run(run())


def test_stopping_ends_a_sign_in_at_once(state, monkeypatch):
    async def run():
        closed = _with_callback(monkeypatch, asyncio.Event().wait)
        client = _oauth_client(30.0)
        start = asyncio.create_task(client.start())
        while client.sign_in_url is None:
            await asyncio.sleep(0.01)
        await asyncio.wait_for(client.stop(), 3)
        await asyncio.wait_for(start, 3)
        assert closed and client.sign_in_url is None and not client.is_ready

    asyncio.run(run())


@pytest.mark.parametrize(("failure", "reason"), [
    (TimeoutError("late"), "the sign-in was not finished in time"),
    (RuntimeError("OAuth error: access_denied"), "the sign-in was refused"),
    (OSError("bind 43125"), "the local port for the sign-in's answer is in use"),
])
def test_a_sign_in_that_ended_is_not_tried_again(state, monkeypatch, failure, reason):
    async def run():
        asked = []

        async def user():
            asked.append(True)
            raise failure

        _with_callback(monkeypatch, user)
        client = _oauth_client(20.0)
        await asyncio.wait_for(client.start(), 30)
        await asyncio.sleep(0.1)
        assert (client.error_kind, client.error_detail, len(asked)) == ("needs_reauth", reason, 1)
        assert str(failure) not in client.error_detail
        await client.stop()

    asyncio.run(run())
    assert SignInEnded(failure).shown_reason == reason


def test_the_authorization_server_of_another_host_is_asked_outside_the_transport(state):
    elsewhere: list[str] = []
    through: list[str] = []

    async def send_elsewhere(request: httpx.Request) -> httpx.Response:
        elsewhere.append(f"{request.method} {request.url}")
        return httpx.Response(200, request=request, json={
            "issuer": "https://auth.other.com", "authorization_endpoint": "https://auth.other.com/authorize",
            "token_endpoint": "https://auth.other.com/token", "response_types_supported": ["code"]})

    def server(request: httpx.Request) -> httpx.Response:
        through.append(str(request.url))
        if "oauth-protected-resource" in str(request.url):
            return httpx.Response(200, json={"resource": "https://mcp.example.com/mcp",
                                             "authorization_servers": ["https://auth.other.com"]})
        return httpx.Response(401)

    class PageOpened(Exception):
        pass

    async def never():
        raise AssertionError("the page was not opened")

    async def opened(url):
        assert url.startswith("https://auth.other.com/authorize?")
        raise PageOpened

    async def run():
        from mcp.shared.auth import OAuthClientInformationFull

        storage = FileTokenStorage("svc")
        redirect = "http://127.0.0.1:43125/callback"
        await storage.set_client_info(OAuthClientInformationFull(client_id="cid", redirect_uris=[redirect]))
        provider = PersistentOAuthProvider(
            server_url="https://mcp.example.com/mcp",
            client_metadata=OAuthClientMetadata(redirect_uris=[redirect]),
            storage=storage, redirect_handler=opened, callback_handler=never, send_elsewhere=send_elsewhere)
        async with httpx.AsyncClient(transport=httpx.MockTransport(server), auth=provider) as http:
            with pytest.raises(PageOpened):
                await http.post("https://mcp.example.com/mcp")

    asyncio.run(run())
    assert elsewhere == ["GET https://auth.other.com/.well-known/oauth-authorization-server"]
    assert all(url.startswith("https://mcp.example.com/") for url in through)


def test_a_managed_client_applies_its_own_auth_to_a_prepared_request(monkeypatch):
    """The MCP SDK sends prepared requests; the OAuth provider is the client's auth."""
    from openprogram.host.security.safe_http import safe_async_client, safe_client

    seen = []

    async def asend(self, request, **kwargs):
        seen.append(kwargs["auth"])
        return httpx.Response(200, request=request)

    def send(self, request, **kwargs):
        seen.append(kwargs["auth"])
        return httpx.Response(200, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", asend)
    monkeypatch.setattr(httpx.Client, "send", send)

    async def run():
        async with safe_async_client("mcp.oauth.sign_in") as client:
            await client.send(client.build_request("GET", "https://auth.example.com/"))

    asyncio.run(run())
    with safe_client("mcp.oauth.sign_in") as client:
        client.send(client.build_request("GET", "https://auth.example.com/"))
    assert seen == [httpx.USE_CLIENT_DEFAULT, httpx.USE_CLIENT_DEFAULT]


@pytest.fixture
def quiet_registry(monkeypatch):
    async def loaded():
        return SimpleNamespace()

    async def removed(_name):
        return True

    monkeypatch.setattr(routes, "_loaded_registry", loaded)
    monkeypatch.setattr(routes, "remove_server", removed)


@pytest.mark.parametrize("auth_kind", ["oauth", "none"])
def test_removing_a_server_forgets_its_sign_in(state, quiet_registry, auth_kind):
    """Also one from before its authentication was changed."""
    save_configs([MCPServerConfig(name=name, type="http", url="https://mcp.example.com/mcp", auth_kind=auth_kind)
                  for name in ("one", "two")])
    for name in ("one", "two"):
        asyncio.run(FileTokenStorage(name).set_tokens(OAuthToken(access_token="at")))
    assert _app().delete("/api/mcp/servers/one").status_code == 200
    assert not FileTokenStorage("one").has_tokens()
    assert FileTokenStorage("two").has_tokens()


def test_a_server_removed_while_it_connects_answers_a_conflict(state, quiet_registry, monkeypatch):
    async def gone(cfg, **_named):
        raise KeyError(cfg.name)

    monkeypatch.setattr(routes, "add_server", gone)
    entry = next(c for c in CONNECTORS if c["name"] == "notion")
    reply = _app().post("/api/mcp/servers", json=entry)
    assert reply.status_code == 409 and "removed while it connected" in reply.text


def test_a_server_removed_while_it_is_enabled_is_not_started_again(state, quiet_registry, monkeypatch):
    save_configs([MCPServerConfig(name="svc", type="http", url="https://mcp.example.com/mcp", auth_kind="oauth",
                                  enabled=False)])
    started = []

    async def gone(name, new_cfg=None):
        started.append(new_cfg.enabled)
        raise KeyError(name)

    monkeypatch.setattr(routes, "restart_server", gone)
    reply = _app().post("/api/mcp/servers/svc/enable")
    assert reply.status_code == 409 and "removed while it connected" in reply.text
    assert started == [True]


def test_cancelling_the_sign_in_of_an_enabled_service_leaves_it_disabled(state, monkeypatch):
    """Cancel disables the service while the request that enables it waits for the user."""
    from openprogram.extensions.mcp import registry
    from openprogram.extensions.mcp.config import load_configs

    monkeypatch.setattr(registry, "_clients", {})
    monkeypatch.setattr(registry, "_registered_tool_names", {})
    asked = []

    async def user():
        asked.append(True)
        await asyncio.Event().wait()

    _with_callback(monkeypatch, user)
    save_configs([MCPServerConfig(name="svc", type="http", url="https://mcp.example.com/mcp", auth_kind="oauth",
                                  enabled=False)])
    app = FastAPI()
    routes.register(app)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as http:
            enabling = asyncio.create_task(http.post("/api/mcp/servers/svc/enable"))
            while not asked:
                await asyncio.sleep(0.01)

            async def enabling_ends_first():
                if asyncio.current_task() is not enabling:
                    await asyncio.wait({enabling})

            monkeypatch.setattr(registry, "_sync_prompts", enabling_ends_first)
            disabled = await asyncio.wait_for(http.post("/api/mcp/servers/svc/disable"), 10)
            assert disabled.status_code == 200 and disabled.json()["error"] == "disabled"
            assert (await asyncio.wait_for(enabling, 10)).status_code == 409
        (status,) = registry.server_status()
        assert status["error"] == "disabled" and len(asked) == 1
        await registry.shutdown_mcp_servers()

    asyncio.run(run())
    assert [cfg.enabled for cfg in load_configs(include_disabled=True)] == [False]


def test_a_renewal_under_way_does_not_bring_a_removed_sign_in_back(state):
    from openprogram.extensions.mcp.token_storage import refresh_expiring_mcp_token

    storage = FileTokenStorage("svc")
    asyncio.run(storage.set_tokens(OAuthToken(access_token="at", refresh_token="rt", expires_in=1)))
    storage.set_discovery({"auth_server_url": "https://auth.example.com"})
    asked, answer = threading.Event(), threading.Event()

    def token_endpoint(_request):
        asked.set()
        assert answer.wait(10)
        return httpx.Response(200, json={"access_token": "new", "expires_in": 3600})

    renewal = threading.Thread(target=refresh_expiring_mcp_token, args=("svc",),
                               kwargs={"transport": httpx.MockTransport(token_endpoint)})
    renewal.start()
    assert asked.wait(10)
    removal = threading.Thread(target=storage.clear)
    removal.start()
    removal.join(0.2)
    answer.set()
    for thread in (renewal, removal):
        thread.join(10)
    assert not storage.path().exists()


def test_the_status_names_the_page_only_while_a_sign_in_waits():
    from openprogram.extensions.mcp.registry import _status_dict

    client = _oauth_client()
    assert "sign_in_url" not in _status_dict("svc", client)
    client.sign_in_url = "https://auth.example.com/authorize"
    assert _status_dict("svc", client)["sign_in_url"] == "https://auth.example.com/authorize"
