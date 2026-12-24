"""Agent accounts, refused reasoning efforts, OpenRouter upstreams, native web
search rows, side routes, held turns, Codex's image drawer, network timing
and the gateway's own MCP servers in the agents' configs, after
yetone/magpie's ``agent_accounts_test.go``, ``effort_accounts_test.go``,
``openrouter_upstream_test.go``, ``search_native_test.go``,
``media_route_test.go``, ``unrouted_test.go``, ``drawing_route_test.go``,
``nettrace_test.go`` and ``mcp_on_test.go`` (MIT License)."""
from __future__ import annotations

import asyncio
import json
import time
import tomllib
from types import SimpleNamespace

import pytest

from openprogram.models.auth import held_accounts, selection
from openprogram.models.auth.credential_provider import CredentialProvider, set_credential_provider_for_testing
from openprogram.models.auth.store import AuthStore, set_store_for_testing
from openprogram.models.auth.selection import NoUsableCredential
from openprogram.models.auth.types import Credential, CredentialData
from openprogram.models.providers.failures.errors import LLMError
from openprogram.models.providers.streaming import credential_failover
from openprogram.models.providers.types import (
    AssistantMessage, EventDone, EventStart, Model, ServerToolUse, SimpleStreamOptions, TextContent,
)

P = "testprov"


@pytest.fixture
def store(tmp_path, monkeypatch):
    from openprogram.state.store.session.session_store import SessionStore
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "data"))
    value = AuthStore(root=tmp_path / "state")
    set_store_for_testing(value)
    set_credential_provider_for_testing(CredentialProvider(store=value))
    sessions = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.state.store.session.session_store.shared._default_store",
                        sessions, raising=False)
    value.sessions = sessions

    async def no_sleep(_s):
        return None
    monkeypatch.setattr(credential_failover.asyncio, "sleep", no_sleep)
    selection.forget_bindings()
    held_accounts.forget_effort_refusals()
    yield value
    held_accounts.forget_effort_refusals()
    selection.forget_bindings()
    set_store_for_testing(None)
    set_credential_provider_for_testing(None)


def _key(store, label: str) -> Credential:
    return store.add_credential(Credential(
        provider_id=P, kind="api_key", label=label,
        payload=CredentialData(kind="api_key", auth_value=f"sk-{label}-0123456789")))


def _account(store, label: str) -> Credential:
    return store.add_credential(Credential(
        provider_id=P, kind="oauth", label=label,
        payload=CredentialData(kind="oauth", auth_value=f"token-{label}",
                               data={"refresh_token": "r", "expires_at_ms": int(time.time() * 1000) + 3600_000})))


class _Http(Exception):
    def __init__(self, status: int, text: str):
        super().__init__(text)
        self.status_code = status


def _model() -> Model:
    return Model(id="m1", name="m1", api="openai-completions", provider=P, base_url="http://127.0.0.1:9")


def _attempt(failures: dict[str, list[BaseException]], seen: list[str]):
    def attempt(opts):
        async def run():
            seen.append(opts.credential.label)
            queue = failures.get(opts.credential.label) or []
            if queue:
                raise queue.pop(0)
            yield EventStart(partial=AssistantMessage.empty(_model()))
            message = AssistantMessage.empty(_model())
            message.stop_reason = "stop"
            yield EventDone(reason="stop", message=message)
        return run()
    return attempt


def _run(attempt, **opts):
    async def go():
        return [e async for e in credential_failover.with_credential(_model(), SimpleStreamOptions(**opts), attempt)]
    return asyncio.run(go())


REFUSED = ('{"error": {"message": "Unsupported value: \'xhigh\' is not supported with this model. Supported '
           'values are: \'low\', \'medium\'.", "param": "reasoning.effort", "code": "unsupported_value"}}')


# Refused efforts (effort_accounts.go)

