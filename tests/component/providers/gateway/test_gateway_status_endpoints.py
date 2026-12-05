"""The gateway's agent-facing status routes, after yetone/magpie's tests of the
``/v1/magpie/…`` routes (``internal/gateway/quotas_scope_test.go``,
``quota_reset_hint_test.go``, ``search_quota_test.go``, ``accounts_list_test.go``,
``usage_api_test.go``, ``usage_ingest_test.go``, ``session_route_test.go``,
``route_events_test.go``, ``statusline_test.go``, ``trace_test.go``; MIT License)."""
from __future__ import annotations

import io
import json
import time
from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from tests.component.providers.gateway.test_gateway_protocols import REF, _sse, provider  # noqa: F401

BASE = "/gateway/openai/v1/openprogram"


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    from openprogram.models.gateway import search_quota, trace
    from openprogram.models.usage import ledger as ledger_module
    from openprogram.models.usage import recorder
    from openprogram.models.usage.quota import default_store
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state))
    fresh = ledger_module.UsageLedger(state / "usage.db")
    monkeypatch.setattr(ledger_module, "default_ledger", fresh)
    monkeypatch.setattr(recorder, "default_ledger", fresh)
    default_store.reset()
    trace.default.reset()
    search_quota.forget()
    yield fresh
    default_store.reset()
    trace.default.reset()


@pytest.fixture
def client(provider, ledger) -> Iterator[TestClient]:  # noqa: F811
    from openprogram.interfaces.server.routes import gateway
    app = FastAPI()
    gateway.register(app)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as test_client:
        yield test_client


def _limit(key: str, label: str, used: float, minutes: int, resets: float, now: float):
    from openprogram.models.usage.quota import QuotaLimit
    return QuotaLimit(limit_key=key, label=label, unit="percent", source="endpoint", fetched_at=now,
                      used_fraction=used, window_minutes=minutes, resets_at=resets)


def _harness_call(ledger, provider: str, account: str, ts: float, agent: str = "claude_code", tokens: int = 10):
    from openprogram.models.usage.event import UsageEvent
    ledger.append(UsageEvent(ts=ts, call_kind="harness", call_label=agent, provider=provider, model_id="m",
                             credential_id=account, input_tokens=tokens, output_tokens=1,
                             total_tokens=tokens + 1, cost_total=0.01, cost_source="model_catalog"))


# The routing trace, a session's route and the route-events feed

def test_a_request_is_traced_and_its_session_told_its_route(client, provider, ledger) -> None:  # noqa: F811
    from openprogram.models.gateway import trace
    snap = client.get(BASE + "/route-events/snapshot").json()
    assert snap["active"] == 0 and snap["routes"] == []
    provider.replies.append([("text", "hello")])
    reply = client.post("/gateway/anthropic/v1/messages", headers={"x-claude-code-session-id": "s-1"}, json={
        "model": REF, "max_tokens": 10, "stream": True, "messages": [{"role": "user", "content": "hi"}]})
    assert reply.status_code == 200 and _sse(reply.text)[-1][0] == "message_stop"

    told = client.get(BASE + "/route", params={"session": "s-1"}).json()
    route = told["route"]
    assert told["session"] == "s-1" and told["seq"] > 0
    assert route["asked"] == REF and route["done"] and route["status"] == 200
    assert route["model"] == REF and route["tries"][0]["model"] == REF and route["tries"][0]["done"]
    # the ledger's record of it went on the route: what answered, its tokens
    whole = trace.default.latest("s-1")[1]
    assert whole.tokens == 155 and whole.output == 20 and whole.served == REF
    # a session named by OpenProgram's own header too, and none: a 400
    assert client.get(BASE + "/route", headers={"x-openprogram-session": "s-1"}).json()["route"]["id"] == route["id"]
    assert client.get(BASE + "/route").status_code == 400
    assert client.get(BASE + "/route", params={"session": "other"}).json()["route"] is None
    # waiting past the latest seq ends at the wait's end, unchanged
    started = time.monotonic()
    waited = client.get(BASE + "/route", params={"session": "s-1", "after": told["seq"], "wait": "0.2"}).json()
    assert waited["seq"] == told["seq"] and time.monotonic() - started >= 0.15

    # the feed told each change after the snapshot's cursor, by an allow list
    events = trace.default.activity_after(snap["cursor"])
    kinds = [e["kind"] for e in events]
    assert kinds[0] == "request_started" and kinds[-1] == "request_finished" and "first_content" in kinds
    last = events[-1]["route"]
    assert last["phase"] == "done" and last["provider"] == "gateway-test" and last["model"] == REF
    assert not ({"session", "account", "error"} & set(last))
    # a cursor of another process, or none, asks for a snapshot
    assert client.get(BASE + "/route-events", params={"after": "nope:0"}).status_code == 409
    assert client.get(BASE + "/route-events").json()["error"] == "snapshot_required"


