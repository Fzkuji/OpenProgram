"""A request refused for a short limit waits for its key and is sent again."""
from __future__ import annotations

import asyncio
import time

import pytest

from openprogram.models.auth import selection
from openprogram.models.auth.credential_provider import CredentialProvider, set_credential_provider_for_testing
from openprogram.models.auth.store import AuthStore, set_store_for_testing
from openprogram.models.auth.types import Credential, CredentialData
from openprogram.models.providers.catalog.register import _load_builtin_providers
from openprogram.models.providers.streaming.stream import stream_simple
from openprogram.models.providers.types import Context, Model, SimpleStreamOptions, UserMessage
from tests.component.providers import _sse_server as wire
from tests.component.providers._sse_server import sse_server  # noqa: F401 -- fixture

ANSWER = "The whole answer."


@pytest.fixture
def store(tmp_path):
    _load_builtin_providers()
    value = AuthStore(root=tmp_path / "state")
    set_store_for_testing(value)
    set_credential_provider_for_testing(CredentialProvider(store=value))
    selection.forget_bindings()
    for provider in ("google", "anthropic"):
        value.add_credential(Credential(
            provider_id=provider, kind="api_key",
            payload=CredentialData(kind="api_key", auth_value=f"sk-{provider}-0000000000")))
    yield value
    set_store_for_testing(None)
    set_credential_provider_for_testing(None)


_MODELS = {
    "google": ("google-generative-ai", "gemini-2.5-flash", "/v1beta"),
    "anthropic": ("anthropic-messages", "claude-sonnet-4-5", ""),
}


async def _send(provider: str, server) -> list:
    api, model_id, path = _MODELS[provider]
    model = Model(id=model_id, name=model_id, api=api, provider=provider, base_url=server.url + path,
                  input=["text"], max_tokens=1000, context_window=200000)
    return [event async for event in stream_simple(
        model, Context(messages=[UserMessage(content="hi", timestamp=0)]), SimpleStreamOptions())]


def _google_429(period: str, delay: str) -> tuple[int, dict]:
    return 429, {"error": {
        "code": 429, "status": "RESOURCE_EXHAUSTED",
        "message": "You exceeded your current quota, please check your plan and billing details.",
        "details": [
            {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [
                {"quotaId": f"GenerateRequestsPer{period}PerProjectPerModel-FreeTier", "quotaValue": "10"}]},
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}]}}


def test_googles_limit_per_minute_is_waited_for_and_the_reply_completes(store, sse_server):  # noqa: F811
    server = sse_server(_google_429("Minute", "0.3s"), wire.gemini_text(ANSWER, "STOP"))
    events = asyncio.run(_send("google", server))
    assert server.requests == 2 and events[-1].type == "done"
    assert events[-1].message.content[0].text == ANSWER
    assert store.get("google").credentials[0].status == "ready"


def test_googles_daily_quota_of_a_model_holds_that_model_for_a_day(store, sse_server):  # noqa: F811
    server = sse_server(_google_429("Day", "0.3s"))
    with pytest.raises(Exception):
        asyncio.run(_send("google", server))
    row = store.get("google").credentials[0]
    assert server.requests == 1 and row.status == "ready"
    assert row.blocked_models[_MODELS["google"][1]] - time.time() * 1000 > 23 * 3600 * 1000
    assert selection.choose("google", "gemini-2.5-pro", record=False).id == row.id


_CLAUDE_429 = (429, {"type": "error", "error": {"type": "rate_limit_error", "message": "Rate limited"}})
_CLAUDE_OK = wire.anthropic_start() + wire.anthropic_text(ANSWER) + wire.anthropic_stop()


def test_requests_refused_together_count_one_limit_and_all_complete(store, sse_server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(selection, "COOLDOWN_BASE_MS", 1_500)
    together = 6
    server = sse_server(*[_CLAUDE_429] * together, _CLAUDE_OK, together=together)

    async def go():
        return await asyncio.gather(*(_send("anthropic", server) for _ in range(together)))

    marks: list[int] = []
    marked = selection._changed
    monkeypatch.setattr(selection, "_changed", lambda *a, **k: (marks.append(
        store.get("anthropic").credentials[0].strikes), marked(*a, **k)))
    replies = asyncio.run(go())
    assert [events[-1].type for events in replies] == ["done"] * together
    assert all(sum(event.type == "retry" for event in events) == 1 for events in replies)
    assert server.requests == 2 * together
    assert marks == [1], "one limit is announced once, with one strike"