def test_a_refusal_of_the_level_is_read_as_magpie_reads_it() -> None:
    assert held_accounts.effort_refused(REFUSED, "xhigh") == (["low", "medium"], True)
    # the same words about another parameter are no refusal of the level
    other = REFUSED.replace("reasoning.effort", "temperature")
    assert held_accounts.effort_refused(other, "xhigh")[1] is False
    assert held_accounts.effort_refused("reasoning effort 'max' is not supported", "max")[1] is True
    assert held_accounts.effort_refused("the model is overloaded", "high")[1] is False


def test_a_sign_in_that_refuses_the_level_hands_on_and_is_remembered(store) -> None:
    a, b = _account(store, "a"), _account(store, "b")
    seen: list[str] = []
    events = _run(_attempt({"a": [_Http(400, REFUSED)]}, seen), reasoning="xhigh")
    assert seen == ["a", "b"] and events[-1].message.credential_id == b.id
    # not cooled: the plan's limit, not the account's fault
    assert store.find(P, a.id).status == "ready"
    assert held_accounts.refused_efforts(P, a.id) == {"m1": ["xhigh"]}
    assert not held_accounts.takes_effort(P, a.id, "m1", "xhigh") and held_accounts.takes_effort(P, a.id, "m1", "low")
    # next time the one that takes the level is asked first
    assert selection.choose(P, "m1", record=False, effort="xhigh").id == b.id
    assert selection.choose(P, "m1", record=False, effort="low").id == a.id


def test_no_account_left_that_takes_the_level_says_which_it_takes(store) -> None:
    _account(store, "a")
    seen: list[str] = []
    with pytest.raises(LLMError) as raised:
        _run(_attempt({"a": [_Http(400, REFUSED)]}, seen), reasoning="xhigh")
    assert "(it takes low, medium)" in str(raised.value) and "pick a lower effort" in str(raised.value)


def test_a_key_is_never_held_to_a_level(store) -> None:
    k = _key(store, "k")
    held_accounts.note_effort_refused(P, k.id, "m1", "xhigh", ["low"])
    assert selection.choose(P, "m1", record=False, effort="xhigh").id == k.id


# Agent accounts (agent_accounts.go)

def test_an_agent_held_to_a_key_uses_it_alone(store) -> None:
    from openprogram.models.gateway import agent_accounts
    a, b = _key(store, "a"), _key(store, "b")
    assert agent_accounts.set_agent_account(P, "Codex", "b") == {"codex": b.id}
    assert agent_accounts.agent_accounts("codex") == {P: b.id}
    assert agent_accounts.agents_on(P, b.id) == ["codex"]
    with agent_accounts.hold("codex"):
        assert selection.choose(P, record=False).id == b.id
        # resting: the agent is told so, never sent on another key
        selection.mark(P, b.id, "cooling", until_ms=int(time.time() * 1000) + 60_000)
        with pytest.raises(NoUsableCredential, match="codex is set to use"):
            selection.choose(P, record=False)
    # another agent, or none, uses every key as before
    with agent_accounts.hold("claude_code"):
        assert selection.choose(P, record=False).id == a.id
    with pytest.raises(agent_accounts.AgentAccountError):
        agent_accounts.set_agent_account(P, "codex", "nope")
    agent_accounts.set_agent_account(P, "codex_cli", a.id)
    with agent_accounts.hold("codex_cli"):
        assert selection.choose(P, record=False).id == a.id
    assert agent_accounts.set_agent_account(P, "codex", "") == {"codex_cli": a.id}