def test_a_failed_request_and_a_retry_are_traced(client, provider, ledger) -> None:  # noqa: F811
    from openprogram.models.gateway import trace
    provider.replies.append([("error", "rate_limit")])
    refused = client.post("/gateway/anthropic/v1/messages", headers={"session_id": "s-2"}, json={
        "model": REF, "max_tokens": 10, "stream": True, "messages": [{"role": "user", "content": "hi"}]})
    assert refused.status_code == 429
    route = trace.default.latest("s-2")[1]
    assert route.done and route.status == 429 and route.failed and route.tries[-1].fail
    # a retry ends the try under way and starts the next, of the same model
    r = trace.default.begin("codex", REF, "gateway-test", session="s-3")
    trace.default.start_try(r, REF)
    trace.default.retried(r, "Switched to OpenAI API: the key is refused on ChatGPT")
    trace.default.first_content(r)
    trace.default.finish(r, 200)
    told = trace.session_route(r)
    assert [t["done"] for t in told["tries"]] == [True, True] and told["tries"][0]["fail"].startswith("Switched")
    assert told["status"] == 200 and trace.activity_of(r)["fallback"] is True
    assert trace.default.totals["rerouted"] == 1 and trace.default.totals["errors"] == 1
    # a request its agent went away from is no failure
    gone = trace.default.begin("codex", REF, "gateway-test")
    trace.default.finish(gone, trace.CANCELED, "the agent went")
    assert not gone.failed and "failed" not in trace.activity_of(gone)


def test_the_trace_is_told_to_this_computer_alone(client, provider, ledger) -> None:  # noqa: F811
    provider.replies.append([("text", "x")])
    client.post("/gateway/openai/v1/chat/completions", json={"model": REF, "messages": [{"role": "user",
                                                                                       "content": "hi"}]})
    whole = client.get(BASE + "/trace").json()
    assert whole["object"] == "trace" and whole["serves"] == "openprogram" and len(whole["routes"]) == 1
    try_ = whole["routes"][0]["tries"][0]
    assert try_["done"] and "own" in try_["net"] and whole["totals"]["requests"] == 1
    assert client.get(BASE + "/trace", params={"after": whole["seq"]}).json()["routes"] == []
    assert client.get(BASE + "/trace", headers={"X-Forwarded-For": "10.0.0.2"}).status_code == 403


def test_the_trace_keeps_sixty_and_tells_the_feed_one_dropped() -> None:
    from openprogram.models.gateway import trace
    t = trace.Trace()
    cursor, _ = t.activity_snapshot()
    first = t.begin("a", "p/m", "p")
    for _ in range(trace.KEEP):
        t.begin("a", "p/m", "p")
    assert first not in t.routes() and len(t.routes()) == trace.KEEP
    assert any(e["kind"] == "request_dropped" and e["route"]["id"] == str(first.id) for e in t.activity_after(cursor))
    assert t.activity_after("x:1") is None