def test_the_accounts_list_tells_each_ones_agents_and_refused_levels(store, monkeypatch) -> None:
    from openprogram.models.gateway import agent_accounts, conversion, status
    from openprogram.models.listing import provider_status
    a = _account(store, "a")
    agent_accounts.set_agent_account(P, "claude_code", a.id)
    held_accounts.note_effort_refused(P, a.id, "m1", "max", ["low", "high"])
    monkeypatch.setattr(provider_status, "connected_providers", lambda: [{"id": P, "label": "T", "enabled": True}])
    monkeypatch.setattr(provider_status, "keys_of", lambda pid: [
        {"credential_id": a.id, "kind": "oauth", "account": "a", "email": "", "enabled": True}])
    monkeypatch.setattr(provider_status, "is_subscription", lambda pid: False)
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [])
    row = status.accounts()[0]
    assert row["pin"] == f"{P}/{a.id}" and row["agents"] == ["claude_code"]
    assert row["refused_efforts"] == {"m1": ["max"]}


def test_the_picks_are_set_through_the_gateways_api(store, monkeypatch) -> None:
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    from openprogram.interfaces.server.routes import gateway
    b = _key(store, "b")
    monkeypatch.setattr("openprogram.models.providers.settings.storage._resolve_base_url",
                        lambda pid: "https://openrouter.ai/api/v1")
    app = FastAPI()
    gateway.register(app)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        put = client.put("/api/gateway/agent-accounts", json={"provider": P, "agent": "codex", "account": "b"})
        assert put.status_code == 200 and put.json()["agents"] == {"codex": b.id}
        assert client.get("/api/gateway/agent-accounts").json()["providers"] == {P: {"codex": b.id}}
        assert client.put("/api/gateway/agent-accounts", json={"provider": P, "agent": "codex",
                                                                "account": "nope"}).status_code == 400
        put = client.put("/api/gateway/model-upstreams", json={"model": "openrouter/qwen/qwen3", "upstream": "groq"})
        assert put.json()["upstreams"] == {"qwen/qwen3": "groq"}
        assert client.get("/api/gateway/model-upstreams").json()["upstreams"] == {"openrouter": {"qwen/qwen3": "groq"}}


# OpenRouter upstreams (openrouter_upstream.go)

def test_a_model_is_sent_to_the_upstream_picked_for_it(store, monkeypatch) -> None:
    from openprogram.models.gateway import openrouter_upstream as up
    monkeypatch.setattr("openprogram.models.providers.settings.storage._resolve_base_url",
                        lambda pid: "https://openrouter.ai/api/v1" if pid == "openrouter" else "https://x.test")
    assert up.clean("Auto") == "" and up.clean("DeepInfra/FP4") == "deepinfra/fp4"
    with pytest.raises(up.UpstreamError):
        up.clean("not a slug!")
    with pytest.raises(up.UpstreamError, match="not OpenRouter"):
        up.set_model_upstream("deepseek/chat", "deepinfra")
    assert up.set_model_upstream("openrouter/qwen/qwen3", "deepinfra") == {"qwen/qwen3": "deepinfra"}
    model = SimpleNamespace(provider="openrouter", id="qwen/qwen3", base_url="https://openrouter.ai/api/v1")
    hook = up.on_payload(lambda params, m: {**params, "seen": True})
    sent = hook({"model": "qwen/qwen3"}, model)
    assert sent["seen"] and sent["extra_body"]["provider"] == {"order": ["deepinfra"], "allow_fallbacks": False}
    # one that names its own provider routing, or another model, is left as it is
    assert up.with_upstream({"extra_body": {"provider": {"sort": "price"}}}, model) is None
    assert up.with_upstream({}, SimpleNamespace(provider="openrouter", id="x", base_url=model.base_url)) is None

    async def later(params, m):
        return {**params, "late": True}
    sent = asyncio.run(up.on_payload(later)({}, model))
    assert sent["late"] and sent["extra_body"]["provider"]["order"] == ["deepinfra"]
    assert up.set_model_upstream("openrouter/qwen/qwen3", "") == {}


# Native web search rows (search_native.go)

def test_each_native_search_is_a_row_of_its_own(tmp_path, monkeypatch) -> None:
    from openprogram.models.gateway import search_native, status
    from openprogram.models.usage import ledger as ledger_module
    fresh = ledger_module.UsageLedger(tmp_path / "usage.db")
    monkeypatch.setattr(ledger_module, "default_ledger", fresh)
    monkeypatch.setattr(status, "_ledger", lambda: fresh, raising=False)
    message = AssistantMessage(content=[
        TextContent(text="found"),
        ServerToolUse(id="ws1", name="web_search", input={"query": "q"}),
        ServerToolUse(id="ws1", name="web_search"),
        ServerToolUse(id="ws2", name="web_search"),
        ServerToolUse(id="x", name="code_execution"),
    ], api="anthropic-messages", provider="anthropic", model="claude-x", timestamp=0)
    assert search_native.count(message) == 2
    assert search_native.record(message, agent="claude_code", provider="anthropic", model="claude-x") == 2
    assert len(search_native.rows(50, agent="a", provider="p", model="m")) == search_native.MAX_ROWS
    page = status.usage_requests({"kind": "web_search"})
    assert [(r["kind"], r["agent"], r["total"], r["cost"]) for r in page["data"]] == [
        ("web_search", "claude_code", 0, 0.0)] * 2


# Side routes and a session's latest route (media_route.go, session_route.go)

def test_a_side_request_is_one_route_of_its_kind() -> None:
    from openprogram.models.gateway import trace
    trace.default.reset()
    with trace.side({"x-claude-code-session-id": "s-9"}, "codex", "openprogram:openai/gpt-image-2", "image") as side:
        side.served("openai", "gpt-image-2")
    route = trace.default.latest("s-9")[1]
    assert route.kind == "image" and route.done and route.status == 200 and route.tries[0].model == "openai/gpt-image-2"
    told = trace.session_route(route)
    assert told["kind"] == "image"
    with pytest.raises(ValueError):
        with trace.side({"session_id": "s-10"}, "codex", "x/y", "embedding"):
            raise ValueError("boom")
    assert trace.default.latest("s-10")[1].status == 502
    seq, latest = asyncio.run(trace.default.session_latest("s-9"))
    assert seq == route.seq and latest["id"] == route.id
    trace.default.reset()


# Held turns (unrouted.go)

def _request(path: str):
    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}
    return SimpleNamespace(url=SimpleNamespace(path=path), headers={"session_id": "s-held"}, _receive=receive)


def test_a_turn_held_before_routing_is_shown_then_stopped(tmp_path, monkeypatch) -> None:
    from openprogram.models.gateway import trace, unrouted
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(unrouted, "SHOW", 0.05)
    monkeypatch.setattr(unrouted, "UNKNOWN", 0.3)
    trace.default.reset()
    answered: list[tuple[int, str]] = []

    async def stuck():
        unrouted.note_asked("deepseek/chat")
        await asyncio.sleep(5)

    def answer(status, text):
        answered.append((status, text))
        return status

    assert asyncio.run(unrouted.watch(_request("/gateway/openai/v1/chat/completions"), "codex", stuck, answer)) == 504
    assert answered[0][0] == 504 and "without routing it" in answered[0][1]
    route = trace.default.latest("s-held")[1]
    assert route.provider == "openprogram" and route.status == 504 and route.held.startswith("held-")
    assert (unrouted.held_dir() / route.held).is_file()

    # one routed in time: its stand-in goes and its own answer is the request's
    trace.default.reset()

    async def routed():
        await asyncio.sleep(0.1)
        unrouted.routed()
        return "served"
    assert asyncio.run(unrouted.watch(_request("/gateway/anthropic/v1/messages"), "codex", routed, answer)) == "served"
    assert trace.default.latest("s-held")[1] is None and len(answered) == 1
    # a path that is no turn is not watched
    assert not unrouted.watched("/gateway/openai/v1/embeddings")
    trace.default.reset()


# Codex's image tool (drawing_route.go)