def test_session_headers_follow_magpies_order() -> None:
    from openprogram.models.gateway.trace import session_of
    assert session_of({"x-openprogram-session": "a", "x-claude-code-session-id": "b"}) == "a"
    assert session_of({"x-session-affinity": "c"}) == "c"
    # Grok's summary after a turn has a conv id of its own: no session
    assert session_of({"x-grok-session-id": "g", "x-grok-conv-id": "turn-summary-1"}) == ""
    assert session_of({"x-grok-session-id": "g", "x-grok-conv-id": "g"}) == "g"
    assert len(session_of({"session_id": "x" * 300})) == 128


# Quotas

def _status(now: float) -> dict:
    limits = [{"limit_key": "primary", "label": "5h", "unit": "percent", "used_fraction": 0.5}]
    return {"providers": [{
        "id": "openai-codex", "label": "ChatGPT", "enabled": True, "billing": "subscription", "plan": "plus",
        "keys": [{"credential_id": "c1", "email": "a@example.com", "label": "", "account": "a@example.com",
                  "enabled": True, "plan": "plus",
                  "quota": {"kind": "windowed", "limits": limits, "fetched_at": now, "stale": False,
                            "read_error": None, "read_at": now}},
                 {"credential_id": "c2", "email": "", "label": "", "account": "Key ····abcd", "enabled": False,
                  "quota": {"kind": "none", "limits": [], "read_error": None}}]}]}


def test_quotas_are_each_keys_card_with_when_it_last_answered(client, ledger, monkeypatch) -> None:
    from openprogram.models.listing import provider_status
    now = time.time()
    asked = []

    def build(*, refresh="none", now=None, **_):
        asked.append(refresh)
        return _status(now)
    monkeypatch.setattr(provider_status, "build_status", build)
    _harness_call(ledger, "openai-codex", "c1", now - 60)
    told = client.get(BASE + "/quotas", params={"kept": "1"}).json()
    assert asked == ["none"] and told["object"] == "list" and told["search"] == []
    (card,) = told["data"]  # a key with nothing read has no card
    assert card["provider"] == "openai-codex" and card["account"] == "c1" and card["user"] == "a@example.com"
    assert card["kind"] == "windowed" and card["on"] and card["last"]
    assert abs(card["last_served_at"] - (now - 60)) < 1
    client.get(BASE + "/quotas")
    assert asked[-1] == "stale"  # not kept: the endpoints older than ten minutes read first


def test_the_search_keys_quota_is_read_and_kept(client, ledger, monkeypatch) -> None:
    from openprogram.models.gateway import search_quota
    from openprogram.models.listing import provider_status
    monkeypatch.setattr(provider_status, "build_status", lambda **_: {"providers": []})
    monkeypatch.setattr(search_quota, "_key", lambda: "tvly-secret-0123456789")
    asks = []

    def ask(key):
        asks.append(key)
        return 200, json.dumps({"key": {"usage": 10, "limit": None},
                                "account": {"current_plan": "Researcher", "plan_usage": 1000, "plan_limit": 1000,
                                            "paygo_usage": 0, "paygo_limit": None}})
    monkeypatch.setattr(search_quota, "_ask", ask)
    assert client.get(BASE + "/quotas", params={"kept": "1"}).json()["search"] == []  # nothing read yet
    (row,) = client.get(BASE + "/quotas").json()["search"]
    assert row["key"] == "tvly····6789" and "secret" not in json.dumps(row)
    assert row["of"] == "plan" and row["used"] == 1000 and row["used_up"] and row["plan"] == "Researcher"
    client.get(BASE + "/quotas")
    assert len(asks) == 1  # kept two minutes
    assert client.get(BASE + "/quotas", params={"kept": "1"}).json()["search"][0]["used"] == 1000