@pytest.mark.parametrize("agent", ["codex", "codex_cli"])
def test_codex_draws_on_the_provider_that_served_its_turn(monkeypatch, agent) -> None:
    from openprogram.models.gateway import drawing_route, image_models, media, trace
    trace.default.reset()
    monkeypatch.setattr(media, "media_models", lambda kind: [
        {"id": "relay/openai/gpt-image-2", "provider": "relay", "model": "openai/gpt-image-2"},
        {"id": "xai/grok-imagine-image", "provider": "xai", "model": "grok-imagine-image"}])
    monkeypatch.setattr(image_models, "drawer", lambda: "xai/grok-imagine-image")
    trace.note_turn("t-1")
    route = trace.default.begin(agent, "relay/gpt-6", "relay", session="s-c", turn="t-1")
    trace.default.start_try(route, "relay/gpt-6")
    trace.default.finish(route, 200)
    headers = {drawing_route.TURN_HEADER: "t-1"}
    assert drawing_route.drawing_model(agent, headers, "gpt-image-2") == "relay/openai/gpt-image-2"
    # a turn that failed, or another agent's request, or a named provider
    failed = trace.default.begin(agent, "relay/gpt-6", "relay", turn="t-2")
    trace.default.finish(failed, 502, "down")
    assert drawing_route.drawing_model(agent, {drawing_route.TURN_HEADER: "t-2"}, "gpt-image-2") == \
        "xai/grok-imagine-image"
    assert drawing_route.drawing_model("claude_code", headers, "gpt-image-2") == "gpt-image-2"
    assert drawing_route.drawing_model(agent, headers, "openai/gpt-image-1") == "openai/gpt-image-1"
    assert drawing_route.draws_family([{"model": "openai/gpt-image-1"}], "gpt-image-2")
    trace.default.reset()


# Network timing (nettrace.go)

def test_a_requests_network_times_go_on_its_try() -> None:
    from openprogram.host.security import safe_http
    from openprogram.models.gateway import trace
    clock = safe_http._NetClock("provider.native_api")
    clock.dns = 3.0
    names = ["connection.connect_tcp.started", "connection.connect_tcp.complete", "connection.start_tls.started",
             "connection.start_tls.complete", "http11.send_request_headers.started",
             "http11.send_request_body.complete", "http11.receive_response_headers.complete"]

    async def told():
        for name in names:
            await clock.atrace(name, {})
            await asyncio.sleep(0.002)
    asyncio.run(told())
    timing = clock.timing()
    assert timing.dns == 3.0 and not timing.reused
    assert all(v is not None and v >= 0 for v in (timing.connect, timing.tls, timing.send, timing.wait, timing.head))
    trace.default.reset()
    route = trace.default.begin("codex", "p/m", "p")
    trace.default.start_try(route, "p/m")
    trace.default.network(route, timing)
    trace.default.network(route, SimpleNamespace(started=time.time(), head=1.0, reused=True))
    net = route.tries[0].wire()["net"]
    assert net["asks"] == 2 and "before" in net and net["reused"] is True and "own" in net
    trace.default.reset()


# The gateway's own MCP servers in an agent's config (mcp_on.go)

@pytest.fixture
def given(monkeypatch):
    from openprogram.models.gateway.agents import own_mcp
    monkeypatch.setattr(own_mcp, "served", lambda name: True)
    return own_mcp