def test_tavily_usage_is_read_as_magpie_reads_it() -> None:
    from openprogram.models.gateway.search_quota import UsageUnread, read_tavily_usage
    own = read_tavily_usage({"key": {"usage": 5, "limit": 100}, "account": {"plan_limit": 1000, "plan_usage": 900}})
    assert own["of"] == "key" and own["used"] == 5 and own["limit"] == 100 and not own["used_up"]
    free = read_tavily_usage({"key": {"usage": 7, "limit": None}, "account": {"plan_limit": None}})
    assert free["unlimited"] and free["used"] == 7 and not free["used_up"]
    paygo = read_tavily_usage({"key": {"usage": 1, "limit": None},
                               "account": {"plan_limit": 10, "plan_usage": 10, "paygo_limit": 50, "paygo_usage": 20}})
    assert paygo["paygo_left"] == 30 and not paygo["used_up"]
    for bad in ({}, {"key": {"usage": 1}}, {"key": {"limit": 5}}, {"key": {"usage": 1, "limit": None}, "account": {}}):
        with pytest.raises(UsageUnread):
            read_tavily_usage(bad)


def test_a_failed_search_quota_read_is_unknown_never_zero(ledger, monkeypatch) -> None:
    from openprogram.models.gateway import search_quota
    monkeypatch.setattr(search_quota, "_key", lambda: "tvly-secret-0123456789")

    def broken(key):
        raise OSError(f"refused for {key}")
    (row,) = search_quota.search_quotas(ask=broken)
    assert not row["known"] and "tvly-secret-0123456789" not in row["err"] and "tvly····6789" in row["err"]


def test_quota_history_is_the_kept_samples(client, ledger) -> None:
    from openprogram.models.usage.quota import default_store
    now = time.time()
    default_store.observe("kimi", "k1", [_limit("primary", "5h", 0.2, 300, now + 3600, now)], force_write=True)
    told = client.get(BASE + "/quotas/history", params={"days": "2"}).json()["data"]
    assert [(s["provider"], s["account"], s["label"]) for s in told] == [("kimi", "k1", "5h")]
    assert told[0]["points"][0]["used_fraction"] == pytest.approx(0.2)
    assert client.get(BASE + "/quotas/history", params={"provider": "other"}).json()["data"] == []
    assert client.get(BASE + "/quotas/history", params={"user": "k1"}).json()["data"]
    assert client.get(BASE + "/quotas/history", params={"user": "nobody"}).json()["data"] == []