def test_claude_code_is_given_its_picked_servers_and_they_go_on_disconnect(tmp_path, monkeypatch, given) -> None:
    from tests.component.providers.gateway.test_agent_claude_code_env import ROWS, _off, _on
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr("openprogram.models.gateway.address.worker_base_url", lambda stable=False: "http://127.0.0.1:18100")
    monkeypatch.setattr("openprogram.models.gateway.conversion.enabled_model_refs", lambda: [dict(r) for r in ROWS])
    monkeypatch.setattr("openprogram.models.gateway.agents.base.app_bundles", lambda app: [])
    (home / ".claude").mkdir(parents=True)
    mine = {"hasCompletedOnboarding": True, "mcpServers": {"mine": {"command": "x"}}}
    (home / ".claude.json").write_text(json.dumps(mine))
    given.pick("claude_code", ["image", "memory"])
    _on()
    doc = json.loads((home / ".claude.json").read_text())
    servers = doc["mcpServers"]
    assert set(servers) == {"mine", "openprogram-image", "openprogram-memory"}
    assert servers["openprogram-image"]["url"].startswith("http://127.0.0.1:18100")
    assert servers["openprogram-image"]["headers"]["Authorization"].startswith("Bearer ")
    # unpicked: gone at the next wiring, not at disconnect
    given.pick("claude_code", ["image"])
    _on()
    assert set(json.loads((home / ".claude.json").read_text())["mcpServers"]) == {"mine", "openprogram-image"}
    _off()
    assert json.loads((home / ".claude.json").read_text()) == mine


def test_codex_is_given_its_picked_servers_as_tables(tmp_path, monkeypatch, given) -> None:
    from openprogram.models.gateway.codex import app as codex_app
    from openprogram.models.gateway.agents import codex as codex_agent
    from openprogram.models.gateway.agents import engine
    root = tmp_path
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr("openprogram.models.gateway.address.worker_base_url", lambda stable=False: "http://127.0.0.1:18100")
    (tmp_path / "codex").mkdir()
    monkeypatch.setattr(codex_app, "base_instructions", lambda _versions: "You are Codex.")
    monkeypatch.setattr(codex_app, "restart_app", lambda home: None)
    monkeypatch.setattr(codex_app, "chatgpt_signed_in", lambda home: (False, True))
    monkeypatch.setattr(codex_app, "move_history", lambda *a: 0)
    monkeypatch.setattr("openprogram.models.gateway.conversion.enabled_model_refs", lambda: [
        {"id": "deepseek/deepseek-chat", "name": "DeepSeek Chat", "provider": "deepseek", "context_window": 128000}])
    monkeypatch.setattr(codex_agent, "codex_readers", lambda: [codex_agent.CodexReader("cli", "0.170.0")])
    config = root / "codex" / "config.toml"
    mine = '[mcp_servers.mine]\ncommand = "x"\n'
    config.write_text(mine)
    given.pick("codex", ["web-search", "sessions"])
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    tables = tomllib.loads(config.read_text())["mcp_servers"]
    assert set(tables) == {"mine", "openprogram-web-search", "openprogram-sessions"}
    assert tables["openprogram-sessions"]["http_headers"]["Authorization"].startswith("Bearer ")
    given.pick("codex", ["sessions"])
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    assert set(tomllib.loads(config.read_text())["mcp_servers"]) == {"mine", "openprogram-sessions"}
    engine.disconnect("codex")
    # the provider table stays for Codex's threads on it; the servers go
    assert tomllib.loads(config.read_text())["mcp_servers"] == tomllib.loads(mine)["mcp_servers"]


# OpenProgram's own requests (agent_accounts.go, OwnAgent)

def test_openprograms_own_requests_are_held_to_its_pick(store) -> None:
    from openprogram.models.gateway import agent_accounts
    a, b = _key(store, "a"), _key(store, "b")
    agent_accounts.set_agent_account(P, "openprogram", "b")
    # no agent's request: OpenProgram's own, on its pick alone
    assert selection.choose(P, record=False).id == b.id
    selection.mark(P, b.id, "cooling", until_ms=int(time.time() * 1000) + 60_000)
    with pytest.raises(NoUsableCredential, match="OpenProgram's own requests are set to use"):
        selection.choose(P, record=False)
    selection.clear(P, b.id)
    # a conversation's own pin is kept over it
    store.sessions.create_session("s1", "main")
    assert selection.set_pin("s1", P, a.id) is True
    assert selection.choose(P, session_id="s1", record=False).id == a.id
    # an agent's request is the agent's, even with none picked for it, until
    # OpenProgram asks something of its own for it
    with agent_accounts.hold("codex"):
        assert selection.choose(P, record=False).id == a.id
        with agent_accounts.own():
            assert selection.choose(P, record=False).id == b.id