def test_a_spent_window_tells_the_reset_on_its_own_line(client, provider, ledger, monkeypatch) -> None:  # noqa: F811
    from openprogram.models.gateway import status
    from openprogram.models.listing import provider_status
    from openprogram.models.usage.quota import default_store
    assert status.go_duration(3723) == "1h2m3s" and status.go_duration(240) == "4m0s" and status.go_duration(9) == "9s"
    assert status.quota_reset_hint("spent", 100.0, now=40.5) == "spent\nopenprogram: (reset after 1m0s)"
    assert status.quota_reset_hint("spent (reset after 1s)", 100.0, now=0) == "spent (reset after 1s)"
    assert status.quota_reset_hint("spent", 10.0, now=20.0) == "spent"
    monkeypatch.setattr(provider_status, "keys_of", lambda pid: [{"credential_id": "a", "enabled": True},
                                                                 {"credential_id": "b", "enabled": True}])
    now = time.time()
    default_store.observe("gateway-test", "a", [_limit("primary", "5h", 1.0, 300, now + 600, now)])
    # another key may answer sooner: no hint
    assert status.reset_back("gateway-test", now) is None
    default_store.observe("gateway-test", "b", [_limit("primary", "5h", 1.0, 300, now + 300, now),
                                                _limit("secondary", "Weekly", 1.0, 10080, now + 900, now)])
    assert status.reset_back("gateway-test", now) == pytest.approx(now + 600)
    provider.replies.append([("error", "rate_limit")])
    refused = client.post("/gateway/anthropic/v1/messages", json={
        "model": REF, "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]})
    assert refused.status_code == 429
    assert "\nopenprogram: (reset after " in refused.json()["error"]["message"]


# Accounts

def test_accounts_list_every_credential_never_a_key(client, ledger, monkeypatch) -> None:
    from openprogram.models.gateway import conversion
    from openprogram.models.listing import provider_status
    monkeypatch.setattr(provider_status, "connected_providers", lambda: [
        {"id": "openai-codex", "label": "ChatGPT", "enabled": True}, {"id": "deepseek", "label": "DeepSeek",
                                                                      "enabled": False}])
    keys = {"openai-codex": [{"credential_id": "c1", "kind": "oauth", "account": "a@example.com",
                              "email": "a@example.com", "enabled": True}],
            "deepseek": [{"credential_id": "k1", "kind": "api_key", "account": "Key ····abcd", "email": "",
                          "enabled": True}]}
    monkeypatch.setattr(provider_status, "keys_of", lambda pid: keys[pid])
    monkeypatch.setattr(provider_status, "plan_of", lambda pid, ks: "plus")
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [
        {"id": "deepseek/deepseek-chat", "provider": "deepseek", "name": "DS", "thinking_levels": []}])
    told = client.get(BASE + "/accounts").json()["data"]
    assert [(a["provider"], a["id"], a["kind"], a["on"]) for a in told] == [
        ("openai-codex", "c1", "account", True), ("deepseek", "k1", "key", False)]
    assert told[0]["user"] == "a@example.com" and told[0]["plan"] == "plus" and "models" not in told[0]
    ids = client.get(BASE + "/accounts", params={"provider": "deepseek", "models": "1"}).json()["data"]
    assert ids == [{**told[1], "models": ["deepseek-chat"]}]
    full = client.get(BASE + "/accounts", params={"provider": "deepseek", "models": "full"}).json()["data"]
    assert full[0]["models"][0]["id"] == "deepseek/deepseek-chat"


# Usage

def test_usage_summary_and_pages(client, ledger) -> None:
    from openprogram.models.usage.event import UsageEvent
    now = time.time()
    _harness_call(ledger, "deepseek", "k1", now - 30, agent="codex", tokens=100)
    _harness_call(ledger, "deepseek", "k1", now - 20, agent="claude_code", tokens=50)
    ledger.append(UsageEvent(ts=now - 10, call_kind="chat", provider="openai", model_id="gpt",
                             input_tokens=5, total_tokens=5))
    summary = client.get(BASE + "/usage", params={"period": "today"}).json()
    assert summary["period"] == "today" and summary["totals"]["requests"] == 3
    agents = {a["agent"]: a for a in summary["by_agent"]}
    assert set(agents) == {"codex", "claude_code", "openprogram"} and agents["codex"]["input_tokens"] == 100
    assert client.get(BASE + "/usage", params={"period": "weird"}).json()["period"] == "30d"
    page = client.get(BASE + "/usage/requests", params={"limit": "2"}).json()
    assert page["total"] == 3 and [r["agent"] for r in page["data"]] == ["openprogram", "claude_code"]
    gw = client.get(BASE + "/usage/requests", params={"via": "gateway", "agent": "codex"}).json()["data"]
    assert [(r["agent"], r["in"], r["via"], r["account"]) for r in gw] == [("codex", 100, "gateway", "k1")]
    assert client.get(BASE + "/usage/requests", params={"day": "13-10"}).status_code == 400


def test_usage_feed_tells_changes_after_a_cursor(client, ledger) -> None:
    now = time.time()
    _harness_call(ledger, "deepseek", "k1", now - 5)
    start = client.get(BASE + "/usage/requests", params={"cursor": "start"}).json()
    assert len(start["rows"]) == 1 and not start["more"]
    here = client.get(BASE + "/usage/requests", params={"cursor": "now"}).json()
    assert here["rows"] == [] and here["cursor"] == start["cursor"]
    _harness_call(ledger, "deepseek", "k1", now - 1, agent="codex")
    after = client.get(BASE + "/usage/requests", params={"cursor": start["cursor"]}).json()
    assert [r["agent"] for r in after["rows"]] == ["codex"]
    changed = client.get(BASE + "/usage/requests", params={"cursor": start["cursor"], "agent": "codex"})
    assert changed.status_code == 400 and changed.json()["error"]["code"] == "cursor_filter_changed"
    assert client.get(BASE + "/usage/requests", params={"cursor": "junk"}).json()["error"]["code"] == "cursor_invalid"


def test_reported_usage_is_written_once_and_told_apart(client, ledger) -> None:
    record = {"t": "2026-10-13T08:00:00.123456789Z", "agent": "my-cli", "provider": "deepseek",
              "model": "deepseek-chat", "in": 1000, "out": 10, "status": 200, "rid": "r-1", "cost": 0.5,
              "ttft_ms": 300, "first_text_ms": 400, "ms": 900}
    posted = client.post(BASE + "/usage/requests", json=[record, {**record, "rid": "r-2", "cost": None}])
    assert posted.status_code == 200, posted.text
    assert posted.json()["accepted"] == 2 and posted.json()["skipped"] == 0
    again = client.post(BASE + "/usage/requests", json=record).json()
    assert again == {"accepted": 0, "skipped": 1, "records": [{"index": 0, "rid": "r-1", "status": "skipped"}]}
    rows = client.get(BASE + "/usage/requests", params={"via": "reported", "period": "all"}).json()["data"]
    assert {r["agent"] for r in rows} == {"my-cli"} and {r["via"] for r in rows} == {"reported"}
    paid = next(r for r in rows if r["cost"] == 0.5)
    assert paid["ttft_ms"] == 300 and paid["cost_known"] and paid["in"] == 1000
    # one bad record: none is written, and the answer names it and its field
    bad = client.post(BASE + "/usage/requests", json=[{**record, "rid": "r-3"}, {**record, "rid": "r-4", "in": -1}])
    assert bad.status_code == 400 and bad.json()["error"]["param"] == "in" and bad.json()["error"]["index"] == 1
    assert client.get(BASE + "/usage/requests", params={"via": "reported", "period": "all"}).json()["total"] == 2
    assert client.post(BASE + "/usage/requests", content=b"{}", headers={"content-type": "text/plain"}).status_code == 415


def test_reported_records_are_checked_field_by_field() -> None:
    from openprogram.models.gateway.status import StatusError, parse_ingest, parse_reported
    now = time.time()
    good = {"t": "2026-10-13T08:00:00Z", "agent": "a", "provider": "p", "model": "m", "status": 200, "rid": "x"}
    assert parse_reported(0, good, now)["t"] == pytest.approx(1791878400.0)

    def fault(change: dict) -> str:
        with pytest.raises(StatusError) as caught:
            parse_reported(0, {**good, **change}, now)
        return caught.value.param
    assert fault({"extra": 1}) == "extra"
    assert fault({"rid": ""}) == "rid"
    assert fault({"agent": "a\x01"}) == "agent"
    assert fault({"t": "2026-10-13 08:00:00"}) == "t"
    assert fault({"t": "1999-01-01T00:00:00Z"}) == "t"
    assert fault({"status": 42}) == "status"
    assert fault({"in": 1.5}) == "in"
    assert fault({"cache_write": 1, "cache_write_1h": 2}) == "cache_write_1h"
    assert fault({"ms": 10, "first_text_ms": 20}) == "first_text_ms"
    assert fault({"ttft_ms": 50, "first_text_ms": 20}) == "first_text_ms"
    assert fault({"ms": 80, "flow_ms": 200}) == "flow_ms"
    assert fault({"cost": -1}) == "cost"
    for body in (b"", b"[]", b"7"):
        with pytest.raises(StatusError):
            parse_ingest(body, now)


# The status line

def test_the_status_line_endpoint_prints_the_scripts_line(client, provider, ledger, monkeypatch) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import claude_statusline as line
    from openprogram.models.usage.quota import default_store
    now = time.time()
    default_store.observe("openai-codex", "c1", [_limit("primary", "5h", 0.62, 300, now + 3600, now),
                                                  _limit("secondary", "Weekly", 0.41, 10080, now + 86400, now)],
                          force_write=True)
    default_store.observe("kimi", "k1", [_limit("primary", "5h", 0.1, 300, now - 1, now)], force_write=True)
    auth = ledger._path().parent / "auth" / "openai-codex"
    auth.mkdir(parents=True)
    (auth / "credentials.json").write_text(json.dumps({"credentials": [
        {"id": "c1", "label": "", "identity": {"email": "a@example.com"}}]}))
    # nothing served lately: every account with windows
    stdin = json.dumps({"session_id": "s-9", "model": {"id": "gateway-test/scripted-1"}})
    told = client.post(BASE + "/statusline", content=stdin).text
    assert told == "→ gateway-test/scripted-1 | kimi 5h 0% | openai-codex a@example.com 5h 62% 7d 41%\n"
    # one served lately: it alone, starred; the session's route names the model
    _harness_call(ledger, "openai-codex", "c1", now - 5)
    provider.replies.append([("text", "x")])
    client.post("/gateway/anthropic/v1/messages", headers={"x-claude-code-session-id": "s-9"}, json={
        "model": REF, "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]})
    told = client.post(BASE + "/statusline", content=stdin).text
    assert told == f"→ {REF} | openai-codex a@example.com* 5h 62% 7d 41%\n"

    out = io.StringIO()
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"model": {"id": REF}})))
    monkeypatch.setattr("sys.stdout", out)
    assert line.main(["--db", str(ledger._path())]) == 0
    assert out.getvalue() == told
    assert client.get(BASE + "/statusline", params={"only": "kimi"}).text == "kimi 5h 0%\n"
    as_json = client.get(BASE + "/statusline", params={"session": "s-9", "format": "json"}).json()
    assert as_json["model"] == REF and as_json["accounts"][0]["last"]
    assert as_json["text"] == told.strip()


def test_the_usage_hook_is_heard_only_for_a_routes_harness_calls() -> None:
    from openprogram.models.gateway import trace
    t = trace.default
    r = t.begin("codex", REF, "gateway-test")
    t.start_try(r, REF)
    event = SimpleNamespace(call_kind="harness", provider="gateway-test", model_id="other", credential_id="c9",
                            total_tokens=7, output_tokens=2)
    trace._on_usage(event)  # no route in this context
    assert r.tokens == 0
    token = trace._current.set(r)
    try:
        trace._on_usage(SimpleNamespace(**{**vars(event), "call_kind": "chat"}))
        trace._on_usage(event)
    finally:
        trace._current.reset(token)
    assert r.tokens == 7 and r.tries[0].account == "c9" and r.served == "gateway-test/other"



def test_route_events_stream_each_change_after_the_cursor(client, ledger, monkeypatch) -> None:
    import asyncio

    from openprogram.interfaces.server.routes import gateway_status
    from openprogram.models.gateway import trace
    monkeypatch.setattr(gateway_status, "BEAT", 0.01)
    cursor = client.get(BASE + "/route-events/snapshot").json()["cursor"]
    r = trace.default.begin("codex", REF, "gateway-test")
    trace.default.start_try(r, REF)
    asked = []

    async def gone() -> bool:
        asked.append(1)
        return len(asked) > 2  # the reader goes after a heartbeat

    async def read() -> list[str]:
        return [chunk async for chunk in gateway_status.event_stream(gone, cursor, trace.default.activity_after(cursor))]
    frames = asyncio.run(read())
    assert frames[0].startswith(f"id: {cursor.split(':')[0]}:1\nevent: route\ndata: ")
    first = json.loads(frames[0].split("data: ", 1)[1])
    assert first["kind"] == "request_started" and first["route"]["agent"] == "codex"
    assert "event: heartbeat" in frames[-1]
    # a cursor fallen out of the feed: a reset
    trace.default.reset()

    async def behind() -> list[str]:
        async def never() -> bool:
            return False
        out = []
        async for chunk in gateway_status.event_stream(never, cursor, []):
            out.append(chunk)
            if len(out) == 1:
                trace.default.begin("codex", REF, "gateway-test")
        return out
    assert "event: reset" in asyncio.run(behind())[-1]