def test_a_gateway_request_is_held_to_its_agent_to_the_end(store) -> None:
    from openprogram.models.auth.held_accounts import held
    from openprogram.models.gateway import agent_accounts
    b = _key(store, "b")
    agent_accounts.set_agent_account(P, "codex", "b")

    async def request():
        agent_accounts.hold_request("codex")

        async def later():
            return held(P)
        return await asyncio.ensure_future(later())
    assert asyncio.run(request()) == ("codex", b.id)
    assert held(P) == ("", "")


# Masking before routing (unrouted.go noteMasking, redact_phase.go)

def test_masking_counts_toward_neither_limit(tmp_path, monkeypatch) -> None:
    from openprogram.models.gateway import trace, unrouted
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(unrouted, "SHOW", 0.05)
    monkeypatch.setattr(unrouted, "UNKNOWN", 0.3)
    monkeypatch.setattr(unrouted, "MOST", 0.3)
    trace.default.reset()
    answered: list[int] = []
    seen: list[dict] = []

    async def masked_long():
        done = unrouted.note_masking()
        await asyncio.sleep(0.6)
        seen.append(trace.activity_of(trace.default.latest("s-held")[1]))
        done()
        unrouted.routed()
        return "served"

    got = asyncio.run(unrouted.watch(_request("/gateway/openai/v1/responses"), "codex", masked_long,
                                     lambda status, text: answered.append(status)))
    assert got == "served" and answered == [] and seen[0]["phase"] == trace.REDACT
    assert "while masking it" in unrouted.message(130, masking=True)
    trace.default.reset()


def test_a_request_is_masked_before_routing_and_its_reply_restored(monkeypatch) -> None:
    from openprogram.models.gateway import masking
    from openprogram.models.providers.request_hygiene import redaction
    from openprogram.models.providers.types import Context, EventTextDelta, EventTextEnd, EventTextStart, UserMessage
    secret = "sk-ant-api03-" + "Zk4vQ9tLw2Rb7XcN" * 3
    monkeypatch.setattr(redaction, "_placeholder_key", lambda: b"k" * 32)
    context = Context(messages=[UserMessage(content=f"my key is {secret}", timestamp=0)])
    monkeypatch.setattr(redaction, "redaction_enabled", lambda: False)
    assert asyncio.run(masking.masked(context)) == (context, None)
    monkeypatch.setattr(redaction, "redaction_enabled", lambda: True)
    sent, vault = asyncio.run(masking.masked(context))
    assert secret not in sent.messages[0].content and vault
    raw, kept = asyncio.run(masking.masked_json({"input": [{"role": "user", "content": f"my key is {secret}"}]}, "codex"))
    assert secret not in str(raw) and kept
    placeholder = sent.messages[0].content.split("is ")[1]

    async def upstream():
        partial = AssistantMessage.empty(_model())
        yield EventTextStart(content_index=0, partial=partial)
        yield EventTextDelta(content_index=0, delta=f"it was {placeholder}", partial=partial)
        yield EventTextEnd(content_index=0, content=f"it was {placeholder}", partial=partial)
        done = AssistantMessage.empty(_model())
        done.content = [TextContent(text=f"it was {placeholder}")]
        yield EventDone(reason="stop", message=done)

    async def read():
        return [e async for e in masking.restored(upstream(), vault)]
    events = asyncio.run(read())
    said = "".join(e.delta for e in events if getattr(e, "type", "") == "text_delta")
    assert said == f"it was {secret}" and events[-1].message.content[0].text == f"it was {secret}"


# Network timing on the sync transport too (nettrace.go)

def test_both_managed_transports_tell_their_network_times() -> None:
    from openprogram.host.security.safe_http import observing_network, safe_async_client, safe_client
    from tests.component.security.test_safe_http_transport import _RecordingHTTPServer, _security
    server = _RecordingHTTPServer()
    told: list = []
    try:
        url = f"http://safe.test:{server.port}/resource"
        with observing_network(told.append):
            with safe_client("runtime.local_probe", configured_origin=url,
                             security=_security(lambda host, port: ("127.0.0.1",))) as client:
                assert client.get(url).text == "ok"

            async def go():
                async with safe_async_client("runtime.local_probe", configured_origin=url,
                                             security=_security(lambda host, port: ("127.0.0.1",))) as client:
                    return (await client.get(url)).text
            assert asyncio.run(go()) == "ok"
    finally:
        server.close()
    assert len(told) == 2
    for timing in told:
        assert timing.consumer == "runtime.local_probe" and timing.dns is not None
        assert timing.connect is not None and timing.wait is not None and not timing.reused


@pytest.mark.parametrize("scope", ["", "profile"])
def test_shared_codex_upgrade_preserves_model_accounts_and_tools_once(store, monkeypatch, scope):
    from openprogram.models.gateway import agent_accounts, stash
    from openprogram.models.gateway.codex import bindings as codex_bindings
    from openprogram.models.gateway.agents import engine, marks, own_mcp

    monkeypatch.setattr(codex_bindings, "find", lambda _id: SimpleNamespace(installed=lambda: True))
    monkeypatch.setattr(own_mcp, "served", lambda _: True)
    app_key = _key(store, "app")
    agent_accounts.set_agent_account(P, "codex", app_key.id)
    own_mcp.pick("codex", ["tools"])
    values = {"model": "p/old", "scope": scope}
    stash.put("codex", {"values": values, "files": {}})
    connected = []

    def connect(agent_id, picks, **kwargs):
        assert own_mcp.picked(agent_id) == ["tools"]
        assert agent_accounts.agent_accounts(agent_id) == {P: app_key.id}
        connected.append((agent_id, picks))
        stash.put(agent_id, {"values": picks, "files": {}})

    monkeypatch.setattr(engine, "connect", connect)
    monkeypatch.setattr(engine, "disconnect", lambda agent_id, mark: stash.put(agent_id, None))
    assert codex_bindings.migrate_codex_cli()
    assert connected == [("codex_cli", {"model": "p/old"})]
    assert (stash.entry("codex") is None) == (scope == "profile")
    assert marks.codex_split_state()[0]
    assert own_mcp.picked("codex") == ["tools"]
    # Explicit clears and an independent terminal disconnect survive the next boot.
    own_mcp.unpick("codex_cli")
    agent_accounts.set_agent_account(P, "codex_cli", "")
    stash.put("codex_cli", None)
    assert codex_bindings.migrate_codex_cli()
    assert len(connected) == 1
    assert own_mcp.picked("codex_cli") == []
    assert agent_accounts.agent_accounts("codex_cli") == {}


def test_legacy_profile_restore_waits_for_cli_and_never_configures_desktop(store, monkeypatch):
    from openprogram.models.gateway.codex import bindings as codex_bindings
    from openprogram.models.gateway.agents import engine, lifecycle, marks

    values = {"model": "p/old", "scope": "profile"}
    marks.keep_quit_restored({"codex": values})
    present = False
    monkeypatch.setattr(codex_bindings, "find", lambda _id: SimpleNamespace(installed=lambda: present))
    calls = []
    monkeypatch.setattr(engine, "connect", lambda agent_id, picks, **kw: calls.append((agent_id, picks)))
    lifecycle.rewire()
    assert calls == []
    assert marks.codex_split_state() == (False, {"codex": values})
    present = True
    lifecycle.rewire()
    assert calls == [("codex_cli", {"model": "p/old"})]
    assert marks.codex_split_state() == (True, {})
